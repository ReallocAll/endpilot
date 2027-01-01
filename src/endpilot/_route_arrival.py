"""Validate transition arrival and retain or retire the exact remaining suffix."""

from __future__ import annotations

import asyncio
from collections import deque
from itertools import pairwise

from ._navigation_goals import _is_gap_jump
from ._movement_types import _fresh_walk_correction

from ._route_recovery import window_capabilities
from ._route_execution import _RouteActivationStamp
from ._route_state import GroundSweep, ReleaseGeometry, RECHECK
from ._route_motion import _OrdinaryAscentLanding, _StraightWalkUnsafe, dry_turn, moving_step
from ._route_input import can_release_input, release as release_route_input

from .navigation import (
    BlockFaceGoal, EntityNearGoal, NearGoal, NavigationEvent, NavigationResult,
    _matches_by_cell, _constrained_click,
)
from .simulation import _REST_SPEED, _runout


def _landing_aligned(owner, landing, settling, window):
    x, _, z = owner.actor.input_position
    if not settling:
        return owner.surfaces.reached_cell(landing, x, z)
    return owner.surfaces.at_center(landing, x, z) or (window and _coast_on_landing(owner, landing))


def _coast_on_landing(owner, landing):
    """Keep the full footprint supported here even if the next input is vetoed."""
    origin = owner.actor.input_position
    x, y, z = origin
    vx, _, vz = owner.motion.velocity
    try:
        owner.surfaces.check_cruise_step(origin, (x + vx, y, z + vz), (landing,))
    except _StraightWalkUnsafe:
        return False
    return True


def _dry_arrival_pose(owner, landing, *, settling, window=False):
    if (
        owner.actor._stop_requested
        or owner.expired()
        or owner.actor.input_position is None
        or owner.actor._foot_cell(owner.actor.input_position) != landing
        or not _landing_aligned(owner, landing, settling, window)
        or owner.reports.teleport_pending is not None
        or owner.motion.pending_landing is not None
        or owner.motion.unconfirmed_ground_release_tick is not None
        or owner.motion.jump.floor is not None
        or owner.motion.jump_was_pressed
        or owner.actor._positions.sequence == owner.reports.external_motion_position_sequence
        or not owner.actor._standard_ground_motion(owner.world.blocks)
        or not owner.actor._ray_pose_current
        or (not settling and (owner.surfaces.horizontal_speed() >= _REST_SPEED or owner.controls.release_input))
        or abs(owner.motion.velocity[1]) >= _REST_SPEED
        or abs(owner.actor.input_position[1] - landing[1] - 1.62) > 0.001
    ):
        return False
    x, eye_y, z = owner.actor.input_position
    feet = x, eye_y - 1.62, z
    return owner.world.blocks.terrain.level_walk_clearance(feet, feet) is True

def ordinary_transition_arrival_proven(owner, landing, *, settling=False):
    """Use the same settled dry contact for suffix and window arrivals."""
    if not _dry_arrival_pose(owner, landing, settling=settling):
        return False
    if owner.motion.fall_velocity is None and owner.reports.observed_ground is True:
        return True
    # An idle-fall contact can outlive the last airborne correction.
    if owner.actor._idle_motion.contact_at(owner.world.blocks, landing[1]) is not None:
        return True
    return (not settling and owner.reports.observed_ground is None
            and owner.actor._supported_stationary_input(owner.world.blocks, owner="navigation") is not None)


def _can_carry_transition(owner, *, water=False):
    return not (
        owner.cursor.passage_pause
        or owner.leases.passage_hold
        or owner.leases.opened_passages
        or owner.leases.pressure_passages
        or owner.leases.unrestored_passage
        or owner.goal_spec.pickup is not None
        or owner.goal_spec.follow_wake is not None
        or owner.launch.parkour_ground_cells
        or owner.travel.ladder_deck is not None
        or (not water and owner.travel.water_footing is not None)
    )


ROLLING_LANDING = object()


def _has_landing_preview(owner, landing, next_cell):
    """Inspect an already finished forecast without claiming it or waiting in motion."""
    cursor = owner.cursor
    preview = cursor.preview
    if (not cursor.partial or not owner.unassisted_route or cursor.plan.endpoint != landing
            or preview is None or preview.stance != landing or not preview.job.done
            or not preview.current(owner) or landing in owner.world.window_origins
            or not owner.partial_advances(cursor.current_goal, landing)):
        return False
    candidate = preview.job.result
    return (owner.window_ready(candidate) and candidate.plan.goal == cursor.goal
            and not candidate.plan.edits and not candidate.plan.passages
            and candidate.plan.nodes[:2] == (landing, next_cell))


def rolling_departure(owner, landing):
    """Check whether a selected step or finished window can take over."""
    route = owner.cursor.route
    if (not route or route[0] != landing
            or not _can_carry_transition(owner) or owner.cursor.terrain_prefix or owner.cursor.handoffs
            or owner.cursor.preferred_goal is not None or owner.edits.edit_submitted
            or not _matches_by_cell(owner.cursor.goal) or owner.cursor.goal != route.plan.goal
            or owner.travel.sprint_start is not None
            or owner.reports.observed_ground is False or owner.motion.fall_velocity is not None
            or not _dry_arrival_pose(owner, landing, settling=True, window=len(route) == 1)):
        return False
    # The ordinary driver witnessed contact on the submitted trajectory.
    # Recheck the local support after callbacks without changing the report.
    if owner.reports.observed_ground is None and (
        owner.actor._unreported_ground_pose(owner.world.blocks) is None
        or not owner.surfaces.cruise_has_footing(landing[1])
    ):
        return False
    if len(route) > 1 and route[1][1] != landing[1]:
        return route.remaining_suffix(landing) is not None and moving_step(owner, route) is not None
    next_cell = _runout(owner.cursor.anchor, landing)
    if _is_gap_jump(owner.cursor.anchor, landing):
        # A gap spans two cells but the following walk starts one cell ahead.
        next_cell = tuple((a + b) // 2 for a, b in zip(landing, next_cell))
    vx, _, vz = owner.motion.velocity
    dx, dz = next_cell[0] - landing[0], next_cell[2] - landing[2]
    if not (vx * dx + vz * dz >= _REST_SPEED and abs(vx * dz - vz * dx) < _REST_SPEED):
        return False
    if len(route) > 1 and route[1] != next_cell:
        next_cell = route[1]
        if not dry_turn(owner.world.graph, landing, next_cell, dx, dz):
            return False
        # Steering interpolates between the inertial stop and the target.
        # Keep the whole stop in the outgoing corridor before handing off.
        origin = owner.actor.input_position
        try:
            owner.surfaces.check_cruise_step(
                origin, (origin[0] + vx, origin[1], origin[2] + vz), (landing, next_cell))
        except _StraightWalkUnsafe:
            return False
    elif not owner.world.graph.dry_steps((landing, next_cell), level=True):
        return False
    if len(route) == 1:
        return not owner.world.rules._ordinary_steps_only and _has_landing_preview(owner, landing, next_cell)
    return (route.remaining_suffix(landing) is not None and route[1] == next_cell
            and owner.edges.walks(landing, next_cell, live_departure=True) is True)


async def _continue_window(owner, landing):
    """The forecast must still pass the normal live departure and adoption checks."""
    owner.remember_window(owner.cursor.preview.job.result)
    owner.world.advance_window(landing)
    candidate = owner.take_window(landing, owner.cursor.current_goal)
    if candidate is None:
        owner.invalidate("edge_unavailable")
        return RECHECK
    owner.adopt(candidate)
    _reset_walk_evidence(owner)
    owner.flat_watch.update(candidate.plan.nodes)
    owner.route_observation_sequence = owner.actor._positions.sequence
    decision = await owner.before_first_input()
    if isinstance(decision, NavigationResult):
        return decision
    if decision is not None:
        owner.invalidate(decision)
    elif not owner.cursor.consume(owner.cursor.route, landing):
        return owner.abandon("unknown", "position_changed")
    return RECHECK


async def retain_transition_window_arrival(owner, landing):
    """Let the ordinary partial-endpoint arrival own a proved window handoff."""
    if (
        owner.world.window_origins is None
        or owner.cursor.plan is None
        or owner.cursor.plan.status != "partial"
        or owner.cursor.plan.endpoint != landing
        or landing in owner.world.window_origins
        or not owner.partial_advances(owner.cursor.current_goal, landing)
        or not ordinary_transition_arrival_proven(owner,landing)
    ):
        return False
    # Preserve route_plan.current, including any proof handoffs; the usual
    # arrival continuation rechecks the stance, advances the window
    # only under its existing metric, and retains the original bounds.
    await owner.release_at_arrival(landing)
    return True

def transition_completion_stamp(owner):
    return _RouteActivationStamp.capture(owner.actor, owner.world.blocks)


def _stopped_walk_correction(owner, landing):
    actor = owner.actor
    return (owner.unassisted_route and not owner.has_passage_permissions
            and owner.goal_spec.pickup is None and owner.goal_spec.follow_wake is None
            and not owner.cursor.passage_pause and not owner.launch.parkour_ground_cells
            and owner.travel.sprint_start is None
            and owner.controls.geometry.height is None and not owner.controls.geometry.ice
            and owner.reports.observed_ground is True and owner.motion.fall_velocity is None
            and _fresh_walk_correction(actor.position_observation, actor.input_position,
                                       owner.route_observation_sequence, (), landing,
                                       remaining=owner.budget.remaining, expired=owner.expired(),
                                       stopped=actor._stop_requested)
            and owner.surfaces.horizontal_speed() < _REST_SPEED
            and ordinary_transition_arrival_proven(owner, landing, settling=True))


def corrected_window(owner, landing):
    """Recognize a stopped correction beyond the old window on a completed forecast."""
    cursor = owner.cursor
    preview = cursor.preview
    actor = owner.actor
    if (not cursor.partial or not cursor.current_goal.fixed_walk_goal()
            or owner.walk_recovery.search_filter is not None
            or owner.world.window_origins is None or landing in owner.world.window_origins
            or owner.controls.release_sneak or not _stopped_walk_correction(owner, landing)):
        return None
    if preview is not None and preview.job.done and preview.current(owner, for_stop=True):
        candidate = preview.job.result
    elif cursor.continuation is not None:
        candidate, capabilities = cursor.continuation
        if capabilities != window_capabilities(actor, owner.world):
            return None
    else:
        return None
    if not owner.window_ready(candidate) or candidate.detour is not None:
        return None
    plan = candidate.plan
    if (plan.status != "found" or plan.edits or plan.passages or plan.water_turns
            or plan.start != cursor.plan.endpoint or plan.nodes.count(landing) != 1
            or landing == plan.endpoint or landing[1] != owner.travel.accepted_level
            or not owner.partial_advances(cursor.current_goal, landing)
            or not all(map(owner.world.blocks.terrain.cruise_stance, plan.nodes))):
        return None
    return candidate


def rejoin_corrected_walk(owner):
    """Advance an existing dry walk to an authoritative stop on its suffix."""
    active = owner.cursor.route
    actor = owner.actor
    if (not active or len(active) < 2 or actor.input_position is None
            or not _matches_by_cell(owner.cursor.goal) or active.plan.goal != owner.cursor.goal
            or active.movement_frames_at_adoption == owner.budget.movement_frames_handed_off):
        return False
    landing = actor._foot_cell(actor.input_position)
    if landing in (active.anchor, active[0]) or not _stopped_walk_correction(owner, landing):
        return False
    index = active.forward_walk_index(landing)
    if index is None:
        return False
    nodes = active.plan.nodes
    prefix = (active.anchor, *nodes[active.index:index + 1])
    if (any(a[1] != b[1] or abs(a[0] - b[0]) + abs(a[2] - b[2]) != 1 for a, b in pairwise(prefix))
            or not all(map(owner.world.blocks.terrain.cruise_stance, prefix))):
        return False
    # A final node stays at the head. Normal dispatch must still release
    # input and verify the goal or hand off the partial window.
    endpoint = index == len(nodes) - 1
    if not endpoint and owner.edges.walks(landing, nodes[index + 1], live_departure=True) is not True:
        return False
    if not owner.cursor.consume(active, landing, retain=endpoint):
        return False
    owner.route_observation_sequence = actor._positions.sequence
    preview = owner.cursor.preview
    if preview is not None and not preview.rejoin(owner, endpoint=endpoint):
        owner.cursor.discard_preview()
    owner.cursor.continuation = None
    owner.launch.begin_approach()
    owner.travel.dry_paced_step = None
    _reset_walk_evidence(owner)
    if owner.controls.release_input:
        owner.controls.select_release_geometry(ReleaseGeometry(
            sweep=GroundSweep("planning", owner.surfaces.check_dry_planning_coast), direct=True))
    if owner.callbacks.guard is not None:
        owner.callbacks.guard.check()
    return True


def anchor_transition_suffix(owner, landing):
    # Keep the landing at the head for the normal arrival and next-edge checks.
    owner.cursor.land(landing)
    _reset_walk_evidence(owner)


def _rejoin_rise(owner, source, landing, entry_tick):
    """A corrected coast can stop on the lip before the partial route hands off."""
    actor, cursor, world = owner.actor, owner.cursor, owner.world
    ground = owner.reports.server_grounding
    if (landing[1] != source[1] + 1 or not cursor.partial or not owner.unassisted_route
            or not cursor.current_goal.fixed_walk_goal() or not _can_carry_transition(owner)
            or world.window_origins is None
            or max(abs(landing[i] - world.graph.origin[i]) for i in (0, 2)) != world.rules.search_radius
            or not owner.partial_advances(cursor.current_goal, landing)
            or owner.controls.release_input or owner.controls.release_sneak
            or owner.travel.accepted_level != landing[1] or ground is None or not ground[1] or ground[0] < entry_tick):
        return False
    # The correction must still be the latest report. The released coast
    # can put the actual feet just beyond it, on the adopted head.
    if not _fresh_walk_correction(actor.position_observation, ground[2], owner.route_observation_sequence,
                                  world.window_origins, landing, remaining=owner.budget.remaining,
                                  expired=owner.expired(), stopped=actor._stop_requested):
        return False
    center = owner.surfaces.dry_edge_center(landing)
    if center is None:
        return False
    # Constrain the entry and its runout to this cell. Only reaching
    # the original partial endpoint can advance the window.
    anchor_transition_suffix(owner, landing)
    owner.travel.edge_entry = deque((center,))
    owner.route_observation_sequence = actor._positions.sequence
    if owner.callbacks.guard is not None:
        owner.callbacks.guard.check()
    return True


def _reset_walk_evidence(owner):
    owner.cursor.aimed_cell = None
    owner.travel.reset_walk()
    owner.launch.gap_walk_origin = None
    owner.controls.last_ground_release = None
    owner.controls.bind_contact(None)
    owner.controls.path_frames = ()


def _current_edit_approach(owner, active, source, landing):
    """Retain only the walk up to the next edit, never its execution."""
    goal = owner.cursor.goal
    if not active or not active.plan._permits_edit_replay(goal):
        return False
    plan = active.plan
    if plan.endpoint is None:
        return False
    latest = owner.planner.resolve_search_goal(goal)
    matches = latest.matches_cell(plan.endpoint)
    if (not matches or not plan.edits or active.action != plan.edits[0]
            or active[0] != landing or active[-1] != active.action.stance
            or not active.index or plan.nodes[active.index - 1] != source):
        return False
    if len(active) == 1:
        # At the edit stance retain only a settled approach. The edit owner
        # still samples the live ray and rechecks inventory before submission.
        if active.action._tower_landing is not None or owner.actor._stationary_mining_pose() is None:
            return False
    planner = owner.planner
    resources = planner.edit_resources(planner.search_rules(), None)
    return planner.edit_proof_current(active.candidate.stamp, latest, resources)


def _shore_ready(owner, landing, suffix):
    if owner.reports.observed_ground is not True or owner.actor._swimming is not False:
        return False
    if owner.travel.water_footing is not None:
        # A stopped dry deck can continue the walk. It cannot establish
        # terminal arrival or authorize a new change of height.
        return (suffix is not None and owner.cursor.route[1][1] == landing[1]
                and owner.surfaces.water_has_footing(landing[1]))
    ground = owner.reports.server_grounding
    return (ground is not None and ground[1] and ground[2] is owner.actor.position
            and ground[2] == owner.actor.input_position)


async def retain_ordinary_transition_arrival(owner, source, landing, *, completion_stamp, water=False, compact_drop=False):
    if not water and await retain_transition_window_arrival(owner,landing):
        return True
    block_face = isinstance(owner.cursor.goal, BlockFaceGoal)
    _, interaction = _constrained_click(owner.cursor.goal)
    active = owner.cursor.route
    suffix = active.remaining_suffix(landing) if active is not None else None
    fixed = _matches_by_cell(owner.cursor.goal)
    terminal = (fixed and active is not None and len(active) == 1 and active[0] == landing
                and active.plan.status == "found" and active.plan.goal == owner.cursor.goal
                and not (active.plan.edits or active.plan.passages))
    # Stopping inside the landing cell can preserve the current walking
    # window. A partial suffix must still advance and pass the live pose
    # and departure checks below.
    settled_walk = fixed and suffix is not None and (
        (compact_drop and (suffix.plan.status == "found" or active.candidate.current_detour_segment))
        or (suffix.plan.status == "partial" and not owner.cursor.handoffs
            and (compact_drop or _is_gap_jump(source, landing)))
    )
    if (
        (water and (not fixed or active is None or active.plan.status != "found"
                    or owner.cursor.handoffs or owner.cursor.action is not None
                    or not _shore_ready(owner, landing, suffix)))
        or (not water and not terminal and abs(source[1] - landing[1]) != 1 and not settled_walk)
        or not (fixed or block_face or interaction or isinstance(owner.cursor.goal, (NearGoal, EntityNearGoal)))
        or owner.cursor.preferred_goal is not None
        or owner.cursor.terrain_prefix
        or owner.edits.edit_submitted
        # Keep the verified walk suffix. Later windows must still pass
        # their own admission checks before crossing.
        or (owner.cursor.handoffs and not active.candidate.current_detour_segment)
        or not _can_carry_transition(owner, water=water)
        or completion_stamp.changed_reason(transition_completion_stamp(owner)) is not None
    ):
        return False
    if owner.cursor.action is not None:
        if source[1] + 1 != landing[1] or not _current_edit_approach(owner, active, source, landing):
            return False
    elif suffix is None and not terminal:
        # Both witnesses exclude edits and passages from this plan. Unused
        # edit permissions do not invalidate an observed walk after a rise.
        return False
    if block_face or interaction:
        # Permission to edit does not make this observed route an
        # edit proof. Only retain a wholly ordinary, still-matching
        # suffix, and preserve the existing settled arrival contract.
        plan = suffix.plan
        position = (interaction or owner.cursor.goal).position
        target = owner.world.blocks.observed_block(position)
        if target is None or target.is_air is not False or plan.goal != owner.cursor.goal:
            return False

        def resource_stamp():
            if owner.planner.edit_resources is None:
                return None
            value = owner.planner.edit_resources(owner.planner.search_rules(), None)
            return value.stamp

        resources = resource_stamp()

        def unchanged():
            # Neutral coasting may legitimately move the input origin.
            # A new correction, incompatible pose or terrain revision
            # invalidates this particular transition witness.
            stamp = transition_completion_stamp(owner)
            return (
                not owner.actor._stop_requested
                and not owner.expired()
                and can_release_input(owner)
                and owner.motion.unconfirmed_ground_release_tick is None
                and completion_stamp.same_report_and_terrain(stamp)
                and suffix.matches(owner.cursor.route)
                and owner.world.blocks.observed_block(position) == target
                and resource_stamp() == resources
            )

        def goal_still_matches():
            latest = owner.planner.resolve_search_goal(owner.cursor.goal)
            if interaction:
                # A newly visible offset is not the original approved click.
                if plan.status != "found" or not plan.matches:
                    return False
                matched, faces = owner.world.graph.check_goal(latest, plan.endpoint)
                return matched is True and faces == plan.matches
            if latest.block_exists is not True:
                return False
            if plan.status == "partial":
                return owner.partial_advances(latest, plan.endpoint)
            return owner.world.graph.check_goal(latest, plan.endpoint)[0] is True

        if not unchanged() or not goal_still_matches():
            return False
        if not ordinary_transition_arrival_proven(owner,landing):
            # Do only the same neutral release an ordinary arrival
            # would already need before a replan. Never force a pose.
            if (
                owner.budget.remaining <= 0
                or not (owner.controls.release_input or owner.surfaces.horizontal_speed() >= _REST_SPEED)
                or not ordinary_transition_arrival_proven(owner,landing, settling=True)
                or not await release_route_input(owner,budgeted=True, guard=unchanged)
            ):
                return False
        if not unchanged() or not goal_still_matches():
            return False
    if (fixed and owner.cursor.action is None) or isinstance(owner.cursor.goal, (NearGoal, EntityNearGoal)):
        goal = owner.cursor.goal
        if isinstance(goal, EntityNearGoal) and owner.bound_target is None:
            return False
        # The adopted endpoint must still satisfy the goal under the
        # original actor bindings. Partial routes must still make progress.
        latest = owner.planner.resolve_search_goal(goal)
        plan = active.plan if terminal else suffix.plan
        endpoint = landing if terminal else suffix.endpoint
        if plan.goal != goal or (not fixed and latest.point is None):
            return False
        if plan.status == "partial":
            if not owner.partial_advances(latest, endpoint):
                return False
        elif plan.status != "found" or owner.world.graph.check_goal(latest, endpoint)[0] is not True:
            return False
    if not ordinary_transition_arrival_proven(owner,landing):
        return False
    if terminal or (owner.cursor.action is not None and len(active) == 1):
        anchor_transition_suffix(owner, landing)
        return True
    # A committed contact proves only this landing. A further descent
    # needs its own entry motion, checked again before takeoff.
    next_cell = owner.cursor.route[1]
    if (next_cell[1] < landing[1]
            and owner.actor._idle_motion.contact_at(owner.world.blocks, landing[1]) is not None):
        if owner.edges.contact_descent(landing, next_cell) is None:
            return False
    elif owner.edges.walks(landing, next_cell, live_departure=True) is not True:
        return False
    owner.flat_watch.update(owner.cursor.route)
    anchor_transition_suffix(owner,landing)
    return True


def _grounded_rise_suffix(owner, active, landing, completion):
    """Normal dispatch must still reach the retained head before walking on."""
    ground = owner.ascent_grounding
    actor, cursor = owner.actor, owner.cursor
    if (ground is None or owner.reports.server_grounding is not ground
            or actor.input_position is not ground[2] or owner.reports.observed_ground is not True
            or not cursor.partial or not owner.unassisted_route
            or not cursor.current_goal.fixed_walk_goal() or cursor.preferred_goal is not None
            or not _can_carry_transition(owner)
            or owner.controls.release_input or owner.controls.release_sneak
            or active.remaining_suffix(landing) is None or active.plan.goal != cursor.goal
            or completion.changed_reason(transition_completion_stamp(owner)) is not None):
        return False
    x, y, z = ground[2]
    return (abs(y - landing[1] - 1.62) < .001 and owner.surfaces.at_center(landing, x, z)
            and _fresh_walk_correction(actor.position_observation, ground[2], owner.route_observation_sequence,
                                       (), landing, remaining=owner.budget.remaining,
                                       expired=owner.expired(), stopped=actor._stop_requested)
            and owner.partial_advances(cursor.current_goal, active.plan.endpoint)
            and _coast_on_landing(owner, landing)
            and owner.world.direct_corridor(active)
            and owner.edges.walks(landing, active[1], live_departure=True) is True)


def _current_flight_route(owner, active, source, landing, completion):
    pose = owner.actor.input_position
    if (pose is None or owner.actor._foot_cell(pose) != landing
            or owner.surfaces.parkour_pose_stamp() != owner.launch.parkour_landing_stamp
            or completion.changed_reason(transition_completion_stamp(owner)) is not None):
        return False
    if active.plan.edits:
        return _current_edit_approach(owner, active, source, landing)
    return (owner.unassisted_route and _matches_by_cell(owner.cursor.goal)
            and active.plan.goal == owner.cursor.goal)


async def cross(owner, mode, movement, *, prefix=None, compact_drop=False):
    """Execute against one adoption and publish only its confirmed transition.

    Physical drivers own their trajectories. The cursor advances here, after
    the driver has finished its input cleanup and any landing checks.
    """
    active, source = owner.cursor.route, owner.cursor.anchor
    landing = active[0]
    entry_tick = owner.actor._tick
    result = await movement
    owner.travel.water_window_approach = None
    if isinstance(result, NavigationResult):
        return result
    if owner.cursor.route is not active:
        return owner.abandon("unknown", "position_changed")
    if isinstance(result, _OrdinaryAscentLanding):
        owner.travel.land(result.cell[1])
        owner.ascent_grounding = result.replan_grounding
    elif result is not None and result is not ROLLING_LANDING:
        if (mode in ("ordinary", "supported_rise") and result == "edge_unavailable"
                and _rejoin_rise(owner, source, landing, entry_tick)):
            return RECHECK
        if mode == "supported_rise":
            # A contradicted takeoff witness must not authorize a second
            # jump. A released coast already on the upper floor can start
            # a fresh search there without accepting the old route.
            if (interruption := owner.interrupted()) is not None:
                return interruption
            if (result != "edge_unavailable" or not owner.unassisted_route
                    or owner.actor.input_position is None or owner.actor._foot_cell(owner.actor.input_position) != landing
                    or (owner.actor._supported_stop_feet(owner.world.blocks, owner="navigation") is None
                        and owner.surfaces.dry_edge_center(landing) is None)):
                return owner.abandon("unknown", result)
        if (result in ("position_changed", "edge_unavailable") and mode == "ordinary" and owner.cursor.partial
                and owner.cursor.movement_only and owner.world.window_origins is not None
                and owner.world.rules.prefer_feasible_ordinary and active.plan.endpoint == landing
                and source[1] == landing[1] + 1 and owner.actor.input_position is not None
                and owner.actor._foot_cell(owner.actor.input_position) == (landing[0], source[1], landing[2])):
            # The body entered the column but stayed on the lip. Prefer a
            # different approach in this window without forbidding a retry.
            owner.world.missed_exit = source, landing
        owner.invalidate(result)
        return RECHECK

    if mode == "flight":
        owner.cursor.land(landing)
        owner.launch.parkour_ground_cells = (landing,)
        owner.launch.parkour_landing_stamp = owner.surfaces.parkour_pose_stamp()
    ordinary = mode in ("ordinary", "ordinary_gap", "supported_rise")
    gap_stamp = None
    pose = owner.actor.input_position
    if (mode == "ordinary_gap" and len(active) > 1 and _matches_by_cell(owner.cursor.goal)
            and owner.unassisted_route and active.plan.status == "found"
            and not (active.action or owner.edits.edit_submitted or owner.cursor.passage_pause
                     or owner.leases.passage_hold or owner.leases.opened_passages or owner.leases.pressure_passages
                     or owner.leases.unrestored_passage)
            and owner.actor._foot_cell(pose) == landing and owner.surfaces.horizontal_speed() < _REST_SPEED):
        gap_stamp = owner.surfaces.gap_arrival_stamp()
        if gap_stamp is not None:
            owner.flat_watch.update(active)
    completion = transition_completion_stamp(owner)
    notify = owner.callbacks.emit_event
    if notify is not None:
        notify(NavigationEvent("transition_completed", owner.goal_spec.goal, plan=active.plan))
        await asyncio.sleep(0)
    if owner.cursor.route is not active:
        return owner.abandon("unknown", "position_changed")
    # The last correction can still be on the wet shelf. A completed
    # ordinary rise has its own dry landing. Recheck both supports after
    # the completion callback before retiring the carried bank witness.
    if (ordinary and landing[1] == source[1] + 1 and owner.travel.water_footing is not None
            and ordinary_transition_arrival_proven(owner, landing)
            and owner.surfaces.water_has_footing(landing[1])):
        owner.travel.water_footing = None
    if mode == "flight" and _current_flight_route(owner, active, source, landing, completion):
        # The flight retained the landing at the head. Normal admission
        # rechecks contact, goal and next edge before issuing more input.
        owner.flat_watch.update(active)
        return RECHECK
    if result is ROLLING_LANDING:
        changed = completion.changed_reason(transition_completion_stamp(owner))
        # The driver already checked the next trajectory. Only publishing
        # completion yields before normal dispatch checks it again.
        if changed or (notify is not None and not rolling_departure(owner, landing)):
            owner.invalidate(changed or "edge_unavailable")
        elif len(active) == 1:
            return await _continue_window(owner, landing)
        else:
            owner.flat_watch.update(active)
            # Keep the landing at the head for moving_step to recheck and consume.
            if active[1][1] == landing[1] and not owner.cursor.consume(active, landing):
                return owner.abandon("unknown", "position_changed")
            _reset_walk_evidence(owner)
            if owner.callbacks.guard is not None:
                owner.callbacks.guard.check()
        return RECHECK
    if gap_stamp is not None:
        if (owner.actor.input_position is not pose or owner.reports.teleport_pending is not None
                or owner.surfaces.gap_arrival_stamp() != gap_stamp):
            owner.invalidate("position_changed")
            return RECHECK
        first = active[1]
        if owner.world.direct_corridor((landing, first)):
            x, y, z = pose
            feet = x, y - 1.62, z
            if owner.world.blocks.terrain.level_walk_clearance(feet, (first[0] + .5, feet[1], first[2] + .5)) is not True:
                owner.invalidate("edge_unavailable")
                return RECHECK
        anchor_transition_suffix(owner, landing)
        return RECHECK
    if mode == "tread":
        if (not prefix or active[:len(prefix)] != tuple(prefix) or owner.actor.input_position is None
                or owner.actor._foot_cell(owner.actor.input_position) != prefix[-1]
                or completion.changed_reason(transition_completion_stamp(owner)) is not None
                or owner.motion.unconfirmed_ground_release_tick is not None):
            return owner.abandon("unknown", "position_changed")
        if (stop := owner.interrupted()) is not None:
            return stop
        if not owner.cursor.consume(active, prefix[-1], retain=True):
            return owner.abandon("unknown", "position_changed")
        return RECHECK
    if mode == "shallow":
        if (stop := owner.interrupted()) is not None:
            return stop
        if (completion.changed_reason(transition_completion_stamp(owner)) is not None
                or not owner.actor._wading_origin(owner.world.graph, landing)):
            return owner.abandon("unknown", "position_changed")
        await owner.release_at_arrival(landing)
        return RECHECK
    if mode == "water" and await retain_ordinary_transition_arrival(
            owner, source, landing, completion_stamp=completion, water=True):
        return RECHECK
    if mode == "rise" and _grounded_rise_suffix(owner, active, landing, completion):
        owner.ascent_grounding = None
        owner.flat_watch.update(active)
        anchor_transition_suffix(owner, landing)
        return RECHECK
    if ordinary or (mode in ("rise", "drop") and owner.ascent_grounding is None
                    and (landing != active.plan.endpoint
                         or active.plan.status == "found" and _matches_by_cell(owner.cursor.goal))):
        if await retain_ordinary_transition_arrival(
                owner, source, landing, completion_stamp=completion, compact_drop=compact_drop):
            return RECHECK
    if not ordinary and owner.cursor.partial:
        if mode == "water" and len(active) > 1 and active.action is None:
            if not owner.cursor.consume(active, landing):
                return owner.abandon("unknown", "position_changed")
            return RECHECK
        if landing == active.plan.endpoint:
            owner.cursor.land(landing)
            return RECHECK
    # The landing can invalidate a diagonal launch without invalidating
    # the way around the obstacle. Prefer the same exits in a fresh search.
    if owner.cursor.partial and (not ordinary or (
            landing != active.plan.endpoint and active.candidate.current_detour_segment)):
        owner.edits.resume_handoffs = owner.cursor.handoffs
    owner.cursor.retire()
    if not owner.launch.parkour_ground_cells:
        owner.travel.corner_corridor = None
    return RECHECK
