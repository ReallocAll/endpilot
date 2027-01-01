"""A blocked goal can have a complete dry route beside an uncertain exit."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import BoxGoal, Client, FootGoal, NearXZGoal
from endpilot._route_action import NavigationRun
from endpilot._route_recovery import RouteRecovery
from endpilot._route_search import RouteSearch
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class UnknownWindowDetour(IsolatedAsyncioTestCase):
    def enclosure(self, protocol=2259, *, closed=False):
        actor, blocks = RegionNativeModel().fixture(protocol)
        actor._navigation_air_supply = lambda: 300
        bot = Client("Walker", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
        # The east goal requires leaving through the west, then walking
        # outside the first window. The last wall can seal that exit.
        walls = {(x, z) for x in range(-3, 2) for z in (-2, 2)}
        walls.update((1, z) for z in range(-1, 2))
        if closed:
            walls.update((-4, z) for z in range(-2, 3))
        for x, z in walls:
            for y in (66, 67, 68):
                put_block(blocks, (x, y, z, 0), stone)
        rules = replace(RULES, search_radius=2, allow_swimming=True, max_expansions=160,
                        prefer_feasible_ordinary=True)
        return bot, actor, blocks, rules

    async def test_water_continues_beyond_window_beside_known_dry_exit(self):
        bot, actor, blocks, rules = self.enclosure()
        # Keep terrain requests enabled. The dry proof shares the allowance
        # left after searching for an observed bank or missing section.
        blocks._columns[0, 0].received[7] = None
        rules = replace(rules, max_expansions=82)
        for x in range(-6, 0):
            put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        goal = FootGoal((6, 66, 0))
        plans = []
        result = await bot.navigate(goal, rules=rules, ticks=240, timeout=20, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, goal.position)
        self.assertLess(plans[0].endpoint[0], 0)
        self.assertEqual(plans[0].expanded, result.expanded)
        self.assertTrue(all(p.goal == goal and not (p.edits or p.passages) for p in plans))
        self.assertFalse(any(x < 0 and z == 0 for p in plans for x, _, z in p.nodes))

    def side_gap(self, *, start_z=0):
        actor, blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        b = bot.protocol.binding
        if start_z:
            pos = (0.5, 67.62, start_z + 0.5)
            actor._positions.observe(pos, "Respawn")
            actor._positions.set_origin(pos)
        blocks._observe_column(b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=0), sub_chunks_count=0,
                                                  client_request_sub_chunk_limit=10))
        # Open water to the west and a known dry exit south. Only the
        # missing northern step leads around the wall within this window.
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        radius = 2 + start_z
        for z in range(-1, start_z + radius + 1):
            for y in (66, 67, 68):
                put_block(blocks, (1, y, z, 0), stone)
        for x in range(-5, 0):
            put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH)
        forget_block(blocks, (0, 66, -1, 0))
        rules = replace(RULES, search_radius=radius, allow_swimming=True, prefer_feasible_ordinary=True,
                        max_expansions=40)
        return bot, actor, blocks, rules

    async def test_side_gap_beside_open_water_still_requests_the_missing_section(self):
        for wait in (False, True):
            with self.subTest(wait_for_announcement=wait):
                bot, actor, blocks, rules = self.side_gap()
                if wait:
                    # From an observed section the player can wait for the adjoining column.
                    blocks._columns[0, 0].received[4] = None
                else:
                    b = bot.protocol.binding
                    blocks._observe_column(b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=-1), sub_chunks_count=0,
                                                              client_request_sub_chunk_limit=10))
                with (patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send,
                      patch.object(actor, "_observe_navigation_terrain", return_value=False) as request):
                    result = await bot.navigate(FootGoal((6, 66, 0)), rules=rules, ticks=200, timeout=10,
                                                route_guard=lambda view: view.phase != "adopted")
                    request.assert_awaited_once()
                    self.assertEqual(request.await_args.args[1], {(0, 4, -1)})
                    self.assertIs(request.await_args.kwargs["await_announcement"], wait)
                    self.assertEqual(result.status, "unknown")
                    send.assert_not_awaited()

    async def test_side_gap_still_allows_approaching_an_unannounced_column(self):
        bot, actor, blocks, rules = self.side_gap(start_z=1)
        blocks._columns[0, 0].received[4] = None
        plans = []
        with (patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send,
              patch.object(actor, "_observe_navigation_terrain", return_value=False) as request):
            result = await bot.navigate(FootGoal((6, 66, 1)), rules=replace(rules, max_expansions=110),
                                        ticks=200, timeout=10,
                                        route_guard=lambda view: view.phase != "adopted", on_plan=plans.append)
            self.assertEqual(result.status, "stopped")
            self.assertEqual([p.nodes for p in plans], [((0, 66, 1), (0, 66, 0))])
            request.assert_not_awaited()
            send.assert_not_awaited()

    async def test_unrequestable_side_gap_leaves_room_for_the_known_dry_detour(self):
        bot, actor, _, rules = self.side_gap()
        plans = []
        with (patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send,
              patch.object(actor, "_observe_navigation_terrain", return_value=False) as request):
            # The first pass alone can exhaust the allowance. It cannot authorize a move.
            short = await bot.navigate(FootGoal((6, 66, 0)), rules=replace(rules, max_expansions=8),
                                       ticks=200, timeout=10, route_guard=lambda view: view.phase != "adopted")
            self.assertEqual((short.status, short.frames), ("budget", 0))
            result = await bot.navigate(FootGoal((6, 66, 0)), rules=rules, ticks=200, timeout=10,
                                        route_guard=lambda view: view.phase != "adopted", on_plan=plans.append)
            self.assertEqual(result.status, "stopped")
            self.assertLessEqual(result.expanded, rules.max_expansions)
            self.assertEqual([p.endpoint for p in plans], [(0, 66, 2)])
            request.assert_not_awaited()
            send.assert_not_awaited()

    async def test_open_water_preserves_the_request_for_a_real_bank(self):
        actor, blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        # Two high banks and two open water lanes. Neither has a known exit.
        for x, z in ((-1, 0), (0, -1)):
            for y in (66, 67):
                put_block(blocks, (x, y, z, 0), stone)
        for n in range(1, 9):
            for x, z in ((n, 0), (0, n)):
                put_block(blocks, (x, 65, z, 0), _SOURCE_WATER_HASH)
        goal = NearXZGoal((6, 0), 0)
        rules = replace(RULES, search_radius=7, vertical_radius=1, allow_swimming=True,
                        prefer_feasible_ordinary=True, max_expansions=8)
        self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "unknown")
        blocks._columns[0, 0].received[7] = None
        with (patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send,
              patch.object(RouteSearch, "terrain_coverage", return_value=(True, False)),
              patch.object(NavigationRun, "observe_candidate", return_value=False) as observe):
            result = await bot.navigate(goal, rules=rules, ticks=110, timeout=6)
            self.assertEqual(result.status, "unknown")
            observe.assert_not_awaited()
            # A six-block crossing now has a dry bank and braking cell,
            # but headroom at the landing still needs a real observation.
            for x in (6, 7):
                put_block(blocks, (x, 65, 0, 0), stone)
            forget_block(blocks, (6, 67, 0, 0))
            result = await bot.navigate(goal, rules=rules, ticks=110, timeout=6)
            self.assertEqual(result.status, "unknown")
            observe.assert_awaited_once()
            send.assert_not_awaited()
        put_block(blocks, (6, 67, 0, 0), air)
        self.assertEqual(bot.plan_navigation(goal, rules=rules).nodes, ((0, 66, 0), (6, 66, 0)))

    async def test_distant_bank_requires_observed_support_before_adoption(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                actor, blocks = RegionNativeModel().fixture(protocol)
                actor._navigation_air_supply = lambda: 300
                bot = Client("Walker", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                b = bot.protocol.binding
                blocks._observe_column(b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=0), sub_chunks_count=0,
                                                          client_request_sub_chunk_limit=10))
                stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                for x, z in ((-1, 0), (0, -1), (0, 1)):
                    for y in (66, 67):
                        put_block(blocks, (x, y, z, 0), stone)
                for x in range(1, 12):
                    put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH)
                goal = NearXZGoal((9, 0), 0)
                rules = replace(RULES, search_radius=10, allow_swimming=True,
                                prefer_feasible_ordinary=True, max_expansions=8)
                plans = []

                async def observe(world, sections, current, **kwargs):
                    self.assertEqual(sections, {(0, 4, 0)})
                    self.assertTrue(current())
                    self.assertFalse(plans)
                    put_block(world, (9, 65, 0, 0), stone)
                    return True

                async def navigate(bounds):
                    return await bot.navigate(goal, rules=bounds, ticks=150, timeout=12, on_plan=plans.append,
                                              route_guard=lambda view: view.phase != "adopted")

                with (patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send,
                      patch.object(actor, "_observe_navigation_terrain", side_effect=observe) as request):
                    self.assertEqual((await navigate(rules)).status, "unknown")
                    request.assert_not_awaited()
                    # Leave the braking cell solid and only the bank support missing.
                    put_block(blocks, (10, 65, 0, 0), stone)
                    forget_block(blocks, (9, 65, 0, 0))
                    self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "unknown")
                    # The same gap cannot end a crossing without room to brake.
                    self.assertEqual((await navigate(replace(rules, search_radius=9))).status, "unknown")
                    request.assert_not_awaited()
                    result = await navigate(rules)
                    request.assert_awaited_once()
                    self.assertEqual(result.status, "stopped")
                    self.assertEqual([p.nodes for p in plans], [((0, 66, 0), (9, 66, 0))])
                    send.assert_not_awaited()

    async def test_missing_side_exit_needs_a_complete_proof_within_its_allowance(self):
        for limit, closed in ((160, False), (60, False), (160, True)):
            with self.subTest(limit=limit, closed=closed):
                bot, actor, blocks, rules = self.enclosure(2225, closed=closed)
                forget_block(blocks, (-3, 66, 0, 0))
                plans = []
                with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send:
                    result = await bot.navigate(FootGoal((6, 66, 0)), rules=replace(rules, max_expansions=limit),
                                                ticks=240, timeout=10, on_plan=plans.append,
                                                route_guard=lambda view: view.phase != "adopted")
                send.assert_not_awaited()
                if closed or limit == 60:
                    self.assertEqual((result.status, plans), ("unknown", []))
                    self.assertLess(result.expanded, limit)
                else:
                    self.assertEqual(result.status, "stopped")
                    self.assertLess(plans[0].endpoint[0], 0)

    async def test_offer_of_unknown_direct_edge_preserves_a_request_or_announcement_wait(self):
        for coverage in ((True, False), (False, True), (False, False)):
            with self.subTest(coverage=coverage):
                bot, actor, blocks, rules = self.enclosure()
                blocks._columns[0, 0].received[7] = None
                for y in (66, 67, 68):
                    forget_block(blocks, (1, y, 0, 0))
                with (patch.object(RouteSearch, "terrain_coverage", return_value=coverage),
                      patch.object(NavigationRun, "observe_candidate", return_value=False) as observe,
                      patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send):
                    result = await bot.navigate(FootGoal((2, 66, 0)), rules=rules, ticks=200, timeout=10,
                                                route_guard=lambda view: view.phase != "adopted")
                send.assert_not_awaited()
                if any(coverage):
                    self.assertEqual(result.status, "unknown")
                    observe.assert_awaited_once()
                else:
                    self.assertEqual(result.status, "stopped")
                    observe.assert_not_awaited()

    async def test_distant_region_approaches_unannounced_column_before_speculating(self):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        actor._positions.observe((2.5, 67.62, 4.5), "Respawn")
        actor._positions.set_origin(actor.position)
        # A dry corridor ends at the last observed column. There is
        # enough budget to check it, but not to flood the unseen area.
        blocks._columns[0, 0].received[4] = None
        del blocks._columns[-1, 0]
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in range(8):
            for z in (3, 5):
                for y in range(66, 70):
                    put_block(blocks, (x, y, z, 0), stone)
        rules = replace(RULES, search_radius=3, vertical_radius=2,
                        prefer_feasible_ordinary=True, max_expansions=38)
        for goal, status in ((NearXZGoal((-9, 4), 2), "partial"),
                             (BoxGoal((-10, 64, 4), (-8, 70, 5)), "partial"),
                             (NearXZGoal((-1, 4), 1), "found")):
            with self.subTest(goal=goal):
                plans = []
                with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send:
                    result = await bot.navigate(goal, rules=rules, ticks=150, timeout=8,
                                                on_plan=plans.append, route_guard=lambda v: v.phase != "adopted")
                send.assert_not_awaited()
                self.assertEqual(result.status, "stopped")
                self.assertEqual(len(plans), 1)
                self.assertEqual((plans[0].goal, plans[0].status), (goal, status))
                self.assertEqual(plans[0].nodes, ((2, 66, 4), (1, 66, 4), (0, 66, 4)))

    async def test_other_policies_keep_the_unknown_exit_without_a_probe(self):
        for options in (dict(prefer_feasible_ordinary=False), dict(max_digs=1),
                        dict(max_placements=1), dict(allow_open_doors=True)):
            with self.subTest(options=options):
                bot, actor, blocks, rules = self.enclosure()
                forget_block(blocks, (-3, 66, 0, 0))
                with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send:
                    result = await bot.navigate(FootGoal((6, 66, 0)), rules=replace(rules, **options),
                                                ticks=240, timeout=10,
                                                route_guard=lambda view: view.phase != "adopted")
                self.assertEqual(result.status, "unknown")
                send.assert_not_awaited()

    async def test_stalled_recovery_does_not_pay_again_for_the_same_failed_detour(self):
        counts = []
        for recovering in (False, True):
            bot, actor, blocks, rules = self.enclosure(closed=True)
            forget_block(blocks, (-3, 66, 0, 0))
            with (patch.object(RouteRecovery, "take_probe", return_value=recovering),
                  patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send):
                result = await bot.navigate(FootGoal((6, 66, 0)), rules=rules, ticks=240, timeout=10)
            self.assertEqual(result.status, "unknown")
            send.assert_not_awaited()
            counts.append(result.expanded)
        # Both orders pay once for local search and once for the dry proof.
        self.assertEqual(*counts)

    async def test_distant_unpublished_goal_keeps_a_detour_to_the_near_edge(self):
        for center, ready in ((21, False), (21, True), (16, True)):
            with self.subTest(center=center, requestable=ready):
                bot, actor, blocks, rules = self.side_gap()
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                # Leave a dry side exit and a missing, unrequestable step.
                # The east wall extends beyond both sides of the first window.
                for x in range(-5, 0):
                    put_block(blocks, (x, 65, 0, 0), stone)
                for z in (-2, -3):
                    for y in (66, 67, 68):
                        put_block(blocks, (1, y, z, 0), stone)
                blocks._published_bounds = (-1, 0, -1, 0)
                if ready:
                    b = bot.protocol.binding
                    blocks._observe_column(b.LevelChunkPacket(
                        pos=b.ChunkPos(x=0, z=-1), sub_chunks_count=0, client_request_sub_chunk_limit=10))
                actor._observe_navigation_terrain = request = AsyncMock(return_value=False)
                plans = []
                with patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send:
                    result = await bot.navigate(
                        NearXZGoal((center, 0), 5), rules=replace(rules, max_expansions=520),
                        ticks=200, timeout=10, route_guard=lambda view: view.phase != "adopted",
                        on_plan=plans.append)
                send.assert_not_awaited()
                if ready and center == 21:
                    request.assert_awaited_once()
                    self.assertEqual(request.await_args.args[1], {(0, 4, -1)})
                else:
                    request.assert_not_awaited()
                if center == 21:
                    self.assertEqual((result.status, plans), ("unknown", []))
                    self.assertLess(result.expanded, 520)
                else:
                    # The center is still outside, but x=11 is reachable.
                    self.assertEqual(result.status, "stopped")
                    self.assertEqual(plans[0].status, "partial")
