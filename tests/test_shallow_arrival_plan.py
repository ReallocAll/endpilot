"""An observed shelf is a possible destination, not a new walkable surface."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import Client, FootGoal, NavigationCosts, NearXZGoal, XZGoal
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, forget_block, put_block


class ShallowArrivalPlan(IsolatedAsyncioTestCase):
    def shelf(self, protocol=2259):
        actor, blocks = RegionNativeModel().fixture(protocol)
        actor._navigation_air_supply = lambda: 300
        bot = Client("Wader", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        for x in range(1, 6):
            put_block(blocks, (x, 65, 0, 0), _SOURCE_WATER_HASH)
        rules = replace(RULES, search_radius=5, vertical_radius=1, allow_swimming=True)
        return bot, actor, blocks, rules

    def test_price_and_charge_an_exact_or_near_terminal_landing(self):
        bot, _, _, rules = self.shelf()
        rules = replace(rules, costs=NavigationCosts(walk=2, down=3, water_penalty=.5))
        for goal in (FootGoal((3, 65, 0)), NearXZGoal((4, 0), 1)):
            with self.subTest(goal=goal):
                plan = bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.cost), ("found", 8.5))
                self.assertEqual(plan.nodes, ((0, 66, 0), (3, 65, 0)))
                short = bot.plan_navigation(goal, rules=replace(rules, max_expansions=plan.expanded - 1))
                self.assertEqual((short.status, short.nodes), ("budget", ()))

    def test_two_column_drop_is_not_an_ordinary_stair_or_an_intermediate(self):
        bot, actor, blocks, rules = self.shelf()
        bank, wet = (0, 66, 0), (2, 65, 0)
        graph = actor._navigation_graph(blocks, bank, rules)
        self.assertEqual(bot.plan_navigation(FootGoal(wet), rules=rules).nodes, (bank, wet))
        self.assertIsNot(graph.edge(bank, wet), True)
        self.assertIs(graph.edge(bank, wet, shallow_arrival=True), True)
        # A fresh loss of the second braking cell invalidates this landing.
        put_block(blocks, (4, 64, 0, 0), _SOURCE_WATER_HASH)
        self.assertIsNone(graph.edge(bank, wet, shallow_arrival=True))
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        put_block(blocks, (4, 63, 0, 0), _SOURCE_WATER_HASH)
        put_block(blocks, (4, 63, 0, 1), air)
        self.assertIs(graph.edge(bank, wet, shallow_arrival=True), False)
        self.assertNotEqual(bot.plan_navigation(FootGoal(wet), rules=rules).status, "found")

    def test_permissions_window_and_older_protocol_cannot_borrow_the_wet_stop(self):
        goal = FootGoal((3, 65, 0))
        bot, actor, _, rules = self.shelf()
        rules = replace(rules, max_expansions=16)
        self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "found")
        for options in (dict(search_radius=4), dict(allow_swimming=False), dict(allow_open_doors=True),
                        dict(max_digs=1), dict(max_placements=1)):
            with self.subTest(options=options):
                self.assertFalse(bot.plan_navigation(goal, rules=replace(rules, **options)).nodes)
        self.assertFalse(bot.plan_navigation(XZGoal((3, 0)), rules=rules).nodes)
        actor._navigation_air_supply = lambda: 79
        self.assertFalse(bot.plan_navigation(goal, rules=rules).nodes)
        older, _, _, _ = self.shelf(2225)
        self.assertFalse(older.plan_navigation(goal, rules=rules).nodes)

    async def test_missing_braking_support_requests_evidence_without_input(self):
        bot, actor, blocks, rules = self.shelf()
        b = bot.protocol.binding
        blocks._observe_column(b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=0), sub_chunks_count=0,
                                                  client_request_sub_chunk_limit=10))
        forget_block(blocks, (5, 64, 0, 0))
        with (patch.object(actor, "_send_typed_input", new_callable=AsyncMock) as send,
              patch.object(actor, "_observe_navigation_terrain", return_value=False) as request):
            result = await bot.navigate(FootGoal((3, 65, 0)), rules=rules, ticks=150, timeout=10)
            self.assertEqual((result.status, result.frames), ("unknown", 0))
            request.assert_awaited_once()
            self.assertEqual(request.await_args.args[1], {(0, 4, 0)})
            send.assert_not_awaited()
