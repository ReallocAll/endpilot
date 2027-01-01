"""A fully observed ordinary axial window can be proposed before general search."""
import asyncio
import math
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import BlockInteractionGoal, BlockPlacementGoal
from endpilot import AnyGoal, BoxGoal, Client, FootGoal, NavigationRegion, NearGoal, NearXZGoal, XZGoal
from endpilot.block_data import _hashes_for_name
from endpilot._route_search import RouteSearch
from endpilot.simulation import _REST_SPEED
from native_ground import RegionNativeModel, RULES, forget_block, put_block


class AxialWindowProposal(IsolatedAsyncioTestCase):
    def bent_window_fixture(self, *, gap=False):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for y in (66, 67):
            put_block(blocks, (6, y, 0, 0), stone)
        if gap:
            air, = _hashes_for_name("minecraft:air", protocol=2259)
            for z in (-1, 1):
                put_block(blocks, (6, 65, z, 0), air)
        return actor, bot, blocks

    def test_column_alternatives_share_a_verified_approach_up_a_step(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Columns", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in range(2, 9):
            for z in range(-2, 3):
                put_block(blocks, (x, 66, z, 0), stone)
        rules = replace(RULES, prefer_feasible_ordinary=True, max_expansions=24, vertical_radius=2)
        goal = AnyGoal((NearXZGoal((8, 0), 0), NearXZGoal((7, 0), 0)))
        plan = bot.plan_navigation(goal, rules=rules)
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.endpoint, (7, 67, 0))
        self.assertIn((2, 67, 0), plan.nodes)
        self.assertLessEqual(plan.expanded, rules.max_expansions)

    async def test_roll_toward_a_distant_click_but_stop_near_reach(self):
        await self.rolling_click(removed=False)

    async def test_roll_does_not_claim_a_removed_target(self):
        await self.rolling_click(removed=True)

    async def rolling_click(self, *, removed):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Click", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        goal = BlockInteractionGoal((10, 66, 0), 2.)
        put_block(blocks, (*goal.position, 0), stone)
        adoptions = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        def adopted(plan):
            adoptions.append((plan.start, actor._motion.velocity[0]))
            if removed and len(adoptions) == 2:
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                put_block(blocks, (*goal.position, 0), air)

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=3, prefer_feasible_ordinary=True)
        result = await bot.navigate(goal, rules=rules, ticks=120, timeout=10, on_plan=adopted)
        self.assertGreater(adoptions[1][1], _REST_SPEED)
        if removed:
            self.assertFalse(result.arrived)
            self.assertFalse(result.matches)
            return
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.matches[0].position, goal.position)
        self.assertEqual([cell[0] for cell, _ in adoptions], [0, 3, 6])
        self.assertLess(abs(adoptions[2][1]), _REST_SPEED)

    async def test_distant_click_preview_rechecks_the_target(self):
        first = BlockInteractionGoal((10, 66, 0), 2.)
        other = BlockInteractionGoal((10, 66, 2), 2.)
        for goal in (first, BlockPlacementGoal((10, 66, 0), 2.8), AnyGoal((first, other))):
            with self.subTest(goal=goal):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("Click", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                if not isinstance(goal, BlockPlacementGoal):
                    for target in (first, other):
                        put_block(blocks, (*target.position, 0), stone)
                previews, plans, removed = [], [], []
                original = RouteSearch.live_steps

                def record(search, *args, **kwargs):
                    if kwargs.get("forecast") is not None:
                        previews.append(actor.input_position[0])
                    candidate = yield from original(search, *args, **kwargs)
                    if kwargs.get("forecast") is not None and isinstance(goal, AnyGoal):
                        removed.append(candidate.plan.matches[0].position)
                        put_block(blocks, (*removed[0], 0), air)
                        self.assertFalse(candidate.activation_reads.current)
                    return candidate

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                actor._send_typed_input = send
                rules = replace(RULES, search_radius=4, prefer_feasible_ordinary=True)
                with patch.object(RouteSearch, "live_steps", record):
                    result = await bot.navigate(goal, rules=rules, ticks=120, timeout=10, on_plan=plans.append)
                self.assertTrue(result.arrived, result)
                approach, arrival = plans
                self.assertLess(previews[0], approach.endpoint[0] - 1)
                self.assertTrue(arrival.matches)
                if isinstance(goal, AnyGoal):
                    self.assertEqual({removed[0], arrival.matches[0].position}, {first.position, other.position})
                else:
                    self.assertEqual(result.expanded, approach.expanded + arrival.expanded)

    async def test_staged_window_search_advances_during_paced_walk(self):
        for goal in (FootGoal((8, 66, 0)), XZGoal((8, 0)), BoxGoal((8, 65, 0), (10, 67, 0)),
                     NearXZGoal((9, 0), radius=1), NearGoal((8.5, 66.1, .5), radius=.3)):
            with self.subTest(goal=goal):
                await self.staged_walk(goal)

    async def test_paid_forecast_survives_a_missed_rolling_handoff(self):
        # Leave no rolling search time. The approach and turn fit exactly once.
        with patch("endpilot._route_action.TICK_PERIOD_NS", 1):
            await self.staged_walk(FootGoal((8, 66, 0)), max_expansions=12)

    async def test_preview_preserves_steps_and_exclusions_until_live_adoption(self):
        goal = FootGoal((8, 66, 0))
        forbidden = NavigationRegion((6.5, 66., 1.5), .45, forbidden=True)
        for policy in (dict(preserve_ordinary_route=True), dict(step_regions=(forbidden,))):
            with self.subTest(policy=policy):
                second = await self.staged_walk(goal, max_expansions=20, **policy)
                self.assertEqual(second.cost, 6)
                if "step_regions" in policy:
                    self.assertNotIn((6, 66, 1), second.nodes)

    async def staged_walk(self, goal, *, max_expansions=128, **policy):
        actor, bot, _ = self.bent_window_fixture()
        frames, samples, plans, completed = [], [], [], []
        original = RouteSearch.live_steps

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            frames.append(packet.pos.x)

        def record(search, *args, **kwargs):
            steps = original(search, *args, **kwargs)
            if kwargs.get("forecast") is None:
                return (yield from steps)
            try:
                while True:
                    samples.append((len(frames), actor.input_position[0]))
                    yield next(steps)
            except StopIteration as done:
                completed.append(done.value.plan)
                return done.value
            finally:
                steps.close()

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=4, max_expansions=max_expansions, prefer_feasible_ordinary=True, **policy)
        with patch.object(RouteSearch, "live_steps", record), patch(
            "endpilot._route_action._NAVIGATION_SEARCH_SLICE_NS", 1
        ):
            result = await bot.navigate(goal, rules=rules, ticks=180,
                                        timeout=15, on_plan=plans.append)

        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        first, second = plans
        self.assertEqual(second.start, first.endpoint)
        self.assertEqual(second.goal, goal)
        self.assertEqual(result.stand_position, (8, 66, 0))
        self.assertEqual(completed, [second])
        self.assertEqual(result.expanded, first.expanded + second.expanded)
        # Begin on the straight approach, before the last two cells.
        self.assertLess(samples[0][1], first.endpoint[0] - 1.5)
        self.assertGreater(samples[-1][0], samples[0][0])
        return second

    async def test_overlapping_regions_stop_at_the_first_matching_window_edge(self):
        for goal in (BoxGoal((-7, 66, 0), (-4, 66, 0)), NearXZGoal((-6, 0), radius=2.5)):
            with self.subTest(goal=goal):
                actor, bot, _ = self.bent_window_fixture()
                plans = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                actor._send_typed_input = send
                rules = replace(RULES, search_radius=4, prefer_feasible_ordinary=True)
                result = await bot.navigate(goal, rules=rules, ticks=90, timeout=8, on_plan=plans.append)
                self.assertTrue(result.arrived, result)
                self.assertEqual(result.stand_position, (-4, 66, 0))
                plan, = plans
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.goal, goal)

    def test_box_search_keeps_alternate_cells_when_nearest_is_blocked(self):
        _, bot, _ = self.bent_window_fixture()
        goal = BoxGoal((6, 66, 0), (7, 66, 1))
        plan = bot.plan_navigation(goal, rules=replace(RULES, search_radius=8))
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.endpoint, (6, 66, 1))
        self.assertNotIn((6, 66, 0), plan.nodes)

    async def test_ground_correction_keeps_completed_turn_without_charging_it_twice(self):
        actor, bot, _ = self.bent_window_fixture()
        binding = bot.protocol.binding
        original = RouteSearch.live_steps
        forecasts, plans, corrections = [], [], []

        def record(search, *args, **kwargs):
            candidate = yield from original(search, *args, **kwargs)
            if kwargs.get("forecast") is not None:
                forecasts.append(candidate.plan)
            return candidate

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            if forecasts and len(plans) == 1 and not corrections:
                actor._on_packet(bot.protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick, on_ground=True, pos=packet.pos,
                    pos_delta=binding.Vec3(x=0., y=0., z=0.))))
                self.assertEqual(actor._reports.last_correction_tick, packet.client_tick)
                corrections.append(packet.client_tick)

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=4, max_expansions=128, prefer_feasible_ordinary=True)
        with patch.object(RouteSearch, "live_steps", record):
            result = await bot.navigate(NearGoal((8.5, 66.1, .5), radius=.3), rules=rules,
                                        ticks=180, timeout=15, on_plan=plans.append)
        self.assertTrue(corrections)
        self.assertTrue(result.arrived, result)
        self.assertEqual(forecasts, [plans[1]])
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))

    async def test_rejoined_approach_can_roll_without_searching_again(self):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        binding = bot.protocol.binding
        searches, plans, speeds, corrections = [], [], [], []
        original = RouteSearch.live_steps

        def record(search, *args, **kwargs):
            candidate = yield from original(search, *args, **kwargs)
            searches.append((kwargs.get("forecast") is not None, candidate.plan))
            return candidate

        def adopted(plan):
            plans.append(plan)
            speeds.append(actor.state.velocity[0])

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            if not corrections and searches[-1][0]:
                x, y, z = plans[0].nodes[-2]
                actor._on_packet(bot.protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick, on_ground=True,
                    pos=binding.Vec3(x=x + .5, y=y + 1.62, z=z + .5),
                    pos_delta=binding.Vec3(x=0., y=0., z=0.))))
                corrections.append(packet.client_tick)

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=4, prefer_feasible_ordinary=True, max_expansions=128)
        goal = AnyGoal((FootGoal((8, 66, 0)), FootGoal((8, 66, 1))))
        with patch.object(RouteSearch, "live_steps", record):
            result = await bot.navigate(goal, rules=rules, ticks=160, timeout=15, on_plan=adopted)
        self.assertTrue(corrections)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(searches, [(False, plans[0]), (True, plans[1])])
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
        self.assertGreater(speeds[1], _REST_SPEED)

    async def test_ground_correction_rejoins_a_completed_forecast(self):
        for case in ("seam", "ahead", "rolling", "blocked", "outside", "veto"):
            with self.subTest(case=case):
                await self.check_forecast_correction(case)

    async def check_forecast_correction(self, case):
        actor, bot, blocks = self.bent_window_fixture()
        binding = bot.protocol.binding
        original = RouteSearch.live_steps
        forecasts, plans, corrections, movement, guards = [], [], [], [], []

        def record(search, *args, **kwargs):
            candidate = yield from original(search, *args, **kwargs)
            if kwargs.get("forecast") is not None:
                forecasts.append(candidate.plan)
            return candidate

        def guard(view):
            if view.phase == "adopted":
                guards.append(view.nodes)
                return case != "veto" or len(guards) == 1
            return True

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            if corrections and (packet.move.x or packet.move.y):
                movement.append(packet.client_tick)
            if not forecasts or corrections or (case == "rolling" and packet.pos.x < 4.4):
                return
            x, y, z = forecasts[0].nodes[0 if case == "seam" else 1]
            if case == "outside":
                z -= 1
            if case == "blocked":
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                put_block(blocks, (*forecasts[0].nodes[2], 0), stone)
            actor._on_packet(bot.protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                tick=packet.client_tick, on_ground=True,
                pos=binding.Vec3(x=x + .5, y=y + 1.62, z=z + .5),
                pos_delta=binding.Vec3(x=0., y=0., z=0.))))
            corrections.append((x, y, z))

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=4, max_expansions=128, prefer_feasible_ordinary=True)
        goal = NearGoal((8.5, 66.1, .5), radius=.3) if case == "rolling" else FootGoal((8, 66, 0))
        with patch.object(RouteSearch, "live_steps", record):
            result = await bot.navigate(goal, rules=rules, ticks=180, timeout=15,
                                        on_plan=plans.append, route_guard=guard)
        self.assertEqual(len(corrections), 1)
        self.assertEqual(result.expanded, plans[0].expanded + forecasts[0].expanded)
        if case in ("outside", "blocked", "veto"):
            self.assertFalse(result.arrived)
            self.assertFalse(movement)
            self.assertEqual(len(guards), 2 if case == "veto" else 1)
            return
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(len(plans), 2)
        self.assertEqual(plans[1].start, corrections[0])
        if case == "seam":
            self.assertEqual(plans[1], forecasts[0])
        else:
            self.assertTrue(plans[1].reused)
            self.assertEqual(plans[1].nodes, forecasts[0].nodes[1:])
            self.assertLess(plans[1].cost, forecasts[0].cost)

    async def test_changed_preview_is_discarded_without_refunding_its_search(self):
        for goal in (FootGoal((8, 66, 0)), NearGoal((8.5, 66.1, .5), radius=.3)):
            with self.subTest(goal=goal):
                await self.check_changed_preview(goal)

    async def test_new_ceiling_over_a_gap_invalidates_the_forecast(self):
        await self.check_changed_preview(FootGoal((8, 66, 0)), gap=True)

    async def check_changed_preview(self, goal, *, gap=False):
        actor, bot, blocks = self.bent_window_fixture(gap=gap)
        original = RouteSearch.live_steps
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        plans, invalidated, retried = [], [], []

        def obstruct(search, *args, **kwargs):
            candidate = yield from original(search, *args, **kwargs)
            if kwargs.get("forecast") is not None and not invalidated:
                invalidated.append(candidate.plan)
                x, y, z = candidate.plan.nodes[3]
                if gap:
                    self.assertEqual((x, abs(z)), (7, 1))
                    put_block(blocks, (6, y + 2, z, 0), stone)
                else:
                    for level in (y, y + 1):
                        put_block(blocks, (x, level, z, 0), stone)
                self.assertFalse(candidate.activation_reads.current)
            elif invalidated and args[0] == invalidated[0].start:
                retried.append(candidate.plan)
            return candidate

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=4, max_expansions=128, prefer_feasible_ordinary=True)
        with patch.object(RouteSearch, "live_steps", obstruct):
            result = await bot.navigate(goal, rules=rules, ticks=180,
                                        timeout=15, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        rejected, = invalidated
        self.assertEqual(retried, [plans[1]])
        self.assertTrue(all(rejected.nodes[3] not in plan.nodes for plan in plans))
        self.assertEqual(result.expanded, rejected.expanded + sum(p.expanded for p in plans))

    async def test_preview_survives_discarded_search_branch_change(self):
        for distance, status in ((8, "found"), (11, "partial")):
            with self.subTest(distance=distance):
                await self.check_unused_branch(distance, status)

    async def test_forecast_keeps_a_turn_into_a_gap_after_an_unrelated_update(self):
        await self.check_unused_branch(8, "found", gap=True)

    async def check_unused_branch(self, distance, status, *, gap=False):
        actor, bot, blocks = self.bent_window_fixture(gap=gap)
        original = RouteSearch.live_steps
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        plans, preview, retries, changed = [], [], [], []

        def change_unused_branch(search, *args, **kwargs):
            steps = original(search, *args, **kwargs)
            if kwargs.get("forecast") is not None and not preview:
                read_cells = set()
                observed = blocks.observed_block

                def record(position, *, layer=0):
                    read_cells.add((*position, layer))
                    return observed(position, layer=layer)

                try:
                    while True:
                        try:
                            with patch.object(blocks, "observed_block", side_effect=record):
                                item = next(steps)
                        except StopIteration as done:
                            candidate = done.value
                            break
                        yield item
                finally:
                    steps.close()
                self.assertIsNotNone(candidate)
                self.assertEqual(candidate.plan.status, status)
                preview.append(candidate.plan)
                # Pick a searched air cell away from the current approach and
                # every selected node, including its one-cell collision halo.
                choices = sorted((x, y, z) for x, y, z, layer in read_cells
                                 if layer == 0 and y == 66 and x >= 5
                                 and all(max(abs(x - a), abs(z - c)) > 1
                                         for a, _, c in candidate.plan.nodes)
                                 and (block := blocks.observed_block((x, y, z))) is not None
                                 and block.is_air is True)
                self.assertTrue(choices, (candidate.plan.nodes, read_cells))
                changed.append(choices[0])
                put_block(blocks, (*choices[0], 0), stone)
            else:
                candidate = yield from steps
                if kwargs.get("staged_window") is not None and preview and args[0] == preview[0].start:
                    retries.append(candidate)
            return candidate

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        # Enough for verified turns, too little to drain the middle window.
        rules = replace(RULES, search_radius=4, max_expansions=32 if status == "partial" else 128,
                        prefer_feasible_ordinary=True)
        with patch.object(RouteSearch, "live_steps", change_unused_branch):
            result = await bot.navigate(FootGoal((distance, 66, 0)), rules=rules, ticks=180,
                                        timeout=15, on_plan=plans.append)
        self.assertTrue(changed)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        if gap:
            nodes = preview[0].nodes
            self.assertTrue(any(math.dist(a, b) == 2 for a, b in zip(nodes, nodes[1:])))
        self.assertEqual(retries, [])
        self.assertEqual(len(plans), 2 if status == "found" else 3)
        self.assertEqual(plans[1], preview[0])
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))

    async def test_cancel_during_preview_closes_search_before_return(self):
        actor, bot, _ = self.bent_window_fixture()
        entered, closed = asyncio.Event(), asyncio.Event()
        original = RouteSearch.live_steps
        plans = []

        def suspend(search, *args, **kwargs):
            steps = original(search, *args, **kwargs)
            if kwargs.get("forecast") is None:
                return (yield from steps)
            try:
                next(steps)
                entered.set()
                yield
                return (yield from steps)
            finally:
                steps.close()
                closed.set()

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        rules = replace(RULES, search_radius=4, prefer_feasible_ordinary=True)
        with patch.object(RouteSearch, "live_steps", suspend), patch(
            "endpilot._route_action._NAVIGATION_SEARCH_SLICE_NS", 1
        ):
            action = asyncio.create_task(bot.navigate(FootGoal((8, 66, 0)), rules=rules, ticks=180,
                                                      timeout=15, on_plan=plans.append))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
            finally:
                action.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await action
        self.assertTrue(closed.is_set())
        self.assertEqual(len(plans), 1)
        self.assertFalse(actor._action_lock.locked())

    def missing_section_fixture(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("EndPilot", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        b = actor.packets.protocol.binding
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        eye = (14.5, 67.62, .5)
        actor._positions.observe(eye, "Respawn")
        actor._positions.set_origin(eye)
        blocks._observe_column(b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=0), sub_chunks_count=0,
                                                  client_request_sub_chunk_limit=1))
        for x in range(12, 22):
            for z in range(-3, 4):
                for y in range(64, 71):
                    put_block(blocks, (x, y, z, 0), stone if y <= 65 else air)
                    put_block(blocks, (x, y, z, 1), air)
        forget_block(blocks, (16, 66, 0, 0))
        rules = replace(RULES, search_radius=4, max_expansions=32, prefer_feasible_ordinary=True)
        return actor, blocks, bot, rules, air

    async def test_axial_prefix_observes_the_missing_announced_section_before_adoption(self):
        actor, blocks, bot, rules, air = self.missing_section_fixture()
        observations, plans = [], []

        async def observe(world, sections, current, **kwargs):
            self.assertIs(world, blocks)
            self.assertTrue(current())
            self.assertEqual(plans, [])
            observations.append(frozenset(sections))
            put_block(blocks, (16, 66, 0, 0), air)
            return True

        with patch.object(actor, "_observe_navigation_terrain", side_effect=observe):
            result = await bot.navigate(FootGoal((24, 66, 0)), rules=rules, ticks=80, timeout=5,
                                        on_plan=plans.append, route_guard=lambda view: view.phase != "adopted")
        self.assertEqual(observations, [frozenset({(1, 4, 0)})])
        (plan,) = plans
        self.assertEqual(plan.nodes, tuple((x, 66, 0) for x in range(14, 19)))
        self.assertFalse(result.movement_attempted)
        self.assertLessEqual(result.expanded, 32)

    async def test_cancel_at_section_handoff_drains_request_without_walking(self):
        actor, blocks, bot, rules, _ = self.missing_section_fixture()
        entered = asyncio.Event()
        drained = asyncio.Event()
        sent, plans = [], []

        async def send(request):
            sent.append((request.center_pos.x, request.center_pos.z,
                         tuple(offset.y for offset in request.sub_chunk_pos_offsets)))
            entered.set()
            try:
                await asyncio.Future()
            finally:
                drained.set()

        actor.packets.send = send
        with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as input_writer:
            action = asyncio.create_task(bot.navigate(FootGoal((24, 66, 0)), rules=rules,
                                                       ticks=80, timeout=5, on_plan=plans.append))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
            finally:
                action.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await action
        self.assertTrue(drained.is_set())
        self.assertEqual(sent, [(1, 0, (4,))])
        self.assertEqual(plans, [])
        input_writer.assert_not_awaited()
        self.assertFalse(blocks._section_observed((1, 4, 0)))

    async def test_single_edge_windows_preview_before_arrival_and_charge_once(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        plans, starts = [], []
        original = RouteSearch.live_steps

        def record(search, *args, **kwargs):
            if kwargs.get("forecast") is not None:
                starts.append((args[0], actor.input_position[0]))
            return (yield from original(search, *args, **kwargs))

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        goal = NearGoal((3.5, 66.1, .5), .3)
        rules = replace(RULES, search_radius=1, max_expansions=128, prefer_feasible_ordinary=True)
        with patch.object(RouteSearch, "live_steps", record), \
             patch("endpilot._route_pacing.WalkPacing.has_slack", return_value=True):
            result = await bot.navigate(goal, rules=rules, ticks=100, timeout=9, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertTrue(starts)
        self.assertEqual([cell for cell, _ in starts], [plan.endpoint for plan in plans[:-1]])
        self.assertTrue(all(x < cell[0] + .5 for cell, x in starts))
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))

    async def test_fixed_sphere_guides_only_windows_outside_its_radius(self):
        rules = replace(RULES, search_radius=4, max_expansions=12, prefer_feasible_ordinary=True)
        for radius, obstacle in ((.45, False), (.45, True), (1.2, False), (3.7, False)):
            with self.subTest(radius=radius, obstacle=obstacle):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("Sphere", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                plans, speeds = [], []
                goal = NearGoal((8.1, 66.1, .5), radius)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                actor._send_typed_input = send

                def observe(plan):
                    plans.append(plan)
                    speeds.append(abs(actor._motion.velocity[0]))
                    if len(plans) == 1:
                        cell = (2, 66, 0, 0) if obstacle else (9, 66, 8, 0)
                        put_block(blocks, cell, _hashes_for_name("minecraft:stone", protocol=2259)[0])

                result = await bot.navigate(goal, rules=rules, ticks=100, timeout=9, on_plan=observe)
                if obstacle:
                    self.assertFalse(result.arrived)
                    self.assertFalse(result.movement_attempted)
                    continue
                self.assertTrue(result.arrived, result)
                statuses = ["found"] if radius == 3.7 else ["partial", "found"]
                self.assertEqual([p.status for p in plans], statuses)
                if radius == .45:
                    self.assertGreater(speeds[1], _REST_SPEED)
                elif radius == 1.2:
                    # Reach starts inside the braking area beyond the first window.
                    self.assertLess(speeds[1], _REST_SPEED)
                self.assertTrue(all(p.goal == goal for p in plans))
                self.assertLessEqual(math.dist(bot.feet_position, goal.position), radius)

    async def test_axial_budget_and_observation_controls(self):
        for mode in ("observed", "sphere", "offset", "both_outside", "blocked", "unknown", "unobserved_exit", "opted_out", "detour"):
            with self.subTest(mode=mode):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("EndPilot", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._navigation_air_supply = lambda: 300
                if mode in ("blocked", "detour"):
                    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                    put_block(blocks, (2, 66, 0, 0), stone)
                elif mode == "unknown":
                    forget_block(blocks, (2, 66, 0, 0))
                elif mode == "unobserved_exit":
                    forget_block(blocks, (5, 65, 0, 0))
                rules = replace(RULES, search_radius=4, max_expansions=512 if mode == "detour" else 5,
                                allow_swimming=True, prefer_feasible_ordinary=mode != "opted_out")
                plans = []
                goal = (NearGoal((9.1, 66., .5), .4) if mode == "sphere" else
                        FootGoal((9, 66, {"offset": 1, "both_outside": 9, "detour": 1}.get(mode, 0))))
                result = await bot.navigate(goal, rules=rules, ticks=80,
                                            timeout=5, on_plan=plans.append,
                                            route_guard=lambda view: view.phase != "adopted")
                self.assertFalse(result.movement_attempted)
                if mode in ("observed", "sphere", "offset", "both_outside"):
                    (plan,) = plans
                    self.assertEqual(plan.goal, goal)
                    self.assertEqual(plan.status, "partial")
                    self.assertEqual(plan.nodes, tuple((x, 66, 0) for x in range(5)))
                    self.assertEqual(plan.expanded, 5)
                elif mode == "detour":
                    (plan,) = plans
                    self.assertEqual(plan.status, "partial")
                    self.assertNotIn((2, 66, 0), plan.nodes)
                    self.assertTrue(any(z != 0 for _, _, z in plan.nodes))
                else:
                    self.assertEqual(plans, [])
                    self.assertEqual(result.status, "budget")

    async def test_bent_region_exit_skips_missing_and_blocked_landings(self):
        actor, blocks = RegionNativeModel().fixture(2225)
        bot = Client("Walker", protocol=2225)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2225)
        put_block(blocks, (2, 66, 0, 0), stone)
        put_block(blocks, (5, 66, 0, 0), stone)
        forget_block(blocks, (5, 65, 1, 0))
        goal = BoxGoal((8, 66, -1), (10, 66, 1))
        for enabled in (False, True):
            rules = replace(RULES, search_radius=4, max_expansions=32, prefer_feasible_ordinary=enabled)
            plans = []
            with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send:
                result = await bot.navigate(goal, rules=rules, ticks=80, timeout=5,
                                            on_plan=plans.append, route_guard=lambda view: view.phase != "adopted")
            send.assert_not_awaited()
            self.assertLessEqual(result.expanded, rules.max_expansions)
            if not enabled:
                self.assertEqual(result.status, "budget")
                self.assertEqual(plans, [])
                continue
            plan, = plans
            self.assertEqual((plan.goal, plan.status), (goal, "partial"))
            self.assertNotIn((2, 66, 0), plan.nodes)
            self.assertEqual(plan.endpoint, (4, 66, -1))

    async def test_rolling_exit_needs_level_runout_but_not_a_level_destination(self):
        for rise, step in ((7, 1), (7, -1), (6, 1)):
            with self.subTest(rise=rise, step=step):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("Walker", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                material = "minecraft:stone" if step > 0 else "minecraft:air"
                support, = _hashes_for_name(material, protocol=2259)
                for x in range(rise, 12):
                    for z in range(-8, 9):
                        put_block(blocks, (x, 66 if step > 0 else 65, z, 0), support)
                arrivals = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                def adopted(plan):
                    arrivals.append((plan.start, actor.state.velocity[0]))

                actor._send_typed_input = send
                rules = replace(RULES, search_radius=4, vertical_radius=1, prefer_feasible_ordinary=True)
                result = await bot.navigate(FootGoal((8, 66 + step, 0)), rules=rules,
                                            ticks=120, timeout=10, on_plan=adopted)
                self.assertTrue(result.arrived, result)
                self.assertEqual([start[0] for start, _ in arrivals], [0, 4])
                speed = arrivals[1][1]
                if rise == 6:
                    self.assertLess(abs(speed), _REST_SPEED)
                else:
                    self.assertGreater(speed, _REST_SPEED)

    async def test_grounded_step_carries_speed_into_the_next_approved_window(self):
        # Radius one begins with a jump. No preceding walk can start the forecast.
        for radius, step, veto in ((4, -1, False), (4, 1, False), (4, -1, True), (4, 1, True), (1, 1, False)):
            with self.subTest(radius=radius, step=step, veto=veto):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("Walker", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                material = "minecraft:air" if step < 0 else "minecraft:stone"
                support, = _hashes_for_name(material, protocol=2259)
                for x in range(radius, 12):
                    for z in range(-8, 9):
                        put_block(blocks, (x, 65 if step < 0 else 66, z, 0), support)
                frames, arrivals = [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    frames.append(bool(packet.move.x or packet.move.y))

                def guard(view):
                    if view.phase == "adopted" and view.plan.start == (radius, 66 + step, 0):
                        arrivals.append((actor.state.velocity[0], len(frames)))
                        return not veto
                    return True

                actor._send_typed_input = send
                rules = replace(RULES, search_radius=radius, vertical_radius=1, prefer_feasible_ordinary=True)
                plans = []
                result = await bot.navigate(FootGoal((2 * radius, 66 + step, 0)), rules=rules,
                                            ticks=120, timeout=10, route_guard=guard, on_plan=plans.append)
                self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
                (speed, first), = arrivals
                self.assertGreaterEqual(speed, _REST_SPEED)
                self.assertFalse(result.input_release_unconfirmed)
                if veto:
                    self.assertEqual(result.status, "stopped")
                    self.assertFalse(any(frames[first:]))
                else:
                    self.assertTrue(result.arrived, result)
                    self.assertTrue(frames[first])

    async def test_boundary_step_or_side_exit_leaves_budget_to_finish(self):
        for height, protocol in ((1, 2225), (2, 2259)):
            with self.subTest(height=height):
                actor, blocks = RegionNativeModel().fixture(protocol)
                bot = Client("Walker", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                for z in range(-3, 4):
                    for y in range(66, 66 + height):
                        put_block(blocks, (4, y, z, 0), stone)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                actor._send_typed_input = send
                plans = []
                rules = replace(RULES, search_radius=3, vertical_radius=1 if height == 1 else 0,
                                max_expansions=56, prefer_feasible_ordinary=True)
                result = await bot.navigate(FootGoal((7, 66, 0)), rules=rules, ticks=220,
                                            timeout=12, on_plan=plans.append)
                self.assertTrue(result.arrived, result)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertLessEqual(result.expanded, rules.max_expansions)
                self.assertEqual(plans[0].status, "partial")
                self.assertEqual(abs(plans[0].endpoint[2]), 0 if height == 1 else 3)
                self.assertEqual(result.stand_position, (7, 66, 0))

    async def test_walk_across_two_axes_keeps_one_search_allowance(self):
        actor, blocks = RegionNativeModel().fixture(2225)
        bot = Client("Walker", protocol=2225)
        bot._live.movement, bot._live.blocks = actor, blocks
        plans = []
        goal = FootGoal((7, 66, 7))
        rules = replace(RULES, search_radius=3, max_expansions=48, prefer_feasible_ordinary=True,
                        allow_parkour=True, allow_sprinting=True)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        result = await bot.navigate(goal, rules=rules, ticks=240, timeout=15, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertLessEqual(result.charged_ticks, 240)
        self.assertGreater(len(plans), 1)
        self.assertTrue(all(plan.goal == goal for plan in plans))
        self.assertEqual(plans[-1].endpoint, goal.position)

    async def test_missing_primary_section_does_not_delay_an_observed_second_axis(self):
        actor, blocks, bot, rules, air = self.missing_section_fixture()
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for z in range(4, 7):
            for y in range(64, 71):
                put_block(blocks, (14, y, z, 0), stone if y <= 65 else air)
                put_block(blocks, (14, y, z, 1), air)
        plans = []
        with patch.object(actor, "_observe_navigation_terrain", new_callable=AsyncMock) as observe:
            result = await bot.navigate(FootGoal((24, 66, 9)), rules=rules, ticks=80, timeout=5,
                                        on_plan=plans.append, route_guard=lambda view: view.phase != "adopted")
        observe.assert_not_awaited()
        self.assertFalse(result.movement_attempted)
        plan, = plans
        self.assertEqual(plan.nodes, tuple((14, 66, z) for z in range(5)))

    async def test_two_axis_window_prefers_larger_extent_and_x_on_tie(self):
        cases = (
            (FootGoal((9, 66, 9)), (1, 0)),
            (XZGoal((12, 9)), (1, 0)),
            (BoxGoal((-9, 66, -13), (-8, 66, -12)), (0, -1)),
            (NearXZGoal((9, -12), radius=1), (0, -1)),
            (FootGoal((-9, 66, -9)), (-1, 0)),
        )
        for goal, (dx, dz) in cases:
            with self.subTest(goal=goal):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("Walker", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                rules = replace(RULES, search_radius=4, max_expansions=5, prefer_feasible_ordinary=True)
                plans = []
                with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send:
                    result = await bot.navigate(goal, rules=rules, ticks=80, timeout=5, on_plan=plans.append,
                                                route_guard=lambda view: view.phase != "adopted")
                send.assert_not_awaited()
                self.assertFalse(result.movement_attempted)
                self.assertLessEqual(result.expanded, 5)
                plan, = plans
                self.assertEqual((plan.goal, plan.status), (goal, "partial"))
                self.assertEqual(plan.nodes, tuple((i * dx, 66, i * dz) for i in range(5)))

    async def test_two_axis_blocked_primary_uses_proved_other_axis(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        put_block(blocks, (2, 66, 0, 0), stone)
        rules = replace(RULES, search_radius=4, max_expansions=8, prefer_feasible_ordinary=True)
        plans = []
        with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send:
            result = await bot.navigate(FootGoal((9, 66, 9)), rules=rules, ticks=80, timeout=5,
                                        on_plan=plans.append, route_guard=lambda view: view.phase != "adopted")
        send.assert_not_awaited()
        self.assertFalse(result.movement_attempted)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        plan, = plans
        self.assertEqual(plan.status, "partial")
        self.assertEqual(plan.nodes, tuple((0, 66, i) for i in range(5)))

    async def test_two_axis_opted_out_or_unknown_does_not_move(self):
        for mode in ("opted_out", "unknown"):
            with self.subTest(mode=mode):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("Walker", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                if mode == "unknown":
                    forget_block(blocks, (2, 66, 0, 0))
                    forget_block(blocks, (0, 66, 2, 0))
                rules = replace(RULES, search_radius=4, max_expansions=5,
                                prefer_feasible_ordinary=mode != "opted_out")
                plans = []
                with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send:
                    result = await bot.navigate(FootGoal((9, 66, 9)), rules=rules, ticks=80, timeout=5,
                                                on_plan=plans.append, route_guard=lambda view: view.phase != "adopted")
                send.assert_not_awaited()
                self.assertFalse(result.movement_attempted)
                self.assertEqual(plans, [])
                self.assertLessEqual(result.expanded, rules.max_expansions)

    async def test_turn_at_or_after_a_window_boundary_reuses_one_search(self):
        for mode in ("turn", "roll", "reject", "exit", "changed", "wire", "unrelated"):
            with self.subTest(mode=mode):
                actor, blocks = RegionNativeModel().fixture(2259)
                bot = Client("Walker", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)

                def wall(x, z):
                    for y in (66, 67):
                        put_block(blocks, (x, y, z, 0), stone)

                wall(6, 0)
                if mode in ("roll", "reject", "exit"):
                    # The next window must enter the exit before turning.
                    wall(4, 1)
                    wall(4, -1)
                plans, sent = [], []
                goal = FootGoal((8, 66, 0))
                rules = replace(RULES, search_radius=4, prefer_feasible_ordinary=True,
                                max_expansions=128 if mode == "changed" else 48)

                blocked = []

                async def send(packet, before_send=None):
                    if mode == "wire" and len(plans) == 2 and not blocked:
                        blocked.append(len(sent))
                        wall(6, plans[1].nodes[3][2])
                    if before_send:
                        before_send()
                    sent.append(packet.pos.x)

                def observe(plan):
                    plans.append(plan)
                    if len(plans) == 2:
                        if mode == "changed":
                            wall(6, plan.nodes[3][2])
                        elif mode == "unrelated":
                            wall(-6, -6)

                def guard(view):
                    if mode == "exit" and (5, 66, 0) in view.nodes:
                        blocked.append(view.pending_exit)
                        return False
                    return not (mode == "reject" and len(plans) == 2 and view.phase == "adopted")

                actor._send_typed_input = send
                result = await bot.navigate(goal, rules=rules, ticks=180, timeout=15, on_plan=observe,
                                            route_guard=guard)
                self.assertLessEqual(result.expanded, rules.max_expansions)
                self.assertFalse(result.input_release_unconfirmed)
                if mode == "exit":
                    self.assertEqual(result.status, "stopped")
                    self.assertEqual(blocked[0], (5, 66, 0))
                    self.assertLess(max(sent), 5)
                    continue
                if mode == "wire":
                    self.assertTrue(blocked)
                    self.assertFalse(result.arrived)
                    self.assertEqual(result.reason, "edge_unavailable")
                    continue
                self.assertEqual(plans[1].start, plans[0].endpoint)
                self.assertEqual(plans[1].endpoint, goal.position)
                if mode == "reject":
                    self.assertEqual(result.status, "stopped")
                    self.assertLess(max(sent), 6)
                elif mode == "changed":
                    self.assertNotIn(plans[1].nodes[3], plans[-1].nodes)
                    self.assertTrue(result.arrived, result)
                else:
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(len(plans), 2)
                    self.assertEqual(result.expanded, sum(p.expanded for p in plans))
