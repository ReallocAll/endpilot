"""Confirmed progress is an internal fallback for an active entity follow."""

import asyncio
from dataclasses import replace
from itertools import product
import math
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import EntityNearGoal, FootGoal, NavigationRules, vanilla_block_state_from_properties
from endpilot.navigation import _GoalState, _StandingGraph, _finish_navigation_search
import test_navigation


class NavigationFollowPartialTests(IsolatedAsyncioTestCase):
    AIR = test_navigation.BlockApproachTests.AIR
    STONE = test_navigation.BlockApproachTests.STONE
    asyncSetUp = test_navigation.BlockApproachTests.asyncSetUp
    asyncTearDown = test_navigation.BlockApproachTests.asyncTearDown
    set_position = test_navigation.BlockApproachTests.set_position
    set_block = test_navigation.BlockApproachTests.set_block
    observe_entity = test_navigation.BlockApproachTests.observe_entity
    spawn_navigation_actor = test_navigation.BlockApproachTests.spawn_navigation_actor
    move_villager = test_navigation.BlockApproachTests.move_villager
    time_navigation = test_navigation.BlockApproachTests.time_navigation
    chunk_navigation_announcement = test_navigation.BlockApproachTests.chunk_navigation_announcement
    chunk_navigation_section = test_navigation.BlockApproachTests.chunk_navigation_section

    START = (0, 100, 0)
    RULES = NavigationRules(search_radius=5, vertical_radius=0, max_digs=0, max_placements=0,
                            allow_swimming=False, allow_sprinting=False, allow_parkour=False)

    def terrain(self, stances, *, openings=(), unknown=()):
        clear = {cell for x, y, z in stances for cell in ((x, y, z), (x, y + 1, z))} | set(openings)
        for cell in product(range(-5, 8), range(98, 105), range(-5, 6)):
            if (cell, 0) not in unknown:
                self.set_block(cell, self.AIR if cell in clear else self.STONE)
            if (cell, 1) not in unknown:
                self.set_block(cell, self.AIR, layer=1)

    def search(self, point, *, start=START, rules=RULES, goal=None, follow=True, limit=1000,
               start_eye=None, window=False, can_dig=None):
        target = _GoalState(EntityNearGoal(21, .25) if goal is None else goal, point=point)
        graph = _StandingGraph(self.blocks, start, rules, allow_vertical=bool(rules.vertical_radius))
        candidates = []
        plan = _finish_navigation_search(graph._plan_steps(
            start, target, limit=limit, start_eye=start_eye, window_origins={start} if window else None,
            can_dig=can_dig, follow_partial=candidates if follow else None,
        ))
        return plan, candidates

    async def test_complete_path_wins_even_when_the_first_step_moves_away(self):
        path = tuple((x, 100, z) for x, z in (
            (0, 0), (-1, 0), (-1, 1), (-1, 2), (0, 2), (1, 2), (2, 2), (3, 2), (4, 2), (4, 1), (4, 0),
        ))
        self.terrain(path)
        plan, candidates = self.search((4.5, 100., .5))
        self.assertEqual((plan.status, plan.nodes, candidates), ("found", path, []))

    async def test_known_wall_returns_native_path_and_preserves_the_normal_outcome(self):
        path = tuple((x, 100, 0) for x in range(4))
        self.terrain(path)
        point = (5.5, 100., .5)
        plan, candidates = self.search(point)
        normal, without_follow = self.search(point, follow=False)
        self.assertEqual((plan, without_follow, plan.status), (normal, [], "unreachable"))
        progress, = candidates
        self.assertEqual((progress.status, progress.nodes, progress.cost, progress.expanded),
                         ("partial", path, 3, plan.expanded))
        self.assertEqual((progress.goal, progress.matches, progress.edits), (plan.goal, (), ()))

        parked, candidates = self.search(point, start=path[-1])
        self.assertEqual((parked.status, candidates), ("unreachable", []))
        regular, candidates = self.search(None, goal=FootGoal((5, 100, 0)))
        self.assertEqual((regular.status, candidates), ("unreachable", []))

    async def test_existing_cross_window_progress_precedes_the_fallback(self):
        path = tuple((x, 100, 0) for x in range(7))
        self.terrain(path)
        plan, candidates = self.search((6.5, 100., .5), rules=replace(self.RULES, search_radius=3), window=True)
        self.assertEqual((plan.status, plan.nodes, candidates), ("partial", path[:4], []))

    async def test_overlapping_follow_radius_preserves_a_complete_detour(self):
        path = tuple((x, 100, z) for x, z in (
            (0, 0), (-1, 0), (-1, 1), (-1, 2), (0, 2), (1, 2), (2, 2), (3, 2), (3, 1), (3, 0),
        ))
        self.terrain(path)
        blockage = path[6]
        self.set_block(blockage, self.STONE)
        rules = replace(self.RULES, search_radius=3, max_digs=1, dig_blocks=("minecraft:stone",))

        # The target's center is outside the window. The last stance is
        # exactly one block away, on the inclusive radius boundary.
        plan, candidates = self.search((4.5, 100., .5), goal=EntityNearGoal(21, 1.), rules=rules,
                                       window=True, can_dig=lambda cell: cell == blockage)
        self.assertEqual((plan.status, plan.nodes, candidates), ("found", path, []))
        self.assertEqual([edit.position for edit in plan.edits], [blockage])

    async def test_follow_window_keeps_corner_tangency_and_offset_foot_centers(self):
        rules = replace(self.RULES, search_radius=3)
        graph = _StandingGraph(self.blocks, self.START, rules, allow_vertical=False)
        self.assertTrue(graph._follow_window_intersects((-6., 100., -7.), 5.))
        self.assertFalse(graph._follow_window_intersects((-6., 100., -7.01), 5.))
        self.assertTrue(graph._follow_window_intersects((4.25, 100., .5), .3))
        self.assertFalse(graph._follow_window_intersects((4.25, 100., .5), .25))

    async def test_follow_radius_tangent_to_the_actual_slab_height_preserves_the_detour(self):
        path = tuple((x, 100, z) for x, z in (
            (0, 0), (-1, 0), (-1, 1), (-1, 2), (0, 2), (1, 2), (2, 2), (3, 2), (3, 1), (3, 0),
        ))
        self.terrain(path, openings=tuple((x, 102, z) for x, _, z in path))
        self.set_block(path[6], self.STONE)
        slab = vanilla_block_state_from_properties("minecraft:oak_slab", {"minecraft:vertical_half": "bottom"}, hashed=True)
        self.set_block(path[-1], slab.runtime_id)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        rules = replace(self.RULES, search_radius=3, max_digs=1, dig_blocks=("minecraft:stone",))
        graph = self.movement._navigation_graph(self.blocks, self.START, rules)
        goal = _GoalState(EntityNearGoal(21, 5.), point=(6.5, 104.5, .5))
        candidates = []
        plan = graph.plan(self.START, goal, limit=rules.max_expansions, window_origins={self.START},
                          can_dig=lambda cell: cell == path[6], follow_partial=candidates)
        self.assertEqual((plan.status, plan.endpoint, candidates), ("found", path[-1], []))
        self.assertEqual([edit.position for edit in plan.edits], [path[6]])

    async def test_equal_distance_prefers_the_lower_cost_confirmed_path(self):
        north = ((0, 100, -1), (1, 100, -1), (2, 100, -1))
        south = ((-1, 100, 0), (-1, 100, 1), (-1, 100, 2), (0, 100, 2), (1, 100, 2), (2, 100, 2), (2, 100, 1))
        self.terrain((self.START, *north, *south))
        plan, candidates = self.search((4.5, 100., .5))
        self.assertEqual(plan.status, "unreachable")
        self.assertEqual((candidates[0].endpoint, candidates[0].cost), (north[-1], 3))
        self.set_block(north[0], self.STONE)
        _, alternate = self.search((4.5, 100., .5))
        self.assertEqual((alternate[0].endpoint, alternate[0].cost), (south[-1], len(south)))

    async def test_distance_uses_elevation_as_well_as_horizontal_progress(self):
        low = ((1, 100, 0), (2, 100, 0))
        high = ((0, 100, 1), (0, 100, 2), (1, 101, 2), (2, 101, 2))
        self.terrain((self.START, *low, *high), openings=((0, 102, 2), (0, 103, 2), (1, 103, 2)))
        plan, candidates = self.search((2.5, 101., 1.5), rules=replace(self.RULES, vertical_radius=1))
        self.assertEqual(plan.status, "unreachable")
        self.assertEqual(candidates[0].nodes, (self.START, *high))

    async def test_actual_start_feet_must_be_farther_than_the_candidate(self):
        adjacent = (0, 100, 1)
        self.terrain((self.START, adjacent))
        point = (4.5, 100., 1.1)
        _, centered = self.search(point)
        self.assertEqual(centered[0].endpoint, adjacent)
        actual, candidates = self.search(point, start_eye=(.68, 101.62, .55))
        self.assertEqual((actual.status, candidates), ("unreachable", []))

    async def test_unknown_edges_and_budget_leave_only_proved_options(self):
        path = tuple((x, 100, 0) for x in range(3))
        self.terrain(path, unknown=(((2, 100, 0), 0), ((2, 101, 0), 0)))
        plan, candidates = self.search((2.5, 100., .5))
        self.assertEqual(plan.status, "unknown")
        self.assertEqual(candidates[0].nodes, path[:2])
        budget, candidates = self.search((2.5, 100., .5), limit=2)
        self.assertEqual((budget.status, budget.expanded, candidates), ("budget", 2, []))

    async def test_traversable_node_with_uncertain_stop_contact_is_ineligible(self):
        path = tuple((x, 100, 0) for x in range(3))
        self.terrain(path, unknown=(((2, 99, 0), 1),))
        plan, candidates = self.search((4.5, 100., .5))
        self.assertEqual(plan.status, "unreachable")
        self.assertEqual(candidates[0].nodes, path[:2])

    async def test_follow_can_park_on_the_only_closer_stable_thin_surface(self):
        leaf = (1, 100, 0)
        self.terrain((self.START, leaf))
        self.set_block(leaf, vanilla_block_state_from_properties("minecraft:waterlily", {}, hashed=True).runtime_id)
        water = vanilla_block_state_from_properties("minecraft:water", {"liquid_depth": 0}, hashed=True)
        self.set_block((1, 99, 0), water.runtime_id)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)
        height = leaf[1] + max(box[4] for box in self.blocks.observed_block_collision_boxes(leaf))
        entity_id, runtime_id = self.spawn_navigation_actor(x=1.)
        self.move_villager(runtime_id, y=101.)
        goal = EntityNearGoal(entity_id, .25)

        ordinary = self.bot.plan_navigation(goal, rules=self.RULES)
        self.assertEqual((ordinary.status, ordinary.nodes), ("unreachable", ()))
        foot = self.bot.plan_navigation(FootGoal(leaf), rules=self.RULES)
        self.assertEqual((foot.status, foot.nodes), ("found", (self.START, leaf)))

        # The target is equally far from both nominal centers. Only the raised
        # contact makes the leaf closer, and the target remains outside the radius.
        parked = asyncio.Queue()
        wait = asyncio.Event.wait

        async def observe_wait(event):
            if event is self.movement._navigation_wake:
                parked.put_nowait(self.bot.movement_state)
            return await wait(event)

        plans = []
        with self.time_navigation(), patch.object(asyncio.Event, "wait", observe_wait):
            async with asyncio.TaskGroup() as tasks:
                follow = tasks.create_task(self.bot.navigate(goal, rules=self.RULES, follow=True, on_plan=plans.append))
                state = await asyncio.wait_for(parked.get(), 2)
                self.assertFalse(follow.done())
                self.assertEqual([(plan.status, plan.nodes) for plan in plans], [("partial", (self.START, leaf))])
                self.assertEqual(self.movement._foot_cell(self.movement.input_position), leaf)
                self.assertAlmostEqual(state.feet_position[1], height, places=4)
                self.assertTrue(state.on_ground)
                self.assertEqual(state.velocity, (0., 0., 0.))
                neutral = self.stream.sent[-1]
                self.assertEqual((neutral.move.x, neutral.move.y), (0., 0.))
                self.assertEqual((neutral.pos_delta.x, neutral.pos_delta.y, neutral.pos_delta.z), (0., 0., 0.))
                await self.bot.stop_moving()
                result = await asyncio.wait_for(follow, 2)
        self.assertEqual(result.status, "stopped")

    async def test_legal_dig_can_serve_a_complete_route_but_never_creates_partial_progress(self):
        path = tuple((x, 100, 0) for x in range(3))
        self.terrain(path)
        self.set_block(path[1], self.STONE)
        rules = replace(self.RULES, max_digs=1, dig_blocks=("minecraft:stone",))
        can_dig = lambda cell: cell == path[1]
        complete, candidates = self.search((2.5, 100., .5), rules=rules, can_dig=can_dig)
        self.assertEqual((complete.status, [edit.position for edit in complete.edits], candidates),
                         ("found", [path[1]], []))
        blocked, candidates = self.search((4.5, 100., .5), rules=rules, can_dig=can_dig)
        self.assertEqual((blocked.status, blocked.edits, candidates), ("unreachable", (), []))

    async def follow_across_missing_column(self, *, reply):
        self.blocks.start()
        binding = self.binding
        packet = binding.SubChunkPacket
        for x, z in product(range(-1, 3), repeat=2):
            self.chunk_navigation_announcement(x, z)
            for y in (12, 13, 14, 15):
                if (x, y, z) == (1, 13, 0):
                    continue
                if y == 13 and x in (0, 1) and z in (0, 1):
                    wall = tuple((8, h, t) for h in range(220, 223) for t in range(4, 11)) if (x, z) == (0, 0) else ()
                    self.chunk_navigation_section(x, z=z, stones=wall)
                else:
                    raw = self.stream.protocol.encode(packet(
                        dimension_type=0, center_pos=binding.SubChunkPos(x=x, y=y, z=z),
                        sub_chunk_data=[packet.SubChunkPacketData(
                            sub_chunk_pos_offset=packet.SubChunkPosOffset(),
                            result=packet.SubChunkRequestResult.SUCCESS_ALL_AIR,
                        )],
                    ))
                    self.stream.observe(raw)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.movement._navigation_hunger = lambda: 20
        self.movement._navigation_air_supply = lambda: 300
        start = (12.5, 220., 8.5)
        target = (22.5, 220., 4.5)
        self.set_position(start[0], start[2], y=start[1] + 1.62, on_ground=True)
        entity, runtime = self.spawn_navigation_actor(x=target[0], z=target[2])
        self.move_villager(runtime, y=target[1])
        goal = EntityNearGoal(entity, 1.5)
        # The observed terrain needs fewer than 500 expansions with the early
        # request. Waiting for an optimistic route spends over twice that.
        rules = NavigationRules(max_expansions=700, max_digs=0, max_placements=0)
        self.assertIsNone(self.blocks.observed_block((16, 220, 8)))
        released = asyncio.Event()
        requests, plans = [], []
        wait = asyncio.Event.wait

        def on_send():
            sent = self.stream.sent[-1]
            if isinstance(sent, binding.SubChunkRequestPacket):
                offset, = sent.sub_chunk_pos_offsets
                requests.append((sent.center_pos.x, sent.center_pos.y + offset.y, sent.center_pos.z))
                self.assertFalse(any(isinstance(p, binding.PlayerAuthInputPacket) for p in self.stream.sent))
                if reply:
                    asyncio.get_running_loop().call_soon(self.chunk_navigation_section, 1)
                else:
                    released.set()

        async def observe_wait(event):
            if (reply and event is self.movement._navigation_wake
                    and math.dist(self.bot.movement_state.feet_position, target) <= goal.radius):
                released.set()
            return await wait(event)

        self.stream.on_send = on_send
        with self.time_navigation(), patch.object(asyncio.Event, "wait", observe_wait):
            async with asyncio.TaskGroup() as tasks:
                follow = tasks.create_task(self.bot.navigate(goal, rules=rules, follow=True, on_plan=plans.append))
                parked = tasks.create_task(released.wait())
                await asyncio.wait((follow, parked), return_when=asyncio.FIRST_COMPLETED)
                self.assertEqual(requests, [(1, 13, 0)])
                self.assertFalse(follow.done())
                self.assertTrue(parked.done())
                await self.bot.stop_moving()
                result = await follow
        self.assertEqual(result.status, "stopped")
        if reply:
            self.assertIn(13, self.blocks.column_coverage((1, 0)).received_section_ys)
            self.assertEqual([(plan.status, plan.endpoint) for plan in plans],
                             [("partial", (20, 220, 4)), ("found", (21, 220, 4))])
            self.assertLessEqual(math.dist(self.bot.movement_state.feet_position, target), goal.radius)
            self.assertGreater(result.frames, 0)
        else:
            self.assertEqual((result.frames, plans), (0, []))
            self.assertEqual(len(self.stream.sent), 1)
            self.assertIsNone(self.blocks.observed_block((16, 220, 8)))

    async def test_follow_requests_the_disjoint_target_section_and_reaches_in_one_action(self):
        await self.follow_across_missing_column(reply=True)

    async def test_follow_requests_the_disjoint_target_section_without_entering_it_unobserved(self):
        await self.follow_across_missing_column(reply=False)

    async def test_follow_waits_outside_the_radius_and_resumes_when_the_wall_opens(self):
        self.terrain(tuple((x, 100, 0) for x in (0, 1, 2, 4)))
        self.set_position(.5, .5, on_ground=True)
        entity_id, _ = self.spawn_navigation_actor(x=4.5)
        parked = asyncio.Queue()
        plans = []
        events = []
        binding = self.binding
        wait = asyncio.Event.wait

        async def observe_wait(event):
            if event is self.movement._navigation_wake:
                parked.put_nowait(len(self.stream.sent))
            return await wait(event)

        def update(cell, runtime_id):
            raw = self.stream.protocol.encode(binding.UpdateBlockPacket(
                pos=binding.BlockPos(x=cell[0], y=cell[1], z=cell[2]), runtime_id=runtime_id, layer=0,
            ))
            self.blocks._on_packet(raw)
            self.stream.observe(raw)

        with self.time_navigation(), patch.object(asyncio.Event, "wait", observe_wait):
            async with asyncio.TaskGroup() as tasks:
                follow = tasks.create_task(self.bot.navigate(EntityNearGoal(entity_id, .25), follow=True,
                                                              rules=self.RULES, on_plan=plans.append,
                                                              on_event=events.append))
                first = await asyncio.wait_for(parked.get(), 2)
                self.assertFalse(follow.done())
                self.assertEqual([(plan.status, plan.endpoint) for plan in plans], [("partial", (2, 100, 0))])
                update((-5, 100, -5), self.AIR)
                idle = await asyncio.wait_for(parked.get(), 2)
                self.assertEqual((len(plans), idle), (1, first))

                update((3, 100, 0), self.AIR)
                update((3, 101, 0), self.AIR)
                await asyncio.wait_for(parked.get(), 2)
                self.assertEqual([(plan.status, plan.endpoint) for plan in plans],
                                 [("partial", (2, 100, 0)), ("found", (4, 100, 0))])
                await self.bot.stop_moving()
                result = await asyncio.wait_for(follow, 2)
        self.assertEqual(result.status, "stopped")
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), (4, 100, 0))
        self.assertEqual([event.result for event in events if event.kind == "finished"], [result])
