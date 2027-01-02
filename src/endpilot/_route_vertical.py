"""Handle supported drops, boosted ascents and ordinary elevation changes."""

from __future__ import annotations
from ._route_approach import verified_prefix
from ._route_arrival import transition_completion_stamp
from ._route_input import release as release_route_input
from ._route_ordinary import OrdinaryCrossing

import asyncio
import math

from ._route_state import CONTROL_RELEASE, GroundSweep, ReleaseGeometry
from ._route_boost import BoostedAscent

from ._movement_intent import FrameIntent, GroundConstraints, JumpIntent, Steering, SubmissionChecks

from ._route_motion import (
    LandingRest,
    _LEDGE_DROP_FORWARD_FRAMES,
    _LEDGE_DROP_MIN_TICKS,
    _LEDGE_DROP_SETTLE_FRAMES,
    _OrdinaryAscentLanding,
    _recent_dry_approach,
    _StraightWalkUnsafe,
    _WalkInterrupted,
    _walking_footprint,
)

from .navigation import FootGoal, _CellGoal
from .simulation import (
    _is_dry_ledge_drop, _runout,
    _GROUND_ACCELERATION,
    _GROUND_FRICTION,
    _horizontal_velocity,
    _PLAYER_HALF_WIDTH,
    _REST_SPEED,
    PlayerSimulationControls,
    PlayerSimulationState,
    _axial_drop_coast,
    _ordinary_launch_pose,
    _ordinary_step_edge,
    _OrdinaryEdge,
    _simulate_dry_step,
)


async def ordinary_contact_drop(owner, source, landing, contact):
    """Use the ordinary axial drop only from a still-current local contact."""
    runout = _runout(source, landing)
    ledge = _is_dry_ledge_drop(source,landing)
    if (
        not owner.unassisted_route
        or owner.leases.opened_passages or owner.leases.pressure_passages
        or owner.motion.unconfirmed_ground_release_tick is not None
        or not owner.world.graph.in_bounds(runout)
        or owner.world.blocks.terrain.descent_landing(runout, runout=True) is not True
        or owner.world.graph.edge(source, landing, allow_ordinary=False) is not True
    ):
        return owner.abandon("unknown", "landing_unconfirmed")

    def departure():
        actor = owner.actor
        if (
            actor._idle_motion.contact_at(owner.world.blocks, source[1]) is not contact
            or actor._foot_cell(actor.input_position) != source
            or owner.motion.velocity[1] != 0.
            or owner.motion.unconfirmed_ground_release_tick is not None
        ):
            return None
        return actor._navigation_ordinary_start(owner.world.blocks, idle_contact=True)

    allow_ice = owner.world.blocks.terrain.ice_descent(source, landing)
    launch = _ordinary_launch_pose(owner.world.blocks,source,departure,allow_ice=allow_ice,
                                   drop_floor=landing[1] if ledge else None)
    if not isinstance(launch, PlayerSimulationState):
        return owner.abandon("unknown", "landing_unconfirmed")
    edge = _ordinary_step_edge(owner.world.blocks, landing, "drop", launch, axial_source=source, allow_ice=allow_ice)
    if not isinstance(edge, _OrdinaryEdge):
        return owner.abandon("unknown", "landing_unconfirmed")
    return await OrdinaryCrossing(owner).run(
        edge, landing, axial_source=source, departure=departure, contact_drop=contact
    )

async def ordinary_drop(owner, source, landing, buffer, *, terminal):
    if (
        not owner.actor._standard_ground_motion(owner.world.blocks)
        or owner.actor._ordinary_prediction_pose() is None
        or owner.actor._positions.sequence == owner.reports.external_motion_position_sequence
        or owner.motion.unconfirmed_ground_release_tick is not None
        or not owner.world.graph.in_bounds(buffer)
        or owner.world.graph.edge(source, landing, allow_ordinary=False) is not True
    ):
        return owner.abandon("unknown", "edge_unavailable")

    active = owner.cursor.route
    suffix = active.remaining_suffix(landing) if active is not None else None

    def descent_departure():
        initial = owner.world.ordinary_departure()
        if (initial is not None or not isinstance(owner.cursor.goal, _CellGoal) or not owner.unassisted_route
                or owner.goal_spec.pickup is not None or owner.goal_spec.follow_wake is not None
                or owner.cursor.route is not active or not active or active[0] != landing
                or active.plan.goal != owner.cursor.goal
                or not owner.surfaces.reached_cell(source, *owner.actor.input_position[::2])
                or max(map(abs, owner.motion.velocity)) >= _REST_SPEED):
            return initial
        pose = owner.actor._unreported_ground_pose(owner.world.blocks)
        complete_suffix = suffix is not None and suffix.matches(active) and suffix.follows(source)
        if pose is None or not (complete_suffix or terminal and active.plan.endpoint == landing):
            return None
        # A partial walk can also begin on a stationary respawn pose.
        # Require the exact origin and recheck that its exit advances.
        if active.plan.status == "partial":
            if not (complete_suffix and owner.partial_advances(owner.cursor.current_goal, suffix.endpoint)
                    and owner.actor._settled_unreported_descent_origin(owner.world.blocks, source)):
                return None
        elif not verified_prefix(owner,source, owner.actor.position) and not (
            complete_suffix
            and (
                owner.actor._settled_unreported_descent_origin(owner.world.blocks, source)
                or _recent_dry_approach(
                    owner.world.blocks,
                    source,
                    owner.travel.dry_paced_step,
                    owner.cursor.plan,
                    pose,
                    owner.actor.input_position,
                )
            )
        ):
            return None
        x, y, z = owner.actor.input_position
        feet = x, y - 1.62, z
        if (
            not _walking_footprint(source[1], x, z).issubset({source})
            or not owner.actor._at_standing_height(source[1], tolerance=0.001)
            or owner.world.blocks.terrain.level_walk_clearance(feet, feet) is not True
        ):
            return None
        return feet, (owner.motion.velocity[0], owner.motion.velocity[2])

    launch_reads = owner.world.blocks.terrain_proof()
    with owner.world.blocks._track_navigation_terrain(launch_reads):
        allow_ice = owner.world.blocks.terrain.ice_descent(source, landing)
        launch = _ordinary_launch_pose(owner.world.blocks, source, descent_departure, allow_ice=allow_ice)
    partial_drop = suffix if owner.cursor.partial else None

    def current_partial_drop():
        return (
            partial_drop is not None
            and partial_drop.follows(source)
            and partial_drop.matches(owner.cursor.route)
            and owner.partial_advances(owner.cursor.current_goal, partial_drop.endpoint)
        )

    def supported_route():
        # A verified window authorizes only its current suffix. The released
        # launch and its trajectory still need fresh local support.
        if owner.cursor.route is not active:
            return False
        if not owner.unassisted_route and not owner.cursor.supported_detour:
            return False
        return owner.cursor.plan.status == "found" or current_partial_drop()

    def supported_departure():
        return (supported_route()
                and owner.actor._navigation_supported_step_start(owner.world.blocks, source, landing) is not None)

    async def supported_drop():
        # Ordinary axis runout uses the same current supported
        # input witness as the other ordinary single-step drops.
        # It does not depend on the kind of the final task goal.
        if owner.controls.release_input:
            if not await release_route_input(owner,budgeted=True):
                return owner.outcome("budget")
        if (result := owner.interrupted()) is not None:
            return result
        if not supported_route():
            return owner.abandon("unknown", "edge_unavailable")
        departure, edge, reads = owner.edges.supported_step(source, landing, axial=True)
        if not isinstance(edge, _OrdinaryEdge):
            return owner.walk_recovery.reject_launch(source, landing, reads)
        return await OrdinaryCrossing(owner).run(
            edge, landing, axial_source=source, departure=departure, launch="supported_drop"
        )

    if launch is None and supported_departure():
        return await supported_drop()
    if not isinstance(launch, PlayerSimulationState):
        return owner.walk_recovery.reject_launch(source, landing, launch_reads)
    with owner.world.blocks._track_navigation_terrain(launch_reads):
        edge = _ordinary_step_edge(owner.world.blocks, landing, "drop", launch, axial_source=source, allow_ice=allow_ice)
    if not isinstance(edge, _OrdinaryEdge):
        # The ordinary cell-arrival tolerance can leave too much offset for a drop.
        # Center using one checked input and its full neutral stop on the upper cell.
        cx, _, cz = launch.feet_position
        align_x, align_z = source[0] + 0.5 - cx, source[2] + 0.5 - cz
        if math.hypot(align_x, align_z) <= 0.01:
            return owner.walk_recovery.reject_launch(source, landing, launch_reads)
        if not isinstance(
            _axial_drop_coast(launch, source, landing, upper_only=True), tuple
        ):
            return owner.abandon("unknown", "edge_unavailable")
        yaw = math.atan2(-align_x, align_z)
        directions = owner.actor._ground_target_directions(align_x, align_z, yaw)
        if directions is None:
            return owner.abandon("unknown", "edge_unavailable")
        strafe, forward = directions
        control = PlayerSimulationControls(strafe=strafe, forward=forward, yaw=math.degrees(yaw))
        step = _simulate_dry_step(launch, control)
        if not isinstance(step, PlayerSimulationState):
            return owner.abandon("unknown", "edge_unavailable")
        coast = _axial_drop_coast(step, source, landing, upper_only=True)
        if not isinstance(coast, tuple):
            return owner.abandon("unknown", "edge_unavailable")
        end = coast[-1][1] if coast else step
        if math.hypot(end.feet_position[0] - source[0] - 0.5, end.feet_position[2] - source[2] - 0.5) > 0.01:
            return owner.abandon("unknown", "edge_unavailable")
        frames = ((control, step),) + (coast or ((PlayerSimulationControls(), end),))
        alignment = _OrdinaryEdge("walk", frames, stop_frames=len(frames), allow_ice=allow_ice)
        if (
            result := await OrdinaryCrossing(owner).run(
                alignment, landing, axial_source=source, departure=descent_departure
            )
        ) is not None:
            return result
        allow_ice = owner.world.blocks.terrain.ice_descent(source, landing)
        launch = _ordinary_launch_pose(owner.world.blocks, source, descent_departure, allow_ice=allow_ice)
        # Centering can move the predicted origin off an uncorrected
        # respawn pose. The new stop must prove its own dry departure.
        if launch is None and supported_departure():
            return await supported_drop()
        if not isinstance(launch, PlayerSimulationState):
            return owner.abandon("unknown", "edge_unavailable")
        edge = _ordinary_step_edge(owner.world.blocks, landing, "drop", launch, axial_source=source, allow_ice=allow_ice)
        if not isinstance(edge, _OrdinaryEdge):
            return owner.abandon("unknown", "edge_unavailable")
    return await OrdinaryCrossing(owner).run(
        edge, landing, axial_source=source, departure=descent_departure
    )

async def ascend(owner, source, landing, *, descent_footing=False, transition_tick):
    boost = owner.actor._navigation_ascent_boost(owner.world.blocks)
    if boost is None or boost != owner.world.graph.ascent_jump_boost:
        return "edge_unavailable"
    if boost:
        return await BoostedAscent(owner).run(source, landing, boost)

    # This fallback advances a free jump arc. A roof over takeoff requires
    # OrdinaryCrossing's collision prediction, even if it appeared mid-route.
    launch_roof = source[0], source[1] + 3, source[2]

    def require_headroom(_tick=None):
        if owner.world.blocks.terrain.stance_clearance(launch_roof) is not True:
            raise _WalkInterrupted(owner.abandon("unknown", "edge_unavailable"))

    require_headroom()

    async def submit(forward, *, jump, surface, release_after):
        tick = await owner.send_input(FrameIntent(jump=JumpIntent(
                jump_pressed=jump, jump_surface=surface if jump else None,
                landing_target=(landing[1], frozenset({(landing[0], landing[2])})) if jump else None,
            ), steering=Steering(forward=forward), hooks=SubmissionChecks(on_transport_send=require_headroom)),
            count_motion=not jump and bool(forward), ground_release=CONTROL_RELEASE if release_after else None)
        if jump:
            owner.launched_ascent(source,landing)
        if release_after is False:
            owner.settled_controls()
        return tick

    return await ascend_ordinary(owner,
        source,
        landing,
        submit,
        transition_tick=transition_tick,
        descent_footing=descent_footing,
        release_pending=owner.controls.release_input,
    )


def _supported_rise_overlap(owner, landing, ahead):
    """The player's center is on the landing but the body spans two blocks."""
    if (not owner.unassisted_route or owner.has_passage_permissions
            or not owner.cursor.current_goal.fixed_walk_goal()
            or owner.controls.release_input or owner.controls.release_sneak
            or owner.reports.observed_ground is not True or not owner.surfaces.direct_grounded(landing[1])
            or owner.motion.unconfirmed_ground_release_tick is not None
            or owner.actor._positions.sequence == owner.reports.external_motion_position_sequence
            or len(owner.cursor.route) < 2
            or not owner.world.direct_corridor((landing, ahead))):
        return False
    feet = owner.actor._input_feet()
    center = landing[0] + .5, feet[1], landing[2] + .5
    return owner.world.blocks.terrain.level_walk_clearance(feet, center) is True


async def _settle_rise_overlap(owner, landing, ahead, grounding, deadline):
    tick, _, _, velocity = grounding
    if not _supported_rise_overlap(owner, landing, ahead):
        return owner.abandon("unreachable", "position_changed")
    if owner.cursor.route[1] == ahead and owner.actor._ground_correction_at_rest(velocity):
        return _OrdinaryAscentLanding(landing, tick, grounding)

    # A correction to the latest neutral input can still drift back toward
    # the landing. Only ordinary friction that stops it in one tick qualifies.
    vx, vy, vz = velocity
    if (tick != owner.actor._tick - 1 or velocity != owner.motion.velocity
            or not owner.actor._idle_ground_delta(vy) or not owner.world.graph.in_bounds(ahead)
            or (ahead[0] - landing[0]) * vx + (ahead[2] - landing[2]) * vz >= 0
            or any(_horizontal_velocity(vx, vz, True))):
        return owner.abandon("unreachable", "position_changed")
    if not owner.budget.fits(2) or asyncio.get_running_loop().time() >= deadline:
        return owner.outcome("budget")
    stamp = transition_completion_stamp(owner)

    def current():
        return (owner.reports.server_grounding is grounding and not owner.actor._stop_requested
                and stamp.same_report_and_terrain(transition_completion_stamp(owner)))

    def check(origin, proposal):
        if not current():
            raise _StraightWalkUnsafe
        owner.surfaces.check_cruise_step(origin, proposal, (landing, ahead))
        owner.surfaces.check_level_coast(origin, proposal, stay_in=landing, check_regions=True)

    owner.travel.use_ground_velocity = True
    owner.controls.select_release_geometry(ReleaseGeometry(sweep=GroundSweep("planning", check), direct=True, ice=False))
    try:
        settled = await release_route_input(owner, budgeted=True, guard=current)
    finally:
        owner.controls.retire_sweep()
    if (stop := owner.interrupted()) is not None:
        return stop
    if asyncio.get_running_loop().time() >= deadline:
        return owner.outcome("budget")
    if (not settled or not current() or not owner.motion.has_release_prediction or any(owner.motion.velocity)
            or owner.actor._supported_stop_feet(owner.world.blocks, owner="navigation") is None
            or not _supported_rise_overlap(owner, landing, ahead)):
        return owner.abandon("unknown", "position_changed")
    # The input origin moved. Keep the server report intact and replan
    # from the local stop without using the correction as a launch pose.
    return _OrdinaryAscentLanding(landing, tick, None)


async def ascend_ordinary(owner, source, landing, submit, *, transition_tick, descent_footing, release_pending):
    sx, sy, sz = source
    lx, ly, lz = landing
    dx, dz = lx - sx, lz - sz
    lower_eye, upper_eye = sy + 1.62, ly + 1.62
    entry_tick = owner.actor._tick
    deadline = asyncio.get_running_loop().time() + 2.0
    brake = 2 if release_pending else 0
    jump_tick = None
    advancing = False
    braking_at_edge = False
    resting_frames = 0

    def raised_surface(x, z):
        if (
            lx - _PLAYER_HALF_WIDTH < x < lx + 1 + _PLAYER_HALF_WIDTH
            and lz - _PLAYER_HALF_WIDTH < z < lz + 1 + _PLAYER_HALF_WIDTH
            and owner.world.blocks._stance_support((lx, ly - 1, lz)) is True
        ):
            return upper_eye
        return None

    while True:
        result = owner.crossing_interruption(entry_tick)
        if result is not None:
            return result
        x, y, z = owner.actor.input_position
        column = (math.floor(x), math.floor(z))
        lateral = x - sx - 0.5 if dz else z - sz - 0.5
        progress = (x - sx - 0.5) * dx + (z - sz - 0.5) * dz
        if abs(lateral) > 0.20 or progress < -0.20 or not lower_eye - 0.05 <= y <= upper_eye + 0.30:
            return owner.abandon("unreachable", "position_changed")
        status = owner.surfaces.stance_failure(owner.world.graph.edge(source, landing))
        if status is not None:
            return owner.abandon(status, "edge_unavailable")

        ground_tick = owner.reports.ground_correction_tick
        if (
            jump_tick is not None
            and ground_tick is not None
            and jump_tick <= ground_tick < owner.actor._tick
            and owner.actor.input_position == owner.actor.position
        ):
            if abs(y - upper_eye) > 0.05 or raised_surface(x, z) is None:
                return owner.abandon("unreachable", "position_changed")
            if column == (lx, lz):
                grounding = owner.reports.server_grounding
                if (
                    grounding is None
                    or grounding[0] < transition_tick
                    or not grounding[1]
                    or owner.actor.input_position is not grounding[2]
                ):
                    grounding = None
                if progress <= 1.20:
                    return _OrdinaryAscentLanding(landing, ground_tick, grounding)
                if grounding is not None and grounding[0] == ground_tick:
                    return await _settle_rise_overlap(owner, landing, (lx + dx, ly, lz + dz), grounding, deadline)
        # Only a settled correction can establish support beyond the two
        # checked columns. Never advance the jump on that assumption.
        if progress > 1.20:
            return owner.abandon("unreachable", "position_changed")
        if owner.budget.remaining <= 0 or asyncio.get_running_loop().time() >= deadline:
            return owner.outcome("budget")

        jump = jump_tick is None and brake == 0
        if jump:
            if not owner.surfaces.at_center(source, x, z):
                return "position_changed"
            launch = owner.actor.input_position
            await owner.actor.look_at((lx + 0.5, y, lz + 0.5))
            if owner.actor._navigation_ascent_boost(owner.world.blocks) != 0:
                return "edge_unavailable"
            if descent_footing:
                # The previous descent can establish contact even when BDS sends no grounded correction.
                if owner.actor.input_position is not launch:
                    return "position_changed"
                if (
                    not owner.actor._descent_has_footing(owner.world.blocks, sy)
                    or owner.surfaces.horizontal_speed() >= _REST_SPEED
                ):
                    return owner.abandon("unknown", "edge_unavailable")
                status = owner.surfaces.stance_failure(owner.world.graph.edge(source, landing))
                if status is not None:
                    return owner.abandon(status, "edge_unavailable")
        # Under a qualified low roof, brake once the whole body clears the lip.
        roof = (lx, ly + 2, lz)
        brake_progress = 0.5 + _PLAYER_HALF_WIDTH if owner.world.blocks.terrain.ascent_low_roof(roof) is True else 0.7
        next_pulse = False
        if (
            not braking_at_edge
            and not descent_footing
            and isinstance(owner.goal_spec.goal, FootGoal)
            and owner.goal_spec.goal.position == landing
            and advancing
            and jump_tick is not None
            and column == (lx, lz)
            and owner.motion.jump.floor is None
            and abs(y - upper_eye) <= 0.005
            and owner.reports.observed_ground is True
            and owner.actor._navigation_ascent_boost(owner.world.blocks) == 0
            and owner.actor._standard_ground_motion(owner.world.blocks)
            and all(
                owner.world.blocks.air(roof, layer=layer) is True
                for layer in (0, 1)
            )
            and all(
                owner.world.blocks._dry_full_support(cell, ordinary_friction=True) is True
                for cell in ((sx, sy - 1, sz), (lx, ly - 1, lz))
            )
        ):
            # The axial fallback proposes a fixed .09 step, not a stop-distance estimate.
            yaw = math.radians(owner.actor._rotation[1])
            next_pulse = progress + 0.09 * (-dx * math.sin(yaw) + dz * math.cos(yaw)) >= brake_progress
        braking_at_edge = (
            braking_at_edge or progress >= brake_progress or next_pulse or (advancing and y < upper_eye - 0.0001)
        )
        # From rest, gain the ledge's height before applying forward input.
        forward = jump_tick is not None and not jump and not braking_at_edge and (advancing or y >= upper_eye)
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

async def descend_dry_ledge(owner, source, landing):
    sx, sy, sz = source
    lx, ly, lz = landing
    dx, dz = lx - sx, lz - sz
    yaw = math.degrees(math.atan2(-dx, dz))
    lower_eye, upper_eye = ly + 1.62, sy + 1.62
    wire_eye = float(owner.actor.packets.protocol.binding.Vec3(y=upper_eye).y)
    wire_step = math.ldexp(1.0, math.frexp(wire_eye)[1] - 24)
    low_columns = frozenset((lx + i * dx, lz + i * dz) for i in range(3))
    entry_tick = owner.actor._tick
    step_tick = air_tick = None
    failed_landing = False
    forward_frames = 0
    rest = LandingRest()

    def progress(position):
        return (position[0] - sx - 0.5) * dx + (position[2] - sz - 0.5) * dz

    def in_corridor(position):
        x, y, z = position
        lateral = x - sx - 0.5 if dz else z - sz - 0.5
        return (
            abs(lateral) <= 0.20
            and -0.20 <= progress(position) <= 3.20
            and lower_eye - 0.05 <= y <= upper_eye + 0.05
        )

    def on_low_platform(position):
        return position is not None and (math.floor(position[0]), math.floor(position[2])) in low_columns

    def landed(position):
        # Keep the whole footprint past the lip and within the three low columns.
        return (
            position is not None
            and in_corridor(position)
            and progress(position) >= 0.5 + _PLAYER_HALF_WIDTH
            and abs(position[1] - lower_eye) <= 0.05
        )

    def observe_descent(tick, on_ground, position, vertical_delta):
        nonlocal air_tick, failed_landing
        if tick is None or step_tick is None or tick < step_tick:
            return
        if on_ground:
            if air_tick is not None and not landed(position):
                failed_landing = True
        elif (
            vertical_delta < 0
            and in_corridor(position)
            and on_low_platform(position)
            and position[1] < upper_eye - 0.05
        ):
            air_tick = tick

    with owner.actor.route_signals.track_position(observe_descent):
        while True:
            result = owner.crossing_interruption(entry_tick)
            if result is not None:
                if result == "position_changed":
                    owner.travel.use_ground_velocity = True
                return result
            if failed_landing:
                return owner.abandon("unreachable", "position_changed")
            status = owner.surfaces.stance_failure(
                owner.world.graph.edge(source, landing, allow_ordinary=False), owner.actor._standard_ground_motion(owner.world.blocks)
            )
            if status is not None:
                return owner.abandon(status, "edge_unavailable")

            x, y, z = owner.actor.input_position
            if step_tick is None:
                if not owner.budget.fits(_LEDGE_DROP_MIN_TICKS):
                    return owner.outcome("budget")
                observed = owner.actor.position
                # A prior ground bit can outlive its coordinates. Prefer the
                # current navigation-owned stance on a verified dry support.
                def stopped_support():
                    if (owner.reports.observed_ground is not False and owner.actor.input_position is not None
                            and owner.actor._foot_cell(owner.actor.input_position) == source):
                        return owner.actor._supported_stationary_input(owner.world.blocks, owner="navigation")

                support = stopped_support()
                walked_here = source != owner.cursor.plan.nodes[0] and observed is owner.travel.walk_origin
                if (
                    not owner.actor._at_standing_height(sy)
                    or owner.reports.observed_ground is False
                    or observed is None
                    or not owner.surfaces.at_center(source, x, z)
                    or max(abs(owner.motion.velocity[0]), abs(owner.motion.velocity[2])) >= _REST_SPEED
                    or support is None and (
                        (not walked_here and not owner.surfaces.at_center(source, observed[0], observed[2]))
                        or y != observed[1]
                        or (
                            owner.reports.ground_correction_tick is None
                            and abs(y - wire_eye) > wire_step
                            and not (
                                owner.world.blocks._protocol == 2259
                                and owner.actor._settled_unreported_descent_origin(owner.world.blocks, source)
                            )
                        )
                    )
                ):
                    return owner.abandon("unknown", "edge_unavailable")
                if owner.reports.teleport_pending is not None or owner.motion.jump_was_pressed:
                    await owner.send_input(FrameIntent(steering=Steering(move_vector=(0.0, 0.0))))
                    await asyncio.sleep(0.05)
                    continue
                owner.actor._set_facing(owner.actor._rotation[0], yaw)
                # Accept corrections during the write, and consume them only after it succeeds.
                step_tick = owner.actor._tick
                def recheck_support(_tick):
                    if stopped_support() != support or owner.world.graph.edge(source, landing, allow_ordinary=False) is not True:
                        raise _StraightWalkUnsafe

                try:
                    step_tick = await owner.send_input(FrameIntent(
                        jump=JumpIntent(landing_target=(ly, low_columns)), steering=Steering(forward=True),
                        hooks=SubmissionChecks(on_transport_send=recheck_support if support is not None else None)),
                        ground_release=CONTROL_RELEASE)
                except _StraightWalkUnsafe:
                    return owner.abandon("unknown", "edge_unavailable")
                owner.travel.use_ground_velocity = False
                forward_frames = 1
                await asyncio.sleep(0.05)
                continue

            if not in_corridor(owner.actor.input_position):
                return owner.abandon("unreachable", "position_changed")
            grounding = owner.reports.server_grounding
            resting = (air_tick is not None and grounding is not None and grounding[1]
                       and air_tick < grounding[0] < owner.actor._tick
                       and owner.reports.observed_ground is True
                       and landed(owner.actor.position)
                       and owner.actor.input_position == owner.actor.position)
            rest.observe(owner.actor.position if resting else None)
            if rest.frames >= _LEDGE_DROP_SETTLE_FRAMES:
                owner.travel.land(ly)
                owner.settled_controls()
                return None

            if owner.budget.remaining <= 0:
                return owner.outcome("budget")
            forward = (
                air_tick is None
                and forward_frames < _LEDGE_DROP_FORWARD_FRAMES
                and progress(owner.actor.input_position) < 0.5 + _PLAYER_HALF_WIDTH
                and y >= upper_eye - 0.05
            )
            if forward:
                owner.actor._set_facing(owner.actor._rotation[0], yaw)
            await owner.send_input(FrameIntent(steering=Steering(forward=forward)))
            if forward:
                forward_frames += 1
            else:
                rest.neutral_sent()
            await asyncio.sleep(0.05)


class Descent:
    """Attempt-local evidence. Only the route budget and input stream survive this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing, *, terminal=False, descent_footing=False):
        self.source = source
        self.landing = landing
        self.terminal = terminal
        self.descent_footing = descent_footing
        self.previous_descent = self.owner.motion.predicted_descent if self.descent_footing else None
        self.buffer = _runout(self.source, self.landing)
        self.path_landing = (
            self.owner.world.grass_path_walking()
            and self.owner.world.blocks.terrain.dry_grass_path_stance(self.landing) is True
        )
        self.short = self.owner.world.blocks.terrain.descent_landing(self.buffer, runout=True) is not True
        x, _, z = self.owner.actor.input_position
        bounded_handoff = not self.terminal and self.owner.walk_recovery.proved_descent_handoff(self.source,self.landing)
        self.direct_stop = not self.short and (
            (self.terminal or bounded_handoff)
            and self.owner.surfaces.at_center(self.source, x, z)
            and (self.owner.reports.observed_ground is not False or self.descent_footing)
            and self.owner.actor._standard_ground_motion(self.owner.world.blocks)
            and self.owner.world.blocks.terrain.short_descent(self.source, self.landing, self.buffer) is True
        )
        self.handoff_stop = bool(bounded_handoff and self.direct_stop)
        if self.handoff_stop:
            self.owner.walk_recovery.consume_handoff()
        self.short |= self.direct_stop or self.path_landing
        self.dx, self.dz = self.landing[0] - self.source[0], self.landing[2] - self.source[2]
        if not self.short and self.source[1] - self.landing[1] == 1 and abs(self.dx) + abs(self.dz) == 1:
            return await ordinary_drop(self.owner,self.source, self.landing, self.buffer, terminal=self.terminal)
        # The measured low-speed driver remains available for a launch
        # that cannot provide a full collision prediction.
        if (self.short and not self.path_landing and not self.direct_stop
                and self.owner.world.graph.allow_short_descent and abs(self.dx) + abs(self.dz) == 1):
            edge = self.owner.world.graph.compact_drop(source, landing, self.owner.world.ordinary_departure)
            if isinstance(edge, _OrdinaryEdge):
                return await OrdinaryCrossing(self.owner).run(edge, landing, axial_source=source)
        self.yaw = math.atan2(-self.dx, self.dz)
        self.lip = 0.5 + _PLAYER_HALF_WIDTH
        self.clearance = 0.5 - _PLAYER_HALF_WIDTH
        lip_strength = 0.12
        # Reserve space for a complete neutral coast at air drag, even
        # though the first neutral frame normally still has ground drag.
        self.acceleration = 0.1 * _GROUND_ACCELERATION
        self.max_step = self.acceleration * lip_strength / (1 - _GROUND_FRICTION)
        # Continue just beyond whole-body lip clearance before neutral.
        self.stop_at = self.lip + (0.075 if self.direct_stop or self.path_landing else 0.035)
        self.margin = 0.005
        self.side_safe = self.clearance - self.margin
        self.last_safe = 1 + self.side_safe

        self.approach_column = (self.source[0], self.source[2])
        columns = {(self.landing[0], self.landing[2])}
        if not self.short:
            columns.add((self.buffer[0], self.buffer[2]))
        self.lower_columns = frozenset(columns)
        self.descent_blocks = (
            self.owner.world.blocks if not self.path_landing and self.source[1] - self.landing[1] == 1 else None
        )
        self.landing_feet_y = self.landing[1] - (1 / 16 if self.path_landing else 0)
        self.lower_y = self.landing_feet_y + 1.62
        self.upper_y = self.source[1] + 1.62
        self.entry_tick = self.owner.actor._tick
        self.step_tick = self.settle_tick = None
        # Stock BDS can report grounded more than two seconds into this edge.
        self.deadline = asyncio.get_running_loop().time() + 3.0
        self.brake = 2 if self.owner.controls.release_input else 0
        self.crossed = False
        self.resting_frames = 0

        return await self.drive()

    def offsets(self, pos):
        x, _, z = pos
        x, z = x - self.source[0] - 0.5, z - self.source[2] - 0.5
        return x * self.dx + z * self.dz, z * self.dx - x * self.dz

    def step_limit(self, along):
        # Still leave one side clearance of overlap on the upper deck
        # before returning to the measured low-speed lip approach.
        fast_step = 0.04
        return fast_step if along + fast_step <= self.lip - self.clearance else self.max_step

    def check_short_step(self, origin, proposal):
        along, across = self.offsets(origin)
        end, side = self.offsets(proposal)
        coast = 0.91 / (1 - 0.91)
        delta = end - along
        min_progress = self.lip + self.margin if self.crossed else -self.side_safe
        if (
            abs(side) + abs(side - across) * coast >= self.side_safe
            or end + max(0, delta) * coast >= self.last_safe
            or end + min(0, delta) * coast <= min_progress
            or delta > self.step_limit(along) + 0.00001
        ):
            raise _StraightWalkUnsafe

    async def drive(self):
        while True:
            result = self.owner.crossing_interruption(self.entry_tick)
            if result is not None:
                return result

            x, y, z = self.owner.actor.input_position
            if self.descent_footing and self.step_tick is None:
                # A verified landing can outlive the last airborne correction. Consume its
                # support only for the next launch and let the new descent own its landing.
                if (
                    self.previous_descent is None
                    or self.owner.actor._foot_cell(self.owner.actor.input_position) != self.source
                    or not self.owner.surfaces.at_center(self.source, x, z)
                    or max(map(abs, self.owner.motion.velocity)) >= _REST_SPEED
                    or self.owner.motion.pending_landing is not None
                    or self.owner.motion.fall_velocity is not None
                    or self.owner.actor._positions.sequence == self.owner.reports.external_motion_position_sequence
                    or not self.owner.actor._descent_has_footing(self.owner.world.blocks, self.source[1])
                    or self.owner.motion.predicted_descent is not self.previous_descent
                ):
                    return self.owner.abandon("unknown", "edge_unavailable")
            column = (math.floor(x), math.floor(z))
            on_lower = column in self.lower_columns
            if not self.lower_y - 0.05 <= y <= self.upper_y + 0.05 or (
                not on_lower and (column != self.approach_column or abs(y - self.upper_y) > 0.05)
            ):
                return self.owner.abandon("unreachable", "position_changed")
            if not on_lower:
                status = self.owner.surfaces.stance_failure(
                    self.owner.world.blocks.terrain.flat_stance(self.source, allow_vegetation=True)
                )
                if status is not None:
                    return self.owner.abandon(status, "stance_unavailable")
                off_axis = abs(x - self.source[0] - 0.5) if self.source[0] == self.landing[0] else abs(z - self.source[2] - 0.5)
                if not self.crossed and off_axis > 0.12:
                    return "position_changed"

            # The launch stance was checked while the player was in the upper column.
            # Do not switch to the low-speed envelope mid-edge if a
            # previously open runout is obstructed during normal descent.
            if self.short:
                clear = self.owner.world.blocks.terrain.short_descent(self.source, self.landing, self.buffer, path_landing=self.path_landing)
                if self.direct_stop and clear is True:
                    clear = self.owner.world.blocks.terrain.descent_landing(self.buffer, runout=True)
            else:
                clear = self.owner.world.blocks.terrain.descent_landing(self.buffer, runout=True)
                if clear is True:
                    clear = self.owner.world.graph.edge(self.source, self.landing, check_descent_source=False)
            if clear is not True:
                return self.owner.abandon("unknown" if clear is None else "unreachable", "edge_unavailable")
            if self.short:
                if not self.owner.actor._standard_ground_motion(self.owner.world.blocks):
                    return self.owner.abandon("unknown", "edge_unavailable")
                progress, lateral = self.offsets(self.owner.actor.input_position)
                # A newer pose can supersede the earlier landing correction.
                if abs(lateral) >= self.side_safe or progress >= self.last_safe or (self.crossed and progress <= self.lip + self.margin):
                    return self.owner.abandon("unreachable", "position_changed")
                if self.step_tick is None:
                    if not self.owner.surfaces.at_center(self.source, x, z) or (
                        self.owner.reports.observed_ground is False and not self.descent_footing
                    ):
                        return self.owner.abandon("unknown", "position_changed")
                    self.owner.travel.use_ground_velocity = True
                self.crossed |= progress >= self.stop_at or y < self.upper_y - 0.05
            elif on_lower:
                progress = (x - self.source[0] - 0.5) * self.dx + (z - self.source[2] - 0.5) * self.dz
                # From a still upper stance, clear the ledge with the whole foot.
                self.crossed = self.crossed or not self.owner.travel.use_ground_velocity or y < self.upper_y - 0.05 or progress >= self.lip
            ground_tick = self.owner.reports.ground_correction_tick
            grounded = (
                ground_tick is not None
                and self.step_tick is not None
                and self.step_tick <= ground_tick < self.owner.actor._tick
                and self.owner.actor.input_position == self.owner.actor.position
            )
            if self.short:
                witness = self.owner.reports.server_grounding
                grounded = False
                if self.settle_tick is not None and witness is not None and self.owner.reports.observed_ground is True:
                    tick, on_ground, received, _ = witness
                    along, across = self.offsets(received)
                    grounded = (
                        self.settle_tick <= tick < self.owner.actor._tick
                        and on_ground
                        and abs(received[1] - self.lower_y) <= 0.05
                        and self.lip + self.margin < along < self.last_safe
                        and abs(across) < self.side_safe
                    )
            predicted = self.owner.actor._descent_has_footing(self.owner.world.blocks, self.landing[1])
            descent = self.owner.motion.predicted_descent
            recovering = (
                descent is not None
                and descent.blocks is self.descent_blocks
                and descent.landing[0] == self.step_tick
                and descent.position is not None
            )
            self.crossed |= recovering
            # Prediction may keep braking safe, but cannot authorize the recovered suffix.
            ground_confirmed = grounded or (predicted and not self.handoff_stop)
            if ground_confirmed and self.crossed and self.resting_frames >= 2:
                if (
                    on_lower
                    and abs(y - self.lower_y) <= 0.05
                    and (not self.short or self.owner.surfaces.horizontal_speed() < _REST_SPEED)
                ):
                    self.owner.travel.accepted_level = self.landing[1]
                    self.owner.travel.use_ground_velocity |= predicted and not self.handoff_stop
                    return None
                if not on_lower:
                    self.owner.actor.finish_landing()
                    return "position_changed"
            if self.owner.budget.remaining <= 0 or asyncio.get_running_loop().time() >= self.deadline:
                return self.owner.outcome("budget")

            if self.short and self.step_tick is None and self.owner.surfaces.horizontal_speed() >= _REST_SPEED:
                self.brake = max(self.brake, 1)
            forward = not self.crossed and self.brake == 0
            if forward:
                if self.short:
                    self.owner.actor._set_facing(self.owner.actor._rotation[0], math.degrees(self.yaw))
                else:
                    await self.owner.actor.look_at((self.landing[0] + 0.5, y, self.landing[2] + 0.5))
            first_step = forward and self.step_tick is None
            strength = 0.0
            if self.short and forward:
                vx, _, vz = self.owner.motion.velocity
                strength = max(0.0, (self.step_limit(progress) - (vx * self.dx + vz * self.dz)) / self.acceleration)
            try:
                tick = await self.owner.send_input(FrameIntent(
                                 jump=JumpIntent(
                        landing_target=(self.landing_feet_y, self.lower_columns) if first_step else None,
                        descent_blocks=self.descent_blocks,
                    ),
                                 steering=Steering(forward=forward, move_vector=(0.0, strength) if self.short else None),
                                 ground=GroundConstraints(predict_grounded=first_step and self.descent_footing),
                                 hooks=SubmissionChecks(validate_step=self.check_short_step if self.short and (not recovering) else None),
                             ), count_motion=bool(forward), ground_release=CONTROL_RELEASE if forward else None)
            except _StraightWalkUnsafe:
                return self.owner.abandon("unreachable", "position_changed")
            if forward:
                if first_step:
                    self.step_tick = tick
            else:
                self.brake = max(0, self.brake - 1)
                if self.crossed and self.settle_tick is None:
                    self.settle_tick = tick
                self.resting_frames += int(self.crossed)
                if (self.crossed and self.resting_frames >= 2) or (not self.crossed and self.brake == 0):
                    self.owner.settled_controls()
            await asyncio.sleep(0.05)
