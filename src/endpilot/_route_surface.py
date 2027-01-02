"""Recover in a known vertical water column at launch or before a wading exit."""

import asyncio
import math
from dataclasses import replace
from typing import NamedTuple

from ._movement_intent import FrameIntent, GroundConstraints, JumpIntent, Steering, SubmissionChecks
from ._route_input import release
from ._route_shallow import _brake_on_bank, _check_motion, _settle, enter_shallows
from ._route_motion import _WADING_FACE_INSET, _WalkInterrupted, _walking_footprint
from ._route_state import CONTROL_RELEASE, WaterStart
from ._route_water import SwimCrossing, WadingCrossing
from ._water_terrain import _UNSTABLE_WATER_FOOTING, _WadingShore, _SurfaceSwim
from .block_raycast import _float32
from .navigation import NearXZGoal, XZGoal
from .navigation_terrain_facts import is_dry_air
from .simulation import (
    _AIR_FRICTION, _GROUND_FRICTION, _ICE_RETENTION, _JUMP_GRAVITY,
    _PLAYER_HALF_WIDTH, _PLAYER_HEIGHT, _REST_SPEED,
)


def _open_column(blocks, start, top):
    x, y, z = start
    return (all(blocks.terrain.still_water((x, j, z)) is True for j in range(y, top))
            and all(is_dry_air(blocks, (x, j, z)) for j in range(top, top + 4)))


def assess_water_start(actor, graph, start, status, missing):
    """A rejected walking stance may only lack the section above the water."""
    with graph.blocks._track_missing_sections() as sections:
        surface = water_start(actor, graph, start)
    if surface is not None:
        return None, surface
    if sections:
        missing.update(sections)
        return "unknown", None
    return status, None


def _clipped_step(actor, blocks, start, top):
    """Match the wading collision inset to the wire position on a single bed face."""
    report = actor._reports.server_grounding
    if (report is None or report[1] or actor.position is None or report[2] is not actor.position
            or actor.input_position is None):
        return False
    x, y, z = start
    px, _, pz = actor.input_position
    if (_walking_footprint(y, px, pz) != {start}
            or math.dist(actor.position[::2], (px, pz)) > .001):
        return False
    face = .5 - _PLAYER_HALF_WIDTH
    for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        if abs((px - x - .5) * dx + (pz - z - .5) * dz - (face - _WADING_FACE_INSET)) > 1e-8:
            continue
        # Even the transverse coordinate is serialized as a float. A
        # residual sideways velocity may change only its discarded bits.
        if actor.position[::2] != (_float32(x + .5 + dx * face if dx else px),
                                   _float32(z + .5 + dz * face if dz else pz)):
            continue
        # A direct rise from three source blocks has a two-block face.
        # The shallow shelf above it must share this column's surface.
        if (top - y in (2, 3)
                and all(blocks._dry_full_support((x + dx, j, z + dz), excluded=_UNSTABLE_WATER_FOOTING)
                        is True for j in range(y, top - 1))
                and _open_column(blocks, (x + dx, top - 1, z + dz), top)):
            return True
    return False


def _resting_bed(actor, blocks, start):
    """A neutral water coast can retain the last fraction of the correction's velocity."""
    report = actor._reports.server_grounding
    x, y, z = start
    if (report is None or report[1] is not True or actor._reports.observed_ground is not True
            or actor._swimming is not False or report[2] is not actor.position or actor.input_position is None
            or actor._motion.velocity != (0., 0., 0.) or not -.005 <= report[3][1] <= 0.
            or max(map(abs, report[3][::2])) >= _REST_SPEED or abs(report[2][1] - 1.62 - y) > .001
            or math.dist(actor.input_position, report[2]) > .001
            or any(actor.input_position[i] != report[2][i] + report[3][i] for i in (0, 2))):
        return False
    return (all(_walking_footprint(y, p[0], p[2]) == {start} for p in (report[2], actor.input_position))
            and blocks._dry_full_support((x, y - 1, z), excluded=_UNSTABLE_WATER_FOOTING) is True
            and _open_column(blocks, start, y + 2))


def water_start(actor, graph, start):
    """Qualify a stationary horizontal origin for a liquid ascent, never a standing start."""
    rules, blocks = graph.rules, graph.blocks
    motion, reports = actor._motion, actor._reports
    if (not rules.allow_swimming or rules._ordinary_steps_only or blocks._protocol != 2259
            or not graph.allow_gap or actor._navigation_air_supply is None
            or reports.teleport_pending is not None
            or reports.unsettled_impulse_tick is not None or motion.pending_landing is not None
            or motion.jump_was_pressed or motion.jump.floor is not None
            or max(map(abs, motion.velocity[::2])) >= _REST_SPEED):
        return None
    x, _, z = start
    cx, eye, cz = actor.position
    y = math.floor(eye - 1.62 + .001)
    bed = (x, y - 1, z)
    submerged = blocks.terrain.still_water(bed) is True
    if actor.input_position != actor.position:
        if (y != start[1] or actor.input_position is None or actor.input_position[1] != eye
                or not (_resting_bed(actor, blocks, start) or any(
                    _open_column(blocks, start, top) and _clipped_step(actor, blocks, start, top)
                    for top in (y + 2, y + 3)))):
            return None
    footprint = _walking_footprint(y, cx, cz)
    if (blocks.terrain.still_water((x, y, z)) is not True
            or not (submerged or blocks._dry_full_support(bed) is True)):
        return None
    if not submerged and y == start[1] and is_dry_air(blocks, (x, y + 1, z)):
        # A descending report against the bank can stay airborne even
        # when the feet reach the shallow bed. A liquid jump needs water
        # and a clear exit. Bound the bobbing pose to the measured lower
        # quarter of the water cell and one tick of liquid acceleration.
        report = reports.server_grounding
        if (report is None or report[1] or report[2] is not actor.position or actor._swimming is not False
                or eye - 1.62 - y > .25 or not -.04 <= report[3][1] <= 0):
            return None
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            if abs((cx - x - .5) * dx + (cz - z - .5) * dz - .2) <= .001:
                # A float32 correction at the exact face may round into
                # the bank. Never excuse a second overlap at a corner.
                if footprint != {start}:
                    edge = .5 - _PLAYER_HALF_WIDTH
                    if (footprint != {start, (x + dx, y, z + dz)}
                            or (cx if dx else cz) != _float32(x + .5 + dx * edge if dx else z + .5 + dz * edge)):
                        continue
                bank = x + dx, y + 1, z + dz
                shore = graph._water_shore(start, bank, 1)
                if isinstance(shore, _WadingShore):
                    return WaterStart(y + 1, (bank, shore))
        return None
    if actor.input_position == actor.position and footprint != {(x, y, z)}:
        return None
    # Bound the unmeasured extension to five layers past the observed
    # fourteen-layer ascent. A roof or an unseen section still blocks it.
    for top in range(y + (1 if submerged else 2), y + 20):
        if not graph.in_bounds((x, top, z)):
            break
        if _open_column(blocks, (x, y, z), top):
            return WaterStart(top)
    return None


def _surface_report(run, launch_tick, top):
    correction = run.reports.server_grounding
    position = run.actor.position
    return (correction is not None and correction[0] >= launch_tick and correction[2] is position
            and position[1] - 1.62 >= top - 1)


async def recover_water_start(run):
    world = run.world
    start = world.water_start
    run.check_active()
    if start.shelf is None:
        return await _rise(run, world)
    run.walk_recovery.announce_recovery()
    if water_start(run.actor, world.graph, world.start) != start:
        return run.outcome("unknown", reason="edge_unavailable")
    landing, shore = start.shelf
    result = await WadingCrossing(run).run(world.start, landing, shore, lift=True)
    if result is None:
        world.restart_window(landing)
    return result


async def wade_from_bank(run, step, source, landing, *, shallow=False):
    """Exchange the preceding dry support for one checked entry into a new lane."""
    actor, blocks = run.actor, run.world.blocks
    position = actor.input_position
    contact, footing = step.idle_contact, run.travel.water_footing
    span = abs(landing[0] - source[0]) + abs(landing[2] - source[2])
    shore = (blocks.terrain.shallow_arrival(source, landing, in_bounds=run.world.graph.in_bounds)
             if shallow else run.world.graph._water_shore(source, landing, span))
    if (isinstance(shore, _SurfaceSwim) and shore.ice_runout and contact is not None
            and not (shallow or step.deck_walk or step.descent_walk or run.has_passage_permissions
                     or run.goal_spec.pickup or run.goal_spec.follow_wake)
            and run.unassisted_route and run.cursor.current_goal.fixed_walk_goal()):
        if not run.planner.water_entry_fits(shore):
            return run.outcome("budget")
        return await _surface_swim(run, source, landing, shore, run.reports.pose_generation, bank=contact)
    if (not isinstance(shore, _WadingShore)
            or not shallow and (shore.bend is not None or shore.depths[0] != 0)
            or step.deck_walk or step.descent_walk or not run.unassisted_route
            or not run.cursor.current_goal.fixed_walk_goal() or run.has_passage_permissions
            or run.goal_spec.pickup or run.goal_spec.follow_wake):
        return run.abandon("unknown", "edge_unavailable")

    def supported():
        if (position is None or actor.input_position is not position or actor._foot_cell(position) != source
                or run.controls.release_sneak or run.reports.teleport_pending is not None
                or run.motion.unconfirmed_ground_release_tick is not None
                or not run.surfaces.reached_cell(source, position[0], position[2])
                or blocks.terrain.cruise_stance(source) is not True):
            return False
        if contact is not None:
            return (footing is None and contact.navigation_only
                    and actor._idle_motion.contact_at(blocks, source[1]) is contact)
        return (footing is not None and run.travel.water_footing is footing
                and run.reports.observed_ground is True and run.surfaces.water_has_footing(source[1]))

    def transfer():
        if not supported():
            raise _WalkInterrupted(run.abandon("unknown", "edge_unavailable"))
        if contact is not None:
            actor._idle_motion.discard_contact(contact)
        run.travel.water_footing = None
        run.travel.water_runout = None

    if not supported():
        return run.abandon("unknown", "landing_unconfirmed")
    if shallow:
        if not run.planner.water_entry_fits(shore):
            return run.outcome("budget")
        return await enter_shallows(run, source, landing, bank=transfer)
    return await WadingCrossing(run, bank=transfer).run(source, landing, shore)


def _bed_contact(run, world, dx, dz, report):
    """Both the correction and the clipped stop must overlap the same submerged floor."""
    actor, blocks = run.actor, world.blocks
    x, y, z = start = world.start
    top = world.water_start.level
    if (blocks._protocol != 2259 or top - y != 2 or actor._swimming is not False
            or report[1] is not True or report[2] is not actor.position or run.reports.observed_ground is not True
            or actor.input_position is None or run.surfaces.horizontal_speed() != 0
            or not y - .01 <= actor.input_position[1] - 1.62 < top + 1
            or abs(report[2][1] - 1.62 - y) > .001 or not -.005 <= report[3][1] <= 0
            or not world.graph.in_bounds(start)
            or blocks._dry_full_support((x, y - 1, z), excluded=_UNSTABLE_WATER_FOOTING) is not True):
        return False
    px, _, pz = actor.input_position
    face = .5 - _PLAYER_HALF_WIDTH - _WADING_FACE_INSET
    if (abs((px - x - .5) * dx + (pz - z - .5) * dz - face) > 1e-8
            or _walking_footprint(y, px, pz) != {start}):
        return False
    cx, _, cz = report[2]
    cells = _walking_footprint(y, cx, cz)
    # Only rise vertically. Even the trailing part of the reported body
    # must have open water and headroom on the original axis.
    return (start in cells and cells <= {start, (x - dx, y, z - dz)}
            and all(world.graph.in_bounds(c) and _open_column(blocks, c, top) for c in cells))


async def cross_water(run, source, landing):
    """A stopped swimmer can clear the final submerged step on the adopted axis."""
    actor = run.actor
    generation = run.reports.pose_generation
    if source[1] == landing[1]:
        span = abs(source[0] - landing[0]) + abs(source[2] - landing[2])
        lane = run.world.graph._water_shore(source, landing, span)
        if isinstance(lane, _SurfaceSwim):
            return await _surface_swim(run, source, landing, lane, generation)
    first_tick = actor._tick
    crossing = SwimCrossing(run)
    result = await crossing.run(source, landing)
    if result != "submerged_step":
        return result
    last_push = actor._tick - 1
    if not await release(run, budgeted=True):
        return run.outcome("budget")
    _check_motion(run, generation)
    x, top, z = landing
    dx, dz = x - source[0], z - source[2]
    if dx and dz:
        return run.abandon("unknown", "edge_unavailable")
    span = abs(dx) + abs(dz)
    dx, dz = dx // span, dz // span
    if actor.input_position is None:
        return run.abandon("unknown", "edge_unavailable")
    level = actor._foot_cell(actor.input_position)[1]
    if top - level not in (2, 3):
        return run.abandon("unknown", "edge_unavailable")
    shore = crossing.shore
    width = 2 if isinstance(shore, _WadingShore) and shore.depths[-3:] == (2, 1, 1) else 1
    start = x - (width + 1) * dx, level, z - (width + 1) * dz
    graph = run.world.graph
    # Use a local datum for the column. Keep the route's original window
    # and require the same bank, even if another exit would be shorter.
    world = replace(run.world, start=start, water_start=WaterStart(top))
    # On 2259 the first correction covering the push took 22 neutral
    # inputs after release. Allow two more ticks for dispatch jitter.
    # The route budget, air and original lane remain binding throughout.
    correction_window = 24
    bed = None
    for waited in range(correction_window + 1):
        report = run.reports.server_grounding
        if width == 2:
            # A two-cell shelf can leave the last grounded report behind
            # the predicted stop. Use their shared floor for ascent only.
            if (report is None or report[0] < first_tick or not actor._water_ready()
                    or not _bed_contact(run, world, dx, dz, report)
                    or abs(actor.input_position[1] - report[2][1]) > .001):
                return run.abandon("unknown", "edge_unavailable")
            bed = report
            break
        if (actor._swimming is not False or report is None or report[1] or report[2] is not actor.position
                or not graph.in_bounds(start) or actor.input_position is None
                or actor._foot_cell(actor.input_position) != start
                or water_start(actor, graph, start) != world.water_start or not _wet_step(world, dx, dz)):
            return run.abandon("unknown", "edge_unavailable")
        if report[0] >= last_push:
            break
        air = actor._navigation_air_supply()
        if waited == correction_window or air is None or air < 80:
            return run.abandon("unknown", "edge_unavailable")
        await run.send_input()
        await asyncio.sleep(.05)
        _check_motion(run, generation)
    result = await _rise(run, world, _SurfaceLane(dx, dz, 1, True, shelf_width=width), bed=bed)
    if result is not None:
        return result
    shelf = x - width * dx, top - 1, z - width * dz
    local = graph._with_origin(shelf)
    shore = local._water_shore(shelf, landing, width)
    if not isinstance(shore, _WadingShore):
        return run.abandon("unknown", "edge_unavailable")
    return await WadingCrossing(run).run(shelf, landing, shore, graph=local)


async def _rise(run, world, step=None, *, bed=None):
    """Hold WANT_UP in the existing stream. Never turn a prediction into a stance."""
    actor = run.actor
    start, top = world.start, world.water_start.level
    y = math.floor(actor.position[1] - 1.62 + .001)
    start = (start[0], y, start[2])
    generation = run.reports.pose_generation
    launch_tick = actor._tick
    clipped = actor.input_position != actor.position
    coast = clipped and step is None and top - y == 2 and _resting_bed(actor, world.blocks, start)
    depth = top - y
    # On stock 2259 the first surface correction at depth 14 can take
    # 4.56 s. Held jump approaches .175 blocks/tick in still water
    # (_water_exit_step). Reserve six more ticks per additional layer.
    ascent_ticks = 80 if depth <= 7 else 96 + 6 * max(0, depth - 14)

    def verify(tick):
        nonlocal until
        _check_motion(run, generation)
        if depth > 14 and actor._tick == launch_tick:
            # Check again when the link takes ownership. Once submerged
            # and rising, do not abandon the ascent as air decreases.
            if not run.budget.fits(ascent_ticks + 2):
                raise _WalkInterrupted(run.outcome("budget"))
            spare = (actor._navigation_air_supply() or 0) - ascent_ticks - 80
            if spare < 0:
                raise _WalkInterrupted(run.outcome("unknown", reason="edge_unavailable"))
            # A slow handoff can consume time without sending an input.
            # Spend only surplus air, keeping the same input limit.
            until = nominal + min(20, spare) / 20
            if run.budget.deadline is not None:
                until = min(until, run.budget.deadline - .1)
        if bed is not None:
            if not _wet_step(world, step.dx, step.dz, step.shelf_width):
                raise _WalkInterrupted(run.outcome("unknown", reason="edge_unavailable"))
            report = run.reports.server_grounding
            if report is bed:
                if (_bed_contact(run, world, step.dx, step.dz, bed)
                        and (tick != launch_tick or actor._water_ready())):
                    return
                raise _WalkInterrupted(run.outcome("unknown", reason="edge_unavailable"))
            if report is None or report[0] < launch_tick or report[2] is not actor.position:
                raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))
        if coast and actor._tick == launch_tick and not _resting_bed(actor, world.blocks, start):
            raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))
        on_face = clipped and not coast and _clipped_step(actor, world.blocks, start, top)
        if clipped and not coast and not on_face and (actor.input_position is None or actor.position is None
                                        or actor.position[::2] != actor.input_position[::2]):
            raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))
        for point in (actor.position, actor.input_position):
            if (point is None or (not on_face and _walking_footprint(y, point[0], point[2]) != {start})
                    or not y - .01 <= point[1] - 1.62 < top + 1):
                raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))
        if (not _open_column(world.blocks, start, top)
                or step is not None and top - y == 3 and not _wet_step(world, step.dx, step.dz)):
            raise _WalkInterrupted(run.outcome("unknown", reason="edge_unavailable"))

    if step is None:
        run.walk_recovery.announce_recovery()
    until = nominal = run.budget.loop.time() + ascent_ticks / 20
    # A depleted launch can take about 2.5 seconds of breathing at
    # four air units per tick to regain the crossing reserve. Allow
    # that time once, only after a new correction at the surface.
    breathing = False
    for index in range(ascent_ticks + 60):
        run._check_frame_allowance()
        verify(None)
        if run.budget.loop.time() >= until or (not breathing and index >= ascent_ticks):
            break
        await run.send_input(FrameIntent(
            jump=JumpIntent(jump_pressed=True, jump_edge=index == 0, water_exit_height=top + 1.62),
            hooks=SubmissionChecks(on_transport_send=verify),
        ), count_motion=True, ground_release=CONTROL_RELEASE)
        await asyncio.sleep(.05)
        if _surface_report(run, launch_tick, top):
            if not actor._water_ready():
                if not breathing:
                    breathing = True
                    until += 3
                continue
            verify(None)
            lane = step or _exit(run)
            if lane is None:
                break
            if actor.input_position[1] >= lane.entry_height(top):
                return await _leave(run, world, lane, generation, launch_tick)
    return run.outcome("unknown", reason="stance_unavailable")


def _span(world, dx, dz, *, shift=0):
    """A straight two-deep surface lane ending in a dry cell against a solid step."""
    blocks, top = world.blocks, world.water_start.level
    x, _, z = world.start
    x, z = x - dz * shift, z + dx * shift

    def solid(cell):
        return blocks._dry_full_support(cell, excluded=_UNSTABLE_WATER_FOOTING, ordinary_friction=True) is True

    # Stay within the measured ten-second swim and include the backstop
    # in the current window. Do not infer a bank at an observation edge.
    for distance in range(min(13, world.rules.search_radius)):
        i, k = x + dx * distance, z + dz * distance
        if not all(is_dry_air(blocks, (i, top + j, k)) for j in range(3)):
            break
        if all(blocks.terrain.still_water((i, top - h, k)) is True for h in (1, 2)):
            continue
        if (distance and solid((i, top - 1, k)) and solid((i, top - 2, k))
                and all(solid((i + dx, top + j, k + dz)) for j in (-1, 0))):
            return distance
        break
    return None


def _wet_step(world, dx, dz, width=1):
    """A submerged step with a known wading exit and its dry runout."""
    x, y, z = world.start
    top = world.water_start.level
    if (y == top - 3 and world.blocks._dry_full_support(
            (x + dx, y, z + dz), excluded=_UNSTABLE_WATER_FOOTING) is not True):
        return False
    if not world.graph.in_bounds((x + (width + 2) * dx, top, z + (width + 2) * dz)):
        return False
    if not _open_column(world.blocks, (x, top - 2, z), top):
        return False
    bank = x + (width + 1) * dx, top, z + (width + 1) * dz
    shore = world.blocks.terrain.wading_exit((x + dx, top - 1, z + dz), bank)
    return isinstance(shore, _WadingShore)


class _SurfaceLane(NamedTuple):
    dx: int
    dz: int
    span: int
    wet: bool = False
    horizon: int = 0
    shelf_width: int = 1
    shift: int = 0

    def entry_height(self, top):
        # Clear the shallow floor before steering, including at dispatch.
        return top - 1 + 1.62 - .001 if self.wet else top + .1


def _exit(run):
    world = run.world
    x, _, z = world.start
    goal = run.planner.resolve_search_goal(run.goal_spec.goal)
    # Prefer an uninterrupted swim. A shelf is a separate landing one
    # step before the dry bank used to rank the available directions.
    for wet in (False, True):
        banks = []
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            if wet:
                if not _wet_step(world, dx, dz):
                    continue
                span = 2
            else:
                span = _span(world, dx, dz)
                if span is None:
                    continue
            distance = goal.progress_distance((x + span * dx, world.water_start.level, z + span * dz))
            banks.append((span, distance or 0, dx, dz))
        if banks:
            span, _, dx, dz = min(banks)
            return _SurfaceLane(dx, dz, 1 if wet else span, wet)
    # With no visible bank, only an explicit column goal gives us
    # a horizontal bearing. Never swim past its projection on this axis.
    target = goal.goal
    if not isinstance(target, (NearXZGoal, XZGoal)) or world.window_origins is None:
        return None
    top = world.water_start.level
    if not goal.progress_distance((x, top, z)):
        return None
    gx, gz = target.position
    delta, dx, dz = max((gx - x, 1, 0), (x - gx, -1, 0), (gz - z, 0, 1), (z - gz, 0, -1))
    span, wet = _water_lane(world, dx, dz, 0, delta)
    # From rest the shift takes up to three blocks of forward travel.
    # Keep a full column to align before the body can touch the lip.
    bank = span + 1
    if (not wet and 5 <= bank <= min(delta, 12, world.rules.search_radius - 1)
            and world.rules.max_digs == world.rules.max_placements == 0 and not run.has_passage_permissions):
        toward = 1 if (gz - z) * dx >= (gx - x) * dz else -1
        for shift in (toward, -toward):
            if _parallel_bank(world, dx, dz, bank, shift):
                return _SurfaceLane(dx, dz, bank, shift=shift)
    if span >= 3:
        return _SurfaceLane(dx, dz, span, wet, delta)
    return None


def _water_lane(world, dx, dz, offset, horizon):
    """Check from the last corrected column through the local braking space."""
    blocks = world.blocks
    x, _, z = world.start
    top = world.water_start.level
    limit = min(horizon, offset + min(world.rules.search_radius, 12))
    for n in range(max(0, offset - 1), limit + 1):
        i, k = x + n * dx, z + n * dz
        if not all(is_dry_air(blocks, (i, top + h, k)) for h in range(3)):
            break
        if blocks.terrain.still_water((i, top - 1, k)) is not True:
            break
        if blocks.terrain.still_water((i, top - 2, k)) is not True:
            if blocks.terrain.shallow_footing((i, top - 1, k)) is True:
                return n, True
            break
    else:
        return limit, False
    return n - 1, False


def _parallel_bank(world, dx, dz, span, shift):
    """Only sidestep a known high face, never a missing column or a shallow bed."""
    x, _, z = world.start
    wall = (x + dx * span, world.water_start.level, z + dz * span)
    return (world.blocks._dry_full_support(
                wall, excluded=_UNSTABLE_WATER_FOOTING, ordinary_friction=True) is True
            and _water_lane(world, dx, dz, 0, span) == (span - 1, False)
            and _span(world, dx, dz, shift=shift) == span)


async def _leave(run, world, lane: _SurfaceLane, generation, launch_tick):
    actor = run.actor
    top = world.water_start.level
    x, _, z = world.start
    dx, dz, span, wet, horizon, shelf_width, shift = lane
    sx, sz = -dz * shift, dx * shift
    surface = bool(horizon)
    offset = 0
    eye = top + 1.62
    floor_eye = eye - 1 if wet else eye
    heading = math.degrees(math.atan2(-dx, dz))
    landing = (x + span * dx + sx, top - 1 if wet else top, z + span * dz + sz)
    entry = actor._tick
    start = run.budget.loop.time()
    last_progress = start
    best = 0

    def distance(p):
        return dx * (p[0] - x - .5) + dz * (p[2] - z - .5)

    def side(p):
        return (shift or 1) * (dx * (p[2] - z - .5) - dz * (p[0] - x - .5))

    def aligned(p):
        if not shift:
            return abs(side(p)) <= .2
        # Both water columns are clear, but only the second has an exit.
        return (.8 if distance(p) >= span - .8 else -.2) <= side(p) <= 1.2

    def check_lane():
        if shift:
            available = actor._swimming is False and _parallel_bank(world, dx, dz, span, shift)
        elif surface:
            length, shelf = _water_lane(world, dx, dz, offset, lane.horizon)
            available = (length, shelf) == (span, wet)
        else:
            available = _wet_step(world, dx, dz, shelf_width) if wet else _span(world, dx, dz) == span
        if not available:
            raise _WalkInterrupted(run.outcome("unknown", reason="edge_unavailable"))
        for point in (actor.position, actor.input_position):
            if (point is None or not aligned(point)
                    or not -.2 <= distance(point) <= span + .201 or not eye - 2 <= point[1] < eye + 3 - _PLAYER_HEIGHT):
                raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))

    def verify(tick):
        _check_motion(run, generation)
        if shift and actor._positions.sequence != sequence:
            raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))
        check_lane()
        # Air metadata and corrections can change before the link owns the
        # first direction. Once underway use the ordinary swim reserve.
        if tick == entry:
            if not _surface_report(run, launch_tick, top) or actor.input_position[1] < lane.entry_height(top):
                raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))
            if not actor._water_ready():
                raise _WalkInterrupted(run.outcome("unknown", reason="edge_unavailable"))
        elif tick is not None:
            air = actor._navigation_air_supply()
            if air is None or air < 80:
                raise _WalkInterrupted(run.outcome("unknown", reason="edge_unavailable"))

    def constrain(origin, proposal):
        if shift:
            # Both ends of a diagonal stride must clear the high face.
            near_lip = max(distance(origin), distance(proposal)) >= span - .8
            if not aligned(proposal) or near_lip and min(side(origin), side(proposal)) < .8:
                raise _WalkInterrupted(run.outcome("unknown", reason="position_changed"))
        # Once clear of the launch column, only three cells above
        # the water are known free. Include the whole upright body.
        if proposal[1] + _PLAYER_HEIGHT >= eye + 3:
            raise _WalkInterrupted(run.outcome("unknown", reason="edge_unavailable"))
        limit = span + .2 if proposal[1] >= floor_eye - .001 else span - .8
        excess = max(0, distance(proposal) - max(distance(origin), limit))
        return proposal[0] - dx * excess, proposal[2] - dz * excess

    def support(px, pz):
        return floor_eye if (not surface or wet) and landing in _walking_footprint(landing[1], px, pz) else None

    # Two ten-second spans share one input stream. A correction on
    # the surface must confirm progress before extending the horizon.
    while run.budget.loop.time() - start < (20 if surface else 10):
        if surface and not wet:
            correction = run.reports.server_grounding
            if (correction and correction[0] >= entry and correction[2] is actor.position
                    and distance(actor.position) >= offset + 3 and actor.position[1] >= eye - 1):
                offset = int(distance(actor.position))
                span, wet = _water_lane(world, dx, dz, offset, lane.horizon)
                floor_eye = eye - 1 if wet else eye
                landing = (x + span * dx, top - 1 if wet else top, z + span * dz)
            if not wet and distance(actor.input_position) >= span - 1:
                break
        run._check_frame_allowance()
        sequence = actor._positions.sequence
        verify(None)
        now = run.budget.loop.time()
        if distance(actor.position) > best + .35:
            last_progress, best = now, distance(actor.position)
        elif now - last_progress >= 2.5:
            # Abandon thrust into a blocked lip and drain held input.
            run.walk_recovery.announce_recovery()
            break
        current = actor.input_position
        ground = run.reports.server_grounding
        contact = ground is not None and ground[0] >= entry and ground[1] and ground[2] is actor.position
        # Stock can report ground one gravity step above a dry bank.
        # Holding jump on that contact can launch the player over the
        # backstop. It suffices to release jump, never to resume walking.
        touching = (shift and contact and actor._foot_cell(ground[2]) == landing
                    and .001 <= ground[2][1] - floor_eye <= -ground[3][1] <= _JUMP_GRAVITY)
        # On a long approach the released swimmer coasts about a third
        # of a block. A later release can overshoot the shelf center.
        # A single stride from the bed can crest above the bank.
        # Leave room to coast and release jump before dry contact.
        close = span == 1 and not wet and not surface and not shift and top - world.start[1] == 2
        brake = .4 if close else .15
        braking_contact = False
        if surface:
            # Reserve three ticks for the release and the first coast
            # correction. Never start braking outside the landing cell.
            speed = max(0., dx * run.motion.velocity[0] + dz * run.motion.velocity[2])
            brake = min(.5, max(brake, 3 * speed + .04))
        if shift:
            # Air drag bounds sideways coast in still water and on the ordinary
            # bank. Aim for the stopping point, without clipping lateral motion.
            vx, _, vz = run.motion.velocity
            coast = side(current) + (vx * sx + vz * sz) / (1 - _AIR_FRICTION)
            trim = min(.95, max(-.95, 2 * (1 - coast)))
            heading = math.degrees(math.atan2(-(dx + sx * trim), dz + sz * trim))
            # Brake inside the landing cell if the last input's measured
            # velocity already carries us to the center on ordinary ground.
            along = vx * dx + vz * dz
            braking_contact = (touching and ground[0] == actor._tick - 1 and ground[2] is current and along > 0
                               and abs(distance(current) + along / (1 - _GROUND_FRICTION) - span) <= brake)
            if braking_contact:
                brake = .5
        if (not surface or wet) and distance(current) >= span - brake and current[1] >= floor_eye - .001:
            if shift and abs(coast - 1) > .2:
                return run.outcome("unknown", reason="stance_unavailable")
            first = actor._tick if touching else entry
            stopped = None
            if braking_contact:
                stopped = await _brake_on_bank(run, landing, dx, dz, generation, ground, check_lane)
            return await _settle(run, world, landing, generation, first, wet=wet,
                                 recheck=check_lane if shift else None, stopped=stopped)
        # The server may ground the front of the body before the rear
        # clears the lip. Finish that stride without starting a dry jump.
        grounded = contact and (touching or abs(actor.position[1] - floor_eye) < .001)
        crest = close and distance(current) > .45 and current[1] >= floor_eye and run.motion.velocity[1] <= 0
        actor._set_facing(0., heading)
        await run.send_input(FrameIntent(
            jump=JumpIntent(jump_pressed=not (grounded or crest), jump_edge=False, jump_surface=support,
                            water_exit_height=eye),
            steering=Steering(move_vector=(0., 1.)),
            ground=GroundConstraints(constrain_horizontal=constrain),
            hooks=SubmissionChecks(on_transport_send=verify),
        ), count_motion=True, ground_release=CONTROL_RELEASE)
        await asyncio.sleep(.05)
    return run.outcome("unknown", reason="stance_unavailable")


def _ice_exit_report(lane, landing, report, face_report, brake_tick, eye, remaining, toward, inside):
    """Match the final correction to the bank face or a descent directly over it."""
    if not all(map(math.isfinite, report[3])) or toward < 0:
        return False
    x, height, z = report[2]
    vx, vy, vz = report[3]
    if height < eye:
        return (abs(remaining) <= .001 or 0 < remaining <= toward and vy > 0
                or lane.ice_runout == 2 and face_report is report and 0 < remaining <= 1 and toward > 0)
    # The correction must already overlap the bank, with the landing
    # plane within one vertical step. Still require the full local stop.
    return (lane.bend is not None and inside(report[2]) and 0 < height - eye <= -vy
            and report[0] <= brake_tick and landing in _walking_footprint(landing[1], x, z)
            and landing in _walking_footprint(landing[1], x + vx, z + vz))


async def _surface_swim(run, source, landing, lane, generation, *, bank=None):
    """Keep the swimmer inside the verified lane and require a fresh dry landing."""
    actor, world = run.actor, run.world
    bend, span = lane.bend, lane.span
    plan = run.cursor.plan
    ice = lane.ice_runout
    coast = 0 if lane.isolated else ice

    def launchable():
        return (ice and bank.navigation_only and bank.position is actor.input_position
                and actor._idle_motion.contact_at(world.blocks, source[1]) is bank
                and actor._foot_cell(bank.position) == source and run.settled_controls()
                and run.motion.velocity == (0., 0., 0.) and not run.controls.release_sneak)

    standing = (launchable() if bank is not None else
                run.reports.observed_ground is not False and actor._at_standing_height(source[1]))
    if (not plan or bend is not None and (source, bend.corner, landing) not in plan.water_turns
            or not actor._water_ready() or not standing or run.motion.jump_was_pressed
            or run.surfaces.horizontal_speed() >= _REST_SPEED):
        return run.abandon("unknown", "edge_unavailable")
    straight = bend is None
    if straight:
        cx, level, cz = source
        bx, bz = (landing[0] - cx) // span, (landing[2] - cz) // span
        ax, az = -bz, bx
    else:
        ax, az = bend.incoming
        bx, bz = bend.outgoing
        cx, level, cz = bend.corner
    eye = level + 1.62
    face = .5 + _PLAYER_HALF_WIDTH
    end = span if straight else span - bend.offset
    entered = actor._tick
    turned = straight
    best = 0 if straight else -bend.offset
    last = run.budget.loop.time()
    reads = None

    def local(p):
        x, _, z = p
        x, z = x - cx - .5, z - cz - .5
        return ax * x + az * z, bx * x + bz * z

    def inside(p):
        u, v = local(p)
        if straight:
            return eye - 2 <= p[1] < eye + 3 - _PLAYER_HEIGHT and abs(u) <= .2 and -.2 <= v <= end + coast + .2
        # Touching the excluded column needs u >= 1.2 and v <= -1.2
        # for a 0.6-wide body. Bound the whole segment by a half-plane.
        if ice and u - v > 2.19:
            return False
        return eye - 2 <= p[1] < eye + 3 - _PLAYER_HEIGHT and (
            (-bend.offset - .2 <= u <= 0 and abs(v) <= .2)
            or max(abs(u), abs(v)) <= 2.19 or (abs(u) <= .2 and 0 <= v <= end + (ice or 1) + .2))

    face_report = None

    def verify(tick):
        nonlocal bank
        _check_motion(run, generation)
        air_ok = actor._water_ready() if tick == entered else (actor._navigation_air_supply() or 0) >= 80
        if (not reads.current or actor._swimming is not False or not air_ok
                or sequence == run.reports.external_motion_position_sequence
                or actor._positions.sequence != sequence or not inside(actor.input_position)):
            raise _WalkInterrupted(run.abandon("unknown", "edge_unavailable"))
        if bank is not None:
            if not launchable():
                raise _WalkInterrupted(run.abandon("unknown", "landing_unconfirmed"))
            if tick is not None:
                actor._idle_motion.discard_contact(bank)
                bank = None

    def coast_fits(point, velocity):
        # Bound the remaining travel even if every step retains ice momentum.
        x, _, z = point
        vx, _, vz = velocity
        stop = (x + vx / (1 - _ICE_RETENTION), eye, z + vz / (1 - _ICE_RETENTION))
        feet = x, level, z
        return (inside(stop) and end - .2 <= local(stop)[1]
                and world.blocks.terrain.level_walk_clearance(feet, (stop[0], level, stop[2])) is True)

    def support(x, z):
        return eye if landing in _walking_footprint(level, x, z) else None

    def landed(report):
        # A correction against the bank can be the last one before a
        # fully simulated exit arc. Carry support only inside this route.
        point = actor.input_position
        if (report is None or report[1] or report[0] < entered or report[2] is not actor.position
                or sequence == run.reports.external_motion_position_sequence
                or (brake_tick if ice == 2 else actor._tick) - report[0] > 32 or not reads.current or actor._positions.sequence != sequence
                or abs(local(report[2])[0]) > .2
                or report[2][1] < eye - (2 if ice else 1) or actor._swimming is not False
                or run.motion.jump.floor is not None or run.motion.velocity != (0., 0., 0.)
                or abs(point[1] - eye) > .001 or not run.settled_controls()
                or _walking_footprint(level, point[0], point[2]) != {landing}):
            return False
        remaining = end - face - local(report[2])[1]
        if ice:
            # A water correction may precede contact by a fraction of one tick.
            toward = report[3][0] * bx + report[3][2] * bz
            if not _ice_exit_report(lane, landing, report, face_report, brake_tick,
                                    eye, remaining, toward, inside):
                return False
            if (actor._tick - brake_tick < 12 or not world.blocks.terrain.ice_stance(landing)
                    or not inside(point) or actor._ordinary_prediction_pose() is None):
                return False
            if not actor._idle_motion.commit_landing_contact(
                    world.blocks, point, actor._ordinary_prediction_pose(), grounding=report, terrain=reads,
                    generation=generation, navigation_only=True):
                return False
            run.travel.land(level)
            return True
        else:
            if report[2][1] >= eye or abs(remaining) > .001:
                return False
            onward = bend.at(span + 1, level)
        run.travel.water_footing = generation, sequence, frozenset((landing, onward))
        run.travel.land(level)
        return True

    def constrain(origin, proposal):
        u, v = local(proposal)
        if not inside(proposal):
            raise _WalkInterrupted(run.abandon("unknown", "position_changed"))
        clipped = max(0., v - max(local(origin)[1], end - face - _WADING_FACE_INSET)) if proposal[1] < eye - .001 else 0.
        return proposal[0] - bx * clipped, proposal[2] - bz * clipped

    while True:
        run._check_frame_allowance()
        if ice and reads is not None and not reads.current:
            return run.abandon("unknown", "edge_unavailable")
        if reads is None or not reads.current:
            reads = world.blocks.terrain_proof()
            with world.blocks._track_navigation_terrain(reads):
                if world.graph._water_shore(source, landing, span) != lane:
                    return run.abandon("unknown", "edge_unavailable")
        sequence = actor._positions.sequence
        verify(None)
        point = actor.input_position
        u, v = local(point)
        vx, _, vz = run.motion.velocity
        along = vx * ax + vz * az
        # Record the first submitted approach to the solid face, before the
        # exit arc and the separate, neutral braking interval.
        report = run.reports.server_grounding
        if (ice == 2 and turned and report is not None and report[0] >= entered
                and 0 <= actor._tick - report[0] <= 10 and point[1] < eye
                and abs(end - face - v) <= .001 and abs(u) <= .2):
            face_report = report
        now = run.budget.loop.time()
        if u + v > best + .35:
            best, last = u + v, now
        elif now - last >= 2.5:
            run.walk_recovery.announce_recovery()
            return run.abandon("unknown", "stance_unavailable")
        if not turned and u >= -min(1.2, max(.05, 6 * along)):
            turned = True
        ready = v >= end - .12 and point[1] >= eye - .001
        if (lane.isolated or lane.dry_to_ice) and ready:
            ready = (run.motion.jump.floor is None and abs(point[1] - eye) <= .001
                     and v + (vx * bx + vz * bz) / (1 - _ICE_RETENTION) <= end + .19)
        if turned and ready:
            brake_tick = actor._tick
            if ice:
                with world.blocks._track_navigation_terrain(reads):
                    if (abs(point[1] - eye) > .001 or run.motion.jump.floor is not None
                            or not coast_fits(point, run.motion.velocity)):
                        return run.abandon("unknown", "stance_unavailable")
            return await _settle(run, world, landing, generation, entered, wet=False, bank=landed,
                                 ice_reads=reads if ice else None)
        if turned:
            side = max(-.95, min(.95, -2 * u - 9 * along))
            dx, dz = bx + side * ax, bz + side * az
        else:
            dx, dz = ax, az
        actor._set_facing(0., math.degrees(math.atan2(-dx, dz)))
        wet = point[1] < eye - .001 or (run.reports.observed_ground is False and v < end - .5)
        thrust = 1.
        if lane.isolated or ice and bend and turned:
            speed = vx * bx + vz * bz
            if v < end - face and speed > (end - v) * (1 - _ICE_RETENTION):
                thrust = .35
            # Avoid reversing against the bank during the rising part
            # of a dry-to-ice turn. Wait for the arc to descend.
            elif (lane.isolated or lane.dry_to_ice and run.motion.velocity[1] <= 0) and (
                    v >= end - face - .001 and point[1] >= eye - .001):
                # Aim to close one fifth of the remaining gap per frame.
                thrust = min(1., max(-1., (.2 * (end - v) - speed) / .02))
        await run.send_input(FrameIntent(
            jump=JumpIntent(jump_pressed=wet, jump_edge=not run.motion.jump_was_pressed,
                            water_exit_height=eye, jump_surface=support),
            steering=Steering(move_vector=(0., thrust)),
            hooks=SubmissionChecks(on_transport_send=verify),
            ground=GroundConstraints(constrain_horizontal=constrain),
        ), count_motion=True, ground_release=CONTROL_RELEASE)
        await asyncio.sleep(.05)
