"""Finish a walk on a submerged shelf using the server's landing report."""

import asyncio
import math

from ._movement_intent import FrameIntent, GroundConstraints, Steering, SubmissionChecks
from ._route_motion import LandingRest, _StraightWalkUnsafe, _WalkInterrupted
from ._route_state import CONTROL_RELEASE
from .simulation import _GROUND_FRICTION, _REST_SPEED


async def enter_shallows(run, source, landing, *, bank=None):
    actor, world, reports = run.actor, run.world, run.reports
    sx, sy, sz = source
    x, _, z = actor.input_position
    grounded = actor._at_standing_height(sy) and reports.observed_ground is not False
    if (not run.surfaces.at_center(source, x, z) or (bank is None and not grounded)
            or run.surfaces.horizontal_speed() >= _REST_SPEED
            or run.motion.jump_was_pressed or run.motion.jump.floor is not None):
        return run.abandon("unknown", "edge_unavailable")

    generation = reports.pose_generation
    target = landing
    lane = world.blocks.terrain.shallow_arrival(source, target, in_bounds=world.graph.in_bounds)
    if not lane:
        return run.abandon("unknown", "edge_unavailable")
    onward = run.cursor.plan.shelf_exit
    intermediate = onward is not None
    if intermediate and (lane.bend or world.window_origins is None):
        return run.abandon("unknown", "edge_unavailable")
    turn = lane.bend
    if turn:
        if (source, turn.corner, target) not in run.cursor.plan.water_turns:
            return run.abandon("unknown", "edge_unavailable")
        landing = turn.corner
    lx, ly, lz = landing
    span = abs(lx - sx) + abs(lz - sz)
    dx, dz = (lx - sx) // span, (lz - sz) // span
    yaw = math.degrees(math.atan2(-dx, dz))

    def along(point):
        return (point[0] - sx - .5) * dx + (point[2] - sz - .5) * dz

    def in_lane(point):
        x, eye, z = point
        return (abs((x - sx - .5) * dz - (z - sz - .5) * dx) <= .20
                and -.20 <= along(point) <= span + 2.20 and ly + 1.619 <= eye <= sy + 1.621)

    def constrain(origin, proposal):
        if not in_lane(proposal):
            raise _StraightWalkUnsafe
        return proposal[0], proposal[2]

    def check(tick):
        nonlocal bank
        if (reports.pose_generation != generation or reports.teleport_pending is not None
                or actor._positions.sequence != sequence or actor.input_position is not origin
                or sequence == reports.external_motion_position_sequence or not in_lane(origin)):
            raise _WalkInterrupted(run.abandon("unknown", "position_changed"))
        air = actor._navigation_air_supply() if actor._navigation_air_supply is not None else None
        if (not actor._standard_ground_motion(world.blocks) or actor._swimming is not False
                or air is None or air < 80
                or (intermediate and world.graph._with_origin(target).edge(target, onward) is not True)
                or world.blocks.terrain.shallow_arrival(
                    source, target, in_bounds=world.graph.in_bounds) != lane):
            raise _WalkInterrupted(run.abandon("unknown", "edge_unavailable"))

        if tick is not None and bank is not None:
            bank()
            bank = None

    run.travel.use_ground_velocity = True
    rest = LandingRest()
    neutral = 0
    started = last_drive = actor._tick
    approach = None
    best = span
    progress_time = run.budget.loop.time()
    try:
        while True:
            run.check_active()
            origin = actor.input_position
            sequence = actor._positions.sequence
            check(None)
            x, _, z = origin
            report = reports.server_grounding
            # A neutral frame can clear the local vertical impulse. Check the
            # original correction too, allowing only the wet bed's liquid gravity.
            rest.observe(origin)
            current = (report is not None and report[0] > started and report[1]
                       and report[2] is actor.position and -.005 <= report[3][1] <= 0)
            if current and report is not approach and report[2] == origin:
                vx, _, vz = report[3]
                if (span - .5 <= along(origin) < span - .12 and actor._foot_cell(origin) == landing
                        and abs(origin[1] - ly - 1.62) <= .001 and 0 < vx * dx + vz * dz <= .1
                        and abs(vx * dz - vz * dx) < _REST_SPEED):
                    approach = report
            if approach is not None and (report is not approach or actor._foot_cell(origin) != landing):
                approach = None
            centered = run.surfaces.reached_cell(landing, x, z)
            # Offset along the entry becomes permanent cross-track error
            # after the turn. Reserve half the centering tolerance for it.
            if landing != target or intermediate:
                centered = centered and abs(span - along(origin)) <= .06
            if (landing != target or intermediate) and centered and rest.frames >= 2 and current and run.settled_controls():
                # A turn spends the same movement budget. Require a grounded
                # correction on the approach and a fully stopped corner.
                if (abs(origin[1] - ly - 1.62) <= .001 and actor._tick - report[0] <= 32
                        and abs(report[2][1] - ly - 1.62) <= .001
                        and span - 1.5 <= along(report[2]) <= span + .2
                        and run.motion.velocity == (0., 0., 0.)):
                    if intermediate:
                        run.motion.shallow_rest = (sequence, actor._positions.origin_revision, generation)
                        if not actor._wading_origin(world.graph._with_origin(landing), landing):
                            return run.abandon("unknown", "stance_unavailable")
                        run.travel.land(ly)
                        world.restart_window(landing)
                        return None
                    sx, sy, sz = landing
                    landing = target
                    dx, dz = turn.outgoing
                    span = abs(target[0] - sx) + abs(target[2] - sz)
                    yaw = math.degrees(math.atan2(-dx, dz))
                    started = last_drive = actor._tick
                    neutral, approach, rest = 0, None, LandingRest()
                    best, progress_time = span, run.budget.loop.time()
                    continue
            # BDS can correct on the leading half of the target and never
            # send another packet during braking. Bind the settled prediction
            # to this one correction and this exact local origin revision.
            if (landing == target and current and report is approach and centered and rest.frames >= 6
                    and 0 <= actor._tick - report[0] <= 32 and run.settled_controls()):
                run.motion.shallow_rest = (sequence, actor._positions.origin_revision, generation)
            if (landing == target and rest.frames >= 2 and current and centered
                    and (report is approach or (report[0] >= last_drive
                         and max(map(abs, report[3][::2])) < _REST_SPEED))
                    and actor._wading_origin(world.graph._with_origin(landing), landing)
                    and run.settled_controls()):
                run.travel.land(ly)
                if world.window_origins is None:
                    world.graph.origin = landing
                else:
                    world.restart_window(landing)
                return None
            # As with a surface exit, allow one second for a late grounding correction.
            if neutral >= 20:
                return run.abandon("unknown", "stance_unavailable")
            if run.budget.remaining <= 2:
                return run.outcome("budget")

            # Bound repeated corrections to the same place even without search recovery enabled.
            run.walk_recovery.note_motion()
            distance = abs(span - along(origin))
            now = run.budget.loop.time()
            if distance < best - .35:
                best, progress_time = distance, now
            elif now - progress_time >= 2.5:
                run.walk_recovery.announce_recovery()
                return run.abandon("unknown", "stance_unavailable")

            vx, _, vz = run.motion.velocity
            coast = (vx * dx + vz * dz) / (1 - _GROUND_FRICTION)
            remaining = span - along(origin) - coast
            limit = 1. if turn and landing == target and remaining > 1. else .65
            power = (0. if centered or abs(remaining) < .04
                     else max(-.35, min(limit, 3 * remaining)))
            actor._set_facing(0., yaw)
            tick = await run.send_input(FrameIntent(
                steering=Steering(move_vector=(0., power)),
                ground=GroundConstraints(constrain_horizontal=constrain),
                hooks=SubmissionChecks(on_transport_send=check),
            ), ground_release=CONTROL_RELEASE)
            rest.neutral_sent(not power)
            if power:
                last_drive = tick
                neutral = 0
            else:
                neutral += 1
            await asyncio.sleep(.05)
    except _StraightWalkUnsafe:
        return run.abandon("unknown", "position_changed")
