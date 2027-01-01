"""One execution cycle. Return RECHECK for a new observation, None to advance, or a terminal receipt."""
from __future__ import annotations
from ._movement_intent import FrameIntent
from ._route_approach import can_start as can_start_approach, prepare_gap, verified_prefix
from ._route_arrival import corrected_window, cross, rejoin_corrected_walk
from ._route_direct import settle_preview, walk_direct
from ._route_edits import EditAttempt
from ._route_follow import park_outside, resume as resume_follow, wait_for_target_contact
from ._route_input import advance_edge_entry, brake_sprint, can_release_input, release, release_sprint
from ._route_ordinary import OrdinaryCrossing
from ._route_passages import (
    execute_passage,
    execute_pressure_passage,
    finish_passage_restorations,
    passage_motion_released,
    passage_target_points,
    reconcile as reconcile_passages,
    restore_passages,
    settle_pressure_passages,
    shared_passage_closed,
    wait_passage_frame,
    wait_passages,
    wait_shared_passages,
)
from ._route_tread import TreadCrossing
from ._route_water import check_footing as check_water_footing
import asyncio
import math
from collections import deque
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING

from ._route_contracts import _NO_EDIT_RESOURCES

from ._route_motion import (
    _block_column,
    _StraightWalkUnsafe,
)
from .navigation import (
    FootGoal,
    NavigationEvent,
    NavigationEdit,
    NavigationPassage,
    NavigationResult,
    _aim_point,
)
from .passages import (
    _read_passage,
)
from .simulation import (
    _REST_SPEED,
    _OrdinaryEdge,
)


from ._movement_types import (
    _fresh_walk_correction
)

from ._route_state import RECHECK, RouteStep, SurfaceHeight, GroundSweep, ReleaseGeometry
if TYPE_CHECKING:
    from ._route_action import NavigationRun


async def admit(run: NavigationRun, step: RouteStep):
    if run.leases.opened_passages:
        finish_passage_restorations(run)
    step.resuming = run.tracking.parked
    if step.resuming:
        result = await resume_follow(run)
        if result is not None:
            return result
        if run.tracking.parked:
            return RECHECK

    result = run.interrupted()
    if result is not None:
        return result
    run.leases.passage_arrival = None
    if not passage_motion_released(run):
        if not await wait_passage_frame(run):
            return run.outcome("budget")
        return RECHECK
    if (result := reconcile_passages(run)) is not None:
        return result
    step.x, step.y, step.z = run.actor.input_position
    step.current = run.actor._foot_cell(run.actor.input_position)
    step.current_y = step.current[1]
    if run.cursor.route:
        run.leases.deferred_shared_passages.intersection_update((*run.cursor.route, step.current))
    if step.current in run.leases.shared_passages and shared_passage_closed(run,step.current):
        if not await wait_passage_frame(run):
            return run.outcome("budget")
        return RECHECK
    if run.launch.parkour_ground_cells and (step.current not in run.launch.parkour_ground_cells
            or run.surfaces.parkour_pose_stamp() != run.launch.parkour_landing_stamp
            or run.reports.teleport_pending is not None):
        return run.abandon("unknown", "position_changed")
    if (result := check_water_footing(run,step.current_y)) is not None:
        return result
    if run.travel.edge_entry is not None:
        advanced = await advance_edge_entry(run, step.current, (step.x, step.y, step.z))
        if isinstance(advanced, NavigationResult):
            return advanced
        if advanced:
            return RECHECK
    if run.travel.water_runout is not None and step.current not in run.travel.water_runout[2]:
        run.travel.water_runout = None
    carpet_footing = run.surfaces.carpet_has_footing(step.current)
    step.carpet_overlap = (run.actor._carpet_overlap(run.world.graph, step.current, predicted=carpet_footing)
                      if not run.cursor.route or run.cursor.anchor == run.cursor.route[0] else None)
    if run.reports.observed_ground is True:
        run.travel.ladder_deck = None
    step.deck_walk = run.surfaces.ladder_has_footing(run.actor.input_position)
    step.descent_walk = run.actor._descent_has_footing(run.world.blocks, step.current_y)
    step.water_walk = run.travel.water_footing is not None and run.reports.observed_ground is not True
    if (run.cursor.route and isinstance(run.controls.geometry.height,SurfaceHeight) and run.controls.geometry.height.kind == "path"
            and run.reports.observed_ground is None and run.budget.remaining > 0 and run.surfaces.recoverable_sprint()
            and any(tick == run.actor._observed_sprint_speed_at[0] and plan is run.cursor.plan
                    and pose == run.actor._unreported_ground_pose(run.world.blocks) and not neutral
                    and geometry == run.controls.geometry.height.key
                    for tick, plan, pose, neutral, geometry in run.controls.path_frames)):
        if await run.travel.pacing.finish():
            return RECHECK
        try:
            await release_sprint(run,None, FrameIntent(), path_walk=run.controls.geometry.height)
        except _StraightWalkUnsafe:
            return run.abandon("unknown", "edge_unavailable")
        return RECHECK
    mixed_footing = False
    if run.cursor.route and run.travel.last_cruise_corridor is not None and run.controls.geometry.height is not None:
        try:
            mixed_footing = abs(step.y - run.controls.geometry.height(step.x, step.z)) <= .001
        except _StraightWalkUnsafe:
            if run.budget.remaining > 0 and run.surfaces.recoverable_sprint():
                if await run.travel.pacing.finish():
                    return RECHECK
                try:
                    await release_sprint(run,run.travel.last_cruise_corridor, FrameIntent(), mixed_surface=True)
                except _StraightWalkUnsafe:
                    return run.abandon("unknown", "edge_unavailable")
                return RECHECK
    # Position-only updates cannot turn an airborne correction into a stance.
    step.tread_standing = False
    step.offset_tread = run.actor._navigation_offset_tread(run.world.graph, step.current)
    step.traversal_standing = run.actor._navigation_traversal_pose(run.world.graph, step.current)
    wading_start = run.world.graph.wading_start(step.current)
    if wading_start:
        step.standing = run.actor._wading_origin(run.world.graph, step.current)
        step.traversal_standing = False
    elif run.launch.parkour_ground_cells:
        # A compatible old airborne correction remains a server observation.
        # The committed contact and coast permit supported movement from this pose.
        try:
            run.surfaces.check_parkour_ground_step(run.actor.input_position, run.actor.input_position)
        except _StraightWalkUnsafe:
            return run.abandon("unknown", "stance_unavailable")
        step.standing = True
    elif (step.deck_walk or step.descent_walk or step.water_walk or mixed_footing or run.surfaces.path_has_footing(step.current_y)
          or carpet_footing):
        step.standing = True
    elif run.cursor.route and run.surfaces.carpet_leg(run.cursor.anchor, run.cursor.route[0]):
        try:
            floor_y = run.surfaces.carpet_height(step.carpet_overlap or (run.cursor.anchor, run.cursor.route[0]), step.x, step.z)
        except _StraightWalkUnsafe:
            return run.abandon("unknown", "edge_unavailable")
        step.standing = abs(step.y - floor_y) <= .001
    elif run.world.graph.carpet_walking and run.world.blocks.terrain.walking_carpet(step.current) and run.reports.observed_ground is True:
        step.standing = run.actor._at_standing_height(step.current_y + 1 / 16, tolerance=.001)
    elif run.world.graph.tread_kind(step.current) is not None or step.offset_tread or step.traversal_standing:
        with run.world.blocks._track_missing_sections() if run.world.window_origins is not None and not run.budget.submitted and run.cursor.route is None else nullcontext(()) as missing_stance:
            footing = run.surfaces.tread_contact(traversal=step.traversal_standing)
        if footing is None:
            if missing_stance:
                pose = run.reports.pose_generation, run.actor._positions.sequence, run.actor.input_position

                def current_stance():
                    return (run.interrupted() is None and run.actor._ray_pose_current
                            and pose == (run.reports.pose_generation, run.actor._positions.sequence,
                                         run.actor.input_position))

                refreshed = await run.actor._refresh_navigation_stance_terrain(
                    run.world.blocks, missing_stance, run.refreshed_stance_sections, current_stance,
                )
                if (result := run.interrupted()) is not None:
                    return result
                if refreshed:
                    return RECHECK
            return run.abandon("unknown", "stance_unavailable")
        step.standing = footing is not False
        step.tread_standing = step.standing and not step.offset_tread
    else:
        step.standing = (run.actor._idle_motion.contact_at(run.world.blocks, step.current_y) is not None
                    or step.carpet_overlap is not None
                    or run.actor._walking_height(run.world.blocks, step.current, run.world.grass_path_walking))
    # A recognized stock sprint burst can arrive during a lowered turn and
    # temporarily fail the walking-height guard despite matching the support.
    if (not step.standing and run.cursor.route and run.travel.corner_corridor is not None
            and step.current in run.travel.corner_corridor and step.current_y == run.travel.accepted_level
            and run.world.graph.in_bounds(step.current) and run.surfaces.lowered_path_plane(step.current_y, step.y)
            and run.reports.observed_ground is True and run.reports.teleport_pending is None
            and run.budget.remaining > 0 and run.surfaces.recoverable_sprint()
            and run.world.blocks.terrain.dry_grass_path_stance(step.current) is True):
        if await run.travel.pacing.finish():
            return RECHECK
        try:
            await release_sprint(run,run.travel.corner_corridor, FrameIntent())
        except _StraightWalkUnsafe:
            return run.abandon("unknown", "edge_unavailable")
        return RECHECK
    step.in_bounds = run.world.graph.in_bounds(step.current)


async def recover(run: NavigationRun, step: RouteStep):
    if (not step.standing and run.cursor.route and not run.airborne_walk_recovery
            and run.goal_spec.pickup is None and run.goal_spec.follow_wake is None
            and run.controls.release_input and run.budget.submitted > 0 and run.budget.remaining > 0
            and run.cursor.movement_only
            and not (run.leases.opened_passages or run.leases.pressure_passages or run.travel.sprint_start is not None
                     or run.travel.ladder_deck is not None or run.travel.water_footing is not None
                     or run.launch.parkour_ground_cells or run.controls.geometry.height is not None
                     or run.travel.edge_entry is not None or run.motion.jump.floor is not None
                     or run.motion.jump_was_pressed)
            and run.cursor.anchor[1] == run.cursor.route[0][1] == run.travel.accepted_level
            and _block_column(step.x, step.z) in {_block_column(run.cursor.anchor[0], run.cursor.anchor[2]),
                                       _block_column(run.cursor.route[0][0], run.cursor.route[0][2])}
            and run.reports.observed_ground is False and run.reports.teleport_pending is None
            and run.actor._positions.sequence != run.reports.external_motion_position_sequence
            and run.actor._standard_ground_motion(run.world.blocks)
            and _fresh_walk_correction(run.actor.position_observation, run.actor.input_position,
                                       run.route_observation_sequence, (), step.current,
                                       remaining=run.budget.remaining, expired=run.expired(),
                                       stopped=run.actor._stop_requested)):
        correction = run.reports.server_grounding
        pose = run.actor._ordinary_prediction_pose()
        if (pose is not None and correction is not None and not correction[1]
                and correction[2] is run.actor.input_position
                and all(map(math.isfinite, (*correction[2], *correction[3])))
                and correction[3][1] > 0 and .05 < step.y - (run.travel.accepted_level + 1.62) <= 1.25):
            # The current supported plane is no longer a standing pose.
            # Retain the server's correction and only resume on real contact.
            run.airborne_walk_recovery = True
            recovery_generation = run.reports.pose_generation
            columns = {(run.cursor.anchor[0], run.cursor.anchor[2]), (run.cursor.route[0][0], run.cursor.route[0][2])}

            def recovery_current():
                return (not run.expired() and not run.actor._stop_requested and not run.actor._closing
                        and not run.actor._server_disconnected and can_release_input(run)
                        and run.reports.teleport_pending is None
                        and run.reports.pose_generation == recovery_generation
                        and run.actor._ordinary_prediction_pose() == pose
                        and run.actor._positions.sequence != run.reports.external_motion_position_sequence
                        and run.actor._standard_ground_motion(run.world.blocks))

            def recovery_landing(cell):
                if ((cell[0], cell[2]) in columns and abs(cell[1] - run.travel.accepted_level) <= 1
                        and run.world.graph.in_bounds(cell)
                        and run.actor._navigation_start_status(run.world.graph, cell) is None
                        and run.world.blocks.terrain.flat_stance(cell, allow_vegetation=True) is True):
                    return cell
                return None

            async def recovery_hold(intent: FrameIntent):
                await run.release_frame(intent)
                run.settled_controls()

            await run.travel.pacing.finish()
            landed = await run.actor._settle_unexpected_walk_correction(
                run.world.blocks, frames=min(20, run.budget.remaining), current=recovery_current,
                landing=recovery_landing, send_hold=recovery_hold,
            )
            if landed is None:
                if (result := run.interrupted()) is not None:
                    return result
                return run.abandon("unknown", "position_changed")
            run.travel.accepted_level = landed[1]
            run.controls.clear_surface(direct=False)
            run.travel.rolling = False
            run.cursor.aimed_cell = None
            run.controls.bind_contact(None)
            run.invalidate("position_changed")
            return RECHECK
    if step.standing and not step.in_bounds and (candidate := corrected_window(run, step.current)):
        if await run.travel.pacing.finish():
            return RECHECK
        # The correction establishes the new window, not a new right to move.
        # Release inside its verified bounds before ordinary route selection.
        run.remember_window(candidate)
        run.world.advance_window(step.current)
        run.cursor.retire(keep_continuation=True)
        if run.controls.release_input:
            run.controls.select_release_geometry(ReleaseGeometry(
                sweep=GroundSweep("planning", run.surfaces.check_dry_planning_coast), direct=True))
            if not await release(run, budgeted=True, planning=True):
                return run.outcome("budget")
        return RECHECK
    if not step.standing or not step.in_bounds:
        uncertain = run.travel.ladder_deck is not None or (run.goal_spec.follow_wake is not None and not step.in_bounds)
        return run.abandon("unknown" if uncertain else "unreachable", "position_changed")
    if run.reports.teleport_pending is not None or step.resuming:
        run.travel.accepted_level = step.current_y
        run.travel.use_ground_velocity |= step.current_y > run.world.start[1]
    elif step.current_y != run.travel.accepted_level:
        return run.abandon("unreachable", "position_changed")

    if run.travel.pacing.active and not run.surfaces.continues_paced_walk(step.current, step.x, step.z, step.deck_walk, cursor=run.cursor, budget=run.budget):
        if await run.travel.pacing.finish():
            return RECHECK
    run.cursor.current_goal = run.planner.resolve_search_goal(run.cursor.preferred_goal or run.cursor.goal)
    if (run.bound_target is not None and run.cursor.current_goal.goal is run.goal_spec.goal
            and run.cursor.current_goal.point is not None):
        run.tracking.observed_target = True
    if run.world.window_origins is not None and (anchors := run.cursor.current_goal.moving_anchors()) != run.moving_anchors:
        if run.cursor.terrain_prefix:
            run.invalidate("goal_unmatched", preserve_cruise=True)
        run.moving_anchors = anchors
        run.world.restart_window(run.world.graph.origin)
    if step.tread_standing or run.world.graph.wading_start(step.current):
        step.stance, step.edge_pose = True, False
    elif run.cursor.route is None:
        step.stance, step.edge_pose = run.actor._navigation_walk_stance(run.world.graph, step.current)
    else:
        step.stance, step.edge_pose = run.world.graph.walk_stance(step.current), False
    step.status = run.surfaces.stance_failure(step.stance)
    step.settled = run.surfaces.horizontal_speed() < _REST_SPEED if step.edge_pose else run.surfaces.reached_cell(step.current, step.x, step.z)
    if (run.inherited_sprint and run.cursor.route is None and run.budget.remaining > 0
            and run.actor._observed_sprint_speed_at is not None
            and (speed_stance := run.actor._navigation_speed_stance(run.world.blocks)) is not None):
        at_goal = run.world.graph.check_goal(
            run.cursor.current_goal, step.current, eye=(step.x, step.y, step.z), visibility_standing=run.planner.visibility_standing,
            edge_pose=step.edge_pose,
        )[0]
        if at_goal is False or (at_goal is True and not step.settled):
            reset = await run.actor._request_navigation_ground_speed(
                run.world.blocks, speed_stance,current=run.callbacks.speed_start_current,budget=run.budget,
            )
            if reset is not None:
                return run.outcome(reset)
            origin = run.world.graph.origin
            refreshed_graph = run.actor._navigation_graph(run.world.blocks, run.world.start, run.world.rules,
                                                          pickup=run.goal_spec.pickup)
            refreshed_graph.origin = origin
            run.world.install(refreshed_graph)
            run.inherited_sprint = False
            return RECHECK
    if run.budget_arrival and (step.status is not None or not (run.reports.observed_ground is True or step.descent_walk)
                           or not run.world.blocks.terrain.cruise_stance(step.current)
                           or not run.actor._standard_ground_motion(run.world.blocks)):
        return run.outcome("budget")


async def resolve_goal(run: NavigationRun, step: RouteStep):
    pickup = run.goal_spec.pickup
    if pickup is not None:
        anchor = pickup.anchor()
        if anchor is None:
            if run.cursor.route is not None:
                run.invalidate("goal_unmatched")
            await run.release_at_arrival(step.current)
            run.tracking.parked = True
            return RECHECK
        # An item may fall again after the first input. Release against
        # the old graph and re-read the actor before changing capabilities.
        rules, descent = pickup.route_bounds(run.world.rules, anchor)
        if rules != run.world.rules or descent != pickup.descent:
            if run.cursor.plan is not None or run.controls.release_input:
                if await run.travel.pacing.finish():
                    return RECHECK
                run.invalidate("goal_unmatched", preserve_cruise=True)
                if run.controls.release_input and not await release(run, budgeted=True, planning=True):
                    return run.outcome("budget")
                return RECHECK
            pickup.descent = descent
            graph = run.actor._navigation_graph(run.world.blocks, run.world.start, rules, pickup=pickup)
            graph.origin = run.world.graph.origin
            run.world.rules = run.planner.plan_rules = rules
            run.world.install(graph)
            return RECHECK
    status = step.status
    if status is not None:
        if status == "unreachable":
            return run.abandon(status, "stance_unavailable")
        run.invalidate("stance_unavailable")
    elif step.current == run.cursor.aimed_cell and step.settled and run.reports.teleport_pending is None:
        if run.cursor.passage_pause:
            await restore_passages(run)
            # An exit can also be the endpoint of the current search window.
            if run.cursor.plan is None or run.cursor.plan.endpoint != step.current:
                run.cursor.retire()
            else:
                run.cursor.active.passage_pause = False
            if run.actor._server_disconnected and run.leases.unrestored_passage is not None:
                return run.outcome("unknown")
            if (result := run.interrupted()) is not None:
                return result
            return RECHECK
        if isinstance(action := run.cursor.action, NavigationPassage):
            if run.budget.remaining <= 0:
                return run.outcome("budget")
            pair = action.stance, action.position
            if pair in run.world.rules.pressure_passages:
                result = await execute_pressure_passage(run,action)
            else:
                state = _read_passage(run.world.blocks, action.position)
                if state is not None and state.opened and action.position not in run.leases.opened_passages:
                    run.invalidate("edge_unavailable")
                    return RECHECK
                result = await execute_passage(run,action)
            if run.actor._server_disconnected and run.leases.unrestored_passage is not None:
                return run.outcome("unknown")
            if (status := run.interrupted(check_deadline=False)) is not None:
                return status
            if result != "confirmed":
                if result == "retry":
                    run.invalidate("passage_external_change")
                    return RECHECK
                if result == "player_blocked":
                    if not await wait_passage_frame(run):
                        return run.outcome("budget")
                    return RECHECK
                if result == "rejected":
                    return run.outcome("rejected", reason="passage_permission")
                if result == "busy":
                    return run.outcome("unknown", reason="passage_click_pending")
                if result == "budget":
                    return run.outcome("budget")
                return run.outcome("unknown", reason=run.leases.unrestored_passage or "passage_open_unavailable")
            run.cursor.retire()
            return RECHECK
        if isinstance(action, NavigationEdit):
            attempt = EditAttempt(run)
            result = await attempt.run(action)
            if isinstance(result, NavigationResult):
                return result
            if attempt.revoked:
                run.invalidate("edge_unavailable")
                return RECHECK
            if result != "confirmed":
                return run.outcome(result)
            run.edits.confirm(action, run.cursor.handoffs, run.cursor.plan)
            if run.callbacks.emit_event is not None:
                run.callbacks.emit_event(NavigationEvent("transition_completed", run.goal_spec.goal, plan=run.cursor.plan))
            run.cursor.retire()
            return RECHECK
        if run.cursor.approach is not None and run.cursor.plan is not None and step.current == run.cursor.plan.endpoint:
            if run.leases.opened_passages:
                await restore_passages(run,finishing=True)
                if run.leases.unrestored_passage is not None:
                    return run.outcome("unknown")
            if (result := await park_outside(run,run.cursor.approach, step.current, approached=True)) is not None:
                return result
            return RECHECK
        if run.cursor.partial:
            if run.cursor.terrain_prefix or run.partial_advances(run.cursor.current_goal, step.current):
                if await settle_preview(run, step.current):
                    return RECHECK
                if run.cursor.handoffs:
                    if (not run.detour_current(run.cursor.active.candidate.detour)
                            or not run.handoff_open(run.cursor.handoffs[0])):
                        run.invalidate("edge_unavailable")
                        return RECHECK
                    run.edits.resume_handoffs = run.cursor.handoffs[1:]
                    run.advance_detour()
                if run.world.graph.allow_water:
                    approach = verified_prefix(run,step.current, run.actor.position,
                                                      carried=run.travel.water_window_approach)
                    origin = (run.travel.flat_walk_origin if run.travel.water_window_approach is None
                              else run.travel.water_window_approach[0])
                    run.travel.water_window_approach = (origin, approach) if approach else None
                run.world.advance_window(step.current)
                run.cursor.retire(keep_continuation=True)
            else:
                run.invalidate("goal_unmatched")
        else:
            matches, faces = run.world.graph.check_goal(run.cursor.current_goal, step.current, eye=(step.x, step.y, step.z),
                                              visibility_standing=run.planner.visibility_standing,
                                              edge_pose=step.edge_pose)
            if matches is True:
                if (run.leases.unrestored_passage is None
                        and any(watch.pending_click is None for watch in run.leases.pressure_passages.values())):
                    run.leases.passage_arrival = (step.current, faces, run.actor.input_position,
                                       run.world.blocks._navigation_revision, passage_target_points(run))
                    await settle_pressure_passages(run)
                    if (result := run.interrupted()) is not None:
                        return result
                    if run.leases.unrestored_passage is None:
                        return RECHECK
                if run.leases.opened_passages:
                    await restore_passages(run,finishing=True)
                    if run.actor._server_disconnected and run.leases.unrestored_passage is not None:
                        return run.outcome("unknown", step.current, faces)
                    if (result := run.interrupted()) is not None:
                        return result
                    if not run.clearance.passage_stance(step.current, run.actor.input_position):
                        return run.abandon("unknown", "stance_unavailable")
                    restoring = tuple(lease for lease in run.leases.opened_passages.values() if lease.restoring)
                    if restoring:
                        run.leases.passage_arrival = (step.current, faces, run.actor.input_position,
                                           run.world.blocks._navigation_revision, passage_target_points(run))
                        await wait_passages(run,restoring)
                        return RECHECK
                if run.leases.unrestored_passage is not None:
                    return run.outcome("rejected" if run.leases.unrestored_passage == "passage_restore_permission" else "unknown",
                                   step.current, faces)
                if run.goal_spec.follow_wake is not None and run.goal_spec.pickup is None:
                    if run.world.window_origins is not None:
                        run.world.restart_window(step.current)
                    run.tracking.parked = True
                    return RECHECK
                point = _aim_point(faces)
                if point is not None:
                    await run.actor.look_at(point)
                return run.outcome("reached", step.current, faces)
            if run.cursor.route is None:
                run.invalidate("goal_unmatched")
    elif run.cursor.route is None and run.cursor.plan is not None:
        # The pose changed after the tentative arrival and input release.
        run.invalidate("position_changed")


async def revalidate(run: NavigationRun, step: RouteStep):
    if (run.goal_spec.follow_wake is not None and run.cursor.route is not None
            and run.reports.ground_correction_tick == run.actor._tick - 1
            and run.actor.input_position is run.actor.position and run.reports.teleport_pending is None
            and run.surfaces.at_center(step.current, step.x, step.z) and run.surfaces.horizontal_speed() < _REST_SPEED
            and run.cursor.current_goal.check(step.current, eye=(step.x, step.y, step.z))[0] is True):
        # The latest sent frame was corrected to an in-range stance on this leg.
        await run.release_at_arrival(step.current)
        return RECHECK

    if run.budget_arrival:
        return run.outcome("budget")

    if run.cursor.route is not None:
        next_cell = run.cursor.route[0]
        # Corrections can place the player outside the current leg.
        off_axis = (abs(step.x - (run.cursor.anchor[0] + 0.5)) if run.cursor.anchor[0] == next_cell[0]
                    else abs(step.z - (run.cursor.anchor[2] + 0.5)))
        if (run.reports.teleport_pending is not None or step.current not in (run.cursor.anchor, next_cell)
                or (run.travel.corner_corridor is None and run.cursor.anchor != next_cell and off_axis > 0.12)):
            if rejoin_corrected_walk(run):
                return RECHECK
            run.invalidate("position_changed")
        elif (edge := run.edges.walks(run.cursor.anchor, next_cell, live_departure=step.current == run.cursor.anchor)) is not True:
            stopped = run.walk_recovery.invalidate_walk_leg(run.cursor.anchor, next_cell, edge, live_departure=step.current == run.cursor.anchor)
            if stopped is not None:
                return stopped
        elif run.flat_watch.blocked_suffix(run.cursor.anchor, run.cursor.route, run.edges.walks):
            run.invalidate("edge_unavailable", preserve_cruise=True)
        elif run.cursor.partial:
            if run.cursor.approach is not None and run.cursor.current_goal.point != run.cursor.approach.goal.point:
                run.invalidate("goal_unmatched", preserve_cruise=True)
            elif run.cursor.approach is None and not run.cursor.terrain_prefix and not run.partial_advances(run.cursor.current_goal, run.cursor.route[-1]):
                run.invalidate("goal_unmatched")
        elif (run.cursor.action is None and not run.cursor.passage_pause
              and run.world.graph.check_goal(run.cursor.current_goal, run.cursor.route[-1])[0] is not True):
            sweep = run.controls.geometry.sweep
            if (run.bound_target is not None and run.goal_spec.follow_wake is None
                    and run.controls.release_input and run.unassisted_route and not run.has_passage_permissions
                    and run.controls.geometry.height is None and not run.controls.geometry.ice
                    and isinstance(sweep, GroundSweep) and sweep.kind == "cruise"):
                if await run.travel.pacing.finish():
                    return RECHECK
                # Only neutral cleanup may use the departing route's sweep.
                # Re-enter admission from the new settled pose before adopting.
                released = await release(run,budgeted=True,planning=True,settle_cruise=True)
                if (result := run.interrupted()) is not None:
                    return result
                if not released or run.surfaces.horizontal_speed() >= _REST_SPEED:
                    return run.abandon("unknown", "edge_unavailable")
                run.travel.rolling = False
                run.invalidate("goal_unmatched")
                return RECHECK
            run.invalidate("goal_unmatched")


async def select_plan(run: NavigationRun, step: RouteStep):
    if run.cursor.route is not None:
        return
    if await run.travel.pacing.finish():
        return RECHECK
    if run.travel.sprint_start is not None:
        result = await brake_sprint(run)
        if result is not None:
            return result
        return RECHECK
    # An invalidation observer can synchronously request a stop.
    if run.callbacks.emit_event is not None and run.actor._stop_requested:
        return run.interrupted()
    if (run.tracking.observed_target and run.goal_spec.follow_wake is None
            and run.cursor.current_goal.goal is run.goal_spec.goal and run.cursor.current_goal.point is None
            and await wait_for_target_contact(run)):
        return RECHECK
    contact_entry = run.actor._navigation_contact_entry(run.world.graph, step.current, run.cursor.current_goal, step.edge_pose)
    actual_footing = contact_entry or step.tread_standing or run.world.graph.wading_start(step.current)
    start_eye = ((step.x, step.y, step.z) if actual_footing or run.surfaces.reached_cell(step.current, step.x, step.z)
                 or run.goal_spec.follow_wake is not None and run.surfaces.horizontal_speed() < _REST_SPEED else None)
    entry_edge = (partial(run.actor._navigation_entry_edge, run.world.graph, (step.x, step.y, step.z), step.current,
                          offset_tread=step.offset_tread)
                  if contact_entry else None)
    bounds = run.planner.search_rules()
    resources = run.planner.edit_resources(bounds, None) if run.planner.edit_resources is not None else _NO_EDIT_RESOURCES
    candidate = await run.select_candidate(
        step.current, run.cursor.current_goal, start_eye, bounds, resources,
        entry_edge=entry_edge, offset_tread=step.edge_pose and step.offset_tread,
        start_confirmed=step.stance is True,
    )
    if candidate is None:
        return RECHECK
    plan = candidate.plan
    has_route = plan.status in ("found", "partial")
    # A delayed close can change collision while the player approaches again.
    blocked_passages = tuple(lease for position, lease in run.leases.opened_passages.items()
                             if lease.restoring and position in plan.nodes)
    if blocked_passages:
        pending = tuple(lease for lease in blocked_passages if not lease.observation.receipt.done())
        while pending:
            if (result := run.interrupted()) is not None:
                return result
            await wait_passages(run,pending)
            pending = tuple(lease for lease in pending if not lease.observation.receipt.done())
        return RECHECK
    if run.expired() or (has_route and not run.budget.admits(plan, start_eye=start_eye)):
        run.cursor.report_considered(plan, adopted=False)
        return run.outcome("budget")
    if run.actor._navigation_ascent_boost(run.world.blocks) != (candidate.graph or run.world.graph).ascent_jump_boost:
        run.cursor.report_considered(plan, adopted=False)
        run.invalidate("edge_unavailable")
        return RECHECK
    if not run.cursor.select_goal(plan) and plan.status != "budget":
        run.cursor.report_considered(plan, adopted=False)
        return RECHECK
    if not has_route:
        run.cursor.report_considered(plan, adopted=False)
        if (plan.status != "budget" and run.budget.remaining > 0 and run.budget.expanded < run.world.rules.max_expansions
                and resources.permitted() != resources):
            # Attribute failure to a permission only when an otherwise viable
            # route requires an edit the server explicitly disallows.
            searched = await run.search_live(step.current, run.cursor.current_goal, start_eye, bounds, resources,
                                         entry_edge=entry_edge, offset_tread=step.edge_pose and step.offset_tread,
                                         ignore_permissions=True)
            if searched is None:
                return RECHECK
            possible = searched.plan
            if run.expired():
                return run.outcome("budget")
            if possible.status == "found":
                for edit in possible.edits:
                    reason = resources.rejection(edit)
                    if reason is not None:
                        return run.outcome("rejected", reason=reason)
        if candidate.needs_observation:
            if run.budget.remaining <= 0 or run.budget.expanded >= run.world.rules.max_expansions:
                return run.outcome("budget")
            if run.controls.release_input or run.surfaces.horizontal_speed() >= _REST_SPEED:
                await run.release_at_arrival(step.current)
                if run.budget.remaining <= 0:
                    return run.outcome("budget")
            if await run.observe_candidate(
                    candidate, step.current, run.cursor.current_goal,
                    start_eye, actual_footing=actual_footing, edge_pose=step.edge_pose):
                return RECHECK
        if plan.status == "unreachable" and any(map(partial(shared_passage_closed,run), run.leases.deferred_shared_passages)):
            if (result := await wait_shared_passages(run)) is not None:
                return result
            return RECHECK
        if run.leases.opened_passages:
            await restore_passages(run,finishing=True)
            if run.actor._server_disconnected and run.leases.unrestored_passage is not None:
                return run.outcome("unknown")
            if (result := run.interrupted(check_deadline=False)) is not None:
                return result
        if run.callbacks.emit_event is not None and plan.status == "unknown":
            # Give a stop scheduled by the plan observer a turn before returning.
            await asyncio.sleep(0)
            if (result := run.interrupted()) is not None:
                return result
        if (candidate.follow is not None and plan is candidate.follow.plan
                and plan.status in ("unknown", "unreachable", "range_limited")):
            if (result := await park_outside(run,candidate.follow, step.current)) is not None:
                return result
            return RECHECK
        if candidate.refused_launches:
            if any(run.walk_recovery.probe(run.world.graph, record.edge) is not record
                   for record in candidate.refused_launches):
                return RECHECK
            return run.outcome("unknown", reason="edge_unavailable")
        return run.outcome(plan.status, reason=candidate.failure_reason)


    # An earlier action's unresolved sprint boost can select a sprint-calibrated
    # walking model. A route that forbids sprinting always uses the walk model,
    # and no frame in it can resolve the boost, so waiting would deadlock.
    if (run.inherited_sprint and run.world.rules.allow_sprinting
            and run.actor._observed_sprint_speed_at is not None
            and (len(plan.nodes) > 1 or start_eye is None or plan.status == "partial")):
        run.cursor.report_considered(plan, adopted=False)
        return run.abandon("unknown", "edge_unavailable")
    run.inherited_sprint &= run.actor._observed_sprint_speed_at is not None
    run.adopt(candidate)
    return await start_plan(run, step, start_eye, entry_edge)


async def start_plan(run: NavigationRun, step: RouteStep, start_eye, entry_edge):
    # Add launch geometry to the search dependencies before yielding to
    # observers. Never install a world read collector across an await.
    reads = run.cursor.active.candidate.activation_reads
    with run.world.blocks._track_navigation_terrain(reads):
        if (run.travel.rolling and run.reports.ground_correction_tick == run.actor._tick - 1
                and run.actor.input_position is run.actor.position and run.reports.teleport_pending is None
                and run.reports.observed_ground is True and run.surfaces.horizontal_speed() < _REST_SPEED):
            # A fresh stationary correction supersedes the prior coast; centre the new start normally.
            run.travel.rolling = False
        run.route_observation_sequence = run.actor._positions.sequence
        run.travel.walk_origin = (run.actor.position if run.reports.observed_ground is True
                       and start_eye == run.actor.position else None)
        run.travel.flat_walk_origin = (
            (run.actor._tick, run.reports.pose_generation, run.actor.position)
            if (run.world.graph.allow_ladder or run.world.graph.allow_water or run.world.graph.allow_lower_slab_lane)
            and start_eye == run.actor.position
            and run.reports.observed_ground is not False and run.motion.pending_landing is None
            and run.motion.fall_velocity is None and can_start_approach(run,step.current) else None
        )
        prefix = tuple(run.cursor.route)
        prepare_gap(run,prefix, step.current, step.x, step.z, start_eye=start_eye)
        run.flat_watch.update(prefix)
    decision = await run.before_first_input()
    if isinstance(decision, NavigationResult):
        return decision
    if decision is not None:
        run.invalidate(decision)
        return RECHECK
    # An ascent starts from rest, including after a flat approach to the ledge.
    run.travel.use_ground_velocity |= any(cell[1] > step.current_y for cell in prefix)
    # A dry upper cell may be usable while the heel still overhangs
    # its edge. Keep the adopted head until a same-cell entry settles.
    if (entry_edge is None and run.unassisted_route and run.cursor.route[0] == step.current
            and (center := run.surfaces.dry_edge_center(step.current)) is not None):
        run.travel.use_ground_velocity = True
        run.travel.edge_entry = deque((center,))
        return RECHECK
    if entry_edge is not None and (step.offset_tread or len(run.cursor.route) == 1
                          or not (run.world.graph.uses_tread(step.current, run.cursor.route[1])
                                  or run.edges.traverses(step.current, run.cursor.route[1]))):
        active = run.cursor.route
        if not run.cursor.consume(active, active[0]):
            return run.abandon("unknown", "position_changed")
        run.travel.use_ground_velocity = True
        if run.cursor.route and step.offset_tread:
            if entry_edge(run.cursor.route[0]) is not True:
                run.invalidate("edge_unavailable")
                return RECHECK
            prefix = (active[0],)
            movement = TreadCrossing(run).run(step.current, prefix, offset_entry=True, traversal=step.traversal_standing)
            return await cross(run, "tread", movement, prefix=prefix)
        if run.cursor.route:
            if (not step.edge_pose and not run.launch.parkour_ground_cells and not run.surfaces.cruise_has_footing(step.current_y)
                    and run.surfaces.reached_cell(step.current, step.x, step.z) and run.surfaces.cruise_target(run.cursor.anchor, run.cursor.route) is not None):
                return RECHECK
            motion = run.actor._navigation_entry_motion(run.world.graph, run.actor.input_position, step.current, run.cursor.route[0])
            if isinstance(motion, _OrdinaryEdge) and motion.kind == "walk":
                run.travel.edge_entry = deque(motion.path)
                feet = (step.x, step.y - 1.62, step.z)
                if run.world.blocks.terrain.overhangs_water(feet):
                    run.travel.shore_entry = run.actor._navigation_shore_pose(run.world.blocks, step.current[1])
            elif isinstance(motion, _OrdinaryEdge):
                rise = (run.cursor.route[0][1] - step.current[1] == 1
                        and run.actor._idle_motion.contact_at(run.world.blocks, step.current[1]) is not None)
                return await cross(run, "ordinary", OrdinaryCrossing(run).run(
                    motion, active[0], launch="contact_rise" if rise else "ordinary"))
            else:
                run.invalidate("edge_unavailable")
        else:
            run.controls.select_release_geometry(ReleaseGeometry(sweep=GroundSweep("entry",run.surfaces.check_entry_coast)))
            await run.release_at_arrival(step.current)
        return RECHECK

    if (run.travel.use_ground_velocity and not run.travel.direct_walk_failed
            and not run.cursor.terrain_prefix and run.cursor.action is None and not run.cursor.passage_pause
            and not run.cursor.handoffs and run.travel.sprint_start is None
            and run.goal_spec.follow_wake is None and run.goal_spec.pickup is None and not run.cursor.current_goal.moving_anchors()):
        upcoming = prefix[1:]
        extra = (run.surfaces.cruise_target(run.cursor.anchor, upcoming)
                 if run.world.rules.allow_sprinting and not run.launch.parkour_ground_cells else None)
        sprint_strip = run.surfaces.sprint_runout(
            run.cursor.anchor, upcoming, extra, deck_walk=step.deck_walk, descent_walk=step.descent_walk,
            idle_contact=run.actor._idle_motion.contact_at(run.world.blocks, step.current_y),
        )
        if sprint_strip is None and run.world.direct_corridor(prefix):
            direct = False
            if run.cursor.plan.status == "found":
                direct = await walk_direct(run,prefix[-1])
            elif (run.world.window_origins is not None and isinstance(run.cursor.current_goal.goal, FootGoal)
                  and run.cursor.current_goal.goal.position[1] == step.current_y and run.surfaces.direct_grounded(step.current_y)):
                direct = await walk_direct(run,run.cursor.current_goal.goal.position, across_windows=True)
            if isinstance(direct, NavigationResult):
                return direct
            if direct:
                return RECHECK

    if run.ascent_grounding is not None:
        grounding, run.ascent_grounding = run.ascent_grounding, None
        if (run.cursor.action is None and not run.cursor.passage_pause
                and len(run.cursor.route) > 1
                and run.reports.server_grounding is grounding and run.actor.input_position is grounding[2]
                and run.reports.observed_ground is True and run.surfaces.at_center(step.current, step.x, step.z)
                and run.world.direct_corridor((step.current, run.cursor.route[1]))):
            active = run.cursor.route
            continued = await walk_direct(run,active[1], ascent_landing=step.current)
            if isinstance(continued, NavigationResult):
                return continued
            if continued:
                if run.cursor.route is active and not run.cursor.consume(active, active[0]):
                    return run.abandon("unknown", "position_changed")
                return RECHECK
