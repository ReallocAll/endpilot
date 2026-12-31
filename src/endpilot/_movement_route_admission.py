"""Route Admission within one Movement input owner."""

import asyncio
from ._movement_entity_approach import PickupTarget
import math
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, nullcontext
from dataclasses import replace
from functools import partial
from time import perf_counter_ns
from typing import TYPE_CHECKING

from ._movement_intent import FrameIntent, GroundConstraints, MotionOverride, SubmissionChecks
from ._route_state import RouteTarget, RouteWorld
from ._navigation_attempt import NavigationBudget, NavigationProposal, _RouteEvidence
from ._route_contracts import _NO_EDIT_RESOURCES, _EditResources
from ._route_motion import (
    _SPRINT_RESET_TIMEOUT,
)
from .block_raycast import _float32
from .entity_view import (
    _PLAYER, _VILLAGER, _VILLAGER_CURSOR_SIZE, _player_flag, _reported_dimension, _upright_box,
)
from .entity_cursor import Box
from .navigation import (
    AllGoal,
    AnyGoal,
    BlockFaceGoal,
    Cell,
    EntityNearGoal,
    EntityVisibilityGoal,
    NavigationEvent,
    NavigationGoal,
    NavigationPlan,
    NavigationResult,
    NavigationRules,
    Point,
    _CellGoal,
    _require_goal,
)
from ._navigation_goals import PlacementProbe, _GoalState, _resolve_goal, _VisibilityScanBudget
from ._navigation_search import _parkour_candidate_search, SearchLaunch, SearchWindow
from ._navigation_graph import _StandingGraph

if TYPE_CHECKING:
    from .blocks import Blocks


from ._movement_types import (
    BlockApproach, _NavigationGroundSpeedLost, _NavigationGroundSpeed,
    _NAVIGATION_SEARCH_SLICE_NS, _WATER_MIN_AIR,
)
from ._route_action import NavigationRun, RouteInteractions
from ._route_execution import RouteGuardMonitor, selected_walk_reads


class RouteAdmission:
    def _navigation_instances(self, *goals: NavigationGoal | None) -> dict[int | EntityNearGoal, object | None]:
        """Bind visible targets before an action can queue behind other movement."""
        instances: dict[int | EntityNearGoal, object | None] = {}
        entities = self._entities
        if entities is None:
            return instances

        def bind(goal: NavigationGoal | None) -> None:
            if isinstance(goal, EntityNearGoal):
                self._navigation_entity_feet(goal, instances)
                if goal._checks_identity:
                    instances.setdefault(goal, None)
            elif isinstance(goal, EntityVisibilityGoal):
                self._navigation_entity_feet(goal.entity_id, instances)
            elif isinstance(goal, (AnyGoal, AllGoal)):
                for child in goal.goals:
                    bind(child)

        for goal in goals:
            bind(goal)
        if goals and isinstance(primary := goals[0], EntityNearGoal) and primary._checks_identity:
            # The continuous follow lifecycle uses the same bound instance to observe death.
            instances[primary.entity_id] = instances[primary]
        return instances

    def _navigation_entity_feet(
        self, entity: int | EntityNearGoal, instances: dict[int | EntityNearGoal, object | None] | None,
    ) -> Point | None:
        entities = self._entities
        if entities is None:
            return None
        guarded = isinstance(entity, EntityNearGoal) and entity._checks_identity
        entity_id = entity.entity_id if isinstance(entity, EntityNearGoal) else entity
        key = entity if guarded else entity_id
        if instances is not None and key in instances and instances[key] is None:
            return None
        if guarded:
            target = entities.actors._navigation_target(
                entity_id, exclude_dead=True, expected_actor_type=entity.expected_actor_type,
                expected_player_uuid=entity.expected_player_uuid,
            )
        else:
            target = entities.actors._navigation_target(entity_id)
        if target is None:
            return None
        instance, feet = target
        if instances is not None and instances.setdefault(key, instance) is not instance:
            return None
        return feet

    def _navigation_goal(
        self, blocks, goal: NavigationGoal, instances: dict[int | EntityNearGoal, object | None] | None = None, *,
        visibility_budget: _VisibilityScanBudget | None = None, track_terrain=False,
    ):
        if isinstance(goal, EntityNearGoal):
            return _GoalState(goal, point=self._navigation_entity_feet(goal, instances))
        if isinstance(goal, (AllGoal, AnyGoal)):
            children = tuple(self._navigation_goal(blocks, child, instances, visibility_budget=visibility_budget,
                                                   track_terrain=track_terrain) for child in goal.goals)
            return _GoalState(goal, children=children)
        return _resolve_goal(goal, blocks, lambda entity_id: self._navigation_entity_feet(entity_id, instances),
                             visibility_budget, track_terrain=track_terrain)

    def _require_follow_reader(self, failure: Exception | None = None) -> None:
        ended, cause = self.packets._reader_end_result()
        if ended and (failure is None or failure is cause):
            raise ConnectionError("packet stream closed during movement") from cause

    def _ordinary_ground_controls(self, blocks, *, owns_sneak: bool = False) -> bool:
        if (self._gap_jump_allowed is None or blocks._player_game_type != "SURVIVAL"
                or self._input_source is not None or (self._sneaking and not owns_sneak)):
            return False
        return not self._gliding_or_crawling() and self._gap_jump_allowed()

    def _standard_motion(self, blocks, *, owns_sprint: bool = False, owns_sneak: bool = False) -> bool:
        # Stock reports a 0.13 movement attribute while this action sprints.
        speed_is_standard = (math.isclose(self._movement_speed, 0.1, rel_tol=0, abs_tol=1e-6)
                             or (owns_sprint and math.isclose(self._movement_speed, 0.13, rel_tol=0, abs_tol=1e-6)))
        return speed_is_standard and self._ordinary_ground_controls(blocks, owns_sneak=owns_sneak)

    def _standard_ground_motion(self, blocks, *, owns_sneak: bool = False) -> bool:
        return (self._standard_motion(blocks, owns_sneak=owns_sneak)
                and not (self._sprint_key or self._sprinting or self._swimming or self._incompatible_pose()))

    def _navigation_speed_stance(self, blocks):
        grounding = self._reports.server_grounding
        eye = self._positions.input_origin
        flags = self.packets.protocol.binding.ActorFlags
        if (blocks._protocol != 2225 or blocks._player_game_type != "SURVIVAL"
                or self._input_source is not None or eye is None or eye != self.position
                or self._reports.observed_ground is not True or self._reports.teleport_pending is not None
                or self._motion.pending_landing is not None or self._motion.fall_velocity is not None
                or self._motion.unconfirmed_ground_release_tick is not None
                or self._motion.jump.floor is not None or self._motion.jump_was_pressed or any(self._motion.jump.sprint_extra)
                or self._positions.sequence == self._reports.external_motion_position_sequence
                or self._positions.sequence == self._ground_speed_moved_sequence
                or self._sprint_key or self._sprinting or self._swimming or self._incompatible_pose()
                or self._sneaking or self._gliding_or_crawling()
                or self._actor_flag(flags.SNEAKING) or self._actor_flag(flags.USINGITEM)
                or self._held_controls or self._move_target is not None or any(self._manual_vector or ())):
            return None
        pose = self._ground_speed_pose()
        if pose is None or not all(map(math.isfinite, eye)):
            return None
        rest = (0., 0., 0.)
        if grounding is not None and grounding[2] is self.position and grounding[:2] == (self._reports.ground_correction_tick, True):
            vx, vy, vz = grounding[3]
            if vx or vz or (vy and not math.isclose(vy, -0.0784, abs_tol=1e-6)):
                return None
            if self._motion.velocity not in (grounding[3], rest):
                return None
        else:
            teleport_rest = self._teleport_speed_rest
            if (teleport_rest is None or teleport_rest[0] != self._positions.sequence or self._motion.velocity != rest
                    or not self._ground_speed_pose_matches(teleport_rest[1], pose, same_action=False)):
                return None
        feet = (eye[0], eye[1] - 1.62, eye[2])
        if blocks.terrain.level_walk_clearance(feet, feet) is not True:
            return None
        return blocks.dimension_id, pose, self._positions.sequence, eye

    def _navigation_speed_stance_current(self, request: _NavigationGroundSpeed) -> bool:
        current = self._navigation_speed_stance(request.blocks)
        return (current is not None and current[0] == request.stance[0] and current[2:] == request.stance[2:]
                and self._ground_speed_pose_matches(request.stance[1], current[1]))

    def _navigation_speed_walk_current(self, request: _NavigationGroundSpeed) -> bool:
        return (request.confirmed and self._movement_speed_tick == request.tick
                and self._observed_sprint_speed_at is None and math.isclose(self._movement_speed, .10, abs_tol=1e-6)
                and self._navigation_speed_stance_current(request))

    async def _request_navigation_ground_speed(self, blocks, stance, *, current, budget):
        deadline = budget.deadline
        loop = asyncio.get_running_loop()
        if deadline is not None and loop.time() >= deadline:
            return "budget"
        request = self._navigation_ground_speed = _NavigationGroundSpeed(blocks, stance, self._tick)

        def check():
            if not current() or not self._navigation_speed_stance_current(request):
                raise _NavigationGroundSpeedLost

        with ExitStack() as observers:
            wake = self.route_signals.watch_packets(self.packets, observers)
            limit = loop.time() + _SPRINT_RESET_TIMEOUT
            if deadline is not None:
                limit = min(limit, deadline)
            timeout = asyncio.timeout_at(limit)
            try:
                async with timeout:
                    check()
                    await self._send_input(FrameIntent(
                        override=MotionOverride(hold_position=True),
                        ground=GroundConstraints(request_sprint_stop=True),
                        hooks=SubmissionChecks(
                            before_send=check, on_transport_send=budget.submission(False, check=lambda _: check()),
                        ),
                    ))
                    while True:
                        wake.clear()
                        check()
                        if self._navigation_speed_walk_current(request):
                            return None
                        await wake.wait()
            except _NavigationGroundSpeedLost:
                if self._server_disconnected:
                    self._raise_server_disconnected()
                return "stopped" if self._stop_requested else "unknown"
            except TimeoutError:
                if not timeout.expired():
                    raise
                return "budget" if deadline is not None and loop.time() >= deadline else "unknown"

    def _flat_cruise_motion(self, blocks, level: int) -> bool:
        if self._standard_ground_motion(blocks):
            return True
        flags = self.packets.protocol.binding.ActorFlags
        return (self._movement_speed_reported and self._speed_effect_walk_allowed is not None and blocks._protocol == 2225
                and blocks._player_game_type == "SURVIVAL" and self._input_source is None
                and self._reports.observed_ground is True and self._reports.teleport_pending is None
                and self._motion.pending_landing is None and self._at_standing_height(level, tolerance=.001)
                and not (self._sprint_key or self._sprinting or self._swimming or self._sneaking
                         or self._gliding_or_crawling() or self._observed_sprint_speed_at is not None)
                and all(self._actor_flag(flag) is False for flag in (
                    flags.RIDING, flags.SWIMMING, flags.SLEEPING, flags.GLIDING, flags.CRAWLING,
                    flags.SPRINTING, flags.SNEAKING, flags.USINGITEM,
                )) and self._speed_effect_walk_allowed(self._movement_speed))

    def _water_ready(self):
        air = None if self._navigation_air_supply is None else self._navigation_air_supply()
        return air is not None and air >= _WATER_MIN_AIR

    def _navigation_ascent_boost(self, blocks) -> int | None:
        boost = 0 if self._ascent_jump_boost is None else self._ascent_jump_boost()
        if boost and (blocks._player_game_type != "SURVIVAL" or self._input_source is not None
                      or not math.isclose(self._movement_speed, .1, rel_tol=0, abs_tol=1e-6)):
            return None
        return boost

    def _navigation_ascent_start(self, boost: int | None) -> tuple[Point, tuple[float, float]] | None:
        if not boost or self._positions.input_origin is None:
            return None
        x, eye_y, z = self._positions.input_origin
        return (x, eye_y - 1.62, z), (self._motion.velocity[0], self._motion.velocity[2])

    def _parkour_motion(self, blocks, sprint_start=None) -> bool:
        marker = self._observed_sprint_speed_at
        speed = math.isclose(self._movement_speed, .10, abs_tol=1e-6) or (
            sprint_start is not None and marker is not None and marker[1] == self._reports.pose_generation
            and marker[2] > sprint_start and math.isclose(self._movement_speed, .13, abs_tol=1e-6)
        )
        hunger = None if self._navigation_hunger is None else self._navigation_hunger()
        flags = self.packets.protocol.binding.ActorFlags
        return (blocks._protocol == 2225 and blocks._player_game_type in ("ADVENTURE", "SURVIVAL") and speed
                and hunger is not None and math.isfinite(hunger) and hunger > 6
                and self._gap_jump_allowed is not None and self._gap_jump_allowed()
                and self._input_source is None and not self._sneaking
                and not (self._swimming or self._incompatible_pose() or self._gliding_or_crawling())
                and not (self._actor_flag(flags.SNEAKING) or self._actor_flag(flags.USINGITEM))
                and (sprint_start is not None or not (self._sprint_key or self._sprinting)))

    def _navigation_graph(self, blocks, start, rules, *, pickup=None) -> _StandingGraph:
        calibrated = self._standard_ground_motion(blocks)
        return _StandingGraph(
            blocks, start, rules, allow_vertical=not (self._sprint_key or self._sneaking),
            allow_gap=calibrated, allow_stone_ledge_drop=calibrated, allow_ladder=calibrated,
            allow_lower_slab_lane=calibrated, allow_short_descent=calibrated and (pickup is None or pickup.descent),
            pickup_descent=pickup is not None and pickup.descent,
            allow_door=calibrated,
            allow_water=calibrated and rules.allow_swimming and self._water_ready(),
            grass_path_walking=partial(self._standard_ground_motion, blocks),
            carpet_walking=calibrated,
            ascent_jump_boost=self._navigation_ascent_boost(blocks),
            allow_parkour=(rules.allow_parkour and rules.allow_sprinting
                           and self._parkour_motion(blocks)),
            parkour_chains=_parkour_candidate_search(blocks),
        )

    def _search_launch(self, graph, *, start_eye, entry_edge, offset_tread, ordinary_start,
                       visibility, read_only, used_ascents=frozenset()):
        blocks = graph.blocks
        return SearchLaunch(
            placements=PlacementProbe(partial(self._navigation_placement_boxes, blocks)),
            used_ascents=used_ascents,
            start_eye=start_eye,
            entry_edge=entry_edge,
            offset_tread=offset_tread,
            ordinary_start=ordinary_start,
            supported_drop_start=(partial(self._navigation_supported_drop_start, blocks, read_only=read_only)
                                  if graph.allow_short_descent else None),
            ascent_start=self._navigation_ascent_start(graph.ascent_jump_boost),
            start_visibility_standing=visibility,
        )

    def _prepare_navigation_plan(self, blocks, goal: NavigationGoal, rules: NavigationRules, *,
                                 edit_resources: _EditResources | None = None,
                                 instances=None, expired=None):
        _require_goal(goal)
        if not isinstance(rules, NavigationRules):
            raise TypeError("expected NavigationRules")
        dimension = blocks.dimension_id
        public_rules = rules._bind_dimensions(dimension)
        rules = public_rules._resolve_dimensions(dimension)
        if self._closing:
            raise ConnectionError("movement is closed")
        if not self._can_send_input or not self._ray_pose_current:
            return NavigationPlan(goal, public_rules, dimension, None, "unknown")
        start = self._foot_cell(self._positions.input_origin)
        self._require_ground_input()
        if rules.step_regions:
            x, y, z = self._positions.input_origin
            if not rules._region_entry((x, y - 1.62, z), start):
                return NavigationPlan(goal, public_rules, dimension, start, "unreachable")
        graph = self._navigation_graph(blocks, start, rules)
        start_status = self._navigation_start_status(graph, start)
        if start_status is not None:
            return NavigationPlan(goal, public_rules, dimension, start, start_status)
        _, edge_pose = self._navigation_walk_stance(graph, start)
        offset_tread = edge_pose and self._navigation_offset_tread(graph, start)
        resources = (edit_resources(rules, None) if edit_resources is not None
                     and (rules.max_digs != 0 or rules.max_placements != 0) else _NO_EDIT_RESOURCES)
        current_goal = self._navigation_goal(blocks, goal, instances,
                                             visibility_budget=_VisibilityScanBudget(rules.max_expansions, expired))
        contact_entry = self._navigation_contact_entry(graph, start, current_goal, edge_pose)
        entry_edge = (partial(self._navigation_entry_edge, graph, self._positions.input_origin, start, offset_tread=offset_tread)
                      if contact_entry else None)
        actual_feet = (contact_entry or graph.tread_kind(start) is not None or self._navigation_traversal_pose(graph, start))
        options = dict(
            limit=rules.max_expansions,
            launch=self._search_launch(
                graph, start_eye=self._positions.input_origin if actual_feet else None,
                entry_edge=entry_edge, offset_tread=offset_tread, read_only=True,
                ordinary_start=partial(self._navigation_ordinary_start, blocks),
                visibility=partial(self._navigation_visibility_standing, supported_blocks=blocks),
            ),
            resources=resources.permitted(),
            window=SearchWindow(window_origins=frozenset({start})),
        )
        return graph, start, current_goal, public_rules, resources, options

    def plan_navigation(self, blocks, goal: NavigationGoal, rules: NavigationRules, *,
                        edit_resources: _EditResources | None = None) -> NavigationPlan:
        prepared = self._prepare_navigation_plan(blocks, goal, rules, edit_resources=edit_resources)
        if isinstance(prepared, NavigationPlan):
            return prepared
        graph, start, current_goal, public_rules, _, options = prepared
        plan = graph.plan(start, current_goal, **options)
        return plan if graph.rules is public_rules else replace(plan, rules=public_rules)

    def _prepared_route_idle(self, *, owned=False):
        """A new explicit plan may use a completed stop, never an active or
        unresolved stop. Holding the new owner's lock is not starting input."""
        return (self._action_lock.locked() == owned and self._active_done is None
                and self._motion.unconfirmed_ground_release_tick is None
                and not self._held_controls and self._manual_vector is None
                and self._move_target is None
                and (not self._stop_requested or (
                    self._completed_stop_pose == self._stop_pose_stamp()
                    and self._stationary_motion())))

    def _planning_pose(self, blocks, rules, *, owned=False, visibility=None):
        if (self._server_disconnected or not self._can_send_input or not self._ray_pose_current
                or self.packets._reader_end_result()[0]
                or self._entities is not None and self._entities.vehicle() is not None):
            return None
        ordinary_pose = self._ordinary_prediction_pose()
        standard_ground = self._standard_ground_motion(blocks)
        if not rules.allow_swimming and standard_ground:
            ordinary_pose = self._dry_prediction_pose(ordinary_pose)
        # Separate report freshness from physical launch facts. Accepted corrections
        # and origin changes remain visible even after returning to the same cell.
        reports = self._reports
        launch = (
                blocks.dimension_id, self._dimension_epoch, reports.pose_generation,
                reports.prediction_pose_revision, self._positions.origin_revision,
                reports.last_correction_tick, self._motion_attempts,
                self._positions.input_origin, self._motion.velocity, self._reports.observed_ground,
                self._reports.teleport_pending, ordinary_pose, self._motion.jump.floor,
                self._movement_speed, self._navigation_visibility_standing(supported_blocks=blocks)
                if visibility is None else visibility, self._action_lock.locked() != owned,
                self._sprint_key, self._sneaking, standard_ground,
                self._navigation_ascent_boost(blocks), self._water_ready() if rules.allow_swimming else None,
                self._parkour_motion(blocks) if rules.allow_parkour and rules.allow_sprinting else None,
                self._navigation_ordinary_start(blocks), self._motion.unconfirmed_ground_release_tick,
                reports.external_motion_position_sequence, self._awaiting_dismount_pose,
                self._idle_motion.contact is not None, self._motion.predicted_jump is not None,
                self._motion.predicted_descent is not None)
        return launch, self._positions.sequence, reports.correction_count

    def _same_level_launch(self, blocks, plan, previous, current):
        """Only an unstarted ordinary walk can survive a report-only update."""
        launch, sequence, _ = previous
        if (current is None or current[0] != launch or not plan.rules._ordinary_steps_only
                or self._motion.fall_velocity is not None or self._motion.has_release_prediction
                or self._reports.observed_ground is not True or self._reports.unsettled_impulse_tick is not None
                or self._observed_sprint_speed_at is not None or self.position != self.input_position):
            return False
        # Older corrections increment the diagnostic count without changing
        # last_correction_tick. Never transfer authority across a real correction.
        # With multiple unexamined reports the last one cannot exclude a
        # transient loss of footing.
        if current[1] != sequence and (
                current[1] != sequence + 1
                or self.position_observation.source not in ("ServerPlayerPostMovePosition", "MovePlayer")):
            return False
        pose = self._stationary_interaction_pose(blocks, navigation_owned=self._active_done is not None)
        return (pose is not None and all(cell[1] == plan.start[1] for cell in plan.nodes)
                and blocks.terrain.level_walk_clearance(pose[2], pose[2]) is True)

    async def plan_navigation_async(self, blocks, goal: NavigationGoal, rules: NavigationRules, *,
                                    edit_resources: _EditResources | None = None,
                                    timeout: float | None = None, guard=None) -> NavigationPlan:
        if guard is not None and not callable(guard):
            raise TypeError("planning guard must be callable")
        if timeout is not None and not 0 <= timeout < math.inf:
            raise ValueError("timeout must be finite and nonnegative")
        deadline = None if timeout is None else asyncio.get_running_loop().time()+timeout
        proposal = await self._cooperative_navigation_plan(
            blocks,goal,rules,edit_resources=edit_resources,deadline=deadline,planning_guard=guard)
        return proposal.plan

    async def _cooperative_navigation_plan(self, blocks, goal, rules, *, edit_resources=None, deadline=None,
                                           budget: NavigationBudget | None = None, planning_guard=None) -> NavigationProposal:
        """One read-only search; only an explicit attempt receives a live proof."""
        _require_goal(goal)
        loop = asyncio.get_running_loop()

        def expired():
            return deadline is not None and loop.time() >= deadline

        issue_proof = budget is not None
        budget = budget or NavigationBudget(allowance=0, deadline=deadline)
        before = budget.expanded
        reads = blocks.terrain_proof()
        instances = self._navigation_instances(goal)
        with blocks._track_navigation_terrain(reads):
            prepared = self._prepare_navigation_plan(
                blocks, goal, rules, edit_resources=edit_resources, instances=instances,
                expired=expired)
        if isinstance(prepared, NavigationPlan):
            return NavigationProposal(prepared, None)
        graph, start, current_goal, public_rules, resources, options = prepared
        dimension = blocks.dimension_id
        def incomplete(status, reason=None):
            plan = NavigationPlan(goal, public_rules, dimension, start, status, expanded=budget.expanded - before)
            return NavigationProposal(plan, None, reason)

        with blocks._track_navigation_terrain(reads):
            pose = self._planning_pose(blocks, rules)
        if pose is None:
            return incomplete("unknown")
        stop_state = self._stop_requested, self._completed_stop_pose
        launch = options["launch"]
        initial = (reads.fork_reads() if issue_proof and isinstance(goal, _CellGoal)
                   and launch.entry_edge is None and launch.start_eye is None and not launch.offset_tread else None)
        points = current_goal.moving_points()
        check_resources = edit_resources is not None and (graph.rules.max_digs != 0 or graph.rules.max_placements != 0)
        slice_end = perf_counter_ns() + _NAVIGATION_SEARCH_SLICE_NS
        steps = graph._plan_steps(start, current_goal, **options, expired=expired,
                                  should_pause=lambda: perf_counter_ns() >= slice_end)
        with closing(budget.track_search(steps)) as search:
            while True:
                if expired():
                    return incomplete("budget")
                if planning_guard is not None and planning_guard() is not True:
                    return incomplete("unknown", "guard_or_session_changed")
                try:
                    with blocks._track_navigation_terrain(reads), blocks._cache_navigation_blocks():
                        next(search)
                except StopIteration as done:
                    plan = done.value
                    if expired():
                        return incomplete("budget")
                    if graph.rules is not public_rules:
                        plan = replace(plan, rules=public_rules)
                    if not issue_proof or plan.status != "found":
                        return NavigationProposal(plan, None)
                    if (not plan.nodes or plan.edits or plan.passages or instances or points
                            or not graph.rules.max_digs == graph.rules.max_placements == 0):
                        return NavigationProposal(plan, None, "not_static_readonly_route")
                    reads = selected_walk_reads(graph, current_goal, plan, initial, reads, expired) or reads
                    if expired():
                        return incomplete("budget")
                    proof = _RouteEvidence(blocks, reads, pose, launch.entry_edge is not None,
                                           launch.offset_tread, stop_state)
                    failure = proof.invalidated_by(self, blocks, rules, phase="prepared", plan=plan)
                    if failure is None:
                        return NavigationProposal(plan, proof)
                    reason = ("input_owner_or_release_pending" if failure in ("owner", "stop")
                              else "prepared_route_invalid")
                    return NavigationProposal(plan, None, reason)
                await asyncio.sleep(0)
                if expired():
                    return incomplete("budget")
                with blocks._track_navigation_terrain(reads):
                    if not reads.current or self._planning_pose(blocks, rules) != pose:
                        return incomplete("unknown")
                    if points and self._navigation_goal(blocks, goal, instances).moving_points() != points:
                        return incomplete("unknown")
                    if check_resources and edit_resources(graph.rules, None).stamp != resources.stamp:
                        return incomplete("unknown")
                    if not options["launch"].placements.current():
                        return incomplete("unknown")
                slice_end = perf_counter_ns() + _NAVIGATION_SEARCH_SLICE_NS

    def _navigation_placement_boxes(self, blocks: "Blocks", *, unresolved_near: Cell | None = None,
                                    players: bool | None = None, passage_sweep: Box | None = None) -> Iterator[Box]:
        entities = self._entities
        if entities is None:
            return
        binding = self.packets.protocol.binding
        for entity in entities.snapshot():
            if (unresolved_near is not None or players is True) and entity.runtime_id == self.player_id:
                continue
            if players is not None and (entity.actor_type == _PLAYER) != players:
                continue
            view = entities.actors.player_view(entity.runtime_id)
            if view is not None and view.game_mode == binding.GameType.SPECTATOR:
                continue
            geometry = entities.actors.observed_entity_geometry(entity.runtime_id, blocks)
            box = None if geometry is None else geometry.bounding_box
            if box is None and geometry is not None and entity.actor_type == _VILLAGER:
                size = geometry.reported_width, geometry.reported_height
                if geometry.pose == "standing" and geometry.reported_scale == 1.0 and size == _VILLAGER_CURSOR_SIZE:
                    # Movement can invalidate villager cursor geometry while its feet remain known to navigation.
                    feet = self._navigation_entity_feet(entity.entity_id, None)
                    metadata = entities.actors.observed_entity_metadata(entity.runtime_id)
                    if feet is not None and metadata is not None:
                        words = metadata[0].value, metadata[92].value
                        if not _player_flag(words, binding.ActorFlags.BABY):
                            box = _upright_box(feet, *size)
            if box is None and unresolved_near is not None and entity.position is not None:
                # A stock cushion is horizontally grid-aligned (Bedrock 26.50).
                # Its observed unit-or-smaller geometry can prove *horizontal*
                # separation from the walking sweep without proving vertical
                # geometry or assuming a non-colliding actor is transparent.
                protocol = self.packets.protocol.number
                if (passage_sweep is not None and entity.actor_type == "minecraft:cushion"
                        and entity.reported_velocity == (0., 0., 0.)
                        and ((protocol == 2225 and geometry is not None)
                             or (protocol == 2259 and blocks is not None and blocks._protocol == protocol
                                 and blocks._can_read_block_state()))):
                    metadata = entities.actors.observed_entity_metadata(entity.runtime_id)
                    if geometry is not None:
                        width, height, scale = geometry.reported_width, geometry.reported_height, geometry.reported_scale
                    else:
                        # The 2259 cursor geometry remains unavailable; only the
                        # actual typed dimensions of this observed cushion are used.
                        width, height, scale = (None if metadata is None else _reported_dimension(metadata, key)
                                                for key in (53, 54, 38))
                    x, _, z = entity.position
                    if (scale == 1.0 and width is not None and 0 < width <= 1
                            and height is not None and 0 < height <= 1
                            and all(map(math.isfinite, entity.position))
                            and x == math.floor(x) + .5 and z == math.floor(z) + .5
                            and metadata is not None and all(k in metadata and metadata[k].type_id == 7
                                                             and isinstance(metadata[k].value, int) for k in (0, 92))):
                        words = metadata[0].value, metadata[92].value
                        flags = binding.ActorFlags
                        lo, hi = passage_sweep
                        if (not any(_player_flag(words, flag) for flag in
                                    (flags.HAS_COLLISION, flags.HAS_GRAVITY, flags.RIDING))
                                and (hi[0] <= x - .5 or x + .5 <= lo[0]
                                     or hi[2] <= z - .5 or z + .5 <= lo[2])):
                            continue
                if all(abs(axis - cell - .5) <= 2 for axis, cell in zip(entity.position, unresolved_near, strict=True)):
                    # An observed nearby actor without a current box cannot verify clearance.
                    yield unresolved_near, tuple(axis + 1 for axis in unresolved_near)
            if box is not None:
                # Bedrock rounds the world-space AABB endpoints to float32 before the overlap test.
                try:
                    low, high = (tuple(map(_float32, corner)) for corner in box)
                except OverflowError:
                    continue
                yield low, high

    async def navigate(self, blocks, goal: NavigationGoal, rules: NavigationRules,
                       budget: NavigationBudget, *, follow: bool = False,
                       on_plan: Callable[[NavigationPlan], None] | None = None,
                       on_event: Callable[[NavigationEvent], None] | None = None, route_guard=None,
                       interactions=None,
                       prepared: NavigationProposal | None = None) -> NavigationResult:
        _require_goal(goal)
        if not isinstance(rules, NavigationRules):
            raise TypeError("expected NavigationRules")
        if not isinstance(follow, bool):
            raise TypeError("follow must be a bool")
        if follow and not isinstance(goal, EntityNearGoal):
            raise TypeError("follow=True requires an EntityNearGoal")
        if follow and rules._ordinary_steps_only:
            option = "preserve_ordinary_route" if rules.preserve_ordinary_route else "step_regions"
            raise ValueError(f"{option} do not support follow=True")
        # Bind before notifying observers or waiting for movement ownership.
        start_world = blocks.dimension_id, self._dimension_epoch
        public_rules = rules._bind_dimensions(start_world[0])
        rules = public_rules._resolve_dimensions(start_world[0])
        loop = asyncio.get_running_loop()

        if route_guard is not None and not callable(route_guard):
            raise TypeError("route_guard must be callable")

        def emit(event: NavigationEvent) -> None:
            if on_event is None:
                return
            try:
                on_event(event)
            except (Exception, asyncio.CancelledError) as error:
                loop.call_exception_handler({
                    "message": "navigation observer failed", "exception": error, "callback": on_event,
                })

        emit(NavigationEvent("started", goal))
        try:
            result = await self._navigate_goal(
                blocks, goal, rules, budget, follow=follow, on_plan=on_plan, emit_event=emit if on_event is not None else None,
                route_guard=route_guard,
                local_windows=True, interactions=interactions,
                start_world=start_world, plan_rules=public_rules, prepared=prepared,
            )
        except asyncio.CancelledError:
            emit(NavigationEvent("finished", goal, reason="cancelled"))
            raise
        except Exception:
            emit(NavigationEvent("finished", goal, reason="error"))
            raise
        if result.expanded != budget.expanded:
            result = replace(result, expanded=budget.expanded)
        emit(NavigationEvent("finished", goal, result=result))
        return result

    async def approach_block(self, blocks, position: tuple[int, int, int], *,
                             ticks: int = 160, search_radius: int = 8,
                             vertical_radius: int = 4) -> BlockApproach:
        if not (0 <= ticks < math.inf and 0 <= search_radius < math.inf and 0 <= vertical_radius < math.inf):
            raise ValueError("ticks and search radii must be finite and nonnegative")
        rules = NavigationRules(int(search_radius), int(vertical_radius), allow_swimming=False,
                                allow_sprinting=False, allow_parkour=False, max_digs=0, max_placements=0)
        result = await self._navigate_goal(blocks, BlockFaceGoal(position), rules, NavigationBudget(allowance=ticks, deadline=None))
        return BlockApproach.from_route(result, result.matches[0].face if result.matches else None)

    def _tower_above_placement(self, landing: Cell) -> bool:
        return self._positions.input_origin is not None and self._positions.input_origin[1] - 1.62 > landing[1] + .01

    async def _observe_navigation_terrain(self, blocks, sections, current, *, await_announcement=False) -> bool:
        """Wait for satisfied coverage or a change that warrants a new search."""
        bounds = blocks._section_range(blocks.dimension_id)
        if bounds is None:
            return False
        positions = {key: tuple(axis << 4 for axis in key) for key in sorted(sections)
                     if bounds[0] <= key[1] < bounds[1]}
        refused = False
        requested = None
        pending = None

        def reject(key):
            nonlocal refused
            if requested is not None and key == requested[0]:
                refused = True
                wake.set()

        async def submit(key, position, column):
            if (current() and not blocks._section_observed(key)
                    and blocks._requestable_column(position) is column):
                await blocks.request_sub_chunk(position)

        with ExitStack() as observers:
            wake = self.route_signals.watch_packets(self.packets, observers)
            observers.callback(blocks._subscribe_sub_chunk_failures(reject))
            try:
                while True:
                    wake.clear()
                    if not current():
                        return True
                    if blocks._closed:
                        raise ConnectionError("world observation ended during navigation")
                    if pending is not None and pending.done():
                        pending.result()
                        pending = None
                    if requested is not None:
                        key, column = requested
                        if blocks._section_observed(key):
                            return True
                        if refused or blocks._requestable_column(positions[key]) is not column:
                            return False
                    else:
                        if any(map(blocks._section_observed, positions)):
                            return True
                        for key, position in positions.items():
                            column = blocks._requestable_column(position)
                            if column is not None:
                                requested = (key, column)
                                pending = asyncio.create_task(submit(key, position, column))
                                pending.add_done_callback(lambda _: wake.set())
                                break
                        else:
                            if not await_announcement or all(blocks.column_coverage((key[0], key[2])).announced
                                                             for key in positions):
                                return False
                    await wake.wait()
            finally:
                if pending is not None:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    async def _refresh_navigation_stance_terrain(self, blocks, missing, refreshed, current) -> bool:
        """Observe a new, requestable part of an unresolved initial stance."""
        bounds = blocks._section_range(blocks.dimension_id)
        if bounds is None or not current():
            return False
        needed = {key for key in missing - refreshed
                  if bounds[0] <= key[1] < bounds[1] and not blocks._section_observed(key)
                  and blocks._requestable_column(tuple(axis << 4 for axis in key)) is not None}
        if not needed or not await self._observe_navigation_terrain(blocks, needed, current):
            return False
        progress = {key for key in needed if blocks._section_observed(key)}
        refreshed.update(progress)
        return bool(progress) and current()

    async def _claim_navigation(self, blocks, goal, instances, wake, cleanup, deadline, settle_epoch):
        """Bind target death before lock acquisition and register a single release."""
        loop = asyncio.get_running_loop()
        death = None
        if wake is not None and goal._checks_identity and instances.get(goal.entity_id) is None:
            return NavigationResult("unknown", 0)
        if wake is not None and instances.get(goal.entity_id) is not None:
            entities = self._entities
            entity_id = goal.entity_id
            if entities.actors._navigation_target(entity_id, exclude_dead=True) is None:
                return NavigationResult("unknown", 0)
            target = entities.actors.get_by_unique_id(entity_id)
            instance = instances[entity_id]
            death = loop.create_future()

            def observe_death(event):
                if (death.done() or event.entity.entity_id != entity_id
                        or entities.actors.actor_instance(event.entity.runtime_id) is not instance):
                    return
                # The binding stays invalid for this call even if the ID is observed again.
                instances[entity_id] = None
                if goal._checks_identity:
                    instances[goal] = None
                death.set_result(None)
                wake.set()
                if self.route_signals.wake is wake:
                    if self._navigation_pose is not None:
                        self._navigation_pose.cancel()
                    self.route_signals.cancel_edit()

            # Bind the subscription before awaiting the movement lock or a position.
            cleanup.callback(entities.health_events.subscribe(
                observe_death, kind="death", runtime_id=target.runtime_id,
            ))
        try:
            async with asyncio.timeout_at(deadline):
                if death is not None:
                    async def acquire_action_lock():
                        await self._action_lock.acquire()
                        # Register ownership even when the death notification wins the race.
                        cleanup.callback(self._action_lock.release)

                    acquire = asyncio.create_task(acquire_action_lock())
                    try:
                        await asyncio.wait((acquire, death), return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        if not acquire.done():
                            acquire.cancel()
                        await asyncio.gather(acquire, return_exceptions=True)
                    if death.done():
                        return NavigationResult("unknown", 0)
                    acquire.result()
                else:
                    if settle_epoch is None:
                        await self._action_lock.acquire()
                    elif not await self._acquire_recovery_stance(blocks, settle_epoch):
                        return NavigationResult("unknown", 0)
                    cleanup.callback(self._action_lock.release)
        except TimeoutError:
            if death is not None and death.done():
                return NavigationResult("unknown", 0)
            return NavigationResult("budget", 0)
        return None

    async def _navigate_goal(self, blocks, goal, rules, budget: NavigationBudget, *, preferred_goal=None,
                             route_guard=None,
                             follow: bool = False, local_windows: bool = False,
                             on_plan: Callable[[NavigationPlan], None] | None = None,
                             emit_event: Callable[[NavigationEvent], None] | None = None,
                             pickup: PickupTarget | None = None,
                             settle_epoch: int | None = None,
                             interactions=None,
                             start_world: tuple[int, int] | None = None, plan_rules: NavigationRules | None = None,
                             prepared=None):
        self._require_prediction()
        loop, deadline = budget.loop, budget.deadline
        instances = self._navigation_instances(goal, preferred_goal)

        cleanup = ExitStack()
        try:
            wake = asyncio.Event() if follow or pickup is not None else None
            refused = await self._claim_navigation(blocks, goal, instances, wake if follow else None, cleanup, deadline, settle_epoch)
            if refused is not None:
                return refused
            if self._closing:
                raise ConnectionError("movement is closed")
            if follow:
                self._require_follow_reader()
            self._require_ground_input()
            self._require_prediction()
            if self._changing_dimension:
                return NavigationResult("unknown", 0)
            if start_world is not None and start_world != (blocks.dimension_id, self._dimension_epoch):
                return NavigationResult("unknown", 0)
            if deadline is not None and loop.time() >= deadline:
                return NavigationResult("budget", 0)
            if follow and instances.get(goal.entity_id) is None:
                return NavigationResult("unknown", 0)
            dimension, epoch = blocks.dimension_id, self._dimension_epoch
            if prepared is not None and prepared._proof.invalidated_by(
                    self, blocks, rules, phase="claim", plan=prepared.plan) is not None:
                return NavigationResult("unknown", 0, expanded=budget.expanded, reason="prepared_route_invalid",
                                        input_attempted=False, movement_attempted=False)
            done = cleanup.enter_context(self._active_motion())
            try:
                if wake is not None:
                    self.route_signals.watch_packets(self.packets, cleanup, wake)
                initial_attempts, initial_motion = self._input_attempts, self._motion_attempts

                def account(result):
                    return replace(result, input_attempted=self._input_attempts != initial_attempts,
                                   movement_attempted=self._motion_attempts != initial_motion,
                                   charged_ticks=budget.charged_ticks,
                                   input_frames_handed_off=budget.input_frames_handed_off,
                                   movement_frames_handed_off=budget.movement_frames_handed_off,
                                   release_frames_handed_off=budget.release_frames_handed_off,
                                   budget_ticks_charged=budget.budget_ticks_charged,
                                   cleanup_ticks_charged=budget.cleanup_ticks_charged)

                def refusal(status, **facts):
                    return account(NavigationResult(status, 0, **facts))

                if route_guard is not None:
                    monitor = RouteGuardMonitor(self, done, route_guard)
                    self._route_guard = monitor
                    cleanup.callback(monitor.close)
                    monitor.poll()
                    if self._stop_requested:
                        return refusal("stopped")
                if self._positions.input_origin is None:
                    wait_time = 15 if deadline is None else max(0, deadline - loop.time())
                    pose = self._navigation_pose = asyncio.create_task(self.wait_for_position_sync(wait_time))
                    try:
                        await asyncio.wait((pose,))
                        if pose.cancelled():
                            if self._stop_requested:
                                return refusal("stopped")
                            if follow and instances[goal.entity_id] is None:
                                return refusal("unknown")
                        pose.result()
                    except TimeoutError as error:
                        if follow:
                            self._require_follow_reader(error)
                            if instances[goal.entity_id] is None:
                                return refusal("unknown")
                        return refusal("budget")
                    finally:
                        self._navigation_pose = None
                        if not pose.done():
                            pose.cancel()
                        await asyncio.gather(pose, return_exceptions=True)
                    self._require_ground_input()
                if follow and instances[goal.entity_id] is None:
                    return refusal("unknown")
                if self._changing_dimension or blocks.dimension_id != dimension or self._dimension_epoch != epoch:
                    return refusal("unknown")
                if not self._ray_pose_current:
                    return refusal("unknown")

                def speed_start_current():
                    return (not (self._stop_requested or self._server_disconnected or self._changing_dimension or self._closing)
                            and blocks.dimension_id == dimension and self._dimension_epoch == epoch
                            and (not follow or instances[goal.entity_id] is not None))

                while True:
                    if not self._confirm_ground_release_from_grounding():
                        return refusal("unknown", reason="input_release_unconfirmed",
                                                input_release_unconfirmed=True)
                    start = self._foot_cell(self._positions.input_origin)
                    if rules.step_regions:
                        x, y, z = self._positions.input_origin
                        if not rules._region_entry((x, y - 1.62, z), start):
                            return refusal("unreachable", reason="region_start_forbidden")
                    inherited_speed = pickup is None and self._observed_sprint_speed_at is not None
                    with blocks._track_missing_sections() if local_windows and budget.remaining > 0 else nullcontext(()) as missing:
                        if pickup is None and self._navigation_grounded_move(blocks):
                            self._rebase_grounded_move()
                        graph = self._navigation_graph(blocks, start, rules, pickup=pickup)
                        start_status = self._navigation_start_status(graph, start)
                        # Fractional starts can need the calibrated walking model even to check their footing.
                        stance = (self._navigation_speed_stance(blocks)
                                  if inherited_speed and budget.remaining > 0 and start_status is not None else None)
                    if stance is not None:
                        if (status := await self._request_navigation_ground_speed(
                            blocks, stance,current=speed_start_current, budget=budget,
                        )) is not None:
                            return refusal(status)
                        continue
                    if inherited_speed and start_status == "unreachable":
                        start_status = "unknown"
                    if start_status is None:
                        break
                    if start_status != "unknown" or not missing:
                        return refusal(start_status)
                    start_goal = self._navigation_goal(blocks, goal, instances,
                                                       visibility_budget=_VisibilityScanBudget(rules.max_expansions))
                    if start_goal.terrain_goal() is None:
                        return refusal("unknown")
                    pose = self._reports.pose_generation

                    def current_start():
                        return (speed_start_current() and self._reports.pose_generation == pose
                                and self._positions.input_origin is not None
                                and self._foot_cell(self._positions.input_origin) == start)

                    terrain_timeout = asyncio.timeout_at(deadline)
                    try:
                        async with terrain_timeout:
                            observed = await self._observe_navigation_terrain(blocks, missing, current_start)
                    except TimeoutError:
                        if not terrain_timeout.expired():
                            raise
                        return refusal("budget")
                    if self._server_disconnected:
                        self._raise_server_disconnected()
                    if (self._changing_dimension or blocks.dimension_id != dimension or self._dimension_epoch != epoch
                            or not self._ray_pose_current or not observed or (follow and instances[goal.entity_id] is None)):
                        return refusal("unknown")
                    if self._stop_requested:
                        return refusal("stopped")
                self._clear_manual_input()
                self._motion.pending_landing = None
                result = await NavigationRun(
                    self,
                    RouteWorld(
                        blocks=blocks, graph=graph, start=start, dimension=dimension, epoch=epoch, rules=rules,
                        window_origins={start} if local_windows else None,
                        ordinary_departure=partial(self._navigation_ordinary_start, blocks),
                    ),
                    RouteTarget(
                        goal=goal, instances=instances, preferred_goal=preferred_goal,
                        follow_wake=wake, pickup=pickup,
                    ),
                    RouteInteractions(
                        on_plan=on_plan, emit_event=emit_event, guard=self._route_guard,
                        speed_start_current=speed_start_current,
                    ),
                    budget=budget, plan_rules=rules if plan_rules is None else plan_rules,
                    prepared=prepared, interactions=interactions,
                ).execute()
                if pickup is not None:
                    await pickup.finish(self, account(result), budget)
                # Publish only the terminal pose of this explicit stop after
                # normal navigation and edit/release cleanup returned. A
                # waiter or an exceptional owner exit cannot mint evidence.
                if (not follow and pickup is None
                        and (rules.max_digs == rules.max_placements == 0
                             or (self._input_attempts == initial_attempts
                                 and result.break_receipt is None))
                        and result.status == "stopped" and result.reason is None
                        and result.release_failure is None
                        and self._stop_requested
                        and self._explicit_stop_owner == (done, self._dimension_epoch, self._reports.pose_generation)
                        and self._can_send_input and self._motion.unconfirmed_ground_release_tick is None):
                    self._completed_stop_pose = self._stop_pose_stamp()
                return account(result)
            finally:
                self._navigation_ground_speed = None
                self._route_guard = None
        except Exception as error:
            if follow and not isinstance(error, ConnectionError):
                self._require_follow_reader(error)
            raise
        finally:
            cleanup.close()
