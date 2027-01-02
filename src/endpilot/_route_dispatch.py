"""One execution cycle. Return RECHECK for a new observation, None to advance, or a terminal receipt."""
from __future__ import annotations
from ._route_arrival import _can_carry_transition, cross
from ._route_direct import direct_window_handoff, walk_direct, window_approach
from ._route_input import brake_sprint, release_and_recheck
from ._route_jumps import GapCrossing, cross_parkour, recenter_gap_entry
from ._route_parkour import ParkourChain
from ._route_ladders import LadderClimb, LadderPlatform
from ._route_ladder_descent import LadderDescent
from ._route_ordinary import OrdinaryCrossing
from ._movement_intent import FrameIntent, MotionOverride
from ._route_stairs import SlabLane, StairAscent, descend_stair, tread_run
from ._route_tread import TreadCrossing
from ._route_vertical import Descent, ascend, descend_dry_ledge, ordinary_contact_drop
from ._route_surface import cross_water, wade_from_bank
from ._route_shallow import enter_shallows
from functools import partial
from typing import TYPE_CHECKING

from ._route_motion import (
    _walking_footprint, moving_step,
)
from ._water_terrain import _WaterShore
from .navigation import FootGoal, NavigationEdit, NavigationResult, _aim_point
from ._navigation_goals import (
    _is_gap_jump, _is_lower_slab_lane, _ladder_descent_geometry, _water_crossing_span,
)
from .simulation import (
    _is_diagonal_rise, _is_dry_ledge_drop,
    _REST_SPEED,
    _OrdinaryEdge,
)
from .stair_motion import (
    is_stair_ascent,
    snow_step,
    snow_step_levels,
    tread_direct,
)


from ._route_state import RECHECK, RouteStep
if TYPE_CHECKING:
    from ._route_action import NavigationRun


async def advance(run: NavigationRun, step: RouteStep):
    active = run.cursor.route
    if (not run.world.rules._ordinary_steps_only and run.travel.use_ground_velocity and not run.travel.direct_walk_failed
            and run.unassisted_route and not run.cursor.passage_pause
            and run.goal_spec.follow_wake is None and run.goal_spec.pickup is None and not run.cursor.current_goal.moving_anchors()
            and run.motion.velocity == (0., 0., 0.) and run.surfaces.direct_grounded(run.cursor.anchor[1], ice=True)
            and run.world.blocks.terrain.ice_stance(run.cursor.anchor)):
        leg = run.surfaces.ice_straight_leg(run.cursor.anchor, run.cursor.route)
        if leg is not None:
            # A fully observed ice field can also use the existing direct shortcut.
            destination = run.cursor.route[-1]
            if (destination != leg and run.cursor.plan.status == "found"
                    and isinstance(run.cursor.current_goal.goal, FootGoal)
                    and destination == run.cursor.current_goal.goal.position
                    and all(node[1] == run.cursor.anchor[1] and run.world.blocks.terrain.ice_stance(node) for node in run.cursor.route)):
                advanced = await walk_direct(run,destination, ice=True)
                if advanced:
                    leg = destination
            else:
                advanced = False
            if not advanced:
                advanced = await walk_direct(run,leg, ice=True)
            if isinstance(advanced, NavigationResult):
                return advanced
            if advanced:
                if run.cursor.route is active:
                    if not run.cursor.consume(active, leg, retain=leg == active[-1]):
                        return run.abandon("unknown", "position_changed")
                    run.travel.rolling = False
                    run.travel.corner_corridor = run.travel.last_cruise_corridor = run.travel.recenter_corridor = None
                return RECHECK

    if run.launch.gap_side_corridor is not None:
        if (result := await recenter_gap_entry(run)) is not None:
            return result
        return RECHECK

    step.extra = None if run.launch.parkour_ground_cells else run.surfaces.cruise_target(run.cursor.anchor, run.cursor.route)
    step.corner = None
    if not run.launch.parkour_ground_cells and (run.travel.corner_corridor is None or step.current == run.cursor.route[0]):
        # An active turn's exit can be the next pivot. Keep its corridor
        # until the next pivot and exit alone can contain the full coast.
        allow_wide = run.travel.corner_corridor is None and run.travel.skipped_corner != (run.cursor.anchor, run.cursor.route[0])
        step.corner = run.surfaces.corner_clearance(run.cursor.anchor, run.cursor.route, allow_wide=allow_wide)
    step.wide_corner = step.corner is not None and len(step.corner) > 2
    step.turning = False
    if step.corner is not None and step.current == step.corner[0] and not run.surfaces.reached_cell(step.current, step.x, step.z):
        pivot = step.corner[0]
        if step.wide_corner:
            along = ((step.x - pivot[0] - .5) * (pivot[0] - run.cursor.anchor[0])
                     + (step.z - pivot[2] - .5) * (pivot[2] - run.cursor.anchor[2]))
            step.turning = -.09 <= along <= .20
        else:
            step.turning = _walking_footprint(pivot[1], step.x, step.z).issubset(step.corner)
    through_center = step.extra is not None and step.current == run.cursor.route[0] and (
        (step.x - step.current[0] - 0.5) * (step.current[0] - run.cursor.anchor[0])
        + (step.z - step.current[2] - 0.5) * (step.current[2] - run.cursor.anchor[2]) >= 0
    )
    stopped_here = run.surfaces.reached_cell(run.cursor.route[0], step.x, step.z)
    if (not stopped_here and step.current == active[0] and _can_carry_transition(run)
            and not step.descent_walk and not step.deck_walk
            and (proposal := moving_step(run, active)) is not None):
        if await run.travel.pacing.finish():
            return RECHECK
        source, landing = active[0], active[1]
        if not run.cursor.consume(active, source):
            return run.abandon("unknown", "position_changed")
        edge, departure = proposal
        if _is_gap_jump(source, landing):
            return await cross(run, "ordinary_gap", OrdinaryCrossing(run).run(
                edge, landing, departure=departure, launch="supported_hop" if departure else "contact_gap"))
        if edge.kind == "jump":
            return await cross_rise(run, edge, landing, departure)
        return await cross(run, "drop", OrdinaryCrossing(run).run(
            edge, landing, axial_source=source, departure=departure or run.world.ordinary_departure,
            launch="supported_drop" if departure else "ordinary"))
    ladder_top = False
    if len(run.cursor.route) > 1 and run.cursor.route[0] == step.current and run.world.graph.ladder_edge(step.current, run.cursor.route[1]) is True:
        ladder = _ladder_descent_geometry(step.current, run.cursor.route[1])
        if ladder is not None:
            lateral, forward = ladder.offsets(step.x, step.z)
            ladder_top = abs(lateral) <= 0.20 and forward >= 1.30
    # The stair executor must validate the starting stripe before any recentering.
    door_stair_start = (not stopped_here and step.current == run.cursor.anchor == run.cursor.route[0] and len(run.cursor.route) > 1
                        and is_stair_ascent(step.current, run.cursor.route[1]) and run.world.graph.is_door(run.cursor.route[1]))
    starting_route = step.current == run.cursor.anchor == run.cursor.route[0] and len(run.cursor.route) > 1
    if starting_route and not stopped_here:
        # Consume only the supported wet launch. Dry arrival still needs a stop.
        stopped_here = run.actor._wading_origin(run.world.graph, step.current)
    entering_traversal = starting_route and run.world.graph.uses_traversal(step.current, run.cursor.route[1])
    entering_tread = starting_route and run.world.graph.uses_tread(step.current, run.cursor.route[1])
    tread_start = entering_traversal and run.edges.traverses(step.current, run.cursor.route[1])
    if entering_tread and not tread_start:
        height = run.surfaces.tread_contact()
        tread_start = (height is not None and height is not False
                       and tread_direct(run.world.blocks, (step.x, height, step.z), run.cursor.route[1]) is True)
        if not tread_start and stopped_here:
            tread_start = isinstance(snow_step_levels(run.world.graph, step.current, active[1]), tuple)
    step.tread_align = entering_tread and not tread_start
    if (run.cursor.route[0][1] == step.current_y and not step.tread_align
            and (stopped_here or through_center or ladder_top or door_stair_start or tread_start)):
        if len(run.cursor.route) == 1 and await run.travel.pacing.finish():
            return RECHECK
        if stopped_here:
            run.travel.rolling = False
            # An edge entry keeps its coast check until ordinary movement takes over.
            run.controls.clear_surface(keep_entry=True)
        run.travel.corner_corridor = step.corner = run.travel.recenter_corridor = None
        step.wide_corner = False
        if run.cursor.route is not active or not run.cursor.consume(active, active[0]):
            return run.abandon("unknown", "position_changed")
        if not run.cursor.route:
            if (run.cursor.action is not None or run.cursor.passage_pause
                    or run.cursor.partial):
                await run.release_at_arrival(run.cursor.anchor)
                return RECHECK
            matches, faces = run.world.graph.check_goal(run.cursor.current_goal, run.cursor.anchor, eye=(step.x, step.y, step.z),
                                              visibility_standing=run.planner.visibility_standing)
            if matches is not True:
                run.invalidate("goal_unmatched")
                return RECHECK
            point = _aim_point(faces)
            if point is not None:
                await run.actor.look_at(point)
            await run.release_at_arrival(run.cursor.anchor)
            return RECHECK
        if run.launch.parkour_ground_cells and run.reports.observed_ground is False:
            next_cell = run.cursor.route[0]
            if (next_cell[1] == run.cursor.anchor[1]
                    and abs(next_cell[0] - run.cursor.anchor[0]) + abs(next_cell[2] - run.cursor.anchor[2]) == 1
                    and run.world.blocks._parkour_support((next_cell[0], next_cell[1] - 1, next_cell[2])) is True):
                run.launch.parkour_ground_cells = (run.cursor.anchor, next_cell)
            elif (run.world.graph.edge(run.cursor.anchor, next_cell) is True
                  or run.edges.parkour_chain(run.cursor.anchor, next_cell) is None):
                return run.abandon("unknown", "landing_unconfirmed")
        else:
            run.launch.parkour_ground_cells = ()
        edge = run.edges.walks(run.cursor.anchor, run.cursor.route[0], live_departure=step.current == run.cursor.anchor)
        if edge is not True:
            stopped = run.walk_recovery.invalidate_walk_leg(run.cursor.anchor, run.cursor.route[0], edge, live_departure=step.current == run.cursor.anchor)
            if stopped is not None:
                return stopped
            return RECHECK
        step.extra = run.surfaces.cruise_target(run.cursor.anchor, run.cursor.route)

    approach = window_approach(run)
    if approach is not None and approach[0][1] == step.current_y and run.surfaces.direct_grounded(step.current_y):
        step.stance, exit_cell = approach
        run.cursor.active.attempted_exit = approach
        staged = await direct_window_handoff(run, step.current, run.cursor.current_goal, exit_cell,
                                             approach=approach)
        if isinstance(staged, NavigationResult):
            return staged
        if staged is None:
            return RECHECK
        continued = await walk_direct(run, exit_cell, local_crossing=staged)
        if isinstance(continued, NavigationResult):
            return continued
        if continued:
            return RECHECK

    step.idle_contact = run.actor._idle_motion.contact_at(run.world.blocks, step.current_y)
    step.sprint_strip = run.surfaces.sprint_runout(run.cursor.anchor, run.cursor.route, step.extra, deck_walk=step.deck_walk, descent_walk=step.descent_walk,
                                idle_contact=step.idle_contact)
    if run.travel.sprint_start is not None and step.sprint_strip is None:
        result = await brake_sprint(run)
        if result is not None:
            return result
        return RECHECK


async def choose(run: NavigationRun, step: RouteStep):
    """Bind one crossing. Only the arrival policy survives selection."""
    source, landing = run.cursor.anchor, run.cursor.route[0]
    graph = run.world.graph
    dy = landing[1] - source[1]
    mode = "normal"
    # A full observed runway through slabs/stairs can keep its speed on
    # intermediate dry platforms. Unknown geometry, actual falls, edits,
    # doors, and contact-only launches keep their specific admission.
    if (not run.world.rules._ordinary_steps_only
            and run.travel.use_ground_velocity
            and (run.reports.observed_ground is True or step.idle_contact is not None
                 and run.actor._idle_motion.contact_current(step.idle_contact))
            and not (step.deck_walk or step.water_walk or step.descent_walk)
            and step.current == run.cursor.anchor and run.unassisted_route
            and not (run.cursor.passage_pause or run.leases.opened_passages
                     or run.leases.pressure_passages or run.travel.sprint_start or run.launch.parkour_ground_cells
                     or run.goal_spec.follow_wake or run.goal_spec.pickup)
            and run.actor._standard_ground_motion(run.world.blocks)):
        cluster, platforms = tread_run(run,run.cursor.anchor,run.cursor.route,whole=True)
        if len(cluster)>1:
            return await cross_treads(run, step, cluster, platforms)

    if graph.wading_start(source):
        span = abs(source[0] - landing[0]) + abs(source[2] - landing[2])
        if not run.actor._wading_origin(graph, source) or graph.edge(source, landing) is not True:
            return run.abandon("unknown", "edge_unavailable")
        mode = "water"
        crossing = partial(cross_water, run)
    elif (dy == -1 and len(run.cursor.route) == 1
          and (run.cursor.plan.status == "found" or run.cursor.plan.shelf_exit is not None)
          and graph.shallow_arrival(source, landing) is True):
        mode = "shallow"
        crossing = partial(enter_shallows, run)
    elif graph.ladder_platform_edge(source, landing) is True:
        crossing = LadderPlatform(run).run
    elif graph.ladder_edge(source, landing) is True:
        crossing = (LadderClimb if dy > 0 else LadderDescent)(run).run
    elif run.edges.traverses(source, landing):
        return await cross_treads(run, step, traversal=True)
    elif dy and graph.uses_tread(source, landing) and isinstance(snow_step_levels(graph, source, landing), tuple):
        decision = await prepare_crossing(run, step, "tread")
        if decision is not None:
            return decision
        if run.controls.release_input:
            return await release_and_recheck(run)
        return await cross(run, "tread", cross_snow_step(run, source, landing), prefix=[landing])
    elif step.idle_contact is not None and not graph.is_door(landing) and (
            is_stair_ascent(source, landing) or dy == 1 and graph.uses_tread(source, landing)):
        return await cross_treads(run, step, [landing])
    elif step.idle_contact is not None and dy == 1:
        return await rise(run, step)
    elif (step.idle_contact is not None and _can_carry_transition(run)
          and (motion := run.edges.contact_descent(source, landing)) is not None):
        return await cross(run, "ordinary", OrdinaryCrossing(run).run(motion, landing))
    elif ((_is_gap_jump(source, landing) or dy == -1 or _is_dry_ledge_drop(source, landing)) and not graph.uses_tread(source, landing)
          and (dy == -2 and run.cursor.route.candidate.current_detour_segment
               and run.cursor.route.candidate.detour.plan.status == "partial"
               or graph.edge(source, landing, allow_ordinary=False) is not True
               or _is_gap_jump(source, landing)
               and run.actor._navigation_supported_step_start(run.world.blocks, source, landing) is not None)):
        return await ordinary_departure(run, landing)
    elif is_stair_ascent(source, landing):
        if not graph.is_door(landing):
            treads, platforms = tread_run(run, source, run.cursor.route)
            if platforms or run.reports.observed_ground is None:
                return await cross_treads(run, step, treads, platforms)
        crossing = StairAscent(run).run
    elif is_stair_ascent(landing, source):
        crossing = partial(descend_stair, run)
    elif step.tread_align or graph.uses_tread(source, landing):
        return await cross_treads(run, step)
    elif (run.edges.allows_parkour() and graph.edge(source, landing) is not True
          and (chain := run.edges.parkour_chain(source, landing)) is not None):
        mode = "flight"
        crossing = partial(ParkourChain(run).run, chain=chain)
    elif _is_gap_jump(source, landing):
        crossing = GapCrossing(run).run
    elif _is_dry_ledge_drop(source, landing):
        mode = "ledge"
        crossing = partial(descend_dry_ledge, run)
    elif run.edges.allows_parkour() and graph.parkour_edge(source, landing) is True:
        mode = "flight"
        crossing = partial(cross_parkour, run)
    elif ((span := _water_crossing_span(source, landing)) is not None
          and (not _is_lower_slab_lane(source, landing)
               or isinstance(graph._water_shore(source, landing, span), _WaterShore))):
        mode = "water"
        crossing = partial(cross_water, run)
    elif _is_lower_slab_lane(source, landing):
        continuation = run.cursor.route[1] if len(run.cursor.route) > 1 else None
        crossing = partial(SlabLane(run).run, continuation=continuation)
    elif dy > 0:
        return await rise(run, step)
    elif dy < 0:
        mode = "drop"
        crossing = partial(Descent(run).run, terminal=len(run.cursor.route) == 1, descent_footing=step.descent_walk)
    else:
        return None

    contact = step.idle_contact
    if mode in ("water", "shallow") and (contact is not None or run.travel.water_footing is not None):
        if await run.travel.pacing.finish():
            return RECHECK
        if run.controls.release_input:
            return await release_and_recheck(run)
        return await cross(run, mode, wade_from_bank(run, step, source, landing, shallow=mode == "shallow"))
    if contact is not None and not (mode == "ledge" or mode == "drop" and dy == -1
                                    and abs(source[0]-landing[0]) + abs(source[2]-landing[2]) == 1):
        return run.abandon("unknown", "landing_unconfirmed")
    decision = await prepare_crossing(run, step, mode)
    if decision is not None:
        return decision
    if mode == "flight" and not run.actor._can_plan_parkour(run.world.blocks, run.world.rules):
        # Still on the runway. Once sprint starts the flight driver owns recovery.
        run.invalidate("edge_unavailable")
        return RECHECK
    if mode in ("water", "shallow"):
        shore = (run.world.blocks.terrain.shallow_arrival(source, landing) if mode == "shallow"
                 else run.world.graph._water_shore(source, landing, span))
        if isinstance(shore, _WaterShore) and not run.planner.water_entry_fits(shore):
            run.invalidate("edge_unavailable")
            return RECHECK
    if contact is not None:
        if run.controls.release_input:
            return await release_and_recheck(run)
        return await cross(run, mode, ordinary_contact_drop(run, source, landing, contact))
    return await cross(run, mode, crossing(source, landing))


async def ordinary_departure(run, landing):
    reads = run.world.blocks.terrain_proof()
    with run.world.blocks._track_navigation_terrain(reads):
        edge = run.world.graph.ordinary_edge(run.cursor.anchor, landing, start=run.world.ordinary_departure)
    step_departure = None
    if (edge is None
            and (start := run.actor._navigation_supported_step_start(run.world.blocks, run.cursor.anchor, landing)) is not None
            and run.world.graph.supported_step_candidate(run.cursor.anchor, landing, start)):
        if await run.travel.pacing.finish():
            return RECHECK
        if run.controls.release_input:
            return await release_and_recheck(run)
        if (result := run.interrupted()) is not None:
            return result
        step_departure, edge, reads = run.edges.supported_step(run.cursor.anchor, landing)
    if not isinstance(edge, _OrdinaryEdge):
        refusal = run.walk_recovery.reject_launch(run.cursor.anchor, landing, reads, recheck_unknown=True)
        if isinstance(refusal, NavigationResult):
            return refusal
        run.invalidate("edge_unavailable")
        return RECHECK
    launch = "ordinary" if step_departure is None else (
        "supported_hop" if edge.kind == "jump" else "supported_drop")
    mode = "ordinary_gap" if _is_gap_jump(run.cursor.anchor, landing) else "ordinary"
    axial = run.cursor.anchor if edge.compact_drop else None
    return await cross(run, mode, OrdinaryCrossing(run).run(
        edge, landing, departure=step_departure, launch=launch, axial_source=axial), compact_drop=edge.compact_drop)


async def rise(run: NavigationRun, step: RouteStep):
    source, landing = run.cursor.anchor, run.cursor.route[0]
    diagonal = _is_diagonal_rise(source, landing)
    if diagonal:
        if await run.travel.pacing.finish():
            return RECHECK
        if run.controls.release_input:
            return await release_and_recheck(run)
    if (step.water_walk and step.idle_contact is None and run.unassisted_route
            and run.cursor.current_goal.fixed_walk_goal() and not run.has_passage_permissions
            and not (run.goal_spec.pickup or run.goal_spec.follow_wake)):
        if await run.travel.pacing.finish():
            return RECHECK
        if run.controls.release_input:
            return await release_and_recheck(run)
        if (result := run.interrupted()) is not None:
            return result
        step.idle_contact = run.surfaces.bank_walk_contact(source)
    edge = run.actor._proved_ascent_edge(run.world.graph, source, landing)
    departure = None
    if not isinstance(edge, _OrdinaryEdge):
        if step.idle_contact is not None:
            return run.abandon("unknown", "landing_unconfirmed")
        if ((run.unassisted_route or run.cursor.supported_detour)
                and not (run.leases.opened_passages or run.leases.pressure_passages)):
            departure = partial(run.actor._navigation_supported_ascent_start, run.world.blocks, source, landing)
            if departure() is not None:
                edge = run.actor._proved_ascent_edge(run.world.graph, source, landing, supported_ascent=True)
        if not isinstance(edge, _OrdinaryEdge):
            if diagonal:
                # The axis driver cannot prove clearance across both sides.
                return run.abandon("unknown", "edge_unavailable")
            tick = run.actor._tick
            decision = await prepare_crossing(run, step, "rise")
            if decision is not None:
                return decision
            return await cross(run, "rise", ascend(
                run, source, landing, descent_footing=step.descent_walk, transition_tick=tick))
    if await run.travel.pacing.finish():
        return RECHECK
    return await cross_rise(run, edge, landing, departure)


async def cross_rise(run, edge, landing, departure):
    return await cross(run, "supported_rise" if departure else "ordinary", OrdinaryCrossing(run).run(
        edge, landing, departure=departure, launch="supported_rise" if departure else "contact_rise"))


async def prepare_crossing(run, step, mode):
    if await run.travel.pacing.finish():
        return RECHECK
    run.travel.water_runout = None
    if (step.deck_walk or run.travel.water_footing is not None
            or (step.descent_walk and mode != "drop"
                and (mode != "rise" or run.world.graph.ascent_jump_boost != 0))):
        return run.abandon("unknown", "edge_unavailable")


async def cross_snow_step(run, source, landing):
    """Jump or descend from rest. Keep the fractional tread as the arrival reference."""
    actor, blocks = run.actor, run.world.blocks
    reads = blocks.terrain_proof()
    position = actor.input_position
    contact = actor._idle_motion.contact_at(blocks)
    if run.reports.observed_ground is False and (
        contact is None or source[1] - landing[1] != 1 or not run.unassisted_route
        or run.leases.opened_passages or run.leases.pressure_passages
    ):
        return run.abandon("unknown", "landing_unconfirmed")

    def departure():
        if (run.controls.release_input or actor.input_position is not position
                or any(run.motion.velocity) or not reads.current
                or actor._navigation_ascent_boost(blocks) != 0):
            return None
        # A false ground flag needs the still-current, settled local contact.
        pose = actor._stopped_input_pose(blocks, owner="navigation")
        if (pose is None or actor._foot_cell(position) != source
                or not run.surfaces.at_center(source, position[0], position[2])):
            return None
        return pose[2], (0., 0.)

    origin = departure()
    if origin is None:
        return run.abandon("unknown", "landing_unconfirmed")
    with blocks._track_navigation_terrain(reads):
        levels = snow_step_levels(run.world.graph, source, landing)
    if not isinstance(levels, tuple):
        return "edge_unavailable"
    edge = snow_step(run.world.graph, source, landing, levels, origin=origin[0])
    if not isinstance(edge, _OrdinaryEdge):
        return run.abandon("unknown", "edge_unavailable")
    supported = run.reports.observed_ground is None
    if edge.kind == "jump":
        launch = "supported_rise" if supported else "contact_rise"
    else:
        launch = "supported_drop" if supported else "ordinary"
    result = await OrdinaryCrossing(run).run(
        edge, landing, departure=departure, launch=launch, snow_reads=reads, contact_drop=contact)
    if result is not None:
        return result
    if (not reads.current or actor.input_position is None or actor._foot_cell(actor.input_position) != landing
            or not run.surfaces.reached_cell(landing, actor.input_position[0], actor.input_position[2])):
        return run.abandon("unknown", "position_changed")
    if supported:
        run.controls.bind_contact(actor._idle_motion.unreported_reference(
            blocks, actor._unreported_ground_pose(blocks), actor.input_position))
    if run.surfaces.tread_contact() != levels[1]:
        return run.abandon("unknown", "landing_unconfirmed")
    # A neutral braking input sent while sliding cannot confirm a stop
    # for a later action. Capture a stationary release at a terminal tread.
    if (supported and run.controls.contact is not None and run.cursor.route[-1] == landing
            and run.budget.fits(2) and not any(run.motion.velocity)):
        run.check_active()
        await run.release_frame(FrameIntent(override=MotionOverride(hold_position=True)))
        run.check_active()
        if not reads.current or run.surfaces.tread_contact() != levels[1]:
            return run.abandon("unknown", "landing_unconfirmed")


async def cross_treads(run, step, treads=None, platforms=(), *, traversal=False):
    decision = await prepare_crossing(run, step, "tread")
    if decision is not None:
        return decision
    if treads is None:
        treads, platforms = tread_run(run,run.cursor.anchor, run.cursor.route, traversal=traversal)
    finishing = (not isinstance(run.cursor.action, NavigationEdit) and run.cursor.plan is not None
                 and run.cursor.plan.status == "found" and len(treads) == len(run.cursor.route)
                 and (run.world.graph.tread_kind(treads[-1]) is not None or traversal)
                 and run.cursor.current_goal.includes_near)
    movement = TreadCrossing(run).run(run.cursor.anchor, treads, platforms=platforms,
                                      arrival_goal=run.cursor.current_goal if finishing else None, traversal=traversal)
    return await cross(run, "tread", movement, prefix=treads)
