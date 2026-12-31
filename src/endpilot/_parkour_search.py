"""Find two-jump routes from revision-scoped terrain and simulated launch contacts."""

from functools import cache, lru_cache
import math
from types import SimpleNamespace

from ._route_motion import _block_column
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
    _GROUND_FRICTION,
    _JUMP_TAKEOFF_SPEED,
    _PLAYER_HALF_WIDTH,
    _jump_step,
    _manual_acceleration,
)


class _ParkourPlanningTerrain:
    """Memoized facts for a synchronous proof against one observed terrain revision."""

    def __init__(self, blocks):
        self._parkour_support = lru_cache(maxsize=4096)(blocks._parkour_support)
        self.terrain = SimpleNamespace(flight_clearance=lru_cache(maxsize=8192)(blocks.terrain.flight_clearance))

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


class ParkourSearch:
    """Share contact probes and candidate chains within one observation scope."""

    def __init__(self, blocks):
        self.blocks = blocks
        self._scope = None
        self._terrain = None
        self._chains = {}

    def find(self, view, source, in_bounds, expired, adaptive, destination, *, origin):
        blocks = self.blocks
        # An overlay has its own geometry. Missing-section probes must
        # collect actual misses even when a regular search just ran.
        if view is not blocks or blocks._missing_sections is not None:
            return _parkour_chain_candidates(view, source, in_bounds, expired, adaptive, destination)

        # A cache hit cannot register dependencies with a different reader.
        # Reset both layers together, including when entering/leaving a proof.
        scope = blocks.dimension_id, blocks._navigation_revision, blocks._collect_navigation_reads
        if self._scope != scope:
            self._scope = scope
            self._terrain = _ParkourPlanningTerrain(blocks)
            self._chains.clear()

        # The same graph can be recentered. Physical pad facts survive a
        # window change but the allowed runway and landing cells may change.
        full = origin, source, adaptive, None
        if destination is not None and (complete := self._chains.get(full)) is not None:
            chain = complete.get(destination)
            return {} if chain is None else {destination: chain}
        key = origin, source, adaptive, destination
        if key not in self._chains:
            result = _parkour_chain_candidates(self._terrain, source, in_bounds, expired, adaptive, destination)
            if expired is not None and expired():
                return {}
            self._chains[key] = result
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


def _parkour_chain_candidates(blocks, source, in_bounds, expired=None, adaptive=True, destination=None):
    """Prove a level two-jump edge from observed supports and a stock input model."""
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
    for middle in cells_in_reach(source, first_reach):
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
        landings = (destination,) if destination is not None else cells_in_reach(middle, second_reach)
        destinations = tuple(
            landing for landing in landings if abs(landing[0] - sx) + abs(landing[2] - sz) > 1
            and abs(landing[0] - mx) + abs(landing[2] - mz) > 1
            and clear_pad(landing) and blocks.has_gap(middle, landing)
        )
        if not destinations:
            continue
        if runway is None:
            runway = tuple(pad for pad in cells_in_reach(source, runway_reach) if clear_pad(pad))
        if expired is not None and expired():
            return {}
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
