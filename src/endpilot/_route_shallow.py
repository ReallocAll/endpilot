"""Confirm a supported stop on a submerged shelf or dry bank before continuing."""

import asyncio
import math

from ._movement_intent import FrameIntent, GroundConstraints, Steering, SubmissionChecks
from ._movement_wire import InputReceipt
from ._route_input import _ordinary_release_ticks, release
from ._route_motion import LandingRest, _StraightWalkUnsafe, _WalkInterrupted, _walking_footprint
from ._route_state import CONTROL_RELEASE
from .simulation import _GROUND_FRICTION, _JUMP_GRAVITY, _REST_SPEED, _capture_terrain, _clip_step, _horizontal_velocity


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


def _check_motion(run, generation):
    run.check_active()
    if (run.reports.pose_generation != generation or run.reports.teleport_pending is not None
            or run.reports.unsettled_impulse_tick is not None
            or not run.actor._standard_ground_motion(run.world.blocks)):
        raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))


async def _brake_on_bank(run, landing, dx, dz, generation, report, check_lane):
    """A grounded correction can still carry its last downward step above the lip."""
    actor, blocks = run.actor, run.world.blocks
    pose = actor._ordinary_prediction_pose()
    observation = actor.position_observation
    # Only advance a continuing route. A goal on this bank still needs
    # its own stopped report, even if the local coast proves support.
    if (not run.planner.resolve_search_goal(run.goal_spec.goal).progress_distance(landing)
            or observation is None or observation.source != "CorrectPlayerMovePrediction"
            or observation.sequence == run.reports.external_motion_position_sequence
            or pose is None or run.motion.velocity != report[3]):
        return None
    x, eye, z = report[2]
    feet = x, eye - 1.62, z
    vx, _, vz = report[3]
    ticks = _ordinary_release_ticks(max(abs(vx), abs(vz)))
    if not run.budget.fits(ticks + 2):
        return None
    reads = blocks.terrain_proof()
    with blocks._track_navigation_terrain(reads):
        check_lane()
        # The rear edge may still overlap the last verified water block.
        # It offers no support. Clip the reported motion against the bank.
        gap = landing[0] - dx, landing[1] - 1, landing[2] - dz
        terrain = _capture_terrain(blocks, feet, ordinary=True, water_gap=gap)
        clipped = _clip_step(terrain, terrain.body(feet), report[3])
        if not isinstance(clipped, tuple):
            return None
        (mx, dy, mz), _ = clipped
        level = feet[1] + dy
        if level != landing[1] or (mx, mz) != (vx, vz):
            return None
        steps = []
        for _ in range(ticks):
            x, z = x + vx, z + vz
            if _walking_footprint(level, x, z) != {landing}:
                return None
            steps.append((x, level + 1.62, z))
            vx, vz = _horizontal_velocity(vx, vz, True)
        if blocks.terrain.level_walk_clearance((x, level, z), (landing[0] + .5, level, landing[2] + .5)) is not True:
            return None

    def current():
        return (reads.current and actor.position_observation is observation
                and actor._positions.sequence == observation.sequence != run.reports.external_motion_position_sequence
                and run.reports.observed_ground is True and run.reports.server_grounding is report
                and actor._ordinary_prediction_pose() == pose)

    def height(x, z):
        if (x, z) != position[::2]:
            raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))
        return level + 1.62

    def verify(tick):
        _check_motion(run, generation)
        if not current() or actor.input_position is not origin:
            raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))

    for position in steps:
        if not current():
            return None
        origin = actor.input_position
        receipt = InputReceipt()
        await run.send_input(FrameIntent(
            steering=Steering(move_vector=(0., 0.)),
            ground=GroundConstraints(walk_height=height),
            hooks=SubmissionChecks(on_transport_send=verify),
        ), receipt=receipt)
        if not receipt.confirmed or not current() or actor.input_position != position:
            return None
        await asyncio.sleep(.05)

    def stopped():
        return current() and actor.input_position == steps[-1] and run.motion.velocity == (0., 0., 0.)

    return stopped


def _dry_bank_rest(landing, report, neutral_frames):
    """Bound the full residual coast on a dry landing with ordinary friction."""
    x, eye, z = report[2]
    vx, vy, vz = report[3]
    y = landing[1]
    speed = math.hypot(vx, vz)
    if (not (abs(eye - y - 1.62) <= .001 and -_JUMP_GRAVITY <= vy <= 0 and speed < _REST_SPEED)
            or _walking_footprint(y, x, z) != {landing}):
        return False
    if speed == 0:
        return True
    # Even without the rest cutoff, the remaining geometric series must
    # end over the same support. A later report restarts the neutral count.
    drag = 1 - _GROUND_FRICTION
    return (neutral_frames >= _ordinary_release_ticks(speed)
            and _walking_footprint(y, x + vx / drag, z + vz / drag) == {landing})


async def _settle(run, world, landing, generation, entry, *, wet, bank=None, ice_reads=None, recheck=None,
                  stopped=None, dry_stop=False):
    # A held jump can cross the lip before the server reports the last
    # airborne arc. Release both keys and allow one arc to finish.
    if not await release(run, budgeted=True):
        return run.outcome("budget")
    actor = run.actor
    strict_stop = dry_stop or ice_reads is not None
    retained = None
    neutral_frames = 0

    def verify_bank(tick=None):
        _check_motion(run, generation)
        if recheck is not None:
            recheck()
        if ice_reads is not None and (
            not ice_reads.current or not world.blocks.terrain.ice_stance(landing)
            or actor._swimming is not False
        ):
            raise _WalkInterrupted(run.abandon("unknown", "edge_unavailable"))

    for _ in range(20):
        verify_bank()
        correction = run.reports.server_grounding
        if dry_stop and retained is not correction:
            retained, neutral_frames = correction, 0
        if bank is not None and bank(correction):
            return None
        if (stopped is not None and stopped()) or (correction is not None and correction[0] >= entry and correction[1]
                and correction[2] is actor.position and actor.input_position == actor.position
                and actor._foot_cell(actor.position) == landing
                and (not dry_stop or _dry_bank_rest(landing, correction, neutral_frames))
                and (ice_reads is None or correction[3][0] == correction[3][2] == 0.)
                and (not strict_stop or run.motion.velocity == (0., 0., 0.) and run.settled_controls())
                and run.surfaces.horizontal_speed() < _REST_SPEED):
            # Refresh air and movement capabilities after surfacing. Only
            # the horizontal window moves with the new shallow stance.
            graph = actor._navigation_graph(world.blocks, run.world.start, world.rules)
            if wet:
                graph.origin = landing
                # An observed wet landing returns control to the ordinary
                # wading search. It never authorizes a dry step by itself.
                if not actor._wading_origin(graph, landing):
                    return run.outcome("unknown", reason="stance_unavailable")
            elif (world.blocks.terrain.flat_stance(landing) is not True
                    or actor._navigation_start_status(graph, landing) is not None):
                return run.outcome("unknown", reason="stance_unavailable")
            # An intermediate shelf on an active edge is not a new route origin.
            if world is run.world:
                if bank is None:
                    world.install(graph)
                    world.restart_window(landing)
                run.travel.land(landing[1])
            return None
        if dry_stop and correction is not None and correction[1]:
            receipt = InputReceipt()
            origin = actor.input_position
            await run.send_input(FrameIntent(hooks=SubmissionChecks(on_transport_send=verify_bank)), receipt=receipt)
            if (receipt.confirmed and receipt.current(run.reports) and receipt.tick > correction[0]
                    and run.reports.server_grounding is correction and correction[2] is actor.position
                    and origin == actor.input_position == actor.position and run.motion.velocity == (0., 0., 0.)):
                neutral_frames += 1
            else:
                neutral_frames = 0
        elif ice_reads is None and recheck is None:
            await run.send_input()
        else:
            await run.send_input(FrameIntent(hooks=SubmissionChecks(on_transport_send=verify_bank)))
        await asyncio.sleep(.05)
    return run.outcome("unknown", reason="stance_unavailable")
