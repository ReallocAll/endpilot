"""Submit and release ground frames using the owning Movement input stream."""

from __future__ import annotations

import asyncio
import math
from dataclasses import replace
from functools import partial
from time import perf_counter_ns

from .navigation_terrain_facts import footprint_cells
from ._movement_intent import FrameIntent, GroundConstraints, MotionOverride, Steering, SubmissionChecks
from ._movement_wire import InputReceipt
from ._route_state import RECHECK, SurfaceHeight, GroundSweep, ReleaseGeometry
from ._route_motion import (
    _SPRINT_FORWARD_THRESHOLD,
    _ICE_ACCELERATION, _ICE_RETENTION, _ICE_REST_SPEED,
    _SPRINT_RESET_TIMEOUT,
    _StraightWalkUnsafe,
    _WalkInterrupted,
)
from .client_clock import TICK_PERIOD_NS
from .simulation import _GROUND_FRICTION, _REST_SPEED
from .stair_motion import Surface

from .navigation import NavigationResult, NavigationPassage
from .passages import _PassageClickUnavailable, _PressurePassageObservation


def check_door_step(owner, origin, proposal, source, destination, *, neutral_sprint=False):
    for cell, state in owner.clearance.door_contacts(origin, proposal, source, destination,
                                                   neutral_sprint=neutral_sprint):
        if cell not in owner.leases.opened_passages:
            owner.leases.shared_passages[cell] = (state,)
            owner.leases.deferred_shared_passages.add(cell)


def check_pressure_step(owner, origin, proposal, *, acquire=True, proposal_tick=None,
                        retention=_GROUND_FRICTION, approaching=False):
    """Own contact observation and passage lease while admitting the actual frame."""
    if origin is None or proposal is None:
        return
    checked_plate = False
    for plate, door, state, touching in owner.clearance.pressure_contacts(origin, proposal, retention=retention):
        watch = owner.leases.pressure_passages.get((plate, door))
        if watch is not None:
            if watch.unsafe:
                raise _StraightWalkUnsafe
            watch.proposal = origin, proposal, owner.actor._tick if proposal_tick is None else proposal_tick
            checked_plate = True
            continue
        if not owner.cursor.route or owner.cursor.route[0] != plate:
            raise _StraightWalkUnsafe
        if not touching and (acquire or approaching):
            continue
        if not acquire:
            raise _StraightWalkUnsafe
        click = owner.leases.opened_passages.get(door)
        if click is not None and (click.restoring or not click.unchanged()):
            raise _StraightWalkUnsafe
        action = click.action if click is not None else NavigationPassage(plate, door, state.parts)
        pad = owner.world.blocks._wood_pressure_plate(plate)
        try:
            watch = _PressurePassageObservation(
                owner.world.blocks,
                action,
                pad,
                state,
                owner.reports.pose_generation,
                partial(owner.clearance.pressure_actor_present, plate, door),
                owner.clearance.pressure_contact_at_update,
                click=click,
                transfer_click=partial(transfer_pressure_click, owner),
            )
        except _PassageClickUnavailable:
            raise _StraightWalkUnsafe from None
        watch.proposal = origin, proposal, owner.actor._tick
        owner.leases.pressure_passages[plate, door] = watch
        owner.leases.passage_cleanup.callback(watch.close)
        watch.observe_actors()
        checked_plate = True
    return checked_plate

def check_passage_brake(owner, origin, proposal, brake, *, proposal_tick=None):
    pressure = owner.world.rules.pressure_passages and check_pressure_step(owner,
        origin,
        proposal,
        acquire=False,
        proposal_tick=proposal_tick,
    )
    # A verified pressure plate has its own flat coast across both terrain layers.
    if (
        brake != owner.surfaces.check_level_coast
        or not pressure
        or owner.reports.observed_ground is not True
        or proposal[1] != origin[1]
        or not owner.actor._at_standing_height(owner.actor._foot_cell(origin)[1], tolerance=0.001)
        or all(origin[axis] != proposal[axis] for axis in (0, 2))
    ):
        brake(origin, proposal)
    owner.clearance.check_passage_runout(origin, proposal)

def transfer_pressure_click(owner, click, change):
    door = click.action.position
    # The earlier click observer consumes this same update first.
    # Any change before the attributed press invalidates the lease.
    if (
        owner.leases.opened_passages.get(door) is not click
        or click.restoring
        or not click.observation.pressure_changed_from(change, click.revision)
    ):
        return False
    owner.leases.opened_passages.pop(door)
    return True

async def release_sprint(
    owner, corridor, intent, *, mixed_surface=False, last_walk_tick=None, path_walk=None, passage_coast=None
):
    if passage_coast is not None and not isinstance(passage_coast,GroundSweep):
        passage_coast = GroundSweep("passage",passage_coast)
    marker = owner.actor._observed_sprint_speed_at
    pose_revision = owner.reports.prediction_pose_revision
    plan = owner.cursor.plan
    path_pose = owner.actor._unreported_ground_pose(owner.world.blocks) if path_walk is not None else None
    prior = owner.controls.path_frames[-1] if path_walk is not None and owner.controls.path_frames else None
    prior_release = owner.controls.last_ground_release if path_walk is None else None
    checked = None
    receipt = InputReceipt()

    def check_passage_stop(origin, proposal):
        nonlocal checked
        if (
            owner.actor._stop_requested
            or not owner.dimension_is_current()
            or owner.actor.input_position is not origin
            or owner.reports.observed_ground is not True
            or not owner.actor._ground_speed_pose_matches(marker[3], owner.actor._ground_speed_pose())
            or owner.actor._positions.sequence == owner.reports.external_motion_position_sequence
            or not owner.surfaces.neutral_sprint_motion()
        ):
            raise _StraightWalkUnsafe
        check_passage_brake(owner,origin, proposal, passage_coast)
        checked = origin, proposal

    def submit_passage_stop(tick):
        check_passage_stop(*checked)

    def can_wait():
        return (
            not (owner.actor._stop_requested or owner.actor._server_disconnected)
            and owner.reports.pose_generation == marker[1]
            and owner.dimension_is_current()
        )

    def current_passage_stop():
        stop = owner.actor._ground_stop_input
        return (
            stop is not None and stop[0][0] == tick == receipt.tick and owner.actor._ground_speed_input_current(stop[0])
        )

    def matches_release(reset_tick):
        if passage_coast is not None:
            return reset_tick == tick and current_passage_stop()
        if reset_tick in (tick, last_walk_tick):
            return True
        if path_walk is not None:
            if prior is None:
                return False
            prior_tick, prior_plan, prior_pose, neutral, geometry = prior
            return (
                neutral and prior_tick == reset_tick == tick - 1 and prior_plan is plan and prior_pose == path_pose and geometry == path_walk.key
            )
        # The server may acknowledge the checked neutral frame just before this release.
        return (
            prior_release is not None
            and reset_tick == tick - 1 == prior_release[0]
            and prior_release[1] == owner.surfaces.gap_prediction_stamp()
            and prior_release[2] is owner.cursor.plan
        )

    with owner.actor.route_signals.sprint_reset(last_walk_tick) as wake:
        if mixed_surface or path_walk is not None:
            profile = (path_walk if path_walk is not None else
                       SurfaceHeight("mixed",partial(owner.surfaces.mixed_surface_height,corridor),corridor))
            height = replace(profile, measure=partial(profile.measure, neutral_sprint=True))
            intent = FrameIntent(ground=GroundConstraints(walk_height=height))
            validate = partial(owner.surfaces.check_surface_coast, height)
            geometry = ReleaseGeometry(height=profile, stationary_control=True)
        elif passage_coast is not None:
            validate = check_passage_stop
            intent = replace(intent, ground=replace(intent.ground, request_sprint_stop=True),
                             hooks=replace(intent.hooks, on_transport_send=submit_passage_stop))
            geometry = ReleaseGeometry(intent.ground.walk_height, passage_coast, stationary_control=True)
        else:
            validate = partial(owner.surfaces.check_cruise_step, corridor=corridor, neutral_sprint=True)
            geometry = ReleaseGeometry(sweep=GroundSweep("cruise",partial(owner.surfaces.check_cruise_coast,corridor=corridor)),
                                       stationary_control=True)
        try:
            intent = replace(intent, steering=Steering(move_vector=(0., 0.)),
                             hooks=replace(intent.hooks, validate_step=validate))
            tick = await submit_ground_input(owner, intent, supported_height=path_walk is not None,
                                             receipt=receipt, ground_release=geometry)
        except (Exception, asyncio.CancelledError):
            if receipt.tick is not None and checked is not None and checked[0] != checked[1] and can_release_input(owner):
                owner.actor.require_release_since(receipt.tick)
            raise
        if not receipt.confirmed:
            raise _StraightWalkUnsafe
        owner.travel.recovered_sprint = marker
        try:
            async with asyncio.timeout(_SPRINT_RESET_TIMEOUT):
                # Keep the usual input cadence even if the reset arrives during send.
                await asyncio.sleep(TICK_PERIOD_NS / 1e9)
                while can_wait():
                    wake.clear()
                    # A reset can wake this task just before an impulse or a pose change.
                    if owner.reports.prediction_pose_revision != pose_revision:
                        raise _StraightWalkUnsafe
                    if passage_coast is not None and not current_passage_stop():
                        raise _StraightWalkUnsafe
                    if path_walk is not None and (
                        owner.cursor.plan is not plan
                        or path_pose != owner.actor._unreported_ground_pose(owner.world.blocks)
                        or not owner.surfaces.unreported_contact()
                    ):
                        raise _StraightWalkUnsafe
                    reset = owner.actor._observed_walk_speed_at
                    if (
                        reset is not None
                        and reset[1] == marker[1]
                        and reset[0] > marker[0]
                        and matches_release(reset[0])
                        and owner.actor._standard_ground_motion(owner.world.blocks)
                    ):
                        return
                    await wake.wait()
        except TimeoutError:
            if can_wait():
                raise _StraightWalkUnsafe from None

async def advance_edge_entry(owner, current, position) -> NavigationResult | bool:
    """Advance a verified off-centre entry without replacing its route."""
    x, y, z = position
    cursor = owner.cursor
    destination = cursor.route[0]
    ty = destination[1]
    shore = owner.travel.shore_entry is not None
    if shore and owner.actor._navigation_shore_pose(owner.world.blocks, ty) != owner.travel.shore_entry:
        return owner.abandon("unknown", "position_changed")
    if (not owner.actor._navigation_edge_pose(ty, owner.world.blocks)
            or any(current[i] not in (cursor.anchor[i], destination[i]) for i in (0, 2))):
        owner.invalidate("position_changed")
        return True
    tx, _, tz = owner.travel.edge_entry[0]
    feet = (x, y - 1.62, z)
    waypoint = (tx, feet[1], tz)
    wet_footprint = shore and owner.world.blocks.terrain.overhangs_water(feet)
    if (owner.world.blocks.terrain.flat_stance(destination, allow_vegetation=True) is not True
            or owner.world.blocks.terrain.level_walk_clearance(feet, waypoint, shore=wet_footprint) is not True):
        owner.invalidate("edge_unavailable")
        return True
    intermediate = len(owner.travel.edge_entry) > 1
    if (not intermediate and owner.surfaces.reached_cell(destination, x, z)
            and owner.reports.teleport_pending is None):
        cursor.land(destination)
        owner.travel.edge_entry = None
        owner.travel.shore_entry = None
    else:
        if intermediate:
            nx, _, nz = owner.travel.edge_entry[1]
            following = (nx, feet[1], nz)
            if owner.world.blocks.terrain.level_walk_clearance(waypoint, following,
                                           shore=shore and owner.world.blocks.terrain.overhangs_water(waypoint)) is not True:
                owner.invalidate("edge_unavailable")
                return True
            if (math.hypot(tx - x, tz - z) <= .12 and owner.surfaces.horizontal_speed() < _REST_SPEED
                    and owner.world.blocks.terrain.level_walk_clearance(feet, following, shore=wet_footprint) is True):
                owner.travel.edge_entry.popleft()
                return True
        if owner.budget.remaining <= 0:
            return owner.outcome("budget")
        ice = shore and owner.world.blocks.terrain.ice_stance(current)
        # A forward tap after braking or turning can
        # activate stock sprint without a sprint flag.
        directions = owner.surfaces.ground_directions(tx - x, tz - z, ice=ice, sideways=shore)
        if directions is None:
            return owner.abandon("unreachable", "edge_unavailable")
        if shore and directions[1] >= _SPRINT_FORWARD_THRESHOLD:
            return owner.abandon("unknown", "edge_unavailable")
        centering = cursor.anchor == destination
        align = intermediate and owner.actor._foot_cell((tx, y, tz)) == cursor.anchor
        stay_in = cursor.anchor if centering or align else None
        coast = GroundSweep("entry",partial(owner.surfaces.check_entry_coast, shore=owner.travel.shore_entry) if shore else owner.surfaces.check_entry_coast)
        try:
            await send_ground_frame(owner,directions, FrameIntent(ground=GroundConstraints(ice_cruise=ice)),
                partial(coast, stay_in=stay_in), None, release_geometry=ReleaseGeometry(sweep=coast, ice=ice if shore else None))
        except _StraightWalkUnsafe:
            return owner.abandon("unknown", "edge_unavailable")
        await asyncio.sleep(.05)
        return True
    return False

async def submit_ground_input(
    owner, intent: FrameIntent, *, cleanup=False, check_contact=True, supported_height=False,
    contact_sweep=None, contact_cruise=None, ground_release=None, receipt=None,
):
    """One checked contact submission, including ordinary tread traversal."""
    sender = owner.release_frame if cleanup else owner.send_input
    actor, blocks = owner.actor, owner.world.blocks
    if not check_contact:
        # The last report at an ice bank can describe the submerged approach.
        # Carry its verified landing through both a stride and its neutral brake.
        bank = actor._idle_motion.contact_at(blocks) if intent.ground.ice_cruise else None
        if bank is None or not bank.navigation_only or intent.ground.walk_height is not None:
            return await sender(intent, ground_release=ground_release, receipt=receipt)
    directions = intent.steering.move_vector
    validate_step = intent.hooks.validate_step
    surface = intent.ground.walk_height
    traversal = isinstance(surface, SurfaceHeight) and surface.traversal
    if isinstance(surface, SurfaceHeight):
        supported_height |= surface.kind in ("path", "carpet", "tread") or traversal
        contact_sweep = contact_sweep or surface.contact_sweep
    stamp = actor._unreported_ground_pose(blocks)
    contact = actor._idle_motion.contact_at(blocks)
    if contact_cruise is not None and contact is None:
        raise _StraightWalkUnsafe
    if contact is not None and contact_sweep is None and (supported_height or surface is not None):
        raise _StraightWalkUnsafe
    if not traversal and stamp is None and contact is None:
        return await sender(intent, ground_release=ground_release, receipt=receipt)
    origin = actor.input_position
    trusted = owner.surfaces.unreported_contact()
    path_entry = (not trusted and isinstance(surface, SurfaceHeight) and surface.kind == "path"
                  and owner.surfaces.stopped_path_entry())
    supported = traversal_proof = None
    revision = blocks._navigation_revision
    check_support = contact_cruise or contact_sweep or owner.surfaces.check_level_coast
    directional = max(map(abs, directions)) > .01
    traversal_direction = traversal and any(directions)
    receipt = receipt or InputReceipt()
    track_contact = False
    transferred = False
    external = intent.hooks.on_transport_send
    if ground_release is None:
        ground_release = ReleaseGeometry(
            sweep=contact_cruise, retain=contact_cruise is None,
            stationary_control=traversal_direction,
        )

    def check_step(before, proposal):
        nonlocal supported, traversal_proof
        if validate_step is not None:
            validate_step(before, proposal)
        if traversal:
            traversal_proof = (before, proposal, blocks._navigation_revision,
                               actor._ground_speed_pose(), actor._movement_speed)
        if contact is not None:
            if before is not contact.position:
                raise _StraightWalkUnsafe
            check_support(before, proposal)
            supported = proposal
        elif (trusted or path_entry) and before is origin:
            level = actor._foot_cell(before)[1]
            path_plane = (
                owner.surfaces.lowered_path_plane(level, before[1])
                and owner.world.grass_path_walking()
                and all(blocks.terrain.dry_grass_path_stance(cell) is True for cell in footprint_cells(
                    before[0], level, before[2], proposal[0]-before[0], proposal[2]-before[2]))
            )
            if supported_height or (before[1]==proposal[1] and (path_plane or blocks.terrain.level_walk_clearance(
                    (before[0], before[1]-1.62, before[2]), (proposal[0], proposal[1]-1.62, proposal[2])) is True)):
                supported = proposal

    def submit(tick):
        nonlocal track_contact, revision
        if path_entry and (actor._unreported_ground_pose(blocks) != stamp
                           or not owner.surfaces.stopped_path_entry()):
            raise _StraightWalkUnsafe
        if contact is not None:
            if not actor._idle_motion.contact_current(contact) or actor.input_position is not origin:
                raise _StraightWalkUnsafe
            if contact_cruise is not None and directional:
                owner.check_active()
            if revision != blocks._navigation_revision:
                check_support(origin,supported)
                revision = blocks._navigation_revision
        if traversal:
            before, proposal, observed_revision, pose, speed = traversal_proof
            current_pose = actor._ground_speed_pose()
            if (actor.input_position is not before or not owner.dimension_is_current()
                    or actor._movement_speed != speed or traversal_direction and actor._stop_requested
                    or (pose != current_pose and not actor._ground_speed_pose_matches(pose,current_pose))):
                raise _StraightWalkUnsafe
            if traversal_direction:
                owner.check_follow_target()
            if observed_revision != blocks._navigation_revision:
                feet = before[0], before[1]-1.62, before[2]
                level = Surface.TRAVERSAL.sweep(blocks,feet,proposal[::2],end_height=proposal[1]-1.62,axis_orders=True)
                if level is None or level is False:
                    raise _StraightWalkUnsafe
                if validate_step is not None:
                    validate_step(before,proposal)
        if external is not None:
            external(tick)
        track_contact = (traversal and (before != proposal or traversal_direction)
                         or contact is not None and (supported != origin or directional))

    try:
        checked = replace(intent, ground=replace(intent.ground, predict_grounded=True) if contact else intent.ground,
                          hooks=replace(intent.hooks, validate_step=check_step,
                                        on_transport_send=submit if traversal or contact is not None or path_entry else external))
        tick = await sender(checked, ground_release=ground_release, receipt=receipt)
        submitted_tick = receipt.tick if track_contact else None
        if contact is not None:
            if actor._positions.sequence != contact.sequence:
                if contact_cruise is not None and directional and submitted_tick is not None:
                    grounding = owner.reports.server_grounding
                    transferred = (grounding is not None and grounding[0] >= submitted_tick
                                   and grounding[1] and grounding[2] is actor.position is actor.input_position
                                   and actor._positions.sequence != owner.reports.external_motion_position_sequence)
                return tick
            if supported is not actor.input_position or not actor._idle_motion.contact_current(contact):
                raise _StraightWalkUnsafe
            if revision != blocks._navigation_revision:
                check_support(origin,supported)
            actor._idle_motion.transfer_contact(contact,supported)
            transferred = actor._idle_motion.contact is not None
        else:
            reference=actor._idle_motion.unreported_reference(blocks,stamp,supported)
            if reference is not None:owner.controls.bind_contact(reference)
        return tick
    except (Exception, asyncio.CancelledError):
        submitted_tick = receipt.tick if track_contact else None
        if (submitted_tick is not None and receipt.current(owner.reports)
                and can_release_input(owner)):
            if traversal:
                owner.actor.require_release_since(submitted_tick)
            elif contact is not None and contact_cruise is None and (directional or actor._idle_motion.contact_current(contact)):
                owner.actor.require_release_since(submitted_tick+int(directional))
        if contact is not None and actor._idle_motion.contact is contact and submitted_tick is not None:
            actor._idle_motion.discard_contact()
        raise
    finally:
        submitted_tick = receipt.tick if track_contact else None
        if (contact_cruise is not None and not transferred and submitted_tick is not None
                and receipt.current(owner.reports) and can_release_input(owner)):
            owner.actor.require_release_since(submitted_tick+int(directional))

def _ordinary_release_ticks(speed):
    """Neutral frames until ordinary ground motion settles, including key release."""
    if not math.isfinite(speed):
        return math.inf
    frames = 0
    while speed >= _REST_SPEED:
        speed *= _GROUND_FRICTION
        frames += 1
    return max(2, frames)


def _ordinary_release_seconds(speed):
    """Bound the two neutral frames and ordinary ground coast in server ticks."""
    return min(8, _ordinary_release_ticks(speed)) * TICK_PERIOD_NS / 1e9


def _ice_directions(owner, directions, *, tread=False):
    """Leave room for opposing input on ice before the neutral release."""
    vx, _, vz = owner.motion.velocity
    speed = math.hypot(vx, vz)
    if not math.isfinite(speed):
        raise _StraightWalkUnsafe
    # Price this impulse at full acceleration, then brake each tick until
    # friction clears the velocity. The last two frames are neutral.
    carried = (speed + _ICE_ACCELERATION) * _ICE_RETENTION
    # A rise can put the next frame on snow, where the ice brake no
    # longer applies. Leave enough time for that ordinary neutral stop.
    snow_stop = 1 + _ordinary_release_ticks(carried) if tread else 0
    ticks = 1 + 2
    while carried >= _ICE_REST_SPEED:
        carried = (carried - _ICE_ACCELERATION) * _ICE_RETENTION
        ticks += 1
    if owner.budget.fits(max(ticks, snow_stop)):
        return directions
    if speed == 0:
        raise _WalkInterrupted(owner.outcome("budget"))
    # Face along the drift so the brake cannot tap forward again. This is
    # still a regular steering input subject to the live sweep and guard.
    yaw = math.atan2(-vx, vz)
    owner.actor._set_facing(owner.actor._rotation[0], math.degrees(yaw))
    return owner.actor._ground_target_directions(0., 0., yaw, ice_cruise=True)


async def send_ground_frame(
    owner,
    directions,
    profile: FrameIntent,
    validate,
    slot_ns,
    *,
    bypass=False,
    passage_validate=None,
    track_walk=False,
    contact_cruise=None,
    release_geometry: ReleaseGeometry | None = None,
    receipt: InputReceipt | None = None,
):
    height = profile.ground.walk_height
    tread = isinstance(height,SurfaceHeight) and (height.kind == "tread" or height.traversal)
    if (profile.ground.ice_cruise and owner.travel.shore_entry is None
            and owner.unassisted_route and not owner.has_passage_permissions):
        directions = _ice_directions(owner, directions, tread=tread)
    # Centering can leave roundoff in an otherwise neutral direction vector.
    release_pose = None
    if (
        not tread and validate is not None
        and owner.reports.teleport_pending is None
        and not (owner.actor._sprint_key or owner.actor._sneaking)
        and max(map(abs, directions)) <= 1e-12
    ):
        release_pose = owner.surfaces.gap_prediction_stamp()
    checked_path = isinstance(height,SurfaceHeight) and height.kind == "path"
    checked_carpet = isinstance(height,SurfaceHeight) and height.kind == "carpet" and validate is not None
    contact_input = profile == FrameIntent() or checked_path or checked_carpet or tread
    path_pose = owner.actor._unreported_ground_pose(owner.world.blocks) if checked_path else None
    plan = owner.cursor.plan
    receipt = receipt or InputReceipt()
    directional = max(map(abs, directions)) > 0.01
    track_carpet = checked_carpet and directional
    track_walk = track_walk and directional
    runout_proof = None
    retention = _ICE_RETENTION if profile.ground.ice_cruise else _GROUND_FRICTION

    def check_step(origin, proposal):
        nonlocal slot_ns, runout_proof
        if validate is not None:
            validate(origin, proposal)
        if slot_ns is not None and perf_counter_ns() - slot_ns >= TICK_PERIOD_NS:
            # Validation ran past the slot. Start a new grid at this frame.
            owner.check_active()
            slot_ns = perf_counter_ns()
        if not tread:
            runout = owner.clearance.check_passage_runout(origin, proposal, bypass=bypass)
            if owner.world.rules.pressure_passages:
                check_pressure_step(owner,origin, proposal, retention=retention)
            if runout or owner.world.rules.pressure_passages or passage_validate is not None:
                runout_proof = origin, proposal, owner.actor._ground_speed_pose(), owner.actor._movement_speed

        # A level walk can inherit the landing's obligation to coast to rest.
        if directional and not profile.ground.ice_cruise:
            coast = owner.controls.resolved_geometry(geometry)
            if coast.direct and not coast.ice:
                speed = max(abs(proposal[i] - origin[i]) for i in (0, 2)) * retention
                if owner.budget.remaining <= _ordinary_release_ticks(speed):
                    raise _WalkInterrupted(owner.outcome("budget"))

    def mark(tick):
        if runout_proof is not None:
            origin, proposal, pose, speed = runout_proof
            current_pose = owner.actor._ground_speed_pose()
            if (
                owner.actor.input_position is not origin
                or owner.actor._stop_requested
                or not owner.dimension_is_current()
                or owner.actor._movement_speed != speed
                or (pose != current_pose and not owner.actor._ground_speed_pose_matches(pose, current_pose))
            ):
                raise _StraightWalkUnsafe
            if passage_validate is not None:
                passage_validate(origin, proposal)
            if owner.world.rules.pressure_passages:
                check_pressure_step(owner, origin, proposal, acquire=False, proposal_tick=tick,
                                    retention=retention, approaching=True)
            owner.clearance.check_passage_runout(origin, proposal, bypass=bypass)
        if profile.hooks.on_transport_send is not None:
            profile.hooks.on_transport_send(tick)

    geometry = release_geometry or (
        ReleaseGeometry(height, contact_cruise or passage_validate)
        if height is not None or passage_validate is not None or contact_cruise is not None
        else ReleaseGeometry(retain=True)
    )
    intent = replace(profile, steering=Steering(move_vector=directions),
                     hooks=replace(profile.hooks, validate_step=check_step, on_transport_send=mark))
    try:
        tick = await submit_ground_input(owner, intent, check_contact=contact_input,
                                         supported_height=checked_path or checked_carpet or tread,
                                         contact_cruise=contact_cruise, ground_release=geometry, receipt=receipt)
    except (Exception, asyncio.CancelledError) as error:
        if receipt.current(owner.reports) and can_release_input(owner):
            if track_carpet:
                owner.actor.require_release_since(receipt.tick)
            if track_walk and isinstance(error, asyncio.CancelledError):
                # Even a stationary report for the direction predates its neutral release.
                owner.actor.require_release_since(receipt.tick + 1)
        raise
    if contact_input:
        if (
            plan is not None
            and path_pose is not None
            and path_pose == owner.actor._unreported_ground_pose(owner.world.blocks)
            and plan is owner.cursor.plan
            and owner.surfaces.unreported_contact()
        ):
            strength = max(map(abs, directions))
            neutral = validate is not None and strength <= 1e-12
            if neutral or strength > 0.01:
                owner.controls.path_frames = (*owner.controls.path_frames[-1:], (tick, plan, path_pose, neutral, height.key))
    if (
        release_pose is not None
        and release_pose == owner.surfaces.gap_prediction_stamp()
        and plan is owner.cursor.plan
    ):
        owner.controls.last_ground_release = tick, release_pose, plan
    return slot_ns

def can_release_input(owner) -> bool:
    return (
        owner.actor._can_send_input
        and owner.dimension_is_current()
        and not owner.actor._awaiting_dismount_pose
        and not owner.actor._vehicles.controls_boat
        and (owner.actor._entities is None or owner.actor._entities.vehicle() is None)
    )

async def release(
    owner, *, budgeted=False, sneak_changed=False, guard=None, planning=False, follow_budget_exit=False, settle_cruise=False
) -> bool:
    attempt = GroundRelease(
        owner, planning=planning, sneak_changed=sneak_changed, follow_budget_exit=follow_budget_exit, settle_cruise=settle_cruise,
    )
    released = await attempt.run(budgeted=budgeted, guard=guard)
    if released:
        return owner.settled_controls(sneak=sneak_changed)
    return False

async def release_and_recheck(owner):
    """Discard the pending departure after a budgeted neutral input."""
    if not await release(owner, budgeted=True):
        return owner.outcome("budget")
    return RECHECK


async def brake_sprint(owner):
    if owner.budget.remaining <= 0 or not await release(owner,budgeted=True):
        return owner.outcome("budget")
    if not owner.actor._standard_ground_motion(owner.world.blocks):
        return owner.abandon("unknown", "edge_unavailable")
    return None


class GroundRelease:
    """One neutralization attempt, retaining the exact pre-release contact and generation."""

    def __init__(self,owner,*,planning,sneak_changed,follow_budget_exit,settle_cruise=False):
        self.owner=owner
        self.send = self.owner.release_frame
        self.planning = planning
        self.sneak_changed = sneak_changed
        self.follow_budget_exit = follow_budget_exit
        self.settle_cruise = settle_cruise
        self.active_sprint, self.checked_strip = self.owner.travel.sprint_start, self.owner.travel.sprint_corridor
        self.contact_cruise = (
            self.owner.controls.geometry.sweep
            if isinstance(self.owner.controls.geometry.sweep, GroundSweep)
            and self.owner.controls.geometry.sweep.kind == "contact_cruise"
            else None
        )
        if self.active_sprint is not None:
            self.owner.actor.release_sprint_key(preserve=True)
            self.owner.travel.sprint_start = self.owner.travel.sprint_corridor = None


        self.neutral = (
            (0.0, 0.0)
            if (
                self.owner.travel.use_ground_velocity
                and not self.owner.leases.passage_hold
                and self.owner.motion.unconfirmed_ground_release_tick is None
            )
            else None
        )
        if (
            self.planning
            and self.owner.goal_spec.follow_wake is not None

            and self.neutral is not None
            and self.checked_strip is None
            and self.owner.controls.geometry.sweep is None
            and self.owner.controls.geometry.height is None
            and not self.owner.launch.parkour_ground_cells
            and self.owner.travel.ladder_deck is None
            and self.owner.travel.water_footing is None
            and self.owner.reports.observed_ground is True
        ):
            # A server sprint report can arrive after the first neutral frame of a replan.
            # Prove that frame's dry coast so its paired walking-speed receipt remains usable.
            self.owner.controls.select_release_geometry(ReleaseGeometry(sweep=GroundSweep("planning",self.owner.surfaces.check_dry_planning_coast)))
        self.release_tick, self.generation = self.owner.actor._tick, self.owner.reports.pose_generation
        self.correction = self.owner.reports.server_grounding
        self.observation = self.owner.actor.position_observation
        self.corrected_pose = None
        # A correction to an earlier input can leave unacknowledged movement after it.
        if (
            self.planning
            and self.neutral is not None

            and self.owner.controls.geometry.height is None
            and not self.owner.launch.parkour_ground_cells
            and isinstance(self.owner.controls.geometry.sweep, GroundSweep)
            and self.owner.controls.geometry.sweep.kind in ("cruise","contact_cruise")
            and self.correction is not None
            and self.observation is not None
            and self.observation.source == "CorrectPlayerMovePrediction"
            and self.correction[0]
            == self.owner.reports.last_correction_tick
            == self.owner.reports.ground_correction_tick
            == self.release_tick - 1
            and self.correction[1]
            and self.correction[2] is self.owner.actor.input_position is self.observation.position
            and self.correction[3] == self.owner.motion.velocity == (0.0, 0.0, 0.0)
            and self.observation.sequence != self.owner.reports.external_motion_position_sequence
        ):
            self.corrected_pose = self.owner.actor._ordinary_prediction_pose()


        self.checked_ground = not self.sneak_changed and (
            self.owner.leases.passage_hold
            or self.neutral is not None
            and (
                self.checked_strip is not None
                or self.owner.controls.geometry.height is not None
                or self.owner.controls.geometry.sweep is not None
                or self.owner.launch.parkour_ground_cells
            )
        )

    def check_sprint_coast(self, origin, proposal):
        if self.owner.reports.pose_generation != self.active_sprint[1] or abs(origin[1] - (self.checked_strip[0][1] + 1.62)) > 0.001:
            raise _StraightWalkUnsafe
        self.owner.surfaces.check_cruise_coast(origin, proposal, self.checked_strip)

    def release_checks(self, validate, *, retention=_GROUND_FRICTION, recheck=False):
        checks = SubmissionChecks(validate_step=validate, track_ground_release=True)
        if not self.owner.world.rules.pressure_passages and not recheck:
            return checks
        checked = None

        def prove(origin, proposal):
            nonlocal checked
            if validate is not None:
                validate(origin, proposal)
            if self.owner.world.rules.pressure_passages:
                check_pressure_step(self.owner,origin, proposal, acquire=False, retention=retention)
            checked = origin, proposal

        def submit(tick):
            origin, proposal = checked
            if self.owner.actor.input_position is not origin or not self.owner.dimension_is_current():
                raise _StraightWalkUnsafe
            if recheck:
                validate(origin, proposal)
            if self.owner.world.rules.pressure_passages:
                check_pressure_step(self.owner,
                    origin, proposal, acquire=False, proposal_tick=tick, retention=retention
                )

        return replace(checks, validate_step=prove, on_transport_send=submit)

    async def release_without_prediction(self):
        # A neutral packet releases input, but unverified terrain can still carry momentum.
        self.owner.actor.defer_ground_release()
        await self.send(FrameIntent(override=MotionOverride(hold_position=True)))

    def check_corrected_coast(self, origin, proposal):
        # A new stationary ground report supersedes the old walking corridor.
        if (
            self.owner.reports.pose_generation != self.generation
            or self.owner.actor.position_observation is not self.observation
            or self.owner.reports.server_grounding is not self.correction
            or self.owner.actor._ordinary_prediction_pose() != self.corrected_pose
            or self.owner.reports.observed_ground is not True
            or self.owner.motion.velocity != (0.0, 0.0, 0.0)
            or origin != self.correction[2]
            or proposal != origin
        ):
            raise _StraightWalkUnsafe
        self.owner.surfaces.check_direct_step(origin, proposal, self.owner.actor._foot_cell(origin)[1])

    def coasting(self):
        return (
            (self.owner.controls.geometry.direct or self.settle_cruise)
            and not self.sneak_changed
            and self.neutral is not None
            and self.owner.motion.unconfirmed_ground_release_tick is None
            and self.owner.surfaces.horizontal_speed()
            >= (_ICE_REST_SPEED if self.owner.controls.geometry.ice else _REST_SPEED)
        )

    async def send_coast(self):
        origin = self.owner.actor.input_position
        validate = self.owner.controls.geometry.sweep
        if self.corrected_pose is not None:
            validate = self.check_corrected_coast
        height = self.owner.controls.geometry.height
        surface = height if isinstance(height, SurfaceHeight) else None
        if validate is None and height is not None:
            validate = partial(self.owner.surfaces.check_surface_coast, self.owner.controls.geometry.height)
        if self.owner.launch.parkour_ground_cells:
            validate = self.owner.surfaces.check_parkour_ground_step
        contact_check = (
            validate if isinstance(validate, GroundSweep) and validate.kind == "contact_cruise"
            and self.owner.reports.observed_ground is not True else None
        )
        if contact_check is not None:
            validate = None
        try:
            coast_check = validate
            if self.owner.has_passage_permissions:

                def check_pressure_release(origin, proposal):
                    if validate is not None:
                        validate(origin, proposal)
                    self.owner.clearance.check_passage_runout(origin, proposal)

                coast_check = check_pressure_release
            recheck_cruise = (
                self.planning
                and (self.owner.goal_spec.follow_wake is not None or self.settle_cruise)
                and isinstance(validate, GroundSweep)
                and validate.kind == "cruise"
            )
            checks = self.release_checks(
                coast_check,
                recheck=getattr(validate,"kind",None) == "planning" or recheck_cruise,
                retention=_ICE_RETENTION if self.owner.controls.geometry.ice else _GROUND_FRICTION,
            )
            ice = bool(self.owner.controls.geometry.ice)
            # Coasting can reach the first tread before the feet center
            # leaves the ice column. Keep the height sweep on both sides.
            ice_step = ice and surface is not None and surface.ice_at is not None
            if ice_step:
                ice = surface.ice_at(origin)
            supported = bool(self.owner.launch.parkour_ground_cells) or (
                validate is not None and self.owner.surfaces.water_has_footing(self.owner.actor._foot_cell(origin)[1])
            )
            intent = FrameIntent(
                steering=Steering(move_vector=self.neutral),
                ground=GroundConstraints(ice_cruise=ice, predict_grounded=supported and not ice,
                                         walk_height=None if ice and not ice_step else height),
                hooks=checks,
            )
            await submit_ground_input(self.owner, intent, cleanup=True, check_contact=ice_step or not (ice or supported),
                                      contact_cruise=contact_check)
            reference=self.owner.controls.contact
            if (reference is not None and self.owner.actor.input_position is reference.position==origin
                    and not self.owner.actor._idle_motion.unreported_surface_current(
                        reference,traversal=surface is not None and surface.traversal)):
                self.owner.controls.bind_contact(None)
        except _StraightWalkUnsafe:
            self.neutral = None
            self.owner.controls.clear_surface(keep_entry=True)
            await self.release_without_prediction()

    async def send_frame(self, frame):
        if self.owner.motion.unconfirmed_ground_release_tick is not None:
            await self.send(FrameIntent(override=MotionOverride(hold_position=True),
                                        steering=Steering(sneak_changed=self.sneak_changed and frame == 0)))
        elif self.active_sprint is not None and self.neutral is not None:
            stop = None
            if frame == 0 and self.owner.actor._observed_sprint_speed_at is not None:
                if self.follow_budget_exit:
                    stop = self.owner.world.blocks, None
                elif self.owner.goal_spec.follow_wake is None and self.owner.unassisted_route:
                    stop = self.owner.world.blocks, self.checked_strip
            try:
                checks = self.release_checks(self.check_sprint_coast, recheck=stop is not None)
                intent = FrameIntent(steering=Steering(move_vector=self.neutral), hooks=checks,
                                     ground=GroundConstraints(sprint_stop=stop))
                await submit_ground_input(self.owner, intent, cleanup=True)
            except _StraightWalkUnsafe:
                self.neutral = None
                await self.release_without_prediction()
        elif self.owner.travel.ladder_deck is not None and self.owner.reports.observed_ground is not True:
            if (
                self.neutral is not None
                and not self.sneak_changed
                and self.owner.surfaces.ladder_has_footing(self.owner.actor.input_position)
            ):
                try:
                    await self.send(FrameIntent(
                        steering=Steering(move_vector=self.neutral), ground=GroundConstraints(predict_grounded=True),
                        hooks=self.release_checks(
                            partial(self.owner.surfaces.check_cruise_step, corridor=self.owner.travel.ladder_deck[1])),
                    ))
                except _StraightWalkUnsafe:
                    self.neutral = None
                    await self.send()
            else:
                await self.send(FrameIntent(steering=Steering(sneak_changed=self.sneak_changed and frame == 0)))
        elif self.neutral is not None and not self.sneak_changed:

            await self.send_coast()
        elif self.owner.leases.passage_hold and not self.sneak_changed and self.owner.surfaces.horizontal_speed() >= _REST_SPEED:
            await self.release_without_prediction()
        elif self.contact_cruise is not None and not self.sneak_changed:
            await self.send(FrameIntent(override=MotionOverride(hold_position=True)))
        else:
            await self.send(FrameIntent(steering=Steering(move_vector=self.neutral,
                                                            sneak_changed=self.sneak_changed and frame == 0)))

    async def run(self, *, budgeted, guard) -> bool:
        finished = False
        try:
            frame = 0
            while frame < 2 or (self.owner.budget.remaining > 0 and self.coasting()):
                if not can_release_input(self.owner):
                    break
                if self.owner.expired() and not self.sneak_changed:
                    if (frame == 0 and not budgeted and guard is None
                            and self.owner.motion.unconfirmed_ground_release_tick is None):
                        # Business expired. The same owner gets one separately
                        # bounded, neutral-only cleanup submission. Unknown
                        # momentum must be proved by a later ground report.
                        async with asyncio.timeout(TICK_PERIOD_NS / 1e9):
                            if self.owner.surfaces.horizontal_speed() >= _REST_SPEED:
                                await self.release_without_prediction()
                            else:
                                await self.send(FrameIntent(override=MotionOverride(hold_position=self.contact_cruise is not None)))
                        finished = self.owner.motion.unconfirmed_ground_release_tick is None
                        return finished
                    return False
                if budgeted and self.owner.budget.remaining <= 0:
                    return False
                if guard is not None and not guard():
                    return False

                await self.send_frame(frame)
                frame += 1
                if (
                    frame == 1
                    or self.active_sprint is not None
                    or self.owner.leases.passage_hold
                    or (self.owner.budget.remaining > 0 and self.coasting())
                ):
                    await asyncio.sleep(0.05)
            if (
                self.active_sprint is not None
                and self.owner.actor._observed_sprint_speed_at is not None
                and can_release_input(self.owner)
                and not self.owner.expired()
            ):
                # The verified sprint modifier can arrive after the forward release.
                await asyncio.sleep(0.05)
            while (
                self.owner.leases.passage_hold
                and not self.sneak_changed
                and self.owner.budget.remaining > 0
                and can_release_input(self.owner)
                and not self.owner.expired()
                and self.owner.motion.unconfirmed_ground_release_tick is None
                and self.owner.surfaces.horizontal_speed() >= _REST_SPEED
            ):
                await asyncio.sleep(TICK_PERIOD_NS / 1e9)
                if (
                    can_release_input(self.owner)
                    and not self.owner.expired()
                    and self.owner.surfaces.horizontal_speed() >= _REST_SPEED
                ):
                    await self.release_without_prediction()
            finished = (frame>=2 or self.sneak_changed and frame>=1) and not self.coasting()
            self.owner.controls.finish_coast()
            return finished
        finally:
            if (
                not finished
                and not self.sneak_changed
                and self.owner.motion.unconfirmed_ground_release_tick is None
                and self.owner.reports.pose_generation == self.generation
                and can_release_input(self.owner)
            ):
                if self.owner.controls.unsettled_walkoff is not None and self.owner.controls.unsettled_walkoff[1:] == (
                    self.generation,
                    self.owner.reports.teleport_pending,
                ):
                    # The transport could have accepted the direction before local velocity was committed.
                    self.owner.actor.require_release_since(self.owner.controls.unsettled_walkoff[0])
                elif self.checked_ground and self.owner.surfaces.horizontal_speed() >= (
                    _ICE_REST_SPEED if self.owner.controls.geometry.ice else _REST_SPEED
                ):
                    # An interrupted release leaves idle input in charge before coasting was settled.
                    self.owner.actor.defer_ground_release(self.release_tick)
            self.owner.controls.finish_coast(ice=True)
