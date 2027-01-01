"""Find two-jump routes from revision-scoped terrain and simulated launch contacts."""

from functools import cache, lru_cache
import math
from types import SimpleNamespace

from ._route_motion import _block_column
from .navigation import _finish_navigation_search
from ._parkour_motion import (
    _PARKOUR_FLIGHT_LIMIT,
    _PARKOUR_RUNUP_LIMIT,
    _parkour_first_contacts,
    _parkour_launch_yaws,
    _parkour_runway_coast,
    _parkour_second_launch,
    _ParkourChain,
    _ParkourChainInput,
    _ParkourChainPose,
)
from .simulation import (
    _AIR_FRICTION,
    _CONTACT_EPSILON,
    _GROUND_FRICTION,
    _JUMP_TAKEOFF_SPEED,
    _PLAYER_HALF_WIDTH,
    _REST_SPEED,
    _jump_step,
    _manual_acceleration,
)


class _ParkourPlanningTerrain:
    """Memoized facts for a synchronous proof against one observed terrain revision."""

    def __init__(self, blocks):
        self._parkour_support = lru_cache(maxsize=4096)(blocks._parkour_support)

        @lru_cache(maxsize=4096)
        def column_clear(x, z, low, high):
            # Cover the whole column, including the thin contact margin
            # normally excluded at the sides of the player's body.
            return blocks.terrain.flight_clearance(
                (x + .5, low, z + .5), (x + .5, high, z + .5), half_width=.5 + 2 * _CONTACT_EPSILON)

        @lru_cache(maxsize=8192)
        def flight_clearance(start, end):
            # Many launch headings share the same empty space. An obstruction
            # outside this particular sweep cannot rule out the trajectory.
            low, high = math.floor(min(start[1], end[1])), math.ceil(max(start[1], end[1]))
            for x in range(math.floor(min(start[0], end[0]) - _PLAYER_HALF_WIDTH),
                           math.floor(max(start[0], end[0]) + _PLAYER_HALF_WIDTH) + 1):
                for z in range(math.floor(min(start[2], end[2]) - _PLAYER_HALF_WIDTH),
                               math.floor(max(start[2], end[2]) + _PLAYER_HALF_WIDTH) + 1):
                    if column_clear(x, z, low, high) is not True:
                        return blocks.terrain.flight_clearance(start, end)
            return True

        self.terrain = SimpleNamespace(flight_clearance=flight_clearance)

        @lru_cache(maxsize=4096)
        def floor_is_air(cell):
            return all(blocks.air(cell, layer=layer) is True for layer in (0, 1))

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
        # A launch only depends on the runway and first pad. The same
        # contact can lead to many different second landings in the queue.
        self.launches = lru_cache(maxsize=4096)(self._launches)

    def _launches(self, source, runway, middle, yaw, walk_frames, adaptive):
        sx, y, sz = source
        pose = _ParkourChainPose((sx + .5, float(y), sz + .5), (0., 0., 0.))
        launches = []
        for tick in range(_PARKOUR_RUNUP_LIMIT):
            outside_source = _block_column(pose.feet[0], pose.feet[2]) != (sx, sz)
            if (tick >= walk_frames and (adaptive or outside_source)
                    and (contacts := _parkour_first_contacts(self, pose, yaw, middle))):
                launches.append(contacts)
            speed = .10 if tick < walk_frames else .13
            pose = _ParkourChainInput(yaw, 1., speed).advance(self, runway, y, tick, pose)
            if pose is None or not _parkour_runway_coast(self, runway, pose):
                break
        return tuple(launches)


class ParkourSearch:
    """Share contact probes and candidate chains within one observation scope."""

    def __init__(self, blocks):
        self.blocks = blocks
        self._scope = None
        self._terrain = None
        self._chains = {}

    def find(self, view, source, in_bounds, expired, adaptive, destination, *, origin):
        return _finish_navigation_search(self.steps(
            view, source, in_bounds, expired, adaptive, destination, origin=origin))

    def steps(self, view, source, in_bounds, expired, adaptive, destination, *, origin, pause=None):
        blocks = self.blocks
        # An overlay has its own geometry. Missing-section probes must
        # collect actual misses even when a regular search just ran.
        if view is not blocks or blocks._missing_sections is not None:
            return (yield from _parkour_chain_candidates(
                view, source, in_bounds, expired, adaptive, destination, pause))

        # A cache hit cannot register dependencies with a different reader.
        # Reset both layers together, including when entering/leaving a proof.
        scope = blocks.dimension_id, blocks._navigation_revision, blocks._collect_navigation_reads
        if self._scope != scope:
            self._scope = scope
            self._terrain = _ParkourPlanningTerrain(blocks)
            self._chains.clear()

        # The same graph can be recentered. Physical pad facts survive a
        # window change but the allowed runway and landing cells may change.
        # A missing destination requests only the geometry shortlist.
        key = origin, source, adaptive, destination
        if key not in self._chains:
            result = yield from _parkour_chain_candidates(
                self._terrain, source, in_bounds, expired, adaptive, destination, pause)
            if expired is not None and expired():
                return {}
            if scope == self._scope:
                self._chains[key] = result
            return result
        return self._chains[key]


def _chain_reach(level):
    """Upper bounds on pad-center distances, independent of heading."""
    acceleration = _manual_acceleration(.13, True, True)
    carry = runway = 0.
    for _ in range(_PARKOUR_RUNUP_LIMIT):
        stride = carry + acceleration
        runway += stride
        carry = stride * _GROUND_FRICTION

    def flight(speed):
        y, rise, distance = float(level), _JUMP_TAKEOFF_SPEED, 0.
        for frame in range(_PARKOUR_FLIGHT_LIMIT):
            # Bound the vector norm by its previous norm plus the
            # acceleration. Dropping near-zero components only shortens it.
            stride = speed + (acceleration + .2 if not frame else _manual_acceleration(.13, False, True))
            distance += stride
            speed = stride * (_AIR_FRICTION if frame else _GROUND_FRICTION)
            y, rise = _jump_step(y, float(level), rise)
            if y <= level:
                break
        return distance, speed

    # The runway also supports braking after a failed takeoff. Include
    # the remaining free coast even though a jump cannot start there.
    coast = carry / (1 - _GROUND_FRICTION)
    first, arrival_speed = flight(carry)
    second, _ = flight(arrival_speed)
    # A supported foot can overlap the corner of a pad. Retain a
    # centimeter of slack for floating-point accumulation at world limits.
    offset = math.sqrt(2) * (.5 + _PLAYER_HALF_WIDTH) + .01
    return runway + coast + offset, runway + first + offset, second + 2 * offset


@lru_cache(maxsize=32)
def _second_reach(level, drive_limit):
    """Bound the mandatory slower second launch in the moving landing frame."""
    y, rise = float(level), _JUMP_TAKEOFF_SPEED
    carry, speed, error = 1., 0., 0.
    drift = reach = slack = 0.
    for frame in range(_PARKOUR_FLIGHT_LIMIT):
        if frame < drive_limit:
            speed += _manual_acceleration(.10, not frame, True)
        if not frame:
            speed += .2
        drift += carry
        reach += speed
        slack += error
        y, rise = _jump_step(y, float(level), rise)
        if y <= level:
            break
        drag = _AIR_FRICTION if frame else _GROUND_FRICTION
        carry *= drag
        speed *= drag
        # Discarding near-zero velocity can help a turn. Allow that
        # much error on each axis at every frame, plus world rounding.
        error = error * drag + _REST_SPEED
    return drift, reach, .5 + _PLAYER_HALF_WIDTH + slack + .01


def _second_possible(landing, point, velocity, limit):
    drift, reach, margin = _second_reach(landing[1], limit)
    dx = abs(landing[0] + .5 - point[0] - drift * velocity[0])
    dz = abs(landing[2] + .5 - point[2] - drift * velocity[2])
    return math.hypot(max(dx - margin, 0.), max(dz - margin, 0.)) <= reach


def _parkour_chain_candidates(blocks, source, in_bounds, expired, adaptive, destination, pause):
    """List possible pads, or prove a specific two-jump edge with the stock input model."""
    if not isinstance(blocks, _ParkourPlanningTerrain):
        blocks = _ParkourPlanningTerrain(blocks)
    sx, y, sz = source
    if blocks._parkour_support((sx, y - 1, sz)) is not True:
        return {}

    def center(cell):
        return cell[0] + .5, float(y), cell[2] + .5

    @cache
    def clear_pad(cell):
        x, _, z = cell
        return (in_bounds(cell) and blocks._parkour_support((x, y - 1, z)) is True
                and blocks.terrain.flight_clearance(center(cell), center(cell)) is True)

    runway_reach, first_reach, second_reach = _chain_reach(y)

    def cells_in_reach(center_cell, reach):
        # Preserve x/z order for equivalent landing choices. Reject geometric
        # impossibilities before consulting block support or flight clearance.
        cx, _, cz = center_cell
        span = math.floor(reach)
        for x in range(cx - span, cx + span + 1):
            if expired is not None and expired():
                return
            for z in range(cz - span, cz + span + 1):
                if math.hypot(x - cx, z - cz) <= reach:
                    yield x, y, z

    if destination is not None:
        dx, dy, dz = destination
        if (dy != y or abs(dx - sx) + abs(dz - sz) <= 1
                or math.hypot(dx - sx, dz - sz) > first_reach + second_reach or not clear_pad(destination)):
            return {}

    runway = None

    found = {}
    for middle in cells_in_reach(source, first_reach):
        if pause is not None:
            yield from pause()
        if expired is not None and expired():
            return {}
        mx, _, mz = middle
        if abs(mx - sx) + abs(mz - sz) <= 1:
            continue
        if destination is not None and not 1 < math.hypot(dx - mx, dz - mz) <= second_reach:
            continue
        if not clear_pad(middle) or not blocks.has_gap(source, middle):
            continue

        # Only a plausible first gap warrants looking for another landing.
        if destination is None:
            for pad in cells_in_reach(middle, second_reach):
                if (pad not in found and abs(pad[0] - sx) + abs(pad[2] - sz) > 1
                        and abs(pad[0] - mx) + abs(pad[2] - mz) > 1
                        and clear_pad(pad) and blocks.has_gap(middle, pad)):
                    found[pad] = None
            continue
        if not blocks.has_gap(middle, destination):
            continue
        if runway is None:
            runway = tuple(pad for pad in cells_in_reach(source, runway_reach) if clear_pad(pad))
        # Search and execution both try the lower-priced straight launch
        # first. The adaptive phase need not simulate it again.
        limit = _PARKOUR_FLIGHT_LIMIT if adaptive else 1
        for heading, yaw in enumerate(_parkour_launch_yaws(center(source), middle)):
            if heading and not adaptive:
                break
            if expired is not None and expired():
                return {}
            # Both sprint acknowledgement timings must admit a launch.
            # Reject a heading as soon as either one cannot reach the pad.
            for walk_frames in (1, 2):
                if pause is not None:
                    yield from pause()
                for contacts in blocks.launches(source, runway, middle, yaw, walk_frames, adaptive):
                    if not all(_second_possible(destination, *contact, limit) for contact in contacts):
                        continue
                    if pause is not None:
                        yield from pause()
                    if all(_parkour_second_launch(blocks, middle, destination, *contact, limit,
                                                  full_support=adaptive) is not None for contact in contacts):
                        break
                else:
                    break
            else:
                chain = _ParkourChain(runway, middle, destination, limit, yaw if heading else None)
                return {destination: chain}
    return found
