"""Coordinate click and pressure passage lifetimes through restoration and stop."""

from __future__ import annotations
from .navigation_terrain_facts import footprint_cells
from ._movement_intent import FrameIntent, GroundConstraints, MotionOverride, Steering, SubmissionChecks
from ._route_input import (
    check_passage_brake,
    release_sprint,
    submit_ground_input,
    send_ground_frame,
)

import asyncio
from contextlib import ExitStack, asynccontextmanager
from functools import partial

from ._route_state import SurfaceHeight, GroundSweep

from ._movement_wire import InputReceipt
from ._route_state import ReleaseGeometry
from ._route_motion import (
    _PassagePlayerBlocked,
    _StraightWalkUnsafe,
    _walking_footprint,
)
from .client_clock import TICK_PERIOD_NS
from .navigation import NavigationEvent
from .passages import _OpenedPassage, _passage_hit, _PassageClickUnavailable, _PassageObservation, _read_passage
from .simulation import _GROUND_FRICTION, _PLAYER_HALF_WIDTH, _REST_SPEED


def passage_event(owner, action, phase):
    if owner.callbacks.emit_event is not None:
        owner.callbacks.emit_event(
            NavigationEvent(
                "passage",
                owner.goal_spec.goal,
                plan=owner.cursor.plan,
                passage=action,
                passage_phase=phase,
            )
        )

def passage_target_points(owner):
    return owner.planner.resolve_search_goal(owner.cursor.goal).moving_points()

def passage_timeout_outcome(owner):
    if owner.leases.passage_arrival is not None and owner.dimension_is_current():
        cell, matches, eye, revision, targets = owner.leases.passage_arrival
        if (
            eye == owner.actor.input_position
            and revision == owner.world.blocks._navigation_revision
            and targets == passage_target_points(owner)
        ):
            return owner.outcome("budget", cell, matches)
    return owner.outcome("budget")

def finish_passage_restorations(owner):
    for lease in tuple(owner.leases.opened_passages.values()):
        watch = lease.observation
        if not lease.restoring or not watch.receipt.done():
            continue
        receipt = watch.receipt.result()
        changed = not lease.unchanged()
        watch.disarm()
        watch.release()
        owner.leases.opened_passages.pop(lease.action.position)
        if receipt is not None and lease.opened.matches_toggle(receipt[0]):
            after, revision = receipt
            if watch.revision == revision and after == lease.original:
                passage_event(owner,lease.action, "restored")
                continue
            if watch.revision == revision:
                owner.leases.unrestored_passage = "passage_closed_orientation_changed"
                passage_event(owner,lease.action, "restore_unknown")
                continue
        if changed and watch.opening_still_known():
            passage_event(owner,lease.action, "external_change")
            continue
        owner.leases.unrestored_passage = "passage_external_change" if changed else "passage_restore_unconfirmed"
        passage_event(owner,lease.action, "external_change" if changed else "restore_unknown")

async def wait_passages(owner, leases):
    with ExitStack() as cleanup:
        wake = owner.actor.route_signals.watch_packets(owner.actor.packets, cleanup)
        wake.clear()
        if owner.interrupted() is None and not any(lease.observation.receipt.done() for lease in leases):
            await wake.wait()

@asynccontextmanager
async def watch_passages(owner):
    try:
        yield
    except asyncio.CancelledError:
        if not owner.timeout.expired() and owner.leases.opened_passages and owner.world.rules.pressure_passages:
            try:
                async with asyncio.timeout(0.6):
                    for lease in tuple(owner.leases.opened_passages.values()):
                        if not any(door == lease.action.position for _, door in owner.world.rules.pressure_passages):
                            continue
                        if not lease.restoring and owner.budget.remaining >= 2:
                            await execute_passage(owner,lease.action, lease)
                        if lease.restoring and not lease.observation.receipt.done():
                            await asyncio.wait((lease.observation.receipt,))
            except (TimeoutError, OSError, asyncio.CancelledError):
                pass
        raise
    finally:
        if owner.leases.blocked_passage_motion is not None and owner.dimension_is_current():
            owner.actor.require_release_since(owner.leases.blocked_passage_motion)
        finish_passage_restorations(owner)
        for lease in owner.leases.opened_passages.values():
            phase = "restore_unknown" if lease.unchanged() else "external_change"
            passage_event(owner,lease.action, phase)
        for watch in owner.leases.pressure_passages.values():
            if watch.pending_click is None:
                passage_event(owner,watch.action, "external_change" if watch.external else "restore_unknown")
        owner.leases.passage_cleanup.close()

async def wait_passage_frame(owner, *, brake=None, walk_height=None):
    may_brake = owner.leases.blocked_passage_motion is None
    if not may_brake:
        grounding = owner.reports.server_grounding
        may_brake = (
            grounding is not None
            and grounding[0] >= owner.leases.blocked_passage_motion
            and grounding[1]
            and grounding[2] is owner.actor.position is owner.actor.input_position
            and grounding[3] is owner.motion.velocity
        )
        if may_brake and owner.leases.blocked_passage_brake is not None:
            brake, walk_height = owner.leases.blocked_passage_brake
    if (
        owner.budget.remaining > 0
        and may_brake
        and brake is not None
        and owner.surfaces.horizontal_speed() >= _REST_SPEED
    ):
        tick = owner.actor._tick
        checked = None
        receipt = InputReceipt()

        def prove(origin, proposal):
            nonlocal checked
            if (
                owner.actor.input_position is not origin
                or not owner.dimension_is_current()
                or owner.actor._positions.sequence == owner.reports.external_motion_position_sequence
                or owner.reports.observed_ground is False
                or not owner.actor._standard_ground_motion(owner.world.blocks)
            ):
                raise _StraightWalkUnsafe
            check_passage_brake(owner,origin, proposal, brake, proposal_tick=tick)
            checked = origin, proposal

        def mark_submission(submitted):
            prove(*checked)

        try:
            await submit_ground_input(owner, FrameIntent(
                steering=Steering(move_vector=(0., 0.)), ground=GroundConstraints(walk_height=walk_height),
                hooks=SubmissionChecks(validate_step=prove, on_transport_send=mark_submission),
            ), cleanup=True, contact_sweep=brake, receipt=receipt)
        except (Exception, asyncio.CancelledError) as error:
            submitted_tick = receipt.tick
            if submitted_tick is not None:
                owner.leases.blocked_passage_motion = submitted_tick
                owner.leases.blocked_passage_brake = (brake, walk_height)
                owner.transfer_release()
            if not isinstance(error, _StraightWalkUnsafe):
                raise
            if submitted_tick is not None:
                await asyncio.sleep(TICK_PERIOD_NS / 1e9)
                return True
        else:
            owner.leases.blocked_passage_motion = owner.leases.blocked_passage_brake = None
            owner.passage_release(
                owner.surfaces.horizontal_speed() >= _REST_SPEED,
                ReleaseGeometry(
                    height=walk_height if walk_height is None or isinstance(walk_height,SurfaceHeight)
                    else SurfaceHeight("passage",walk_height),
                    sweep=brake if isinstance(brake,GroundSweep) else GroundSweep("passage",brake),
                ),
            )
            await asyncio.sleep(TICK_PERIOD_NS / 1e9)
            return True
    if owner.surfaces.horizontal_speed() >= _REST_SPEED and owner.leases.blocked_passage_motion is None:
        owner.leases.blocked_passage_motion = owner.actor._tick
        owner.leases.blocked_passage_brake = (brake, walk_height) if brake is not None else None
    owner.transfer_release()
    if owner.budget.remaining <= 0:
        return False
    await owner.release_frame(FrameIntent(override=MotionOverride(hold_position=True)))
    await asyncio.sleep(TICK_PERIOD_NS / 1e9)
    return True

def passage_motion_released(owner):
    if owner.leases.blocked_passage_motion is None:
        return True
    if not owner.actor.ground_released_since(owner.leases.blocked_passage_motion):
        return False
    owner.leases.blocked_passage_motion = owner.leases.blocked_passage_brake = None
    return True

def relinquish_passage(owner, lease):
    position = lease.action.position
    owner.leases.opened_passages.pop(position)
    lease.observation.release()
    owner.leases.shared_passages[position] = lease.original, lease.opened
    if not lease.progress.passed:
        owner.leases.deferred_shared_passages.add(position)
    pending = pending_pressure_watch(owner,lease)
    if pending is None:
        passage_event(owner,lease.action, "external_change")
    else:
        pending.pending_click = None
        pending.external = True

def shared_passage_closed(owner, position):
    state = _read_passage(owner.world.blocks, position)
    return (
        state is not None
        and not state.opened
        and any(prior.same_passage(state) for prior in owner.leases.shared_passages[position])
    )

async def wait_shared_passages(owner):
    revision, sequence = owner.world.blocks._navigation_revision, owner.actor._positions.sequence
    while (
        owner.world.blocks._navigation_revision == revision
        and owner.actor._positions.sequence == sequence
        and any(map(partial(shared_passage_closed,owner), owner.leases.deferred_shared_passages))
    ):
        if (result := owner.interrupted()) is not None:
            return result
        if not await wait_passage_frame(owner):
            return owner.outcome("budget")
    return None

def passage_crossings(owner):
    position = owner.actor.input_position
    for lease in owner.leases.opened_passages.values():
        entered = owner.actor._foot_cell(position) == lease.action.position
        axis = lease.opened.travel_axis
        lower = lease.action.position[axis]
        if lease.action.stance[axis] < lower:
            passed = position[axis] - _PLAYER_HALF_WIDTH >= lower + 1
        else:
            passed = position[axis] + _PLAYER_HALF_WIDTH <= lower
        if lease.progress.observe(entered=entered, cleared=passed):
            passage_event(owner,lease.action, "passed")

def pending_pressure_watch(owner, lease):
    return next((watch for watch in owner.leases.pressure_passages.values() if watch.pending_click is lease), None)


def relinquish_pressure_passage(owner, key, watch):
    watch.close()
    del owner.leases.pressure_passages[key]
    passage_event(owner,watch.action, "external_change")

def pressure_progress(owner):
    eye = owner.actor.input_position
    if eye is None:
        return
    for (plate, door), watch in tuple(owner.leases.pressure_passages.items()):
        if watch.pending_click is not None:
            continue
        watch.observe_actors()
        if watch.external:
            if (
                not watch.unsafe
                and watch.progress.entered
                and not any(owner.clearance.pressure_footprint(cell, eye) for cell in (plate, door))
            ):
                relinquish_pressure_passage(owner,(plate, door), watch)
            continue
        if watch.opened and not watch.open_notice:
            watch.open_notice = True
            if not watch.original.opened and watch.action.stance == plate:
                passage_event(owner,watch.action, "opened")
        if watch.opened:
            entered = owner.actor._foot_cell(eye) == door
            axis = watch.opened.travel_axis
            forward = 1 if watch.action.stance[axis] < door[axis] else -1
            edge = door[axis] + (1 if forward > 0 else 0)
            if watch.progress.observe(entered=entered, cleared=forward * (eye[axis] - edge) >= _PLAYER_HALF_WIDTH):
                passage_event(owner,watch.action, "passed")
        if watch.reset() and not any(owner.clearance.pressure_footprint(cell, eye) for cell in (plate, door)):
            watch.close()
            del owner.leases.pressure_passages[plate, door]
            if watch.reports_reset:
                passage_event(owner,watch.action, "restored")

async def cross_pressure_passage(owner, watch):
    plate, door = watch.plate.position, watch.action.position
    exit_cell = tuple(2 * end - start for start, end in zip(plate, door, strict=True))
    corridor = (plate, door, exit_cell)
    if owner.cursor.plan is None:
        return "unknown"
    keeps_window = exit_cell in owner.cursor.plan.nodes
    if not keeps_window:
        # The required doorway runout may be a known cell just outside a partial plan.
        dx, _, dz = (b - a for a, b in zip(door, exit_cell, strict=True))
        if (
            owner.world.window_origins is None
            or exit_cell in owner.world.window_origins
            or owner.cursor.plan.status != "partial"
            or owner.cursor.plan.endpoint != door
            or not owner.world.graph._window_clips_edge(door, exit_cell, dx, dz)
            or not owner.partial_advances(owner.cursor.current_goal, exit_cell)
            or owner.world.graph._with_origin(exit_cell).edge(door, exit_cell) is not True
        ):
            return "unknown"
    if (
        owner.world.graph.pressure_runout(exit_cell) is not True
        or owner.world.graph.edge(door, exit_cell, bounded=keeps_window) is not True
    ):
        return "unknown"
    level = plate[1]
    contact_pose = owner.actor._unreported_ground_pose(owner.world.blocks)
    tx, tz = exit_cell[0] + 0.5, exit_cell[2] + 0.5
    axis = 0 if plate[0] != door[0] else 2
    forward = 1 if plate[axis] < exit_cell[axis] else -1
    edge = door[axis] + (1 if forward > 0 else 0)

    def check_cells(footprint, *, neutral_sprint=False):
        ground = (
            owner.surfaces.neutral_sprint_motion()
            if neutral_sprint
            else owner.actor._standard_ground_motion(owner.world.blocks)
        )
        if (
            owner.reports.pose_generation != watch.generation
            or owner.reports.observed_ground is False
            or owner.reports.teleport_pending is not None
            or not ground
            or not set(footprint).issubset(corridor)
        ):
            raise _StraightWalkUnsafe
        for cell in footprint:
            if cell == exit_cell:
                if owner.world.graph.pressure_runout(cell) is not True:
                    raise _StraightWalkUnsafe
            elif (
                owner.world.graph.walk_stance(cell) is not True
                or owner.world.blocks._door_walk_support(cell) is not True
                or cell == door
                and not watch.usable_opening()
            ):
                raise _StraightWalkUnsafe

    def height(x, z, *, neutral_sprint=False):
        footprint = _walking_footprint(level, x, z)
        check_cells(footprint, neutral_sprint=neutral_sprint)
        return level + 1.62 + (1 / 16 if any(map(owner.world.blocks.terrain.walking_carpet, footprint)) else 0)

    def coast(origin, proposal, *, neutral_sprint=False):
        x, y, z = origin
        dx, dz = ((proposal[i] - origin[i]) / (1 - _GROUND_FRICTION) for i in (0, 2))
        end = x + dx, proposal[1], z + dz
        footprint = tuple(footprint_cells(x, level, z, dx, dz))
        check_cells(footprint, neutral_sprint=neutral_sprint)
        if (
            abs(y - height(x, z, neutral_sprint=neutral_sprint)) > 0.001
            or abs(proposal[1] - height(proposal[0], proposal[2], neutral_sprint=neutral_sprint)) > 0.001
        ):
            raise _StraightWalkUnsafe
        if door in footprint:
            owner.clearance.check_door_panel(door, origin, end)
        owner.clearance.check_passage_actors((plate, door), origin, end)

    height_profile=SurfaceHeight("passage",height)
    coast_profile=GroundSweep("passage",coast)
    while owner.interrupted() is None:
        pressure_progress(owner)
        if watch.unsafe:
            return "unknown"
        cleared_door = forward * (owner.actor.input_position[axis] - edge) >= _PLAYER_HALF_WIDTH
        if not passage_motion_released(owner) or not (cleared_door or watch.usable_opening()):
            if not await wait_passage_frame(owner):
                return "budget"
            continue
        x, y, z = owner.actor.input_position
        recovering = owner.budget.remaining > 0 and owner.surfaces.recoverable_sprint()
        try:
            if recovering:
                await release_sprint(owner,
                    None,
                    FrameIntent(ground=GroundConstraints(walk_height=SurfaceHeight("passage",partial(height,neutral_sprint=True)))),
                    passage_coast=GroundSweep("passage",partial(coast,neutral_sprint=True)),
                )
                continue
            if abs(y - height(x, z)) > 0.001:
                return "unknown"
            if (
                owner.surfaces.at_center(exit_cell, x, z)
                and owner.surfaces.horizontal_speed() < _REST_SPEED
                and owner.actor._foot_cell(owner.actor.input_position) == exit_cell
            ):
                if not keeps_window:
                    if not owner.partial_advances(owner.cursor.current_goal, exit_cell):
                        return "unknown"
                    owner.world.advance_window(exit_cell)
                feet = (x, y - 1.62, z)
                if (
                    contact_pose is not None
                    and contact_pose == owner.actor._unreported_ground_pose(owner.world.blocks)
                    and not watch.external
                    and owner.world.blocks.terrain.level_walk_clearance(feet, feet) is True
                ):
                    owner.controls.bind_contact(owner.actor._idle_motion.unreported_reference(
                        owner.world.blocks,contact_pose,owner.actor.input_position))
                if watch.external and owner.leases.pressure_passages.get((plate, door)) is watch:
                    relinquish_pressure_passage(owner,(plate, door), watch)
                return "confirmed"
            if owner.budget.remaining <= 0:
                return "budget"
            directions = owner.surfaces.ground_directions(tx - x, tz - z)
            if directions is None:
                return "unknown"
            await send_ground_frame(owner,
                directions, FrameIntent(ground=GroundConstraints(walk_height=height_profile)), coast_profile, None, passage_validate=coast_profile,
                release_geometry=ReleaseGeometry(height_profile, coast_profile)
            )
        except _PassagePlayerBlocked:
            if not await wait_passage_frame(owner,brake=coast_profile, walk_height=height_profile):
                return "budget"
            continue
        except _StraightWalkUnsafe:
            if owner.budget.remaining > 0 and owner.surfaces.recoverable_sprint() and not recovering:
                continue
            return "unknown"
        await asyncio.sleep(0.05)
    return "unknown"

async def execute_pressure_passage(owner, action):
    key = action.stance, action.position
    watch = owner.leases.pressure_passages.get(key)
    if watch is None:
        return "unknown"
    while owner.interrupted() is None and owner.clearance.passage_stance(
        action.stance, owner.actor.input_position
    ):
        pressure_progress(owner)
        if watch.usable_opening() and owner.world.graph.edge(action.stance, action.position) is True:
            await asyncio.sleep(0)
            return await cross_pressure_passage(owner,watch)
        if watch.unsafe or owner.reports.pose_generation != watch.generation:
            break
        if watch.external:
            if not await wait_passage_frame(owner):
                return "budget"
            continue
        if owner.budget.remaining <= 0:
            return "budget"
        await send_ground_frame(owner,(0.0, 0.0), FrameIntent(), None, None)
        await asyncio.sleep(0.05)
    return "unknown"

async def settle_pressure_passages(owner):
    while owner.interrupted() is None:
        pressure_progress(owner)
        active = tuple(watch for watch in owner.leases.pressure_passages.values() if watch.pending_click is None)
        if not active:
            return
        if any(watch.unsafe for watch in active):
            owner.leases.unrestored_passage = "passage_external_change"
            return
        for watch in active:
            if watch.external:
                relinquish_pressure_passage(owner,(watch.plate.position, watch.action.position), watch)
        if any(watch.external for watch in active):
            continue
        if any(
            owner.clearance.pressure_footprint(watch.plate.position, owner.actor.input_position) for watch in active
        ):
            owner.leases.unrestored_passage = "passage_restore_unconfirmed"
            return
        await asyncio.sleep(0.05)

def pressure_plates_idle(owner, door):
    for plate, paired_door in owner.world.rules.pressure_passages:
        if paired_door == door:
            state = owner.world.blocks._wood_pressure_plate(plate)
            watch = owner.leases.pressure_passages.get((plate, door))
            if (
                state is None
                or state.properties["redstone_signal"]
                or owner.clearance.pressure_actor_present(plate, door)
                or owner.clearance.pressure_footprint(plate, owner.actor.input_position)
                or watch is not None
                and watch.pending_click is not None
                and owner.clearance.pressure_contact_at_update(watch)
            ):
                return False
    return True

async def execute_passage(owner, action, lease=None):
    await asyncio.sleep(0)
    position = action.position
    restoring = lease is not None
    state = lease.opened if restoring else _read_passage(owner.world.blocks, position)
    interactions = owner.interactions
    if state is None or interactions is None:
        return "unknown"
    if interactions.passage_permission() is False:
        return "rejected"
    if not restoring and (
        state.opened or state.parts != action.runtime_ids or position in owner.leases.opened_passages
    ):
        return "unknown"
    if restoring and not lease.unchanged():
        return "changed"
    if owner.budget.remaining < 2:
        return "budget"
    if owner.interrupted() is not None:
        return "unknown"
    obstruction = owner.clearance.passage_actor(
        (position, *(plate for plate, door in owner.world.rules.pressure_passages if door == position))
    )
    if obstruction == "player" or (
        restoring and obstruction is None and owner.clearance.passage_competitor(position)
    ):
        return "player_blocked"
    if obstruction is not None or not pressure_plates_idle(owner,position):
        return "unknown"
    if not restoring and position in owner.leases.shared_passages:
        return (
            "player_blocked"
            if any(prior.same_passage(state) for prior in owner.leases.shared_passages[position])
            else "unknown"
        )
    if not owner.world.graph.passage_click_allowed(position):
        return "unknown"
    eye = owner.actor.input_position
    cell = owner.actor._foot_cell(eye)
    if (
        not owner.clearance.passage_stance(cell, eye)
        or not owner.clearance.passage_clear(position, eye)
        or (not restoring and cell != action.stance)
    ):
        return "unknown"
    hit = _passage_hit(owner.world.blocks, position, state, eye)
    if hit is None:
        return "unknown"
    origin_task = asyncio.current_task()
    cancellations = origin_task.cancelling()
    if restoring:
        watch = lease.observation
    else:
        try:
            paired_plates = tuple(plate for plate, door in owner.world.rules.pressure_passages if position == door)
            watch = _PassageObservation(
                owner.world.blocks,
                position,
                len(state.parts),
                interactions.passage_permission,
                pressure_plates=paired_plates,
            )
        except _PassageClickUnavailable:
            return "busy"
        owner.leases.passage_cleanup.callback(watch.release)
    revision = watch.revision
    watch.arm(state)
    click_committed = False
    competed = owner.clearance.passage_competitor(position)
    b = owner.actor.packets.protocol.binding
    competitor_packets = (
        b.AddPlayerPacket.ID,
        b.MovePlayerPacket.ID,
        b.MoveActorAbsolutePacket.ID,
        b.MoveActorDeltaPacket.ID,
        b.packet_id("UpdatePlayerGameTypePacket"),
    )

    def observe_competition(raw):
        nonlocal competed
        if not competed and raw.packet_id in competitor_packets:
            competed = owner.clearance.passage_competitor(position)

    def authorize():
        # Recheck new clicks at transport handoff. Restoring an owned passage
        # has its own lease and competition checks below.
        if not restoring and owner.callbacks.guard is not None and not owner.callbacks.guard.check():
            return False
        if (
            origin_task.cancelling() > cancellations
            or owner.interrupted() is not None
            or owner.budget.remaining < 2
            or not owner.dimension_is_current()
            or not owner.world.graph.passage_click_allowed(position)
            or watch.revision != revision
            or watch.current() != state
            or owner.actor.input_position != eye
            or not owner.clearance.passage_stance(cell, eye)
            or not owner.clearance.passage_clear(position, eye)
            or owner.clearance.passage_actor((position,)) is not None
            or (restoring and competed)
            or not pressure_plates_idle(owner,position)
            or _passage_hit(owner.world.blocks, position, state, eye) != hit
        ):
            return False
        if not restoring and not owner.world.graph.passage_edge_current(
            action, eye, owner.actor._navigation_ascent_start(owner.actor._navigation_ascent_boost(owner.world.blocks))
        ):
            return False
        if restoring and (pending := pending_pressure_watch(owner,lease)) is not None:
            owner.leases.pressure_passages.pop((pending.plate.position, position))
            pending.close()
        watch.submitted = True
        owner.budget.charge_passage()
        return True

    async def send_and_observe():
        nonlocal click_committed
        result = await interactions.click_passage(hit, authorize, watch)
        if result != "sent":
            return result
        click_committed = True
        receipt = watch.receipt
        while not receipt.done():
            if owner.interrupted() is not None:
                break
            if not owner.clearance.passage_stance(cell, owner.actor.input_position):
                return "unknown"
            if owner.budget.remaining > 0:
                # Stock BDS processes the click with a subsequent player input.
                await owner.release_frame(FrameIntent(steering=Steering(move_vector=(0.0, 0.0))))
            if restoring:
                break
            # Keep checking footing even after the input budget is exhausted.
            await asyncio.wait((receipt,), timeout=TICK_PERIOD_NS / 1e9)
        return result

    unsubscribe = owner.actor.packets.subscribe_raw(observe_competition)
    status = "unknown"
    try:
        task = await owner.actor.route_signals.run_edit(send_and_observe())
        if not task.cancelled():
            status = task.result()
    except OSError:
        observed = watch.current()
        if not watch.submitted and (restoring or not state.same_passage(observed) or not observed.opened):
            raise
    finally:
        unsubscribe()
        if restoring:
            if click_committed and not competed:
                lease.restoring = True
                status = "sent"
            else:
                if not watch.submitted:
                    watch.disarm()
                if competed or not lease.unchanged() and watch.opening_still_known():
                    status = "player_blocked"
        else:
            receipt = watch.receipt.result() if watch.receipt.done() else None
            current = watch.current()
            if receipt is not None and state.matches_toggle(receipt[0]) and click_committed and not competed:
                after, observed_revision = receipt
                watch.disarm()
                owner.leases.opened_passages[position] = _OpenedPassage(
                    action, watch, state, after, observed_revision
                )
                status = "confirmed"
                passage_event(owner,action, "opened")
            elif current is not None and current.opened and watch.opening_still_known():
                owner.leases.shared_passages[position] = state, current
                watch.release()
                status = "retry"
                passage_event(owner,action, "external_change")
            elif watch.submitted:
                owner.leases.unrestored_passage = "passage_open_unconfirmed"
                passage_event(owner,action, "open_unknown")
            else:
                watch.release()
    if status == "confirmed" and owner.callbacks.emit_event is not None:
        # Honor cancellation requested by the opened observer before resuming movement.
        await asyncio.sleep(0)
    if status == "unknown" and not watch.submitted and owner.clearance.passage_actor((position,)) == "player":
        return "player_blocked"
    return status

async def restore_passages(owner, *, finishing=False):
    for lease in tuple(owner.leases.opened_passages.values()):
        if not lease.restoring and (lease.progress.passed or finishing):
            pending = pending_pressure_watch(owner,lease)
            if pending is not None and owner.clearance.pressure_contact_at_update(pending):
                continue
            position = lease.action.position
            result = await execute_passage(owner,lease.action, lease)
            if result == "player_blocked" or (result == "changed" and lease.observation.opening_still_known()):
                relinquish_passage(owner,lease)
                continue
            if result != "sent":
                changed = not lease.unchanged()
                owner.leases.opened_passages.pop(position)
                lease.observation.release()
                if changed:
                    owner.leases.unrestored_passage = "passage_external_change"
                    passage_event(owner,lease.action, "external_change")
                else:
                    owner.leases.unrestored_passage = (
                        "passage_restore_permission" if result == "rejected" else "passage_restore_unconfirmed"
                    )
                    passage_event(owner,lease.action, "restore_unknown")
    finish_passage_restorations(owner)

def reconcile(owner):
    """Apply observed changes to both kinds of lease before reading the next leg."""
    if owner.leases.pressure_passages:
        pressure_progress(owner)
    if owner.leases.opened_passages:
        for lease in tuple(owner.leases.opened_passages.values()):
            if lease.restoring or lease.unchanged():
                continue
            if not lease.observation.opening_still_known():
                owner.leases.unrestored_passage = "passage_external_change"
                owner.leases.passage_hold = True
                owner.retain_release()
                return owner.outcome("unknown")
            relinquish_passage(owner,lease)
            owner.invalidate("passage_external_change", preserve_cruise=True)
        passage_crossings(owner)
    return None
