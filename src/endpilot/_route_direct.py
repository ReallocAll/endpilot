"""Execute direct dry legs and validate their handoff into an observed route."""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import pairwise

from ._movement_intent import FrameIntent, GroundConstraints
from ._route_arrival import corrected_window
from ._route_contracts import _NO_EDIT_RESOURCES
from ._route_input import can_release_input
from ._route_motion import _direct_window_exit, _DirectWindowHandoff, _PassageRunoutBlocked, _StraightWalkUnsafe
from ._route_passages import passage_motion_released, wait_passage_frame
from ._route_recovery import window_capabilities
from ._route_search import SearchJob
from ._route_state import GroundSweep, ReleaseGeometry, RECHECK
from .navigation import Cell, FootGoal, NavigationResult
from .simulation import _REST_SPEED


def direct_exit_open(owner, window, next_window, stance, exit_cell):
    dx, dz = exit_cell[0] - stance[0], exit_cell[2] - stance[2]
    return (
        owner.world.blocks.terrain.cruise_stance(stance)
        and owner.world.blocks.terrain.cruise_stance(exit_cell)
        and window._window_handoff_open(stance, exit_cell, dx, dz, next_window=next_window)
    )

def direct_window_clear(owner, level, start, end, next_window):
    if not next_window.in_bounds((math.floor(end[0]), level, math.floor(end[1]))):
        following = _direct_window_exit(next_window, level, start, end)
        if following is None:
            return False
        stance, exit_cell, boundary = following
        axis = 0 if stance[0] != exit_cell[0] else 1
        dx, dz = boundary[0] - start[0], boundary[1] - start[1]
        distance = abs((dx, dz)[axis])
        # Leave the following window's boundary footprint to its own proof.
        scale = max(0.0, 1.0 - 0.5 / distance) if distance else 0.0
        end = start[0] + dx * scale, start[1] + dz * scale
    return owner.surfaces.direct_clear(
        level,
        *start,
        end[0] - start[0],
        end[1] - start[1],
        set(),
        in_bounds=lambda cell: owner.world.graph.in_bounds(cell) or next_window.in_bounds(cell),
    )

def _window_stance(owner, *, preview, landing=None):
    """A forecast may look beyond dry steps. Only level approaches can roll across."""
    cursor = owner.cursor
    if not cursor.partial or not cursor.route:
        return None
    # Forecast even during a single approach edge, but never start a
    # second search after this approach already tried a rolling crossing.
    if preview and cursor.active.attempted_exit is not None:
        return None
    if not preview and len(cursor.route) != 1:
        return None
    if (not owner.unassisted_route
            or owner.world.window_origins is None or cursor.passage_pause or owner.budget.remaining <= 0
            or owner.travel.sprint_start is not None or not owner.travel.use_ground_velocity
            or owner.goal_spec.pickup is not None or owner.goal_spec.follow_wake is not None
            or not cursor.current_goal.can_forecast(owner.world.graph, rolling=not preview)):
        return None
    stance = cursor.route[-1]
    if stance != cursor.plan.endpoint:
        return None
    if landing is not None:
        # The active transition owns the first edge. Forecast only from
        # its observed dry bank, never from the current in-water pose.
        if cursor.route[0] != landing:
            return None
        nodes = cursor.route
        if len(nodes) == 1:
            return stance if owner.world.blocks.terrain.cruise_stance(stance) else None
    else:
        nodes = (cursor.anchor, *cursor.route)
    if preview:
        return stance if owner.world.graph.dry_steps(nodes, level=False) else None
    if owner.world.direct_corridor(nodes):
        return stance
    return None


def window_approach(owner):
    """Only a rolling crossing needs an exit aligned with the last edge."""
    cursor = owner.cursor
    if (stance := _window_stance(owner, preview=False)) is None:
        return None
    if cursor.preview is not None and not cursor.preview.same_approach(owner):
        # A corrected approach can still use the forecast at rest.
        return None
    exit_cell = tuple(b + (b - a) for a, b in zip(cursor.anchor, stance, strict=True))
    # An adopted approach owns one rolling attempt. Unrelated terrain
    # updates cannot restart it. At rest the live search can still replan.
    if cursor.active.attempted_exit == (stance, exit_cell) or owner.world.graph.in_bounds(exit_cell):
        return None
    return stance, exit_cell


def preview_stamp(owner):
    reports = owner.reports
    return (owner.cursor.current_goal.goal, owner.world.graph.origin, owner.actor._dimension_epoch,
            reports.pose_generation, reports.teleport_pending, reports.external_motion_position_sequence,
            owner.actor._ray_pose_current,
            window_capabilities(owner.actor, owner.world), owner.actor._movement_speed)


@dataclass(slots=True)
class WindowPreview:
    """One cursor owns the only suspended search against the action budget."""

    stance: Cell
    stamp: tuple
    job: SearchJob
    correction: tuple

    def same_approach(self, owner):
        return self.correction == approach_stamp(owner)

    def rejoin(self, owner, *, endpoint):
        """A verified stop on the active suffix starts a new approach."""
        if not self.current(owner, for_stop=True):
            return False
        if not endpoint and self.job.done:
            # Only the future stance is reused. DirectLeg still verifies the
            # new line, crossing and braking strip before it can send input.
            self.correction = approach_stamp(owner)
        return True

    def current(self, owner, *, for_stop=False):
        if owner.walk_recovery.search_filter is not None or self.stamp != preview_stamp(owner):
            return False
        if self.same_approach(owner):
            return True
        # Only a completed walk proof is independent of the incoming leg.
        return (for_stop and self.job.done and owner.cursor.current_goal.fixed_walk_goal()
                and owner.window_ready(self.job.result))


def approach_stamp(owner):
    return owner.reports.last_correction_tick, owner.reports.correction_count


def preview_window(owner, *, landing=None):
    cursor = owner.cursor
    if cursor.preview is not None:
        if owner.expired() or not cursor.preview.current(owner, for_stop=True):
            cursor.discard_preview()
        else:
            cursor.preview.job.advance()
        return
    if (owner.has_passage_permissions or owner.expired()
            or owner.budget.expanded >= owner.world.rules.max_expansions
            or owner.walk_recovery.search_filter is not None):
        return
    if (stance := _window_stance(owner, preview=True, landing=landing)) is None:
        return
    if stance in owner.world.window_origins or not owner.partial_advances(cursor.current_goal, stance):
        return
    window = owner.actor._navigation_graph(owner.world.blocks, owner.world.start, owner.world.graph.rules)
    window.origin = stance
    stamp = preview_stamp(owner)
    job = owner.start_search(
        stance, cursor.current_goal, None, window.rules, _NO_EDIT_RESOURCES,
        staged_window=window, forecast=lambda: (preview_stamp(owner), approach_stamp(owner)),
    )
    cursor.preview = WindowPreview(stance, stamp, job, approach_stamp(owner))
    cursor.preview.job.advance()


async def settle_preview(owner, current) -> bool:
    """Finish a parked forecast before rebasing. Recheck arrival after yielding."""
    preview = owner.cursor.preview
    if (preview is None or preview.stance != current or not preview.current(owner, for_stop=True)
            or owner.cursor.continuation is not None):
        return False
    if not preview.job.done:
        if owner.controls.release_input or owner.controls.release_sneak or owner.expired():
            return False
        # The cursor still owns this job and the forecast still names the
        # old origin. Do not advance it or commit a handoff across an await.
        await owner.finish_search(preview.job, parked=True)
        return True
    owner.remember_window(preview.job.result)
    return False


async def claim_window(owner, approach, goal, window, crossing_clear):
    """Transfer the cursor's job once. A stale branch can spend only the remaining budget."""
    cursor = owner.cursor
    preview = cursor.preview
    cursor.staging_window = True
    try:
        if preview is not None and approach is not None and preview.stance == window.origin and preview.current(owner):
            # Do not spend the next input slot waiting for a rolling exit.
            # Keep the cursor's paid forecast for the remaining approach and
            # settle_preview, which can finish it after releasing input.
            if owner.controls.release_input and not preview.job.done:
                return None
            cursor.preview = None
            candidate = await owner.finish_search(preview.job)
            if preview.job.deferred_approach or not preview.current(owner):
                return None
            if candidate is not None and candidate.activation_reads.current:
                return candidate
            # A stale forecast used this approach's search slot. Finish
            # the verified leg before paying for a replacement that could
            # be cancelled at the very next input deadline.
            if owner.controls.release_input or owner.walk_recovery.probe_pending or not crossing_clear():
                return None
        else:
            cursor.discard_preview()
        if owner.expired() or owner.budget.expanded >= owner.world.rules.max_expansions:
            return owner.outcome("budget")
        return await owner.search_live(
            window.origin, goal, None, window.rules, _NO_EDIT_RESOURCES, staged_window=window
        )
    finally:
        cursor.staging_window = False


async def direct_window_handoff(owner, current, current_goal, destination, *, approach=None):
    x, _, z = owner.actor.input_position
    start, end = (x, z), (destination[0] + 0.5, destination[2] + 0.5)
    level = current[1]
    crossing = _direct_window_exit(owner.world.graph, level, start, end)
    if crossing is None or (approach is not None and crossing[:2] != approach):
        return None
    stance, exit_cell, _ = crossing
    metric = owner.world.graph._window_metric(current_goal, start=current)
    if (
        stance in owner.world.window_origins
        or metric is None
        or metric(stance) >= min(metric(owner.world.graph.origin), metric(current))
    ):
        return None
    next_window = owner.world.graph._with_origin(stance)

    def crossing_clear():
        return (direct_exit_open(owner, owner.world.graph, next_window, stance, exit_cell)
                and direct_window_clear(owner, level, start, end, next_window))

    if not crossing_clear():
        return None
    if owner.expired():
        return owner.outcome("budget")
    searched = await claim_window(owner, approach, current_goal, next_window, crossing_clear)
    if searched is None or isinstance(searched, NavigationResult):
        return searched
    plan = searched.plan
    if plan.status == "budget" or owner.expired():
        return owner.outcome("budget")
    if (
        plan.status not in ("found", "partial")
        or plan.edits
        or plan.passages
        or len(plan.nodes) < 2
        or plan.nodes[0] != stance
    ):
        return None
    if approach is not None:
        owner.remember_window(searched)
        if plan.nodes[1] != exit_cell:
            return None
    if not owner.world.direct_corridor(plan.nodes, local_exit=approach is not None):
        return None
    return _DirectWindowHandoff(stance, exit_cell, plan), next_window

def outside_direct_line(owner, line, x, z):
    ox, oz, dx, dz = line
    sx, sz = x - ox, z - oz
    along = sx * dx + sz * dz
    # Ignore arithmetic noise at an unchanged heading. The proposed
    # frame still uses an exact sweep from the actual feet.
    return not 0 <= along <= dx * dx + dz * dz or abs(sx * dz - sz * dx) > 1e-6 * math.hypot(dx, dz)

def direct_arrival(owner, cell, position, target, *, ice, bypass):
    x, _, z = position
    close_to_target = (
        math.hypot(target[0] - x, target[1] - z) <= 0.08
        if ice or bypass is not None
        else owner.surfaces.at_center(cell, x, z)
    )
    if ice:
        arrived = close_to_target and owner.surfaces.horizontal_speed() == 0.0
    elif bypass is None:
        arrived = owner.surfaces.reached_cell(cell, x, z)
    else:
        arrived = (
            owner.actor._foot_cell(position) == cell
            and close_to_target
            and owner.surfaces.horizontal_speed() < _REST_SPEED
        )
    return close_to_target, arrived

async def walk_direct(owner, cell, *, across_windows=False, ascent_landing=None, local_crossing=None, ice=False, bypass=None):
    return await owner.drive_supported_ground(
        DirectLeg(owner, cell, across_windows, ascent_landing, local_crossing, ice, bypass))

async def sidestep_passage(owner, obstruction):
    origin = owner.actor.input_position
    current = owner.actor._foot_cell(origin)
    dx, dz = obstruction.delta
    if (
        owner.surfaces.horizontal_speed() >= _REST_SPEED
        or not owner.surfaces.direct_grounded(current[1])
        or not (dx or dz)
    ):
        return False
    if abs(dx) > abs(dz):
        forward = math.copysign(1, dx), 0
        sides = ((0, -1), (0, 1))
    else:
        forward = 0, math.copysign(1, dz)
        sides = ((-1, 0), (1, 0))
    fx, fz = map(int, forward)
    paths = []
    for ox, oz in sides:
        side = current[0] + ox, current[1], current[2] + oz
        beyond = side[0] + fx, side[1], side[2] + fz
        if (
            not all(map(owner.world.blocks.terrain.cruise_stance, (current, side, beyond)))
            or owner.world.graph.edge(current, side) is not True
            or owner.world.graph.edge(side, beyond) is not True
        ):
            continue
        # Move sideways from the actual feet before converging on the next centre.
        target = (side[0] + 0.5 if ox else origin[0], origin[1], side[2] + 0.5 if oz else origin[2])
        farther = beyond[0] + 0.5, origin[1], beyond[2] + 0.5
        checked = set()
        if (
            not owner.surfaces.direct_clear(
                current[1], origin[0], origin[2], target[0] - origin[0], target[2] - origin[2], checked
            )
            or not owner.surfaces.direct_clear(
                current[1], target[0], target[2], farther[0] - target[0], farther[2] - target[2], checked
            )
            or owner.clearance.entity_in_passage_sweep(origin, target, include_nonplayers=True)
            or owner.clearance.entity_in_passage_sweep(target, farther, include_nonplayers=True)
        ):
            continue
        paths.append((side, target[::2]))
    if not paths:
        return False
    metric = owner.world.graph._window_metric(owner.cursor.current_goal, start=current)
    side, target = min(paths, key=lambda option: metric(option[0])) if metric is not None else paths[0]
    result = await walk_direct(owner,side, bypass=(current, target))
    if result is True:
        owner.invalidate("position_changed")
    return result


class DirectLeg:
    """Geometry of an observed dry leg; the navigation owner submits and settles it."""

    def __init__(self,owner,cell,across_windows,ascent_landing,local_crossing,ice,bypass):
        self.owner=owner
        self.cell, self.level = cell, cell[1]
        self.target = (cell[0]+.5, cell[2]+.5) if bypass is None else bypass[1]
        self.local_edge = ((bypass[0], cell) if bypass is not None else
                           None if ascent_landing is None else (ascent_landing, cell))
        self.across_windows, self.local_crossing, self.ice, self.bypass = across_windows, local_crossing, ice, bypass
        self.handoff, self.next_window = local_crossing or (None, None)
        self.bounds = self.within_verified_windows if across_windows or local_crossing is not None else None
        self.geometry = ReleaseGeometry(sweep=GroundSweep("direct",self.coast_guard),
            direct=self.local_edge is None, ice=ice, stationary_control=ice, walkoff=ice)
        self.sent = False
        self.verified_line = self.verified_revision = self.verified_pose = self.current_goal = None

    def handoff_clear(self, start):
        world, handoff = self.owner.world, self.handoff
        crossing = _direct_window_exit(world.graph, self.level, start, self.target)
        if (
            crossing is None
            or crossing[:2] != (handoff.stance, handoff.next_cell)
            or not direct_exit_open(self.owner, world.graph, self.next_window, handoff.stance, handoff.next_cell)
            or not world.direct_corridor(handoff.plan.nodes, local_exit=self.local_crossing is not None)
            or any(self.next_window.edge(a, b) is not True for a, b in pairwise(handoff.plan.nodes))
        ):
            return False
        return direct_window_clear(self.owner, self.level, start, self.target, self.next_window)

    def within_verified_windows(self, cell):
        return self.owner.world.graph.in_bounds(cell) or (self.next_window is not None and self.next_window.in_bounds(cell))

    def coast_guard(self, origin, proposal):
        self.owner.surfaces.check_direct_step(origin, proposal, self.level, in_bounds=self.bounds, ice=self.ice)
        if self.bypass is not None:
            self.owner.clearance.check_passage_runout(origin, proposal, bypass=True)

    async def settle_interrupted_exit(self, generation, release_tick):
        """A rolling handoff lost footing. Wait only for the outstanding release."""
        core = self.owner
        actor = core.actor
        if core.motion.unconfirmed_ground_release_tick is None:
            return False

        def current():
            return (core.reports.pose_generation == generation and core.reports.teleport_pending is None
                    and not actor._stop_requested and not actor._closing and not actor._server_disconnected
                    and can_release_input(core) and core.budget.fits(2)
                    and actor._positions.sequence != core.reports.external_motion_position_sequence
                    and actor._standard_ground_motion(core.world.blocks))

        def landing(cell):
            if (cell[1] == self.level and core.world.graph.in_bounds(cell)
                    and actor._navigation_start_status(core.world.graph, cell) is None):
                return cell
            return None

        # Allow up to four more server ticks for a correction delayed past
        # the neutral pair. Keep two frames in reserve for exit cleanup.
        landed = await actor._settle_unexpected_walk_correction(
            core.world.blocks, frames=min(4, core.budget.remaining - 2),
            current=current, landing=landing, send_hold=core.release_frame, release_tick=release_tick,
        )
        return landed is not None and core.settled_controls()

    async def failed(self, reason="edge_unavailable"):
        if not self.sent and reason != "goal_unmatched":
            return False
        core = self.owner
        if reason == "position_changed" and self.handoff is not None and core.actor.input_position is not None:
            landing = core.actor._foot_cell(core.actor.input_position)
            if not core.world.graph.in_bounds(landing) and corrected_window(core, landing) is not None:
                return True
        core.invalidate(reason)
        if not self.sent:
            return True
        generation, release_tick = core.reports.pose_generation, core.actor._tick
        if not await core.settle_supported_ground(budgeted=True, force=True):
            if (reason != "edge_unavailable" or self.local_crossing is None
                    or not await self.settle_interrupted_exit(generation, release_tick)):
                return core.outcome("budget")
        core.controls.retire_sweep()
        if core.budget.remaining <= 0 and self.owner.surfaces.horizontal_speed() >= _REST_SPEED:
            return core.outcome("budget")
        if self.local_edge is None and self.local_crossing is None:
            core.travel.direct_walk_failed = reason == "edge_unavailable"
        if self.bounds is not None and (core.actor.input_position is None
                or not core.world.graph.in_bounds(core.actor._foot_cell(core.actor.input_position))):
            return core.outcome("unknown")
        return True

    async def arrive(self):
        if self.local_edge is not None:
            return True
        if await self.owner.travel.pacing.finish():
            return RECHECK
        if self.ice:
            if not await self.owner.settle_supported_ground(budgeted=True, force=True):
                return self.owner.outcome("budget")
            self.owner.controls.retire_sweep()
        else:
            await self.owner.release_at_arrival(self.cell)
        return True

    async def step(self):
        core,surfaces=self.owner,self.owner.surfaces
        if self.bypass is not None and not passage_motion_released(core):
            if not await wait_passage_frame(core):
                return core.outcome("budget")
            return RECHECK
        position = core.actor.input_position
        if position is None:
            return core.abandon("unknown", "position_changed")
        if not surfaces.direct_grounded(self.level, ice=self.ice):
            return await self.failed()
        x, _, z = position
        if (not self.ice and not self.sent and self.local_edge is None and not self.across_windows
                and self.local_crossing is None and min(abs(self.target[0]-x), abs(self.target[1]-z)) <= 1e-8):
            return False
        if self.local_edge is not None and core.actor._foot_cell(position) not in self.local_edge:
            return await self.failed("position_changed")
        revision = core.world.blocks._navigation_revision
        if revision != self.verified_revision:
            if self.local_edge is not None:
                if core.world.graph.edge(*self.local_edge) is not True:
                    return await self.failed()
            elif self.local_crossing is None and not self.ice:
                self.current_goal = core.actor._navigation_goal(
                    core.world.blocks, core.cursor.goal, core.goal_spec.instances, visibility_budget=core.planner.visibility_budget)
                if core.world.graph.check_goal(self.current_goal,self.cell)[0] is not True:
                    return await self.failed("goal_unmatched")
        close, arrived = direct_arrival(core,self.cell,position,self.target,ice=self.ice,bypass=self.bypass)
        if arrived:
            return await self.arrive()
        if core.budget.remaining <= 0:
            return core.outcome("budget")
        dx, dz = self.target[0]-x, self.target[1]-z
        checked = set()
        pose = core.reports.pose_generation, core.reports.last_correction_tick
        if self.across_windows and self.handoff is None and not core.world.graph.in_bounds(self.cell):
            staged = await direct_window_handoff(core,core.actor._foot_cell(position),self.current_goal,self.cell)
            if isinstance(staged, NavigationResult):
                return staged
            if staged is None:
                return await self.failed()
            self.handoff, self.next_window = staged
        if revision != self.verified_revision or pose != self.verified_pose or outside_direct_line(core,self.verified_line,x,z):
            if not (self.handoff_clear((x, z))
                    if self.handoff else surfaces.direct_clear(self.level,x,z,dx,dz,checked,ice=self.ice)):
                return await self.failed()
            self.verified_revision, self.verified_pose, self.verified_line = revision, pose, (x,z,dx,dz)
        previous_rotation = core.actor._rotation
        if ((self.ice or isinstance(core.cursor.goal,FootGoal) and self.cell == core.cursor.goal.position
                and self.local_crossing is None and self.local_edge is None and self.handoff is None
                and core.reports.observed_ground is True) and core.actor._foot_cell(position)==self.cell and close):
            core.actor._set_facing(*previous_rotation)
            yaw = math.radians(previous_rotation[1])
            directions = core.actor._ground_target_directions(0., 0., yaw, ice_cruise=self.ice)
        else:
            # Keep the turn's strafe through a rolling exit. Pressing forward
            # again just after the pivot can trigger a double-tap sprint.
            sideways = (self.local_crossing is not None and core.travel.corner_corridor is not None
                        and not core.has_passage_permissions)
            directions = surfaces.ground_directions(dx, dz, ice=self.ice, sideways=sideways)
        if directions is None:
            core.actor.restore_heading(previous_rotation)
            return await self.failed()

        def validate(origin, proposal):
            if self.local_edge is not None and core.actor._foot_cell(proposal) not in self.local_edge:
                raise _StraightWalkUnsafe
            if self.handoff and not core.world.graph.in_bounds(core.actor._foot_cell(proposal)):
                crossing = _direct_window_exit(core.world.graph,self.level,origin[::2],proposal[::2])
                if crossing is None or crossing[:2] != (self.handoff.stance,self.handoff.next_cell):
                    raise _StraightWalkUnsafe
            surfaces.check_direct_step(origin,proposal,self.level,checked,in_bounds=self.bounds,ice=self.ice)

        # Let the existing transport guard see the live crossing before
        # committing to the next cell. Adoption still follows actual movement.
        active = core.cursor.active
        if self.handoff is not None:
            active.pending_exit = self.handoff.next_cell
        try:
            await core.supported_frame(directions, FrameIntent(ground=GroundConstraints(ice_cruise=self.ice)), validate, self.geometry,
                                              bypass=self.bypass is not None,track_walk=True)
        except _PassageRunoutBlocked:
            core.actor.restore_heading(previous_rotation)
            if self.bypass is None:
                return await self.failed()
            if not await wait_passage_frame(core,brake=self.coast_guard):
                return core.outcome("budget")
            core.travel.pacing.reset()
            return RECHECK
        except _StraightWalkUnsafe:
            core.actor.restore_heading(previous_rotation)
            return await self.failed()
        finally:
            if self.handoff is not None:
                active.pending_exit = None
        self.sent = True
        if self.handoff is None:
            return RECHECK
        if (stop := core.interrupted()) is not None:
            return stop
        position = core.actor.input_position
        if position is None:
            return await self.failed("position_changed")
        if core.world.graph.in_bounds(core.actor._foot_cell(position)):
            return RECHECK
        crossing = _direct_window_exit(core.world.graph,self.level,(x,z),position[::2])
        if (crossing is None or crossing[:2] != (self.handoff.stance,self.handoff.next_cell)
                or self.local_crossing is not None and core.actor._foot_cell(position)!=self.handoff.next_cell
                or (core.reports.pose_generation,core.reports.last_correction_tick)!=pose
                or not surfaces.direct_grounded(self.level)
                or core.world.blocks._navigation_revision!=revision and not self.handoff_clear((x, z))):
            return await self.failed("position_changed")
        crossed = self.handoff
        self.handoff = self.next_window = self.verified_revision = None
        decision = await core.activate_crossing(crossed,local_crossing=self.local_crossing)
        if isinstance(decision,NavigationResult):
            return decision
        if decision is not None:
            return await self.failed(decision)
        return True if self.local_crossing is not None else RECHECK
