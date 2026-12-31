"""Predict and check supported parkour contacts and runway motion."""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from ._route_motion import _SPRINT_FORWARD_THRESHOLD, _block_column, _walking_footprint
from .blocks import Blocks
from .navigation import Cell, Point, _PARKOUR_STRIDE
from .simulation import (
    _GROUND_FRICTION,
    _JUMP_TAKEOFF_SPEED,
    _PLAYER_HALF_WIDTH,
    _REST_SPEED,
    _horizontal_delta,
    _horizontal_velocity,
    _jump_step,
    _manual_acceleration,
)

_PARKOUR_FLIGHT_LIMIT = 14
_PARKOUR_RUNUP_LIMIT = 8
_PARKOUR_BRAKES = (0.0, -0.25, -0.5, -0.75, -1.0)


def _parkour_top_support(blocks: "Blocks", platform: Cell, x: float, z: float) -> bool | None:
    """Require a positive overlap with the platform's dry full-block top."""
    px, py, pz = platform
    width = _PLAYER_HALF_WIDTH
    if not (px - width < x < px + 1 + width and pz - width < z < pz + 1 + width):
        return False
    return blocks._parkour_support((px, py - 1, pz))


def _parkour_touchdown(
    blocks: "Blocks",
    platform: Cell,
    start: Point,
    proposal: Point,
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
    checks = (
        *support,
        blocks.terrain.flight_clearance(start, contact),
        blocks.terrain.flight_clearance(contact, end),
    )
    if False in checks:
        return False
    return end if all(checks) else None


def _parkour_goal_stop(blocks: "Blocks", goal: Cell, feet: Point, velocity: Point) -> bool | None:
    """Check one possible settled pose against the exact goal cell."""
    x, y, z = feet
    if _block_column(x, z) != (goal[0], goal[2]) or abs(y - goal[1]) > 0.001 or max(map(abs, velocity)) >= _REST_SPEED:
        return False
    support = _parkour_top_support(blocks, goal, x, z)
    if support is not True:
        return support
    return blocks.terrain.flight_clearance(feet, feet)


def _parkour_predict_contact(
    blocks, start: Point, velocity: Point, yaw: float, landing: Cell, drive_frames: int, launch_speed: float
) -> tuple[Point, Point] | None:
    position = start
    vx, _, vz = velocity
    rise = _JUMP_TAKEOFF_SPEED
    flight = [start]
    for frame in range(_PARKOUR_FLIGHT_LIMIT):
        grounded = frame == 0
        acceleration = _manual_acceleration(launch_speed, grounded, True) if frame < drive_frames else 0.0
        if grounded:
            acceleration += 0.2
        dx, dz = _horizontal_delta(0.0, 1.0, yaw, acceleration, 1.0)
        dx, dz = dx + vx, dz + vz
        x, y, z = position
        proposal = (x + dx, y + rise, z + dz)
        vx, vz = _horizontal_velocity(dx, dz, grounded)
        if proposal[1] <= landing[1]:
            contact = _parkour_touchdown(blocks, landing, position, proposal)
            if contact is False or contact is None:
                return None
            if any(blocks.terrain.flight_clearance(a, b) is not True for a, b in pairwise(flight)):
                return None
            return contact, (vx, 0.0, vz)
        flight.append(proposal)
        position = proposal
        _, rise = _jump_step(y, float(landing[1]), rise)
    return None


def _parkour_predict_stop(
    blocks, landing: Cell, position: Point, velocity: Point, yaw: float, speed: float, brake: float = 0.0
) -> Point | None:
    vx, _, vz = velocity
    ax, az = _horizontal_delta(0.0, brake, yaw, _manual_acceleration(speed, True, False), 1.0)
    vx, vz = vx + ax, vz + az
    while vx or vz:
        x, y, z = position
        next_position = (x + vx, y, z + vz)
        if (
            _parkour_top_support(blocks, landing, next_position[0], next_position[2]) is not True
            or blocks.terrain.flight_clearance(position, next_position) is not True
        ):
            return None
        position = next_position
        vx, vz = _horizontal_velocity(vx, vz, True)
    return position if _parkour_goal_stop(blocks, landing, position, (vx, 0.0, vz)) is True else None


def _parkour_predict_jump(
    blocks, start: Point, velocity: Point, yaw: float, landing: Cell, drive_frames: int, launch_speed: float
) -> Point | None:
    contact = _parkour_predict_contact(blocks, start, velocity, yaw, landing, drive_frames, launch_speed)
    if contact is None:
        return None
    return _parkour_predict_stop(blocks, landing, *contact, yaw, launch_speed)


def _parkour_chain_finish(
    blocks,
    middle: Cell,
    landing: Cell,
    launches: tuple[tuple[Point, Point], ...],
    nominal: Point,
    *,
    drive_frames: int = 1,
    require_supported_footprint: bool = False,
    yaw: float | None = None,
) -> tuple[float, float] | None:
    """Choose a common heading and grounded brake across verified second-launch branches."""
    if not launches:
        return None
    if yaw is None:
        yaw = math.atan2(nominal[0] - landing[0] - 0.5, landing[2] + 0.5 - nominal[2])
    contacts = []
    for position, velocity in launches:
        if (
            abs(position[1] - middle[1]) > 0.001
            or _parkour_top_support(blocks, middle, position[0], position[2]) is not True
        ):
            return None
        for speed in (0.10, 0.13):
            for drive in (drive_frames, drive_frames + 1):
                contact = _parkour_predict_contact(blocks, position, velocity, yaw, landing, drive, speed)
                if contact is None:
                    return None
                contacts.append(contact)
    for brake in _PARKOUR_BRAKES:
        if all(
            (stop := _parkour_predict_stop(blocks, landing, *contact, yaw, speed, brake)) is not None
            and (not require_supported_footprint or _parkour_supported_footprint(blocks, landing, stop))
            for contact in contacts
            for speed in (0.10, 0.13)
        ):
            return yaw, brake
    return None


def _parkour_supported_footprint(blocks, landing, point):
    return all(blocks._parkour_support(cell) is True for cell in _walking_footprint(landing[1] - 1, point[0], point[2]))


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


def _parkour_launch_yaws(point, pad):
    x, _, z = point
    px, _, pz = pad
    yield math.atan2(x - px - 0.5, pz + 0.5 - z)
    # Try alternate headings within the observed top; the motion proof checks the actual footprint.
    for u, v in ((0.1, 0.1), (0.1, 0.9), (0.9, 0.1), (0.9, 0.9)):
        yield math.atan2(x - px - u, pz + v - z)


def _parkour_second_launch(blocks, middle, landing, point, velocity, drive_limit, *, full_support):
    headings = _parkour_launch_yaws(point, landing) if drive_limit > 2 else (None,)
    for yaw in headings:
        for drive in range(1, drive_limit + 1):
            finish = _parkour_chain_finish(
                blocks,
                middle,
                landing,
                ((point, velocity),),
                point,
                drive_frames=drive,
                require_supported_footprint=full_support,
                yaw=yaw,
            )
            if finish is not None:
                return finish[0], drive
    return None


@dataclass(frozen=True, slots=True)
class _ParkourChainPose:
    feet: Point
    velocity: Point
    platform: Cell | None = None
    launch_tick: int | None = None
    rise: float = 0.0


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
        dx, dz = _horizontal_delta(0.0, self.direction, self.yaw, acceleration, 1.0)
        if self.launch_to is not None:
            if not grounded or not sprinting or not supported(start):
                return None
            platform, launch_tick, rise = self.launch_to, tick, _JUMP_TAKEOFF_SPEED
            boost_x, boost_z = _horizontal_delta(0.0, 1.0, self.yaw, 0.2, 1.0)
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
                launch_tick, rise = None, 0.0
            else:
                if blocks.terrain.flight_clearance(start, end) is not True:
                    return None
                _, rise = _jump_step(y, level, rise)
        elif not _parkour_ground_sweep(blocks, supports, start, end):
            return None
        vx, vz = _horizontal_velocity(dx, dz, grounded)
        return _ParkourChainPose(end, (vx, end[1] - y, vz), platform, launch_tick, rise)


def _parkour_first_contacts(blocks, pose, yaw, middle):
    contacts = tuple(
        _parkour_predict_contact(
            blocks,
            pose.feet,
            pose.velocity,
            yaw,
            middle,
            _PARKOUR_FLIGHT_LIMIT,
            speed,
        )
        for speed in (0.10, 0.13)
    )
    return () if None in contacts else contacts


def _parkour_ground_sweep(blocks, supports, start, end):
    """Require positive top overlap throughout the movement, including coasting."""
    if blocks.terrain.flight_clearance(start, end) is not True:
        return False
    # The runway can contain many possible launch pads. Only intersect
    # intervals for columns overlapping this frame's swept footprint.
    x0, x1 = min(start[0], end[0]), max(start[0], end[0])
    z0, z1 = min(start[2], end[2]), max(start[2], end[2])
    intervals = []
    for cell in supports:
        if (cell[0] - _PLAYER_HALF_WIDTH >= x1 or cell[0] + 1 + _PLAYER_HALF_WIDTH <= x0
                or cell[2] - _PLAYER_HALF_WIDTH >= z1 or cell[2] + 1 + _PLAYER_HALF_WIDTH <= z0):
            continue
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
            if (
                lower < upper
                and lower < 1
                and upper > 0
                and blocks._parkour_support((cell[0], cell[1] - 1, cell[2])) is True
            ):
                intervals.append((lower, upper))
    covered = 0.0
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
