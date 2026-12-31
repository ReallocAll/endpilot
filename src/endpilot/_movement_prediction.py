"""Ordinary input projection without committing controls or a server position."""

import math
from collections.abc import Callable
from dataclasses import dataclass

from .navigation import Point
from ._movement_intent import GroundConstraints, JumpIntent, Steering
from ._route_motion import (
    _ICE_ACCELERATION,
    _SPRINT_FORWARD_THRESHOLD,
    _PredictedDescent,
)
from .simulation import (
    _AIR_FRICTION,
    _GROUND_FRICTION,
    _SNEAK_SCALE,
    _JUMP_TAKEOFF_SPEED,
    _horizontal_delta,
    _horizontal_retention,
    _horizontal_velocity,
    _jump_step,
    _water_exit_step,
    _manual_acceleration,
)


class UnsafeDescent(Exception):
    """The retained descent proof does not cover the directional prediction."""


@dataclass(frozen=True, slots=True)
class JumpProjection:
    tick: int | None = None
    floor: float | None = None
    surface: Callable[[float, float], float | None] | None = None
    velocity: float = 0.0
    sprint_extra: tuple[float, float] = (0.0, 0.0)
    reached_floor: bool = False

    def without_flight(self) -> "JumpProjection":
        return JumpProjection(None, None, None, 0.0, self.sprint_extra, self.reached_floor)


@dataclass(frozen=True, slots=True)
class GroundProjection:
    position: Point
    velocity: Point
    delta: Point
    strafe: float
    direction: float
    scale: float
    forward: bool
    backward: bool
    sprinting: bool
    sprint_changed: bool
    jump: JumpProjection
    descent_valid: bool
    descent_speed: float | None
    descent_terrain_revision: int | None
    descent_dx: float
    descent_dz: float


@dataclass(frozen=True, slots=True)
class GroundOrigin:
    position: Point
    velocity: Point
    yaw: float
    tick: int
    fall_velocity: float | None
    on_ground: bool | None
    movement_speed: float
    was_sprinting: bool


@dataclass(frozen=True, slots=True)
class GroundDrive:
    """Resolved manual/automatic controls after neutral release and descent checks."""

    vector: tuple[float, float] | None
    sneaking: bool
    sprint_key: bool
    release_sprint: bool
    jump_pressed: bool
    glide_press: bool
    neutral: bool
    predict_grounded: bool
    supplied_distance: float | None


def predict_ground(
    pose: GroundOrigin,
    drive: GroundDrive,
    *,
    steering: Steering,
    jump: JumpProjection,
    launch: JumpIntent,
    surface: GroundConstraints,
    descent: _PredictedDescent | None,
    boost: Callable[[], float] | None,
) -> GroundProjection:
    origin = pose.position
    forward, backward, strafe = steering.forward, steering.backward, steering.strafe
    y_rad = pose.yaw
    jump_tick, jump_floor, active_surface = jump.tick, jump.floor, jump.surface
    jump_velocity, sprint_jump_extra = jump.velocity, jump.sprint_extra
    reached_jump_floor = False
    descent_valid, descent_speed, descent_terrain_revision = True, None, None
    descent_dx = descent_dz = 0.0
    x, y, z = origin
    direction = 1 if forward else -1 if backward else 0
    scale = _SNEAK_SCALE if drive.sneaking else 1.0
    if drive.vector is None:
        sprinting = drive.sprint_key and forward and not drive.sneaking
    else:
        strafe, direction = drive.vector
        sprinting = (
            (drive.sprint_key or (pose.was_sprinting and not drive.release_sprint))
            and direction >= _SPRINT_FORWARD_THRESHOLD
            and not drive.sneaking
        )
        forward, backward = scale * direction > 0.01, scale * direction < -0.01
    sprint_changed = sprinting != pose.was_sprinting
    step = (
        (0.09 if drive.supplied_distance is None else drive.supplied_distance)
        * scale
        * (1.3 if sprinting else 1.0)
    )
    if drive.vector is not None:
        grounded = (pose.on_ground is not False or drive.predict_grounded) and jump_floor is None
        step = (
            _ICE_ACCELERATION
            if surface.ice_cruise and grounded
            else _manual_acceleration(pose.movement_speed, grounded, sprinting) * scale
        )
    dx, dz = _horizontal_delta(strafe, direction, y_rad, step, scale)
    if drive.vector is not None:
        dx += pose.velocity[0]
        dz += pose.velocity[2]
    if drive.jump_pressed and jump_floor is None:
        jump_floor = y
        jump_tick = pose.tick
        active_surface = launch.jump_surface
        jump_velocity = _JUMP_TAKEOFF_SPEED
        if launch.water_exit_height is not None:
            jump_velocity = 0.
        elif launch.ascent_takeoff_speed is not None:
            jump_velocity = launch.ascent_takeoff_speed
        elif boost is not None:
            jump_velocity += boost()
        if sprinting:
            # Sprint-jump takeoff adds a forward impulse of 0.2.
            jump_dx, jump_dz = -math.sin(y_rad) * 0.2, math.cos(y_rad) * 0.2
            if drive.vector is None:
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
            descent_valid = False
            if not drive.neutral:
                raise UnsafeDescent
            dx = dz = 0.0
            next_y = y
        else:
            descent_terrain_revision = descent.blocks._navigation_revision
    finish_jump = drive.glide_press
    if drive.glide_press:
        assert pose.fall_velocity is not None
        next_y += pose.fall_velocity
    elif jump_floor is not None and launch.water_exit_height is not None and y < launch.water_exit_height:
        next_y, jump_velocity = _water_exit_step(y, jump_velocity, launch.water_exit_height)
    elif jump_floor is not None:
        next_y, next_jump_velocity = _jump_step(y, jump_floor, jump_velocity)
        surface_y = (
            active_surface(x + dx, z + dz)
            if jump_velocity <= 0 and active_surface is not None
            else None
        )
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
    if surface.walk_height is not None:
        next_y = surface.walk_height(x + dx, z + dz)
    dy = next_y - y
    if surface.constrain_horizontal is not None:
        next_x, next_z = surface.constrain_horizontal(origin, (x + dx, next_y, z + dz))
        dx, dz = next_x - x, next_z - z
    # The launch frame uses ground friction; airborne frames use air friction.
    friction = _GROUND_FRICTION if jump_floor is None or y == jump_floor else _AIR_FRICTION
    sprint_jump_extra = _horizontal_retention(*sprint_jump_extra, friction, 0.0)
    next_pos = (x + dx, next_y, z + dz)
    if drive.vector is None:
        next_velocity = (dx, dy, dz)
    else:
        vx, vz = _horizontal_velocity(dx, dz, grounded, ice=surface.ice_cruise and grounded)
        next_velocity = (vx, dy, vz)
    return GroundProjection(
        next_pos,
        next_velocity,
        (dx, dy, dz),
        strafe,
        direction,
        scale,
        forward,
        backward,
        sprinting,
        sprint_changed,
        JumpProjection(
            jump_tick,
            jump_floor,
            active_surface,
            jump_velocity,
            sprint_jump_extra,
            reached_jump_floor,
        ),
        descent_valid,
        descent_speed,
        descent_terrain_revision,
        descent_dx,
        descent_dz,
    )
