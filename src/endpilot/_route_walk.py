"""One execution cycle. Return RECHECK for a new observation, None to advance, or a terminal receipt."""
from __future__ import annotations
from dataclasses import replace
from ._movement_intent import FrameIntent, GroundConstraints, Steering
from ._route_arrival import rejoin_corrected_walk
from ._route_direct import preview_window, sidestep_passage
from ._route_input import (
    brake_sprint,
    check_door_step,
    release_and_recheck,
    release_sprint,
    send_ground_frame,
)
from ._route_passages import wait_passage_frame
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import math
from functools import partial
from typing import TYPE_CHECKING


from ._route_motion import (
    _DOOR_PANEL_INSET,
    _SPRINT_FORWARD_THRESHOLD,
    _PassagePlayerBlocked,
    _PassageRunoutBlocked,
    _StraightWalkUnsafe,
    _walking_footprint,
)
from .navigation import NavigationResult, _CellGoal


from ._movement_types import (
    _fresh_walk_correction
)

from ._route_state import ReleaseGeometry
from ._route_state import RECHECK, RouteStep, SurfaceHeight, GroundSweep
if TYPE_CHECKING:
    from ._route_action import NavigationRun
    from .navigation import Point, Cell


async def prepare_walk(run: NavigationRun, step: RouteStep):
    if run.budget.remaining <= 0:
        if (run.cursor.action is None and not run.cursor.passage_pause
                and (run.cursor.plan is None or run.cursor.plan.status == "found")
                and len(run.cursor.route) == 1 and step.current == run.cursor.route[0]
                and run.controls.release_input and run.travel.use_ground_velocity and run.surfaces.at_center(step.current, step.x, step.z)
                and (run.reports.observed_ground is True or step.descent_walk) and run.reports.teleport_pending is None
                and run.world.blocks.terrain.cruise_stance(step.current) and run.actor._standard_ground_motion(run.world.blocks)):
            if await run.travel.pacing.finish():
                return RECHECK
            # Reuse normal arrival checks after the existing two neutral cleanup frames.
            await run.release_at_arrival(step.current)
            run.budget_arrival = True
            return RECHECK
        return run.outcome("budget")
    step.aim = run.cursor.route[0] if step.extra is None else step.extra
    if step.turning:
        step.aim = run.cursor.route[1]
    step.cell_x, _, step.cell_z = step.aim
    height = None
    if run.cursor.anchor == run.cursor.route[0] and step.carpet_overlap is not None:
        height = SurfaceHeight("carpet",partial(run.surfaces.carpet_height, step.carpet_overlap),step.carpet_overlap)
    elif run.surfaces.carpet_leg(run.cursor.anchor, run.cursor.route[0]):
        height = SurfaceHeight("carpet",partial(run.surfaces.carpet_height, (run.cursor.anchor, run.cursor.route[0])))
    elif run.cursor.anchor[1] == run.cursor.route[0][1]:
        first, second = run.cursor.anchor, run.cursor.route[0]
        if (run.world.blocks.terrain.dry_grass_path_stance(first) is True
                and run.world.blocks.terrain.flat_stance(second, allow_vegetation=True) is True):
            height = SurfaceHeight("path",partial(run.surfaces.path_height, first, second),(first,second))
        elif (run.world.blocks.terrain.dry_grass_path_stance(second) is True
                and run.world.blocks.terrain.flat_stance(first, allow_vegetation=True) is True):
            height = SurfaceHeight("path",partial(run.surfaces.path_height, second, first),(second,first))
    step.walk_input = FrameIntent(ground=GroundConstraints(walk_height=height))
    step.door_exit = run.world.graph.is_door(run.cursor.anchor)
    step.door_entry = run.world.graph.is_door(run.cursor.route[0])
    if step.descent_walk:
        if step.walk_input.ground.walk_height is not None or step.door_entry or step.door_exit:
            return run.abandon("unknown", "edge_unavailable")
        step.walk_input = replace(step.walk_input, ground=replace(step.walk_input.ground, descent_footing=run.motion.predicted_descent))
    step.paced_walk = run.travel.use_ground_velocity and not (step.deck_walk or step.door_entry or step.door_exit)
    if run.launch.gap_walk_origin is not None and (
        not step.paced_walk or step.walk_input.ground.walk_height is not None or run.surfaces.gap_prediction_stamp() != run.launch.gap_walk_origin
    ):
        run.launch.gap_walk_origin = None
    if not step.paced_walk and await run.travel.pacing.finish():
        return RECHECK
    passage_stop = None
    if run.surfaces.recoverable_sprint():
        if step.door_entry or step.door_exit:
            passage_stop = partial(check_door_step, run, source=run.cursor.anchor, destination=run.cursor.route[0],
                                   neutral_sprint=True)
        elif (step.walk_input.ground.walk_height is None and run.clearance.is_passage_runout(_walking_footprint(step.current_y, step.x, step.z))):
            passage_stop = run.surfaces.check_level_coast
    if passage_stop is not None:
        if await run.travel.pacing.finish():
            return RECHECK
        try:
            await release_sprint(run,None, step.walk_input, passage_coast=passage_stop)
        except _PassagePlayerBlocked:
            if not await wait_passage_frame(run,brake=passage_stop, walk_height=step.walk_input.ground.walk_height):
                return run.outcome("budget")
        except _StraightWalkUnsafe:
            return run.abandon("unknown", "edge_unavailable")
        return RECHECK


@dataclass(slots=True)
class WalkCommand:
    directions: tuple[float, float]
    validate: Callable | None = None
    corridor: tuple[Cell, ...] | None = None
    passage_validate: Callable | None = None
    contact_cruise: Callable | None = None
    chained_proposal: Point | None = None
    checked_offcenter_tail: bool = False


async def steer(run: NavigationRun, step: RouteStep):
    # Door motion must use the swept check even without ground velocity.
    dx, dz = step.cell_x + 0.5 - step.x, step.cell_z + 0.5 - step.z
    if step.wide_corner and not step.turning:
        dx += .16 * (step.cell_x - run.cursor.anchor[0])
        dz += .16 * (step.cell_z - run.cursor.anchor[2])
    if step.door_entry and not step.door_exit and step.current == run.cursor.anchor:
        axis, low_side = run.world.blocks._open_door_panel(run.cursor.route[0])
        offset = run.actor.input_position[axis] - (run.cursor.anchor[axis] + .5)
        if (-offset if low_side else offset) > .5 - _DOOR_PANEL_INSET:
            # First steer away from the panel while still outside the doorway.
            dx, dz = (-offset, 0) if axis == 0 else (0, -offset)
    # Friction follows the column under the current feet, even when the
    # destination, previous step or next steering target uses another surface.
    ice = (run.travel.use_ground_velocity and not step.descent_walk and not step.water_walk
           and not step.deck_walk and not step.door_entry and not step.door_exit
           and step.walk_input.ground.walk_height is None and not run.launch.parkour_ground_cells
           and run.world.blocks.terrain.ice_stance(step.current))
    if ice:
        step.walk_input = replace(step.walk_input, ground=replace(step.walk_input.ground, ice_cruise=True))
    brake = None if step.extra is not None else "corridor" if run.travel.rolling else "active"
    # Braking into a pivot and pressing forward again on exit can trigger
    # BDS double-tap sprint. Keep the checked world-space turn at walk speed.
    # On ice, centering before a descent can also require a reverse
    # input and a second forward tap to cancel the slide.
    center_drop = (ice and len(run.cursor.route) > 1 and run.cursor.anchor == run.cursor.route[0]
                   and run.cursor.route[1][1] < run.cursor.anchor[1])
    pivot = not ice and (step.turning or run.travel.corner_corridor is not None)
    sideways = ((center_drop or pivot)
                and run.unassisted_route and not run.has_passage_permissions and step.sprint_strip is None
                and not (step.deck_walk or step.water_walk or step.descent_walk
                         or step.walk_input.ground.walk_height or run.launch.parkour_ground_cells))
    directions = run.surfaces.ground_directions(dx, dz, ice=ice, sideways=sideways, brake=brake)
    if directions is None:
        return run.abandon("unreachable", "edge_unavailable")
    command = WalkCommand(directions)
    if step.door_exit and run.cursor.anchor != run.cursor.route[0]:
        command.directions = tuple(max(-.65, min(.65, v)) for v in command.directions)
    run.travel.rolling |= step.extra is not None
    if run.launch.parkour_ground_cells:
        if run.budget.remaining < 3:
            return run.outcome("budget")
        command.validate = run.surfaces.check_parkour_ground_step
        step.walk_input = replace(step.walk_input, ground=replace(step.walk_input.ground, predict_grounded=True))
    elif step.deck_walk:
        command.corridor = run.travel.ladder_deck[1]
        command.validate = partial(run.surfaces.check_cruise_step, corridor=command.corridor)
        step.walk_input = replace(step.walk_input, ground=replace(step.walk_input.ground, predict_grounded=True))
    elif step.water_walk:
        command.corridor = (run.cursor.anchor, run.cursor.route[0], step.aim)
        step.walk_input = replace(step.walk_input, ground=replace(step.walk_input.ground, predict_grounded=True))
    elif step.door_entry or step.door_exit:
        door_step = command.passage_validate = GroundSweep("passage",partial(check_door_step, run, source=run.cursor.anchor, destination=run.cursor.route[0]))

        command.validate = door_step
    elif step.wide_corner or step.turning or run.travel.corner_corridor is not None:
        command.corridor = step.corner if step.wide_corner or step.turning else run.travel.corner_corridor
        if step.extra is not None:
            command.corridor += (step.extra,)
    elif run.travel.rolling:
        command.corridor = (run.cursor.anchor, run.cursor.route[0], step.aim)
        if run.cursor.anchor == run.cursor.route[0] and run.travel.recenter_corridor is not None:
            command.corridor += run.travel.recenter_corridor
        if (step.idle_contact is not None and step.walk_input.ground.walk_height is None
                and not run.surfaces.cruise_has_footing(run.cursor.anchor[1])):
            command.contact_cruise = GroundSweep("contact_cruise",partial(run.surfaces.check_contact_cruise, corridor=command.corridor))
    elif step.walk_input.ground.walk_height is not None:
        command.validate = partial(run.surfaces.check_surface_coast, step.walk_input.ground.walk_height)
    if command.corridor is not None and not step.deck_walk and command.contact_cruise is None:
        if (not all(map(run.surfaces.cruise_stance(run.cursor.anchor[1], step.y), command.corridor))
                and run.surfaces.mixed_cruise(command.corridor)):
            run.launch.gap_walk_origin = None
            height = SurfaceHeight("mixed",partial(run.surfaces.mixed_surface_height,command.corridor),command.corridor)
            step.walk_input = replace(step.walk_input, ground=replace(step.walk_input.ground, walk_height=height))
            step_check = partial(run.surfaces.check_surface_coast, height)
        else:
            step_check = partial(run.surfaces.check_cruise_step, corridor=command.corridor)
        if step.turning and run.travel.corner_corridor is not None:
            def validate(origin, proposal):
                step_check(origin, proposal)
                command.chained_proposal = proposal
            command.validate = validate
        else:
            command.validate = step_check
    if step.sprint_strip is not None and command.directions[1] >= _SPRINT_FORWARD_THRESHOLD:
        run.launch.gap_walk_origin = None
        step.paced_walk = False
        if await run.travel.pacing.finish():
            return RECHECK
        if run.travel.sprint_start is None:
            run.check_sprint_budget()
            run.travel.sprint_start = run.actor._tick, run.reports.pose_generation
            run.actor.steer_sprint(True)

        def submit_sprint(tick):
            # Queueing the packet may have consumed the release reserve
            # or superseded the speed evidence used to project this frame.
            if not run.actor._sprint_key or not run.surfaces.sprint_motion():
                raise _StraightWalkUnsafe
            run.check_sprint_budget()

        run.travel.sprint_corridor = step.sprint_strip
        command.corridor = step.sprint_strip
        command.validate = partial(run.surfaces.check_cruise_step, corridor=command.corridor, sprinting=True)
        hooks = replace(step.walk_input.hooks, track_controls=True, on_transport_send=submit_sprint)
        step.walk_input = replace(step.walk_input, hooks=hooks)
    elif run.travel.sprint_start is not None:
        result = await brake_sprint(run)
        if result is not None:
            return result
        return RECHECK
    # A server-side sprint burst can outlive local sprint state.
    # Give it one geometry-checked release, never a boosted drive.
    if (run.travel.sprint_start is None and command.corridor is not None and not step.door_entry and not step.door_exit
            and run.surfaces.recoverable_sprint(command.corridor)):
        if await run.travel.pacing.finish():
            return RECHECK
        release_tick = run.actor._tick
        previous_walk = release_tick - 1 if run.travel.water_runout is None else None
        try:
            await release_sprint(run,command.corridor, step.walk_input, last_walk_tick=previous_walk)
        except _StraightWalkUnsafe:
            # A correction and walk-speed reply can cover the same neutral
            # turn frame. They permit a new plan, never the old steering.
            if (sideways and pivot and previous_walk is not None
                    and run.actor._tick == release_tick + 1
                    and run.reports.ground_correction_tick == run.actor._movement_speed_tick == release_tick
                    and run.actor._standard_ground_motion(run.world.blocks)
                    and replan_corrected_walk(run)):
                return RECHECK
            return run.abandon("unknown", "edge_unavailable")
        return RECHECK
    # The checked neutral sprint release above preserves dry contact.
    if run.launch.gap_walk_origin is not None:
        if not run.actor._standard_ground_motion(run.world.blocks):
            run.launch.gap_walk_origin = None
        elif run.launch.gap_entry_tail is not None and (not run.launch.gap_tail_started
                or run.launch.gap_entry_tail[0] in _walking_footprint(step.current_y,step.x,step.z)):
            tail, entry, axis, entry_plan, _, captured_local, entry_reads = run.launch.gap_entry_tail
            next_straight = tuple(a+b for a,b in zip(entry,axis,strict=True))
            if not (step.paced_walk and run.cursor.anchor == entry and run.cursor.route[0] in (entry, next_straight) and not step.turning):
                return run.abandon("unknown", "edge_unavailable")
            exact_corridor = tail, entry, next_straight
            entry_proposal = None

            def check_entry_tail(origin, proposal):
                nonlocal entry_proposal
                if (run.actor.input_position is not origin or run.cursor.plan is not entry_plan
                        or not run.actor._standard_ground_motion(run.world.blocks)
                        or run.surfaces.gap_prediction_stamp() != run.launch.gap_walk_origin
                        or (not run.launch.gap_tail_started and origin is not captured_local)
                        or not entry_reads.current):
                    raise _StraightWalkUnsafe
                if sum((proposal[i]-origin[i])*axis[i] for i in (0,2)) < -1e-12:
                    raise _StraightWalkUnsafe
                run.surfaces.check_cruise_step(origin, proposal, corridor=exact_corridor)
                entry_proposal = origin, proposal

            def commit_entry_tail(_tick):
                if entry_proposal is None or run.actor._stop_requested or not run.dimension_is_current():
                    raise _StraightWalkUnsafe
                check_entry_tail(*entry_proposal)

            command.validate = check_entry_tail
            step.walk_input = replace(step.walk_input, hooks=replace(step.walk_input.hooks, on_transport_send=commit_entry_tail))
            command.checked_offcenter_tail = True
        elif command.validate is None:
            command.validate = partial(run.surfaces.check_cruise_step, corridor=(run.cursor.anchor, run.cursor.route[0]))
    return await submit_walk(run, step, command)


def replan_corrected_walk(run: NavigationRun) -> bool:
    """Discard the old corridor and brake from a fresh corrected ground pose."""
    if not (run.world.rules.max_digs == run.world.rules.max_placements == 0
            and not run.has_passage_permissions and run.cursor.movement_only
            and run.reports.teleport_pending is None
            and run.actor._positions.sequence != run.reports.external_motion_position_sequence
            and run.reports.observed_ground is True and run.actor._ordinary_prediction_pose() is not None
            and _fresh_walk_correction(
                run.actor.position_observation, run.actor.input_position,
                run.route_observation_sequence, run.recovered_walk_cells,
                run.actor._foot_cell(run.actor.input_position), remaining=run.budget.remaining,
                expired=run.expired(), stopped=run.actor._stop_requested)):
        return False
    run.recovered_walk_cells.add(run.actor._foot_cell(run.actor.input_position))
    run.travel.dry_paced_step = None
    run.travel.rolling = False
    run.controls.select_release_geometry(ReleaseGeometry(height=run.controls.geometry.height,
        sweep=GroundSweep("planning", run.surfaces.check_dry_planning_coast), direct=True))
    run.invalidate("position_changed")
    return True


async def submit_walk(run: NavigationRun, step: RouteStep, command: WalkCommand):
    active = run.cursor.route
    step.send_slot_ns = None
    if step.paced_walk:
        step.send_slot_ns = run.travel.pacing.slot()
        step.walk_pose = run.reports.last_correction_tick, run.reports.pose_generation
    frame_tick = run.actor._tick
    track_walk = step.paced_walk and step.walk_input.ground.walk_height is None and not (step.descent_walk or step.water_walk)
    walk_pos = run.actor.input_position
    walk_contact = (run.actor._unreported_ground_pose(run.world.blocks)
                    if track_walk and isinstance(run.cursor.goal, _CellGoal) and run.unassisted_route
                    and not run.launch.parkour_ground_cells and command.contact_cruise is None else None)
    release_sweep = (command.passage_validate or command.contact_cruise or
        (GroundSweep("cruise", partial(run.surfaces.check_cruise_coast, corridor=command.corridor))
         if command.corridor is not None and step.walk_input.ground.walk_height is None and not step.deck_walk else None))
    geometry = ReleaseGeometry(step.walk_input.ground.walk_height, release_sweep,
                               ice=step.walk_input.ground.ice_cruise,
                               walkoff=bool(run.launch.parkour_ground_cells and max(map(abs, command.directions)) > .01))
    try:
        if not run.launch.parkour_ground_cells:
            step.send_slot_ns = await send_ground_frame(run,
                command.directions, step.walk_input, command.validate, step.send_slot_ns,
                passage_validate=command.passage_validate, track_walk=track_walk, contact_cruise=command.contact_cruise,
                release_geometry=geometry,
            )
            if command.checked_offcenter_tail:
                run.launch.gap_tail_started = True
        else:
            async with run.control_window(run.parkour_control_deadline):
                step.send_slot_ns = await send_ground_frame(run,command.directions, step.walk_input, command.validate, step.send_slot_ns, release_geometry=geometry)
            run.controls.unsettled_walkoff = None
    except _PassagePlayerBlocked as obstruction:
        if isinstance(obstruction, _PassageRunoutBlocked):
            bypassed = await sidestep_passage(run,obstruction)
            if isinstance(bypassed, NavigationResult):
                return bypassed
            if bypassed:
                return RECHECK
        if not await wait_passage_frame(run,brake=command.validate or run.surfaces.check_level_coast, walk_height=step.walk_input.ground.walk_height):
            return run.outcome("budget")
        return RECHECK
    except _StraightWalkUnsafe:
        if step.deck_walk or step.descent_walk or step.water_walk:
            return run.abandon("unknown", "edge_unavailable")
        if run.surfaces.recoverable_sprint() and (command.passage_validate is not None or (
                step.walk_input.ground.walk_height is None and run.clearance.is_passage_runout(_walking_footprint(step.current_y, step.x, step.z)))):
            return RECHECK
        if track_walk and run.actor._tick == frame_tick and rejoin_corrected_walk(run):
            return RECHECK
        if step.wide_corner:
            run.travel.skipped_corner = (run.cursor.anchor, run.cursor.route[0])
            return RECHECK
        if not step.turning:
            if track_walk and run.actor._tick == frame_tick and replan_corrected_walk(run):
                return RECHECK
            return run.abandon("unknown", "edge_unavailable")
        # Keep braking toward the pivot until the projected turn fits.
        step.turning = False
        pivot = run.cursor.route[0]
        command.corridor = run.travel.corner_corridor or (run.cursor.anchor, pivot)
        command.directions = run.surfaces.ground_directions(pivot[0] + .5 - step.x, pivot[2] + .5 - step.z)
        try:
            command.validate = partial(run.surfaces.check_cruise_step, corridor=command.corridor)
            step.send_slot_ns = await send_ground_frame(run,command.directions, FrameIntent(), command.validate, step.send_slot_ns,
                track_walk=track_walk, release_geometry=ReleaseGeometry(sweep=GroundSweep("cruise",partial(run.surfaces.check_cruise_coast, corridor=command.corridor))))
        except _StraightWalkUnsafe:
            return run.abandon("unknown", "edge_unavailable")
    walk_end = run.actor.input_position
    if walk_contact is not None and walk_contact == run.actor._unreported_ground_pose(run.world.blocks):
        if walk_pos != walk_end:
            run.travel.dry_paced_step = run.cursor.plan, walk_contact, walk_pos, walk_end
        elif run.travel.dry_paced_step is not None and run.travel.dry_paced_step[-1] is walk_pos:
            run.travel.dry_paced_step = (*run.travel.dry_paced_step[:-1], walk_end)
    else:
        run.travel.dry_paced_step = None
    if command.chained_proposal is not None and run.actor.input_position is not command.chained_proposal:
        # A synchronized pose superseded the proposed turn during its send.
        step.turning = False
        command.corridor = run.travel.corner_corridor
    run.travel.last_cruise_corridor = command.corridor
    if step.turning:
        run.travel.corner_corridor = step.corner
        if run.cursor.route is not active or not run.cursor.consume(active, active[0]):
            return run.abandon("unknown", "position_changed")
    step.moving_frame = max(map(abs, command.directions)) > 0.01


async def turn(run: NavigationRun, step: RouteStep):
    previous_yaw = run.actor._rotation[1]
    _, yaw = await run.actor.look_at((step.cell_x + 0.5, step.y, step.cell_z + 0.5))
    if run.controls.release_input and abs(math.remainder(yaw - previous_yaw, 360)) >= 45:
        # BDS can carry the previous leg's velocity through a sharp turn.
        return await release_and_recheck(run)
    try:
        await run.send_input(replace(step.walk_input, steering=Steering(forward=True)), ground_release=ReleaseGeometry(step.walk_input.ground.walk_height))
    except _StraightWalkUnsafe:
        return run.abandon("unknown", "edge_unavailable")
    step.moving_frame = True


async def pace(run: NavigationRun, step: RouteStep):
    run.cursor.aimed_cell = None
    if step.paced_walk:
        run.travel.pacing.book_next(step.send_slot_ns)
        # Finish a known stop before checking the goal and releasing input.
        position = run.actor.input_position
        ending_walk = (run.budget.remaining <= 0 or position is None or not run.cursor.route
                       or run.surfaces.reached_cell(run.cursor.route[0], position[0], position[2]))
        if ending_walk:
            await run.travel.pacing.finish()
        else:
            if run.travel.pacing.has_slack(run.planner.slice_ns):
                preview_window(run)
            await run.travel.pacing.await_next()
            if (step.walk_pose != (run.reports.last_correction_tick, run.reports.pose_generation)
                    or run.reports.teleport_pending is not None):
                await run.travel.pacing.finish()
    else:
        await asyncio.sleep(0.05)
