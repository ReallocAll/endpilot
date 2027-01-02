"""Navigation lifecycle, action boundaries and domain bindings."""
from ._route_follow import parked_status
from ._route_input import _ordinary_release_seconds, _ordinary_release_ticks, release as release_route_input, send_ground_frame
from ._route_passages import passage_timeout_outcome, watch_passages
from dataclasses import dataclass, replace
import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager, closing
from fractions import Fraction
from itertools import pairwise



from ._route_contracts import _input_release_outcome
from ._route_clearance import PassageChecks



from ._route_direct import preview_window
from ._route_edges import RouteEdges
from ._route_execution import _RouteActivationStamp
from ._route_recovery import RouteRecovery, window_capabilities

from ._route_footing import SurfaceChecks



from ._route_motion import (
    _StraightWalkUnsafe,
    _WalkInterrupted,
)


from ._route_search import RouteSearch, SearchHistory, SearchJob, TerrainObservations

from ._movement_intent import FrameIntent
from ._movement_wire import InputReceipt
from ._navigation_attempt import NavigationBudget
from ._route_state import (
    EditState,
    FollowState,
    RouteTarget,
    InputState,
    JumpState,
    ReleaseGeometry, CONTROL_RELEASE,
    PassageState,
    RouteCursor,
    RouteWorld,
    TravelState,
)

from ._route_watch import _FlatRouteWatch

from .client_clock import TICK_PERIOD_NS
from .navigation import _EntityGoal, NavigationResult, NavigationRules, _matches_by_cell
from ._navigation_goals import _VisibilityBudgetExhausted, _VisibilityScanBudget
from .simulation import _REST_SPEED

from ._movement_types import (
    _NavigationMiningEvidence, _FollowTargetLost, _RouteGoalMoved, _NavigationGroundSpeedLost, _NAVIGATION_SEARCH_SLICE_NS
)


from ._route_state import RECHECK, RouteStep
from ._route_surface import recover_water_start
from ._route_execution import RouteCandidate
from ._route_admission import (
    admit as admit_route,
    recover as recover_route,
    resolve_goal,
    revalidate,
    select_plan,
)
from ._route_dispatch import advance as advance_route, choose as choose_traversal
from ._route_walk import pace as pace_walk, prepare_walk, steer as steer_walk, turn as turn_walk


@dataclass(frozen=True, slots=True)
class RouteInteractions:
    on_plan: Callable | None
    emit_event: Callable | None
    speed_start_current: Callable
    guard: object | None = None


class NavigationRun:
    """Serial owner of plan publication, invalidation, deadline and final release."""

    def __init__(self, actor, world: RouteWorld, goal_spec: RouteTarget, callbacks: RouteInteractions,
                 *, budget: NavigationBudget, plan_rules: NavigationRules, prepared, interactions):
        self.actor = actor
        self.reports = actor._reports
        self.motion = actor._motion
        self.world = world
        self.goal_spec = goal_spec
        self.budget, self.plan_rules, self.prepared = budget, plan_rules, prepared
        self.callbacks = callbacks
        self.interactions = interactions
        self.mining = _NavigationMiningEvidence()

    async def execute(self):
        self._start()
        self._bind_readers()
        try:
            result = await self._drive()
        except (Exception, asyncio.CancelledError) as error:
            self.mining.attach(error)
            if self.edits.receipts:
                error.navigation_edit_receipts = self.edits.receipts
            raise
        finally:
            self.cursor.discard_preview()
            unresolved = (self.controls.release_input or self.controls.release_sneak
                          or self.motion.unconfirmed_ground_release_tick is not None)
            if unresolved and self.dimension_is_current():
                self.actor.defer_ground_release()
            self.budget.settle_input(released=not unresolved and self.dimension_is_current())
        # Both releases are final only after all input and edit tasks drain.
        if not unresolved and self.dimension_is_current() and self.path_stop is not None:
            self.actor._idle_motion.accept_path_release(self.path_stop)
        elif (not unresolved and self.dimension_is_current() and self.travel.water_footing is not None
              and result.status in ("unknown", "unreachable", "budget") and result.reason is None
              and not self.edits.receipts and self.actor.input_position is not None and self.settled_controls()):
            self.surfaces.bank_walk_contact(self.actor._foot_cell(self.actor.input_position))
        return self.mining.outcome(_input_release_outcome(
            replace(result, edit_receipts=self.edits.receipts), unconfirmed=unresolved))

    def _start(self):
        self.inherited_sprint = self.actor._observed_sprint_speed_at is not None
        self.timeout = asyncio.timeout_at(self.budget.deadline)
        self.controls = InputState()
        self.path_stop = None
        self.travel = TravelState(
            accepted_level=self.world.start[1],
            use_ground_velocity=(
                self.reports.observed_ground is not False or self.actor._descent_has_footing(self.world.blocks, self.world.start[1])
                or self.actor._idle_motion.contact_at(self.world.blocks, self.world.start[1]) is not None
            ),
        )
        self.cursor = RouteCursor(target=self.goal_spec, emit_event=self.callbacks.emit_event)
        self.tracking = FollowState()
        self.leases = PassageState()
        self.edits = EditState()
        self._used_ascents = set()
        self.walk_recovery = RouteRecovery(self)
        self.launch = JumpState()
        self.route_observation_sequence = self.actor._positions.sequence
        self.recovered_walk_cells = set()
        self.airborne_walk_recovery = False
        self.interrupted_treads = set()
        self.ascent_grounding = None
        self.budget_arrival = False
        self.refreshed_stance_sections = set()
        self.pending_error = None
        self.observations = TerrainObservations()
        self.moving_anchors = ()
        self.world.graph.shared_passages = self.leases.shared_passages
        self.has_passage_permissions = bool(self.world.rules.allow_open_doors or self.world.rules.open_passages or self.world.rules.pressure_passages)
        if self.world.rules.pressure_passages and self.actor._supported_pressure_carpet_start(self.world.graph, self.world.start):
            self.controls.bind_contact(self.actor._idle_motion.unreported_reference(
                self.world.blocks,self.actor._unreported_ground_pose(self.world.blocks),self.actor.input_position))
        if self.callbacks.guard is not None:
            self.callbacks.guard.attach(self.cursor, self.budget, self.edits)
        self.flat_watch = _FlatRouteWatch(self.world.dimension)
        goal = self.goal_spec.goal
        self.bound_target = None
        if isinstance(goal, _EntityGoal) and self.goal_spec.pickup is None:
            if goal._checks_identity:
                self.bound_target = self.goal_spec.instances.get(goal)
            elif self.goal_spec.follow_wake is not None:
                self.bound_target = self.goal_spec.instances.get(goal.entity_id)
        self.target_check = (self.check_navigation_direction if self.bound_target is not None else
                             self.check_pickup_direction if self.goal_spec.pickup is not None else None)
        self.follow_input = self.goal_spec.follow_wake is not None or self.target_check is not None
        self.parkour_control_deadline = None if self.budget.deadline is None else self.budget.deadline - 3 * TICK_PERIOD_NS / 1e9

    async def send_input(self, intent=FrameIntent(), *, count_motion=None, ground_release=None, receipt=None):
        if self.follow_input:
            hooks = intent.hooks
            intent = replace(intent, hooks=replace(
                hooks, before_send=hooks.before_send or self.check_follow_target,
                before_direction_submit=hooks.before_direction_submit or self.target_check,
            ))
        steer = intent.steering
        moving = (bool(steer.forward or steer.backward or steer.strafe)
                  if steer.move_vector is None else max(map(abs, steer.move_vector)) > .01)
        return await self._submit_frame(intent, moving if count_motion is None else count_motion,
                                        business=True, ground_release=ground_release, receipt=receipt)

    def check_control_budget(self, until):
        if until is not None and self.budget.loop.time() >= until:
            raise _WalkInterrupted(self.outcome("budget"))

    def check_sprint_budget(self):
        # GroundRelease sends two neutral frames, or a longer coast
        # inherited from a landing. Include the next sprint impulse.
        neutral = 2
        if self.controls.geometry.direct:
            neutral = _ordinary_release_ticks(self.surfaces.horizontal_speed() + .13)
        if self.budget.remaining <= neutral:
            raise _WalkInterrupted(self.outcome("budget"))
        if self.budget.deadline is not None:
            # Allow one slot each for the direction, a late walking-speed
            # reply and link handoff. Waiting does not charge input ticks.
            self.check_control_budget(self.budget.deadline - (neutral + 3) * TICK_PERIOD_NS / 1e9)

    @asynccontextmanager
    async def control_window(self, until):
        if self.actor._stop_requested:
            raise _WalkInterrupted(self.outcome("stopped"))
        self.check_control_budget(until)
        budget = asyncio.timeout_at(until)
        operation_error = None
        try:
            async with budget:
                self.actor.route_signals.parkour_control = budget
                try:
                    yield
                except TimeoutError as error:
                    operation_error = error
                    raise
                finally:
                    self.actor.route_signals.parkour_control = None
        except TimeoutError as error:
            if error is operation_error or not budget.expired():
                raise
            status = "stopped" if self.actor._stop_requested else "budget"
            raise _WalkInterrupted(self.outcome(status)) from error

    def _check_frame_allowance(self):
        if not self.dimension_is_current():
            raise _WalkInterrupted(self.abandon("unknown", "dimension_changed"))
        if self.actor._stop_requested:
            raise _WalkInterrupted(self.outcome("stopped"))
        if self.budget.remaining <= 0 or self.expired():
            raise _WalkInterrupted(self.outcome("budget"))

    def _needs_ground_reserve(self, ground_release: ReleaseGeometry | None) -> bool:
        if self.reports.observed_ground is True:
            return self.controls.release_input and self.motion.fall_velocity is None
        # A submitted landing can retain the airborne report and its fall
        # velocity. Even the first walk input after a settled hop starts a
        # new coast on that contact. Check it only when time is short.
        return (ground_release is not None and not ground_release.ice
                and self.actor._idle_motion.contact_at(self.world.blocks) is not None)

    def _account_frame(self, check, moving, *, business, ground_release: ReleaseGeometry | None = None, receipt: InputReceipt | None = None):
        # Even a first dry tread impulse needs a release. It may start
        # from a stopped unreported contact after a long search.
        tread = (ground_release is not None and ground_release.ice is False
                 and ground_release.height is not None and ground_release.height.kind == "tread")

        def allowance():
            self._check_frame_allowance()
            # Include one possible directional impulse: this check runs before
            # the next handoff, so current speed alone underestimates its coast.
            if (moving and self.budget.deadline is not None
                    and (tread or self.budget.movement_frames_handed_off)
                    and self.unassisted_route and not self.has_passage_permissions
                    and not self.controls.geometry.ice
                    and self.motion.jump.floor is None and self.motion.pending_landing is None
                    and not self.motion.jump_was_pressed
                    and self.actor._standard_ground_motion(self.world.blocks)
                    and self.budget.deadline - self.budget.loop.time()
                    < _ordinary_release_seconds(self.surfaces.horizontal_speed() + self.actor._movement_speed)
                    and (tread or self._needs_ground_reserve(ground_release))):
                raise _WalkInterrupted(self.outcome("budget"))

        def verify(tick):
            # START itself still needs the adopted path. Its send callback
            # marks the edit submitted, so sample ownership before that call.
            holding_dig = not moving and self.edits.holding_dig
            if business:
                allowance()
            if check is not None:
                check(tick)
                if business:
                    allowance()
                    if self.target_check is not None:
                        self.target_check()
            active = self.cursor.active
            if (business and not holding_dig and active is not None
                    and active.movement_frames_at_adoption == self.budget.movement_frames_handed_off):
                reads = active.candidate.activation_reads
                if reads is not None and not reads.current:
                    raise _WalkInterrupted(self.abandon("unknown", "edge_unavailable"))

        def account(tick, displaced):
            self.path_stop = None
            if ground_release is not None and (moving or displaced or ground_release.stationary_control):
                self.controls.record_ground(ground_release)
                if ground_release.walkoff:
                    self.controls.unsettled_walkoff = (tick, self.reports.pose_generation, self.reports.teleport_pending)

        return self.budget.submission(moving, business=business, check=verify, handoff=account,
                                      receipt=receipt)

    async def start_swimming(self, directions, *, constrain_horizontal=None):
        return await self.actor._submit_swim(
            True, directions, constrain_horizontal=constrain_horizontal,
            before_send=self.check_follow_target, before_direction_submit=self.target_check,
            on_transport_send=self._account_frame(None, directions[1] > 0, business=True, ground_release=CONTROL_RELEASE),
        )

    async def release_frame(self, intent=FrameIntent(), *, count_motion=False, ground_release=None, receipt=None):
        stop = None
        if not count_motion and self.controls.contact is not None:
            stop = self.actor._idle_motion.path_release(self.world.graph, self.controls.contact)
            receipt = receipt or InputReceipt()
        tick = await self._submit_frame(intent, count_motion, business=False,
                                        ground_release=ground_release, receipt=receipt)
        if stop is not None and receipt.confirmed:
            self.path_stop = stop
        return tick

    async def _submit_frame(self, intent, moving, *, business, ground_release, receipt):
        hooks = intent.hooks
        check = hooks.on_transport_send
        if business and self.goal_spec.pickup is not None and intent.jump.jump_pressed:
            # Do not launch toward an old anchor. A live item can still
            # be pursued after the frame is rejected before handoff.
            goal = self.cursor.current_goal
            anchor = None if goal is None else goal.point
            prior = check

            def require_anchor():
                if anchor is None or self.goal_spec.pickup.anchor() != anchor:
                    self.check_follow_target()
                    raise _RouteGoalMoved

            def check(tick):
                require_anchor()
                if prior is not None:
                    prior(tick)
                    require_anchor()
        submission = self._account_frame(check, moving, business=business, ground_release=ground_release, receipt=receipt)
        return await self.actor._send_input(replace(intent, hooks=replace(hooks, on_transport_send=submission)))

    def settled_controls(self, *, sneak=False) -> bool:
        """Close the route's release intent only after the native stream has no unknown debt."""
        if not self.dimension_is_current() or self.motion.unconfirmed_ground_release_tick is not None:
            return False
        if sneak:
            self.controls.release_sneak = False
        else:
            self.controls.acknowledge_release()
        if not self.controls.release_input and not self.controls.release_sneak:
            self.budget.settle_input(released=True)
        return True

    def retain_release(self, geometry: ReleaseGeometry = CONTROL_RELEASE):
        self.controls.record_ground(geometry)

    def transfer_release(self):
        """A specialized action/lease takes responsibility for its own release;
        native unresolved transport debt is never cleared here."""
        self.controls.transfer_ground()

    def passage_release(self, needs_release: bool, geometry: ReleaseGeometry):
        # A known passage coast replaces the previous geometry even at rest.
        self.controls.record_ground(geometry)
        if not needs_release:
            self.settled_controls()

    async def drive_supported_ground(self, segment, *, releasing=False):
        """Run a geometry segment through one owner, one clock and actual submissions."""
        while True:
            if not releasing and (stop := self.interrupted()) is not None:
                return stop
            decision = await (segment.coast_step() if releasing else segment.step())
            if decision is not RECHECK:
                return decision

    async def finish_supported_frame(self, slot, receipt, *, landing=None):
        # A transport reservation is not a physical transition. The next
        # geometry decision observes the actual post-submit pose.
        if not receipt.confirmed:
            raise _StraightWalkUnsafe
        pacing = self.travel.pacing
        pacing.book_next(slot)
        if landing is not None and self.cursor.partial and pacing.has_slack(self.planner.slice_ns):
            preview_window(self, landing=landing)
        await pacing.await_next()

    async def supported_frame(self, directions, profile: FrameIntent, validate, geometry, *, bypass=False, track_walk=False):
        self._check_frame_allowance()
        receipt = InputReceipt()
        slot = await send_ground_frame(self,
            directions, profile, validate, self.travel.pacing.slot(),
            bypass=bypass, track_walk=track_walk, release_geometry=geometry, receipt=receipt,
        )
        if geometry.walkoff and receipt.confirmed:
            self.controls.unsettled_walkoff = None
        await self.finish_supported_frame(slot, receipt)
        return receipt

    def window_ready(self, candidate: RouteCandidate | None) -> bool:
        """A completed dry preview carries evidence, never authority over input."""
        return (candidate is not None and candidate.plan.status in ("found", "partial")
                and not (candidate.handoffs or candidate.descent_certificate or candidate.expected_eye is not None
                         or self.has_passage_permissions or self.leases.opened_passages or self.leases.pressure_passages)
                and candidate.activation_reads is not None and candidate.activation_reads.current)

    def remember_window(self, candidate: RouteCandidate | None) -> None:
        self.cursor.continuation = ((candidate, window_capabilities(self.actor, self.world))
                                    if self.window_ready(candidate) else None)

    def detour_current(self, path, resources=None):
        if path is not None and path.plan.status == "partial" and not path.reads.current:
            return False
        if path is None or path.edit_proof is None:
            return True
        # Resource and occupancy evidence travels across windows. The launch
        # pose does not: each segment checks its own departure.
        expected, placements = path.edit_proof
        if resources is None:
            resources = self.planner.edit_resources(self.planner.search_rules(), None)
        return path.reads.current and resources.stamp == expected and placements.current()

    def advance_detour(self):
        candidate = self.cursor.active.candidate
        path = candidate.detour
        if path is not None:
            segment = path.after(candidate.handoffs, self.world.graph)
            self.cursor.continuation = (segment, path.capabilities) if segment is not None else None

    def take_window(self, current, goal, *, resources=None, crossed_plan=None, bounds=None, start_eye=None) -> RouteCandidate | None:
        saved, self.cursor.continuation = self.cursor.continuation, None
        if saved is None:
            return None
        candidate, capabilities = saved
        plan = candidate.plan
        if (candidate.handoffs != self.edits.resume_handoffs or len(plan.nodes) < 2
                or plan.start != plan.nodes[0] or plan.goal != goal.goal
                or self.world.graph.origin != current or plan.dimension_id != self.world.dimension
                or not candidate.activation_reads.current
                or capabilities != window_capabilities(self.actor, self.world)):
            return None
        if plan.start != current:
            # A correction can skip the old seam. The paid forecast supplies
            # geometry only. Price the suffix in the new live window.
            if (bounds is None or start_eye is None or candidate.detour is not None
                    or plan.status != "found" or plan.edits or plan.passages or plan.water_turns
                    or not goal.fixed_walk_goal() or self.walk_recovery.search_filter is not None
                    or plan.nodes.count(current) != 1 or current == plan.endpoint):
                return None
            suffix = replace(plan, start=current, nodes=plan.nodes[plan.nodes.index(current):])
            return self.planner.replay_route(suffix, goal, bounds, start_eye, self._used_ascents, resources)
        if not self.detour_current(candidate.detour, resources):
            return None
        # DirectLeg checked this corridor in the recentered graph and
        # rechecked any terrain change during the crossing frame. There
        # is no yield between that check and adoption of the same plan.
        if crossed_plan is not None:
            return candidate if plan is crossed_plan else None

        # The original terrain proof covers later edges. Recheck only the
        # actual departure and any action-local exclusions acquired since
        # planning. The normal movement drivers own later transitions.
        deferred = self.walk_recovery.search_filter
        if self._used_ascents or deferred is not None:
            for edge in pairwise(plan.nodes):
                if edge in self._used_ascents or (deferred and deferred(self.world.graph, edge)):
                    return None
        with self.world.blocks._track_navigation_terrain(candidate.activation_reads):
            if self.edges.walks(current, plan.nodes[1], live_departure=True) is not True:
                return None
        return candidate

    async def activate_crossing(self, handoff, *, local_crossing):
        self.world.advance_window(handoff.stance)
        plan = handoff.plan
        continuation = None
        if local_crossing is not None and self.cursor.continuation is not None:
            continuation = self.take_window(handoff.stance, self.cursor.current_goal, crossed_plan=plan)
        if local_crossing is not None and continuation is None and len(plan.nodes) > 2:
            # Without a current continuation, commit only the verified exit.
            plan = replace(plan, status="partial", nodes=plan.nodes[:2], matches=(),
                           cost=Fraction(plan.rules.costs.walk))
        if continuation is not None:
            active = self.cursor.adopt(continuation, self.leases.opened_passages)
        else:
            active = self.cursor.adopt(RouteCandidate(plan), None, crossing=local_crossing is not None)
        if local_crossing is not None:
            if not self.cursor.consume(active, handoff.stance):
                return "position_changed"
            self.travel.cruise((self.cursor.anchor, self.cursor.route[0]))
            self.flat_watch.update(plan.nodes)
        return await self.before_first_input()

    async def settle_supported_ground(self, *, budgeted=False, force=False):
        await self.travel.pacing.finish()
        if not (force or self.controls.release_input):
            return True
        if budgeted and self.budget.remaining < 2:
            return False
        return await release_route_input(self,budgeted=budgeted)

    def start_search(self, *args, staged_window=None, **options) -> SearchJob:
        """Retire any forecast before charging a new search to this action."""
        self.cursor.discard_preview()
        history = SearchHistory(frozenset(self._used_ascents), self.walk_recovery.search_filter,
                                probe_detour=staged_window is None and self.walk_recovery.take_probe())
        steps = self.planner.live_steps(*args, history=history, staged_window=staged_window, **options)
        return SearchJob(steps, staged=staged_window is not None, detour=history.detour)

    async def search_live(self, *args, **options):
        return await self.finish_search(self.start_search(*args, **options))

    async def finish_search(self, job: SearchJob, *, parked=False) -> RouteCandidate | None:
        # A rolling exit is optional. If the preview still needs work when
        # the next input is due, stay on the verified approach. At rest a
        # parked forecast may use the remaining planning budget.
        coast_until = self.budget.loop.time() + TICK_PERIOD_NS / 1e9
        with closing(job):
            while job.advance():
                # A staged window has no authority to interrupt the live
                # certified coast. Ordinary planning relinquishes input.
                if job.staged and self.controls.release_input and (
                        self.budget.loop.time() >= coast_until
                        or not self.budget.fits(_ordinary_release_ticks(self.surfaces.horizontal_speed()) + 1)):
                    return None
                if not job.staged and self.controls.release_input:
                    await release_route_input(self, planning=True)
                    self.check_active()
                await asyncio.sleep(0)
                self.check_active()
                if self.actor.input_position is None or not self.actor._ray_pose_current:
                    raise _WalkInterrupted(self.abandon("unknown", "position_changed"))
                self.walk_recovery.note_motion()
                approach = job.staged and not parked
                if self.walk_recovery.retire_stalled_search(job.detour, approach=approach):
                    job.deferred_approach = approach
                    self.check_active()
                    return None
            return job.result

    async def select_candidate(
        self,
        current,
        goal,
        start_eye,
        bounds,
        resources,
        *,
        entry_edge,
        offset_tread,
        start_confirmed: bool,
    ) -> RouteCandidate | None:
        """Only current candidates are reusable. Frontier proposals live for one search."""
        terrain = waiting = None
        blocks = self.world.blocks

        def accept(frontier):
            nonlocal terrain, waiting
            requestable, approach = self.planner.terrain_coverage(frontier, start_confirmed=start_confirmed)
            if frontier.observation_only and (not requestable or not self.observations.allows(frontier)):
                return False
            if requestable:
                terrain = frontier
                return True
            if approach and waiting is None:
                waiting = frontier
                # A checked approach can reveal an unannounced column. For a
                # distant walk prefer making progress over exploring every
                # possible height in the unknown part of the window.
                rules = self.world.rules
                if (frontier.exit_to is not None and len(frontier.nodes) > 1
                        and rules.prefer_feasible_ordinary and not self.has_passage_permissions
                        and rules.max_digs == rules.max_placements == 0 and _matches_by_cell(goal.goal)
                        and frontier.nodes[-1] not in self.world.window_origins):
                    distance = self.world.graph._window_metric(goal, start=current)
                    return distance is not None and distance(frontier.nodes[-1]) < min(
                        distance(current), distance(self.world.graph.origin))
            return False

        enabled = self.world.window_origins is not None and blocks._has_navigation_terrain()
        proof, self.edits.replacement = self.edits.replacement, None
        if proof is None or (proof.plan.start != current
                or not self.planner.edit_proof_current(proof.stamp, goal, resources)):
            proof = None
        if proof is None and self.prepared is not None:
            prepared, self.prepared = self.prepared, None
            with blocks._track_navigation_terrain(prepared._proof.terrain):
                proof = self.planner.prepared_route(prepared, current, goal, start_eye, bounds, resources,
                                                    entry_edge=entry_edge, offset_tread=offset_tread)
        hint, self.edits.route_hint = self.edits.route_hint, None
        if proof is None and start_confirmed and entry_edge is None and not offset_tread:
            proof = self.take_window(current, goal, resources=resources, bounds=bounds, start_eye=start_eye)
            if (proof is None and hint is not None and start_eye is not None
                    and self.walk_recovery.search_filter is None and not self.has_passage_permissions):
                proof = self.planner.route_after_edit(hint, current, goal, bounds, start_eye, self._used_ascents, resources)
        else:
            self.cursor.continuation = None
        if proof is None:
            # Contact may forbid reusing a path, but a confirmed stance
            # still anchors a fresh search with its original entry check.
            if start_confirmed and not offset_tread and not self.edits.resume_handoffs and not self.has_passage_permissions:
                self.planner.recheck_window(current, goal)
            proof = await self.search_live(
                current,
                goal,
                start_eye,
                bounds,
                resources,
                entry_edge=entry_edge,
                offset_tread=offset_tread,
                resume=self.edits.resume_handoffs,
                accept_terrain=accept if enabled else None,
            )
        if proof is None:
            return None
        self.edits.resume_handoffs = ()
        plan = proof.plan
        frontier = (terrain or waiting) if plan.status == "unknown" else None
        announced = wait = False
        if frontier is not None:
            announced, wait = self.planner.terrain_coverage(frontier, start_confirmed=start_confirmed)
            if wait and not announced and len(frontier.nodes) > 1 and frontier.nodes[-1] not in self.world.window_origins:
                plan = replace(plan, status="partial", nodes=frontier.nodes, cost=frontier.cost)
        failure = proof.follow
        if (
            failure is not None
            and plan is failure.plan
            and plan.status in ("unknown", "unreachable", "range_limited")
            and failure.approach is not None
            and not (announced or wait)
        ):
            plan = failure.approach
        return replace(proof, plan=plan, frontier=frontier, announced=announced, wait_for_announcement=wait)

    def adopt(self, candidate):
        if candidate.graph is not None:
            self.world.install(candidate.graph)
        plan = candidate.plan
        if candidate.descent_certificate is not None:
            self.walk_recovery.certify(plan, *candidate.descent_certificate)
        self.leases.deferred_shared_passages.intersection_update(plan.nodes)
        self.cursor.adopt(candidate, self.leases.opened_passages)

    async def observe_candidate(
        self,
        candidate: RouteCandidate,
        current,
        goal,
        start_eye,
        *,
        actual_footing,
        edge_pose,
    ) -> bool:
        """Wait only while the same pose, goal match and window progress still justify the request."""
        frontier = candidate.frontier
        blocks = self.world.blocks
        pose = self.reports.pose_generation
        target_points = goal.moving_points()
        checked_points = target_points
        match_reads = None

        def current_frontier():
            nonlocal checked_points, match_reads
            if self.interrupted() is not None:
                return False
            if (
                self.reports.pose_generation != pose
                or self.actor.input_position is None
                or self.actor._foot_cell(self.actor.input_position) != current
                or actual_footing
                and self.actor.input_position != start_eye
            ):
                return False
            if not target_points:
                return True
            latest_goal = self.planner.resolve_search_goal(goal.goal)
            latest_points = latest_goal.moving_points()
            if latest_points == checked_points and (
                match_reads is None or match_reads.current
            ):
                return True
            match_reads = blocks.terrain_proof()
            with blocks._track_navigation_terrain(match_reads):
                if not self.planner.same_search_matches(
                    goal, latest_goal, self.world.graph, current, start_eye, edge_pose=edge_pose
                ):
                    return False
            if frontier.exit_to is not None:
                metric_goal = latest_goal.terrain_goal()
                distance = (
                    self.world.graph._window_metric(metric_goal, start=current) if metric_goal is not None else None
                )
                if distance is None or distance(frontier.exit_to) >= min(
                    distance(self.world.graph.origin), distance(current)
                ):
                    return False
            checked_points = latest_points
            return not self.expired()

        self.observations.reserve(frontier)
        return await self.actor._observe_navigation_terrain(
            blocks, frontier.sections, current_frontier, await_announcement=candidate.wait_for_announcement
        )

    def _bind_readers(self):
        self.surfaces=SurfaceChecks(actor=self.actor,reports=self.reports,motion=self.motion,world=self.world,
                                   travel=self.travel,controls=self.controls,launch=self.launch)
        self.edges=RouteEdges(actor=self.actor,world=self.world,controls=self.controls,cursor=self.cursor,
                              budget=self.budget,timeout=self.timeout,surfaces=self.surfaces)
        self.clearance=PassageChecks(actor=self.actor,world=self.world,reports=self.reports,motion=self.motion,
            has_passage_permissions=self.has_passage_permissions,
            surfaces=self.surfaces,walk_leg=self.edges.walks)
        self.planner = RouteSearch(
            actor=self.actor, world=self.world, target=self.goal_spec, budget=self.budget,
            slice_ns=_NAVIGATION_SEARCH_SLICE_NS,
            edit_resources=(self.interactions.resources if self.interactions is not None
                            and (self.world.rules.max_digs != 0 or self.world.rules.max_placements != 0) else None),
            plan_rules=self.plan_rules,
            edits=self.edits,
            visibility_standing=self.surfaces.visibility_standing,
            visibility_budget=_VisibilityScanBudget(self.world.rules.max_expansions, self.expired),
        )


    async def before_first_input(self):
        """One observer boundary for ordinary plans and direct window crossings."""
        active = self.cursor.active
        active.movement_frames_at_adoption = self.budget.movement_frames_handed_off
        callbacks = self.callbacks
        if callbacks.emit_event is None and callbacks.on_plan is None and callbacks.guard is None:
            return None
        goal = self.cursor.current_goal
        # A cooperative search can already have proved that later target
        # coordinates match the same stances. Check from that exact sample.
        points = active.candidate.verified_points or (goal.moving_points() if goal is not None else ())
        stamp = _RouteActivationStamp.capture(self.actor, self.world.blocks)
        self.cursor.report_considered(active.plan, adopted=True)
        if callbacks.on_plan is not None:
            try:
                callbacks.on_plan(active.plan)
            except (Exception, asyncio.CancelledError) as error:
                # Preserve observer failure if a deadline interrupts cleanup.
                self.pending_error = error
                raise
        if callbacks.guard is not None:
            callbacks.guard.check(adopted=True)
        # A scheduled stop must run before even a synchronous transport.
        await asyncio.sleep(0)
        if (stop := self.interrupted()) is not None:
            return stop
        if self.cursor.active is not active:
            return "position_changed"
        current = _RouteActivationStamp.capture(self.actor, self.world.blocks)
        if (reason := stamp.changed_reason(current, active.candidate.activation_reads)):
            return reason
        if not self.detour_current(active.candidate.detour):
            return "edge_unavailable"
        if points and self.planner.resolve_search_goal(goal.goal).moving_points() != points:
            return "goal_unmatched"
        return None

    def outcome(self, status, cell=None, matches=(), *, reason=None):
        restoration = self.leases.unrestored_passage
        if restoration is None and (self.leases.opened_passages or self.leases.pressure_passages):
            restoration = "passage_restore_unconfirmed"
        if restoration is not None:
            reason = reason or restoration
            if status not in ("stopped", "rejected"):
                status = "unknown"
        if reason is None and (self.airborne_walk_recovery and self.motion.unconfirmed_ground_release_tick is not None):
            reason = "input_release_unconfirmed"
        return NavigationResult(status, self.budget.submitted, self.budget.expanded, cell, matches, reason)

    def invalidate(self, reason, *, preserve_cruise=False):
        # A new target can replace the path while the current footprint still
        # straddles a cell from the previous, already checked cruise.
        if self.cursor.route is not None and (preserve_cruise or (self.goal_spec.follow_wake is not None and reason == "goal_unmatched")):
            self.travel.recenter_corridor = self.travel.last_cruise_corridor
        elif not (reason == "position_changed" and self.travel.recenter_corridor is not None
                  and self.reports.teleport_pending is None
                  and self.actor._foot_cell(self.actor.input_position) in self.travel.recenter_corridor):
            self.travel.recenter_corridor = None
        self.travel.corner_corridor = self.travel.last_cruise_corridor = None
        self.travel.water_window_approach = self.travel.edge_entry = self.travel.shore_entry = None
        self.cursor.invalidate(reason)

    def abandon(self, status, reason):
        self.invalidate(reason)
        return self.outcome(status, reason=reason)

    @property
    def unassisted_route(self) -> bool:
        """No planned edits, passage actions, terrain prefix or proof handoffs.

        A live passage lease or pending release is a separate execution constraint.
        """
        return self.cursor.movement_only and not (self.cursor.terrain_prefix or self.cursor.handoffs)

    def partial_advances(self, current_goal, endpoint):
        distance = self.world.graph._window_metric(current_goal, static_progress=True)
        if distance is None:
            return False
        if distance(endpoint) < distance(self.world.graph.origin):
            return True
        # A complete verified detour proof may authorize its exact next
        # window center, not an arbitrary backwards partial route.
        return bool(self.cursor.partial
                    and self.cursor.plan.goal == current_goal.goal and self.cursor.plan.endpoint == endpoint
                    and self.cursor.handoffs and self.cursor.handoffs[0].detour
                    and self.cursor.handoffs[0].stance == endpoint and self.handoff_open(self.cursor.handoffs[0]))

    def launched_ascent(self, source, landing):
        self._used_ascents.add((source,landing))

    def dimension_is_current(self):
        return not self.actor._changing_dimension and self.world.blocks.dimension_id == self.world.dimension and self.actor._dimension_epoch == self.world.epoch

    def handoff_open(self,handoff):
        self.world.graph.ascent_jump_boost=self.actor._navigation_ascent_boost(self.world.blocks)
        return self.edges.handoff_open(handoff)

    def expired(self):
        return self.timeout.expired() or self.budget.expired()

    def crossing_interruption(self, entry_tick):
        """Check owner loss before interpreting corrections on a committed edge."""
        stop = self.interrupted()
        if stop is None and self.reports.teleport_pending is not None and self.actor._tick > entry_tick:
            return "position_changed"
        return stop

    def check_active(self):
        if (stop := self.interrupted()) is not None:
            raise _WalkInterrupted(stop)

    def interrupted(self, *, check_deadline=True):
        if self.actor._server_disconnected:
            self.actor._raise_server_disconnected()
        if self.goal_spec.follow_wake is not None:
            self.actor._require_follow_reader()
            if self.actor._closing:
                return self.outcome("stopped")
        if not self.dimension_is_current():
            return self.abandon("unknown", "dimension_changed")
        if self.actor._stop_requested:
            return self.outcome("stopped")
        if (self.actor._navigation_ground_speed is not None
                and not self.actor._navigation_speed_walk_current(self.actor._navigation_ground_speed)):
            return self.abandon("unknown", "position_changed")
        if self.motion.unconfirmed_ground_release_tick is not None:
            status = "budget" if self.budget.remaining <= 0 or (check_deadline and self.expired()) else "unknown"
            self.invalidate("input_release_unconfirmed")
            return self.outcome(status, reason="input_release_unconfirmed")
        if self.goal_spec.pickup is not None:
            if not self.goal_spec.pickup.live():
                return self.abandon("unknown", "goal_unmatched")
        elif ((self.goal_spec.follow_wake is not None and self.actor._navigation_entity_feet(
                  self.cursor.goal, self.goal_spec.instances) is None)):
            return self.abandon("unknown", "goal_unmatched")
        self.actor._require_ground_input()
        if check_deadline and self.expired():
            return passage_timeout_outcome(self)
        return None

    def check_follow_target(self):
        if self.goal_spec.pickup is not None:
            if not self.goal_spec.pickup.live():
                raise _FollowTargetLost
        elif ((self.goal_spec.follow_wake is not None and self.goal_spec.instances[self.cursor.goal.entity_id] is None)):
            raise _FollowTargetLost

    def check_pickup_direction(self):
        # The bound actor may move on its proved support while we approach.
        # Reuse a still-valid adopted endpoint, not an old target coordinate.
        point = self.goal_spec.pickup.anchor()
        current = self.cursor.current_goal
        if point is None or current is None:
            if self.goal_spec.pickup.live() is not None:
                raise _RouteGoalMoved
            raise _FollowTargetLost
        if point == current.point:
            return
        fresh = self.planner.resolve_search_goal(current.goal)
        if fresh.point is None:
            if self.goal_spec.pickup.live() is not None:
                raise _RouteGoalMoved
            raise _FollowTargetLost
        plan = self.cursor.plan
        if (plan is not None and self.cursor.route is not None and (
                plan.status == "found" and self.world.graph.check_goal(fresh,plan.endpoint)[0] is True
                or plan.status == "partial" and self.partial_advances(fresh,plan.endpoint))
                and self.goal_spec.pickup.anchor()==fresh.point):
            self.cursor.current_goal=fresh
            return
        raise _RouteGoalMoved

    def bound_feet(self):
        entities = self.actor._entities
        target = None if entities is None else entities.actors._navigation_target(
            self.goal_spec.goal.entity_id, exclude_dead=True, expected_actor_type=self.goal_spec.goal.expected_actor_type,
            expected_player_uuid=self.goal_spec.goal.expected_player_uuid,
        )
        if target is None or target[0] is not self.bound_target:
            raise _FollowTargetLost
        return target[1]

    def check_navigation_direction(self):
        if self.bound_feet() is None and self.goal_spec.follow_wake is None:
            raise _RouteGoalMoved

    async def release_at_arrival(self, cell):
        moving = self.surfaces.horizontal_speed() >= _REST_SPEED
        if self.controls.release_input or moving or self.reports.teleport_pending is not None:
            if moving:
                self.retain_release()
            await release_route_input(self)
        self.cursor.aimed_cell = cell
        self.cursor.clear_route()

    @asynccontextmanager
    async def release_on_exit(self, *, sneak_changed=False, budgeted=False, guard=None):
        unwinding_error = False
        try:
            yield
            if not sneak_changed and self.controls.release_input and not self.controls.release_sneak:
                await self.travel.pacing.finish()
        except (Exception, asyncio.CancelledError) as error:
            unwinding_error = not isinstance(error, _VisibilityBudgetExhausted) or self.pending_error is error
            if not sneak_changed and unwinding_error and not isinstance(error, asyncio.CancelledError):
                self.pending_error = error
            raise
        finally:
            needs_release = (self.controls.release_sneak if sneak_changed else
                             self.travel.sprint_start is not None or (self.controls.release_input and not self.controls.release_sneak))
            if needs_release:
                try:
                    await release_route_input(self,sneak_changed=sneak_changed, budgeted=budgeted, guard=guard,
                                  planning=(self.cursor.route is None or self.cursor.staging_window)
                                  and guard is None and not sneak_changed,
                                  follow_budget_exit=(self.goal_spec.follow_wake is not None and self.budget.remaining <= 0 and not unwinding_error
                                                      and guard is None and not sneak_changed and not self.actor._stop_requested))
                except (Exception, asyncio.CancelledError):
                    if not unwinding_error:
                        raise

    async def _step(self):
        self.walk_recovery.note_motion()
        step = RouteStep()
        # Only a continuing phase may pass this observation to its successor.
        for phase in (admit_route, recover_route, resolve_goal, revalidate, select_plan,
                      advance_route, choose_traversal, prepare_walk):
            decision = await phase(self, step)
            if decision is not None:
                return decision
        steer = steer_walk if self.travel.use_ground_velocity or step.door_entry or step.door_exit else turn_walk
        decision = await steer(self, step)
        if decision is not None:
            return decision
        await pace_walk(self, step)
        return RECHECK

    async def _drive(self):
        # A held sneak release must still be sent after the action deadline.
        async with self.release_on_exit(sneak_changed=True):
            try:
                async with (self.timeout, self.release_on_exit(), self.flat_watch.observe(
                        self.world.blocks, active=lambda: self.cursor.route is not None,
                        accepted_level=lambda: self.travel.accepted_level), watch_passages(self)):
                    if self.world.water_start is not None and (result := await recover_water_start(self)) is not None:
                        return result
                    while True:
                        try:
                            decision = await self._step()
                        except _RouteGoalMoved:
                            self.invalidate("goal_unmatched",preserve_cruise=True)
                            if self.controls.release_input and not await release_route_input(self,budgeted=True,planning=True):
                                return self.outcome("budget")
                            continue
                        if decision is not RECHECK:
                            return decision
            except _WalkInterrupted as stop:
                return stop.result
            except _FollowTargetLost:
                return self.abandon("unknown", "goal_unmatched")
            except _NavigationGroundSpeedLost:
                return self.abandon("unknown", "position_changed")
            except _VisibilityBudgetExhausted as error:
                if self.pending_error is error:
                    raise
                return self.outcome("budget")
            except TimeoutError as error:
                if not self.timeout.expired() or self.pending_error is error:
                    raise
                if self.pending_error is not None:
                    raise self.pending_error from error
                if self.edits.edit_submitted:
                    return self.outcome("unknown")
                if self.leases.passage_arrival is not None:
                    return passage_timeout_outcome(self)
                if self.goal_spec.follow_wake is not None:
                    return parked_status(self) if self.tracking.parked else self.interrupted()
                return self.outcome("budget")
