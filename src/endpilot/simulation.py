"""Pure, bounded local prediction for ordinary dry movement."""

from dataclasses import dataclass, field, replace
from itertools import product
import math
from typing import Literal, TYPE_CHECKING

if TYPE_CHECKING:
    from .blocks import Blocks


_LEDGE_DROP_HEIGHTS = (2, 3)
_GROUND_FRICTION = 0.546
_GROUND_ACCELERATION = 0.16277136 / _GROUND_FRICTION**3
_REST_SPEED = 0.003
# Dry ice and packed ice share a friction profile.
_ICE_RETENTION = 0.8918
_ICE_ACCELERATION = 0.02249064
_ICE_REST_SPEED = 0.001 * (1 - _ICE_RETENTION)
_PLAYER_HALF_WIDTH = 0.30
_PLAYER_HEIGHT = 1.8
_CONTACT_EPSILON = .0001
# Static shapes in the observed palette can extend outside the owning cell.
_SHAPE_BOTTOM = -1 / 16
_SHAPE_TOP = 1.5
_JUMP_TAKEOFF_SPEED = 0.42
_JUMP_BOOST_PER_LEVEL = 0.10
_AIR_FRICTION = 0.91
_JUMP_GRAVITY = 0.08
_JUMP_VERTICAL_DRAG = 0.98
_STEP_HEIGHT = 0.5
# An unboosted jump peaks near 1.25. Keep one eighth of a block
# below the apex for horizontal clearance onto the next snow layer.
_SNOW_STEP_LIMIT = 1.125
_SNEAK_SCALE = 0.3  # Wire axes
_SNEAK_IMPULSE = _SNEAK_SCALE * 0.98  # Dry prediction after input damping
_SNEAK_INSET = 0.025
_SNEAK_INCREMENT = 0.05
_SNEAK_PROBE_DEPTH = (9 / 16) * 1.01
_POSE_TOLERANCE = 0.00003
_EPSILON = 1e-8
_CAPTURE_WIDTH = 5
_CAPTURE_HEIGHT = 7
_COLLISION_ROUNDING = 0.000008
type _Box = tuple[float, float, float, float, float, float]
type _Support = bool | Literal["ice"]
type _Cell = tuple[tuple[_Box, ...], _Support]


def _overlap_times(origin, delta, low, high):
    """Open interval of a moving point inside an expanded collision slab.

    Do not clip to the tick here. Continuous support needs to distinguish
    strict overlap at each endpoint from merely touching the surface.
    """
    if delta == 0:
        return (-math.inf, math.inf) if low < origin < high else (1., 0.)
    a, b = (low - origin) / delta, (high - origin) / delta
    return (a, b) if delta > 0 else (b, a)


def _world_boxes(cell, boxes):
    return tuple(tuple(value + cell[i % 3] for i, value in enumerate(box)) for box in boxes)


def _manual_acceleration(speed: float, grounded: bool, sprinting: bool) -> float:
    return speed * _GROUND_ACCELERATION if grounded else 0.026 if sprinting else 0.02


def _ice_braking_speed(distance: float) -> float:
    """Largest first step that can brake to rest within the remaining distance."""
    if not math.isfinite(distance) or distance < 0:
        raise ValueError("braking distance must be finite and nonnegative")
    # With maximum opposing input each subsequent step is retention * v - a.
    # Sum those affine terms until the next tick can cancel all residual motion.
    weight = retention = 1.
    loss = offset = 0.
    while True:
        speed = (distance + loss) / weight
        retention *= _ICE_RETENTION
        offset = _ICE_RETENTION * offset + _ICE_ACCELERATION
        if retention * speed <= offset:
            return speed
        weight += retention
        loss += offset


def _horizontal_delta(strafe: float, forward: float, yaw: float, step: float, scale: float) -> tuple[float, float]:
    # Normalize full-strength diagonal motion without changing the raw inputs.
    step /= max(1.0, math.hypot(scale * strafe, scale * forward))
    return (step * (strafe * math.cos(yaw) - forward * math.sin(yaw)),
            step * (forward * math.cos(yaw) + strafe * math.sin(yaw)))


def _horizontal_retention(dx: float, dz: float, drag: float, rest: float) -> tuple[float, float]:
    """Retain horizontal motion after a frame using the caller's model."""
    vx, vz = dx * drag, dz * drag
    return (0.0 if abs(vx) < rest else vx, 0.0 if abs(vz) < rest else vz)


def _horizontal_velocity(dx: float, dz: float, grounded: bool, *, ice: bool = False) -> tuple[float, float]:
    drag = _ICE_RETENTION if ice else _GROUND_FRICTION if grounded else _AIR_FRICTION
    rest = _ICE_REST_SPEED if ice else _REST_SPEED
    return _horizontal_retention(dx, dz, drag, rest)


def _water_exit_step(y: float, velocity: float, bank: float) -> tuple[float, float]:
    """Predict one held jump frame against a clear, one-block bank in still water."""
    rise = velocity + 0.04
    y += rise
    velocity = rise * 0.8 - 0.005
    # The liquid exit tests clearance above the next vertical step.
    # Once the player clears the water, resume ordinary airborne drag.
    if rise < 0.3 and y + velocity + 0.6 >= bank:
        velocity = 0.3
    return y, velocity


def _jump_step(
    y: float, floor_y: float, rise: float, *,
    gravity: float = _JUMP_GRAVITY, vertical_drag: float = _JUMP_VERTICAL_DRAG,
) -> tuple[float, float]:
    return max(floor_y, y + rise), (rise - gravity) * vertical_drag


def _runout(source: tuple[int, int, int], landing: tuple[int, int, int]) -> tuple[int, int, int]:
    return 2 * landing[0] - source[0], landing[1], 2 * landing[2] - source[2]


def _is_diagonal_rise(source, landing):
    return landing[1] == source[1] + 1 and abs(landing[0] - source[0]) == abs(landing[2] - source[2]) == 1


def _is_dry_ledge_drop(source: tuple[int, int, int], landing: tuple[int, int, int]) -> bool:
    return (source[1] - landing[1] in _LEDGE_DROP_HEIGHTS
            and abs(landing[0] - source[0]) + abs(landing[2] - source[2]) == 1)


@dataclass(frozen=True, slots=True)
class PlayerSimulationControls:
    """One frame of local movement axes, jump and sneak.

    Positive axes move left and forward relative to yaw. Supply a yaw in
    Bedrock degrees to turn for this frame. Omit it to retain the state's yaw.
    """

    strafe: float = 0.0
    forward: float = 0.0
    jump: bool = False
    yaw: float | None = None
    sneak: bool = False

    def __post_init__(self):
        if not (-1 <= self.strafe <= 1 and -1 <= self.forward <= 1):
            raise ValueError("simulation axes must be finite and within [-1, 1]")
        if not isinstance(self.jump, bool):
            raise TypeError("simulation jump must be boolean")
        if not isinstance(self.sneak, bool):
            raise TypeError("simulation sneak must be boolean")
        if self.yaw is not None and not math.isfinite(self.yaw):
            raise ValueError("simulation yaw must be finite")


@dataclass(frozen=True, slots=True)
class _Terrain:
    origin: tuple[int, int, int]
    half_width: float
    height: float
    cells: tuple[_Cell | Literal[False] | None, ...]
    water_gap: tuple[int, int, int] | None = None

    # Repeated sweeps during prediction often span exactly the same cells.
    # Only this immutable capture can reuse the shapes, never a later world view.
    _sweeps: dict[tuple[range, range, range], tuple[tuple[_Box, _Support], ...]] = field(
        default_factory=dict, init=False, repr=False, compare=False,
    )

    def body(self, feet: tuple[float, float, float]) -> _Box:
        x, y, z = feet
        w = self.half_width
        return x - w, y, z - w, x + w, y + self.height, z + w

    def boxes(
        self, body: _Box, delta: tuple[float, float, float] = (0.0, 0.0, 0.0),
    ) -> tuple[tuple[_Box, _Support], ...] | Literal[False] | None:
        # The collision catalog reaches half a block above and 1/16 below a cell.
        # Include that span when checking for cells with unresolved geometry.
        dx, dy, dz = delta
        min_x, min_y, min_z, max_x, max_y, max_z = body
        ox, oy, oz = self.origin
        columns = range(math.floor(min_x + min(0, dx) + _EPSILON) - ox,
                        math.ceil(max_x + max(0, dx) - _EPSILON) - ox)
        layers = range(math.floor(min_y + min(0, dy) - 0.5 - _EPSILON) - oy,
                       math.ceil(max_y + max(0, dy) + 0.0625 - _EPSILON) - oy)
        rows = range(math.floor(min_z + min(0, dz) + _EPSILON) - oz,
                     math.ceil(max_z + max(0, dz) - _EPSILON) - oz)
        if (columns.start < 0 or columns.stop > _CAPTURE_WIDTH or rows.start < 0
                or rows.stop > _CAPTURE_WIDTH or layers.start < 0 or layers.stop > _CAPTURE_HEIGHT):
            return None
        key = columns, layers, rows
        cached = self._sweeps.get(key)
        if cached is not None:
            return cached
        boxes = []
        for x, y, z in product(columns, layers, rows):
            cell = self.cells[(x * _CAPTURE_HEIGHT + y) * _CAPTURE_WIDTH + z]
            if not isinstance(cell, tuple):
                return cell
            shapes, ordinary = cell
            for shape in shapes:
                boxes.append((shape, ordinary))
        result = tuple(boxes)
        self._sweeps[key] = result
        return result


def _overlap(body: _Box, box: _Box, axis: int) -> bool:
    return body[axis] < box[axis + 3] - _EPSILON and body[axis + 3] > box[axis] + _EPSILON


def _offset(body: _Box, axis: int, movement: float) -> _Box:
    x0, y0, z0, x1, y1, z1 = body
    if axis == 0:
        return x0 + movement, y0, z0, x1 + movement, y1, z1
    if axis == 1:
        return x0, y0 + movement, z0, x1, y1 + movement, z1
    return x0, y0, z0 + movement, x1, y1, z1 + movement


def _clip(body: _Box, boxes: tuple[tuple[_Box, _Support], ...], axis: int, movement: float) -> float:
    if movement == 0:
        return movement
    a, b = ((1, 2), (0, 2), (0, 1))[axis]
    eps = _EPSILON
    for box, _ in boxes:
        if not (body[a] < box[a + 3] - eps and body[a + 3] > box[a] + eps
                and body[b] < box[b + 3] - eps and body[b + 3] > box[b] + eps):
            continue
        if movement > 0 and body[axis + 3] <= box[axis] + eps:
            movement = min(movement, max(0, box[axis] - body[axis + 3]))
        elif movement < 0 and body[axis] >= box[axis + 3] - eps:
            movement = max(movement, min(0, box[axis + 3] - body[axis]))
    return movement


def _slide(body: _Box, boxes: tuple[tuple[_Box, _Support], ...], dx: float, dz: float) -> tuple[float, float] | None:
    x = _clip(body, boxes, 0, dx)
    z = _clip(_offset(body, 0, x), boxes, 2, dz)
    if abs(dx) > _EPSILON and abs(dz) > _EPSILON:
        # Limit the result to contacts that don't depend on the horizontal axis order.
        first_z = _clip(body, boxes, 2, dz)
        after_x = _clip(_offset(body, 2, first_z), boxes, 0, dx)
        if abs(after_x - x) > _EPSILON or abs(first_z - z) > _EPSILON:
            return None
    return x, z


def _feet_contact(
    body: _Box, boxes: tuple[tuple[_Box, _Support], ...], tolerance: float = _EPSILON,
) -> tuple[float, _Support] | Literal[False] | None:
    contact = False
    for box, profile in boxes:
        if (_overlap(body, box, 0) and _overlap(body, box, 2)
                and abs(body[1] - box[4]) <= tolerance):
            if not profile or (contact is not False and contact[1] != profile):
                return None
            contact = (float(box[4]) if contact is False else max(contact[0], box[4]), profile)
    return contact


def _feet_support(
    body: _Box, boxes: tuple[tuple[_Box, _Support], ...], tolerance: float = _EPSILON,
) -> float | Literal[False] | None:
    contact = _feet_contact(body, boxes, tolerance)
    return contact[0] if isinstance(contact, tuple) else contact


def _ordinary_ground_profile(state: "PlayerSimulationState") -> _Support | None:
    if not state.on_ground:
        return False
    body = state._terrain.body(state.feet_position)
    boxes = state._terrain.boxes(body)
    if not isinstance(boxes, tuple):
        return None
    contact = _feet_contact(body, boxes, _POSE_TOLERANCE)
    return contact[1] if isinstance(contact, tuple) else None


def _collision_pose(terrain: _Terrain, feet: tuple[float, float, float]) -> tuple[float, float, float] | None:
    body = terrain.body(feet)
    boxes = terrain.boxes(body)
    if not isinstance(boxes, tuple):
        return None
    for box, _ in boxes:
        if not all(_overlap(body, box, axis) for axis in range(3)):
            continue
        for axis in range(3):
            below = box[axis + 3] - body[axis]
            above = body[axis + 3] - box[axis]
            if 0 < below <= _POSE_TOLERANCE:
                shift = below + _COLLISION_ROUNDING
            elif 0 < above <= _POSE_TOLERANCE:
                shift = -above - _COLLISION_ROUNDING
            else:
                continue
            # A float32 correction can cross a contact face by less than a wire step.
            feet = tuple(value + (shift if i == axis else 0.) for i, value in enumerate(feet))
            body = terrain.body(feet)
            break
    boxes = terrain.boxes(body)
    if not isinstance(boxes, tuple) or any(all(_overlap(body, box, a) for a in range(3)) for box, _ in boxes):
        return None
    return feet


def _sneak_travel(terrain: _Terrain, body: _Box, dx: float, dz: float):
    """Constrain carried and newly requested travel using observed support under the feet."""
    left, feet, near, right, _, far = body
    footprint = (left + _SNEAK_INSET, feet - _SNEAK_PROBE_DEPTH, near + _SNEAK_INSET,
                 right - _SNEAK_INSET, feet, far - _SNEAK_INSET)
    boxes = terrain.boxes(footprint, (dx, 0., dz))
    if not isinstance(boxes, tuple):
        return boxes
    floors = [box for box, _ in boxes if _overlap(footprint, box, 1)]

    def supported(x, z):
        moved = _offset(_offset(footprint, 0, x), 2, z)
        return any(_overlap(moved, box, 0) and _overlap(moved, box, 2) for box in floors)

    def shorten(value):
        return math.copysign(max(0., abs(value) - _SNEAK_INCREMENT), value)

    # Preserve travel parallel to a ledge. Two individually supported
    # components can still cross an exposed inside corner together.
    while dx and not supported(dx, 0.):
        dx = shorten(dx)
    while dz and not supported(0., dz):
        dz = shorten(dz)
    while dx and dz and not supported(dx, dz):
        dx, dz = shorten(dx), shorten(dz)
    return dx, dz


def _clip_step(terrain: _Terrain, body: _Box, delta: tuple[float, float, float]):
    boxes = terrain.boxes(body, delta)
    if not isinstance(boxes, tuple):
        return boxes
    dx, dy, dz = delta
    dy = _clip(body, boxes, 1, dy)
    slide = _slide(_offset(body, 1, dy), boxes, dx, dz)
    if slide is None:
        return False
    return (slide[0], dy, slide[1]), boxes


def _clip_ladder_step(terrain: _Terrain, feet: tuple[float, float, float],
                      delta: tuple[float, float, float]) -> tuple[float, float, float] | None:
    feet = _collision_pose(terrain, feet)
    if feet is None:
        return None
    clipped = _clip_step(terrain, terrain.body(feet), delta)
    if not isinstance(clipped, tuple):
        return None
    movement, _ = clipped
    return tuple(value + step for value, step in zip(feet, movement, strict=True))


@dataclass(frozen=True, slots=True)
class PlayerSimulationState:
    """A forkable dry movement snapshot from Client.capture_simulation_state.

    Feet position is in blocks. Velocity is the carried motion for the next
    step in blocks per tick. Yaw is in Bedrock degrees.
    """

    feet_position: tuple[float, float, float]
    velocity: tuple[float, float, float]
    on_ground: bool
    yaw: float
    _terrain: _Terrain = field(repr=False)


def _capture_simulation_pose(
    blocks: "Blocks", feet: tuple[float, float, float], body_size: tuple[float, float],
    yaw: float,
) -> PlayerSimulationState | None:
    pose = _capture_pose(blocks, feet, body_size, yaw, ordinary=False)
    return None if pose is False else pose


def _capture_terrain(
    blocks: "Blocks", feet, body_size=(.60, 1.80), *, ladder=False, ordinary=False, origin=None, allow_ice=False, water_gap=None,
) -> _Terrain:

    if origin is None:
        x, y, z = feet
        origin = math.floor(x) - 2, math.floor(y + _POSE_TOLERANCE) - 2, math.floor(z) - 2
    ox, oy, oz = origin
    cells = []
    for cell in product(range(ox, ox + _CAPTURE_WIDTH), range(oy, oy + _CAPTURE_HEIGHT),
                        range(oz, oz + _CAPTURE_WIDTH)):
        # A jump can sweep over the surface of one verified source block.
        # It supplies no support. Never extrapolate dry motion into the water.
        if cell == water_gap:
            cells.append(((), False))
            continue
        cells.append(blocks.terrain.simulation_cell(cell, ordinary=ordinary, ladder=ladder, allow_ice=allow_ice))
    width, height = body_size
    return _Terrain(origin, max(_PLAYER_HALF_WIDTH, width / 2), max(1.8, height), tuple(cells), water_gap)


def _capture_pose(
    blocks, feet, body_size, yaw, *, ordinary, on_ground=True, velocity=(0., 0., 0.), terrain_origin=None, allow_ice=False, water_gap=None,
) -> PlayerSimulationState | Literal[False] | None:
    if not all(map(math.isfinite, feet)):
        return False
    if water_gap is not None and (feet[1] < water_gap[1] + 1 - _EPSILON
                                  or blocks.terrain.still_water(water_gap) is not True):
        return False
    terrain = _capture_terrain(blocks, feet, body_size, ordinary=ordinary, origin=terrain_origin,
                               allow_ice=allow_ice, water_gap=water_gap)
    body = terrain.body(feet)
    boxes = terrain.boxes(body)
    if not isinstance(boxes, tuple):
        return boxes
    if on_ground:
        support = _feet_support(body, boxes, _POSE_TOLERANCE)
        if support is None or support is False:
            return support
        feet = (feet[0], support, feet[2])
        body = terrain.body(feet)
    if any(all(_overlap(body, box, axis) for axis in range(3)) for box, _ in boxes):
        return False
    return PlayerSimulationState(feet, velocity, on_ground, yaw, terrain)


def simulate_player_step(
    state: PlayerSimulationState, controls: PlayerSimulationControls, *,
    gravity: float = _JUMP_GRAVITY, vertical_drag: float = _JUMP_VERTICAL_DRAG,
) -> PlayerSimulationState | None:
    """Predict one input tick using only the immutable snapshot and controls.

    After applying this tick's vertical displacement, subtract ``gravity`` in
    blocks per tick squared and multiply by ``vertical_drag`` to obtain the
    next tick's vertical speed. Both parameters must be finite. Gravity zero
    adds no downward acceleration. A multiplier of one applies no damping.
    The parameters apply to this step only.

    Return None if the sweep leaves confirmed dry geometry, lands on an
    unsupported material, encounters an ambiguous corner, or produces a
    non-finite result. Branches can reuse any earlier state after disconnect.
    """
    if not isinstance(state, PlayerSimulationState) or not isinstance(controls, PlayerSimulationControls):
        raise TypeError("expected PlayerSimulationState and PlayerSimulationControls")
    if not math.isfinite(gravity) or not math.isfinite(vertical_drag):
        raise ValueError("gravity and vertical_drag must be finite")
    result = _simulate_dry_step(state, controls, gravity=gravity, vertical_drag=vertical_drag)
    return None if result is False else result


def _simulate_dry_step(
    state: PlayerSimulationState, controls: PlayerSimulationControls, *,
    gravity: float = _JUMP_GRAVITY, vertical_drag: float = _JUMP_VERTICAL_DRAG,
) -> PlayerSimulationState | Literal[False] | None:
    x, y, z = state.feet_position
    vx, rise, vz = state.velocity
    yaw = state.yaw if controls.yaw is None else controls.yaw
    profile = _ordinary_ground_profile(state)
    if profile is None:
        return None
    ice = profile == "ice"
    acceleration = _ICE_ACCELERATION if ice else _manual_acceleration(0.1, state.on_ground, False)
    scale = _SNEAK_IMPULSE if controls.sneak else 1.0
    dx, dz = _horizontal_delta(controls.strafe, controls.forward, math.radians(yaw), acceleration * scale, scale)
    dx += vx
    dz += vz
    if state.on_ground and controls.jump:
        rise = _JUMP_TAKEOFF_SPEED
    if not all(map(math.isfinite, (x + dx, y + rise, z + dz))):
        return None

    terrain = state._terrain
    body = terrain.body(state.feet_position)
    if controls.sneak and state.on_ground and rise <= 0 and (dx or dz):
        travel = _sneak_travel(terrain, body, dx, dz)
        if not isinstance(travel, tuple):
            return travel
        dx, dz = travel
    clipped = _clip_step(terrain, body, (dx, rise, dz))
    if not isinstance(clipped, tuple):
        return clipped
    (move_x, dy, move_z), boxes = clipped
    if state.on_ground and rise == 0 and (move_x, move_z) != (dx, dz):
        step_boxes = terrain.boxes(body, (dx, _STEP_HEIGHT, dz))
        if not isinstance(step_boxes, tuple):
            return step_boxes
        up = _clip(body, step_boxes, 1, _STEP_HEIGHT)
        raised = _offset(body, 1, up)
        step = _slide(raised, step_boxes, dx, dz)
        if step is None:
            return False
        if math.hypot(*step) > math.hypot(move_x, move_z) + _EPSILON:
            move_x, move_z = step
            moved = _offset(_offset(raised, 0, move_x), 2, move_z)
            dy = up + _clip(moved, step_boxes, 1, -up)
            boxes = step_boxes

    end = (x + move_x, y + dy, z + move_z)
    if terrain.water_gap is not None and end[1] < terrain.water_gap[1] + 1 - _EPSILON:
        return False
    support = _feet_support(terrain.body(end), boxes)
    if support is None:
        return False
    on_ground = rise <= 0 and support is not False
    vx, vz = _horizontal_velocity(dx if move_x == dx else 0.0, dz if move_z == dz else 0.0, state.on_ground, ice=ice)
    rise_next = 0.0 if on_ground else ((rise if dy == rise else 0.0) - gravity) * vertical_drag
    if not math.isfinite(rise_next):
        return None
    return PlayerSimulationState(end, (vx, rise_next, vz), on_ground, yaw, terrain)

@dataclass(frozen=True, slots=True)
class _OrdinaryEdge:
    kind: Literal["walk", "jump", "drop"]
    frames: tuple[tuple[PlayerSimulationControls, PlayerSimulationState], ...] = ()
    path: tuple[tuple[float, float, float], ...] = ()
    stop_frames: int = 0
    allow_ice: bool = False
    compact_drop: bool = False


def _ordinary_pose_cell(state: PlayerSimulationState) -> tuple[int, int, int]:
    x, y, z = state.feet_position
    return math.floor(x), round(round(y, 4)), math.floor(z)


def _ordinary_coast(state, floor, *, advance=None):
    frames = []
    if advance is None:
        advance = _simulate_dry_step
    neutral = PlayerSimulationControls()
    limit = 28
    ice_horizon = False
    while len(frames) < limit:
        profile = _ordinary_ground_profile(state)
        if profile is None:
            return None
        ice = profile == "ice"
        speed = max(abs(state.velocity[0]), abs(state.velocity[2]))
        if not math.isfinite(speed):
            return None
        rest = _ICE_REST_SPEED if ice else _REST_SPEED
        if state.on_ground and speed < rest:
            return tuple(frames)
        if ice and not ice_horizon:
            # A first ice contact needs its own complete neutral stop, not
            # the ordinary grass horizon. Caller reserves every frame.
            limit = max(limit, len(frames) + 2 + math.ceil(
                math.log(rest / speed) / math.log(_ICE_RETENTION)))
            ice_horizon = True
        state = advance(state, neutral)
        if state is None or state is False:
            return state
        if state.feet_position[1] < floor - _POSE_TOLERANCE:
            return False
        frames.append((neutral, state))
    return False


def _axial_drop_coast(state, source, landing, *, upper_only=False, compact=False, advance=None):
    coast = _ordinary_coast(state, source[1] if upper_only else landing[1], advance=advance)
    if not isinstance(coast, tuple):
        return coast
    # The compact ledge trajectory reserves only the landing. Every
    # prefix must also be safe if the next input is neutral.
    runout = source if upper_only else landing
    if not upper_only and not compact:
        runout = _runout(source, landing)
    for frame in (state, *(frame for _, frame in coast)):
        if upper_only and (not frame.on_ground or abs(frame.feet_position[1] - source[1]) > _POSE_TOLERANCE):
            return False
        body = frame._terrain.body(frame.feet_position)
        if any(body[axis] < min(source[axis], runout[axis]) - _POSE_TOLERANCE
               or body[axis + 3] > max(source[axis], runout[axis]) + 1 + _POSE_TOLERANCE
               for axis in (0, 2)):
            return False
    end = coast[-1][1] if coast else state
    _, y, _ = end.feet_position
    body = end._terrain.body(end.feet_position)
    on_upper = abs(y - source[1]) <= _POSE_TOLERANCE and all(
        body[axis] < source[axis] + 1 and body[axis + 3] > source[axis] for axis in (0, 2)
    )
    on_lower = abs(y - landing[1]) <= _POSE_TOLERANCE and _ordinary_pose_cell(end) == landing
    if not (on_upper or on_lower):
        return False
    return coast


def _ordinary_launch_pose(blocks, source, start, *, allow_ice=False, drop_floor=None, water_gap=None) -> PlayerSimulationState | Literal[False] | None:
    if callable(start):
        start = start()
        if start is None or start is False:
            return start
    if start is None:
        x, y, z = source
        if blocks.terrain.dry_grass_path_stance(source) is True:
            y -= 1 / 16
        start = (x + .5, y, z + .5), (0.0, 0.0)
    feet, velocity = start
    terrain_origin = None
    if drop_floor is not None:
        x,y,z=feet
        terrain_origin=(math.floor(x)-2,min(math.floor(y+_POSE_TOLERANCE)-2,drop_floor-1),math.floor(z)-2)
    state = _capture_pose(blocks,feet,(.6,1.8),0.0,ordinary=True,allow_ice=allow_ice,terrain_origin=terrain_origin,water_gap=water_gap)
    if not isinstance(state, PlayerSimulationState):
        return state
    if _ordinary_pose_cell(state) != source:
        return False
    return replace(state, velocity=(velocity[0], 0.0, velocity[1]))


def _ordinary_step_memo(launch):
    # All candidate launch schedules and neutral coasts branch from the
    # same immutable observation. Reuse exact simulated steps locally: no
    # cost ranking, collision result, unknown state, or frame cap changes.
    steps = {}

    def advance(current, control):
        if current._terrain is not launch._terrain:
            return _simulate_dry_step(current, control)
        key = (current.feet_position, current.velocity, current.on_ground, current.yaw, control)
        if key in steps:
            return steps[key]
        result = _simulate_dry_step(current, control)
        if len(steps) < 4096:
            steps[key] = result
        return result

    return advance


def _ordinary_step_edge(
    blocks, destination, kind, state: PlayerSimulationState, *, axial_source=None, contact_ascent=False,
    immediate_jump=False, allow_ice=False, compact_drop=False, snow_height=None,
) -> _OrdinaryEdge | Literal[False] | None:
    feet = state.feet_position
    x, y, z = destination
    height = snow_height
    if height is None:
        height = y - 1 / 16 if blocks.terrain.dry_grass_path_stance(destination) is True else y
    center = x + .5, height, z + .5
    center_pose = _capture_pose(blocks, center, (.6, 1.8), 0.0, ordinary=True, allow_ice=allow_ice)
    if not isinstance(center_pose, PlayerSimulationState):
        return center_pose

    def landing(pos):
        return (_ordinary_pose_cell(pos) == destination
                and math.dist(pos.feet_position, center) <= .12
                and blocks.terrain.level_walk_clearance(pos.feet_position, center) is True)

    floor = min(height, state.feet_position[1])
    drop_limit = _SNOW_STEP_LIMIT if snow_height is not None else 1.0625
    if kind == "jump" and not 0 <= state.feet_position[1] - height <= 1.0625:
        if not (contact_ascent and math.isclose(height - state.feet_position[1], 1., abs_tol=.001)
                or snow_height is not None and 0 < height - feet[1] <= _SNOW_STEP_LIMIT):
            return False
    if kind == "drop" and not .5 < feet[1] - height <= drop_limit:
        if axial_source is None or not _is_dry_ledge_drop(axial_source,destination):
            return False
        compact_drop = True
        if not math.isclose(feet[1], axial_source[1], abs_tol=_POSE_TOLERANCE):
            return False
    advance = _ordinary_step_memo(state)

    if axial_source is not None:
        coast = _axial_drop_coast(state, axial_source, destination, compact=compact_drop, advance=advance)
        if not isinstance(coast, tuple):
            return coast
    unknown = False
    patterns = ((1, 1.), (0, 1.), (2, 1.), (3, 1.)) if kind == "jump" else ((0, 1.), (0, .65), (0, .4))
    if contact_ascent and kind == "jump":
        # Try a standing takeoff before a run-up on an already proved rise.
        patterns = ((0, 1.), (1, 1.), (2, 1.), (3, 1.))
    if immediate_jump and kind == "jump":
        patterns = ((0, 1.),)
    offsets = ((0., 0.),) if axial_source is not None else ((0., 0.), (-.18, 0.), (.18, 0.), (0., -.18), (0., .18))
    for ox, oz in offsets:
        dx, dz = (center[0] + ox - feet[0], center[2] + oz - feet[2]) if axial_source is None else (
            destination[0] - axial_source[0], destination[2] - axial_source[2])
        yaw = math.degrees(math.atan2(-dx, dz))
        for approach, strength in patterns:
            current = state
            launched = False
            frames = []
            stop_frames = 0
            for frame in range(24):
                jump = kind == "jump" and frame == approach
                control = PlayerSimulationControls(forward=strength, jump=jump, yaw=yaw)
                proposed = advance(current, control)
                if proposed is None:
                    unknown = True
                    break
                if proposed is False or proposed.feet_position[1] < floor - _POSE_TOLERANCE:
                    break
                if axial_source is not None and (
                    not proposed.on_ground or abs(proposed.feet_position[1] - axial_source[1]) > _POSE_TOLERANCE
                ):
                    break
                if kind == "jump" and not launched and not jump and not proposed.on_ground:
                    break
                if jump and proposed.feet_position[1] <= current.feet_position[1]:
                    break
                coast = (_ordinary_coast(proposed, floor, advance=advance) if axial_source is None
                         else _axial_drop_coast(proposed, axial_source, destination, compact=compact_drop, advance=advance))
                if coast is None:
                    unknown = True
                    break
                if coast is False:
                    break
                landed = coast[-1][1] if coast else proposed
                frames.append((control, proposed))
                stop_frames = max(stop_frames, len(frames) + max(1, len(coast)))
                if landing(landed) and (kind == "drop" or launched or jump):
                    # Send a release even if a clipping contact removed all carried speed.
                    sequence = tuple(frames) + (coast or ((PlayerSimulationControls(), landed),))
                    return _OrdinaryEdge(kind, sequence, stop_frames=stop_frames, allow_ice=allow_ice,
                                         compact_drop=compact_drop)
                current = proposed
                launched |= jump
    return None if unknown else False
