"""Navigation edits share the real input budget; the peer supplies observations."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch
from types import SimpleNamespace as NS

from endpilot import AnyGoal, BoxGoal, Client, FootGoal, NavigationRules
from endpilot._navigation_interactions import NavigationInteractions
from endpilot._navigation_search import _OrdinaryPlanEdgeMemo
from endpilot._route_edits import EditAttempt
from endpilot import _navigation_edits
from endpilot._navigation_edits import GraphEdits, _NO_EDITS
from endpilot._route_contracts import _NavigationEditResources
from native_ground import RULES, RegionNativeModel, forget_block, put_block
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
import test_public_wire_receipts as core


class EditReceipts(IsolatedAsyncioTestCase):
    bot, peer, connect, task, applied = (core.CoreContracts.bot,core.CoreContracts.peer,
        core.CoreContracts.connect,core.CoreContracts.task,core.CoreContracts.applied)
    play, block, slot = core.CoreContracts.play,core.CoreContracts.block,core.CoreContracts.slot

    def adjacent_uphill_fixture(self, *, open_side=None, protected=()):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Adjacent", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        candidates = ((1, 67, 0), (-1, 67, 0))
        for x, y, z in candidates:
            put_block(blocks, (x, y - 1, z, 0), stone)
            if (x, y, z) != open_side:
                put_block(blocks, (x, y, z, 0), dirt)
        rules = replace(RULES, search_radius=2, vertical_radius=2, max_expansions=12,
                        max_digs=2, max_placements=0, dig_blocks=("minecraft:dirt",),
                        protected_digs=tuple(protected), edit_policy="adjacent")
        return actor, bot, candidates, rules

    def test_adjacent_any_goal_skips_protected_and_keeps_shared_budget(self):
        first, second = (1, 67, 0), (-1, 67, 0)
        actor, bot, _, rules = self.adjacent_uphill_fixture(protected=(first,))
        goal = AnyGoal((FootGoal(first), FootGoal(second)))
        stock = _NavigationEditResources(can_dig=lambda _: True)
        with (patch.object(NavigationInteractions, "resources", return_value=stock),
              patch.object(actor, "_send_typed_input") as send):
            plan = bot.plan_navigation(goal, rules=rules)
        send.assert_not_called()
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.goal, goal)
        self.assertEqual(plan.nodes, ((0, 66, 0), second))
        self.assertEqual([(edit.kind, edit.position) for edit in plan.edits], [("dig", second)])
        self.assertLessEqual(plan.expanded, rules.max_expansions)
        self.assertGreaterEqual(plan.expanded, 2)

    def test_adjacent_any_goal_prefers_open_sibling_before_dig(self):
        second = (-1, 67, 0)
        actor, bot, candidates, rules = self.adjacent_uphill_fixture(open_side=second)
        goal = AnyGoal(tuple(FootGoal(cell) for cell in candidates))
        stock = _NavigationEditResources(can_dig=lambda _: True)
        with (patch.object(NavigationInteractions, "resources", return_value=stock),
              patch.object(actor, "_send_typed_input") as send):
            plan = bot.plan_navigation(goal, rules=rules)
        send.assert_not_called()
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.goal, goal)
        self.assertEqual(plan.nodes, ((0, 66, 0), second))
        self.assertEqual(plan.edits, ())
        self.assertLessEqual(plan.expanded, rules.max_expansions)

    def test_adjacent_any_goal_tie_order_and_budget(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                actor, bot, candidates, rules = self.adjacent_uphill_fixture()
                if reverse:
                    candidates = candidates[::-1]
                goal = AnyGoal(tuple(FootGoal(cell) for cell in candidates))
                stock = _NavigationEditResources(can_dig=lambda _: True)
                with (patch.object(NavigationInteractions, "resources", return_value=stock),
                      patch.object(actor, "_send_typed_input") as send):
                    small = bot.plan_navigation(goal, rules=replace(rules, max_expansions=1))
                    plan = bot.plan_navigation(goal, rules=rules)
                send.assert_not_called()
                self.assertEqual(small.status, "budget")
                self.assertLessEqual(small.expanded, 1)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.goal, goal)
                self.assertEqual(plan.nodes, ((0, 66, 0), candidates[0]))
                self.assertEqual([(edit.kind, edit.position) for edit in plan.edits], [("dig", candidates[0])])
                self.assertLessEqual(plan.expanded, rules.max_expansions)

    def test_edit_prefilters_only_a_definitely_blocked_final_edge(self):
        actor, blocks = RegionNativeModel().fixture(2225)
        source, lower = (0, 66, 0), (1, 65, 0)
        floor = (1, 64, 0, 0)
        stone, = _hashes_for_name("minecraft:stone", protocol=2225)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2225)
        put_block(blocks, (*lower, 0), dirt)
        rules = NavigationRules(search_radius=2, vertical_radius=2, max_digs=1, max_placements=0,
                                dig_blocks=("minecraft:dirt",), allow_swimming=False)
        graph = actor._navigation_graph(blocks, source, rules)

        for status in ("missing", "unknown", "supported"):
            with self.subTest(status=status):
                if status == "unknown":
                    forget_block(blocks, floor)
                else:
                    put_block(blocks, floor, HASHED_AIR_RUNTIME_ID if status == "missing" else stone)
                with patch.object(_navigation_edits, "trace_mining_face",
                                  wraps=_navigation_edits.trace_mining_face) as ray:
                    result = graph._edit_step(graph, source, lower, _NO_EDITS, (), None,
                                              lambda _: True, 0, None, lambda _: False)
                if status == "missing":
                    self.assertIsNone(result)
                    ray.assert_not_called()
                else:
                    self.assertIsNotNone(result)
                    ray.assert_called_once()
                    _, (edit,), confirmed = result
                    self.assertEqual((edit.kind, edit.position), ("dig", lower))
                    self.assertEqual(confirmed, status == "supported")

    def test_unproved_direct_edit_does_not_suppress_an_alternate_stance(self):
        actor, blocks = RegionNativeModel().fixture(2225)
        bot = Client("Miner", protocol=2225)
        bot._live.movement, bot._live.blocks = actor, blocks
        target = (1, 66, 0)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2225)
        put_block(blocks, (*target, 0), dirt)
        rules = NavigationRules(search_radius=2, vertical_radius=0, max_expansions=200,
                                max_digs=1, max_placements=0, dig_blocks=("minecraft:dirt",),
                                allow_swimming=False, allow_parkour=False, allow_sprinting=False)
        stock = _NavigationEditResources(can_dig=lambda cell: True)
        trace = _navigation_edits.trace_mining_face

        def obstruct_start(eye, *args, **kwargs):
            hit = trace(eye, *args, **kwargs)
            return replace(hit, status="miss") if eye[0] < 1 else hit

        with (patch.object(NavigationInteractions, "resources", return_value=stock),
              patch.object(_navigation_edits, "trace_mining_face", side_effect=obstruct_start)):
            plan = bot.plan_navigation(FootGoal(target), rules=rules)
        self.assertEqual(plan.status, "found")
        self.assertEqual(plan.cost, 11)
        edit, = plan.edits
        self.assertEqual(edit.position, target)
        self.assertEqual(edit.stance, plan.nodes[-2])
        self.assertNotEqual(edit.stance, plan.nodes[0])

    def test_fast_edit_priority_can_trade_extra_digs_for_fewer_expansions(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Audit", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        row = tuple((x, 66, 0) for x in (1, 2, 3))
        for position in row:
            put_block(blocks, (*position, 0), dirt)
        rules = replace(RULES, search_radius=3, max_expansions=200, max_digs=3,
                        dig_blocks=("minecraft:dirt",))
        for invalid in (0, .9, True, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                replace(rules, edit_heuristic_weight=invalid)
        goal = FootGoal(row[-1])
        stock = _NavigationEditResources(can_dig=lambda _: True)
        with patch.object(NavigationInteractions, "resources", return_value=stock):
            ranked = bot.plan_navigation(goal, rules=rules)
            weighted = bot.plan_navigation(goal, rules=replace(rules, edit_heuristic_weight=100))
            protected = bot.plan_navigation(goal, rules=replace(
                rules, edit_heuristic_weight=100, protected_digs=row[:2]))
        self.assertEqual((ranked.status, ranked.cost, len(ranked.edits)), ("found", 13, 1))
        self.assertEqual((weighted.status, weighted.cost), ("found", 27))
        self.assertEqual(tuple(edit.position for edit in weighted.edits), row)
        self.assertLess(weighted.expanded, ranked.expanded)
        self.assertEqual((protected.status, protected.cost), ("found", 13))
        self.assertEqual(tuple(edit.position for edit in protected.edits), (row[-1],))

    def test_walk_memo_limits_default_capabilities_to_level_cardinal_edges(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        start, target, diagonal = (0, 66, 0), (1, 66, 0), (1, 66, 1)
        rules = replace(RULES, allow_swimming=True, allow_parkour=True,
                        allow_sprinting=True, max_digs=1)
        graph = actor._navigation_graph(blocks, start, rules)
        memo = _OrdinaryPlanEdgeMemo(graph, level_only=True)
        proof = blocks.terrain_proof()
        with patch.object(type(graph), "edge", wraps=graph.edge) as edge:
            with blocks._track_navigation_terrain(proof):
                expected = memo.edge(start, target)
                self.assertIs(memo.edge(start, target), expected)
                self.assertEqual(edge.call_count, 1)
                memo.edge(start, diagonal)
                memo.edge(start, diagonal)
                self.assertEqual(edge.call_count, 3)
                # A changed destination must not reuse the earlier dry result.
                dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
                put_block(blocks, (*target, 0), dirt)
            proof = blocks.terrain_proof()
            with blocks._track_navigation_terrain(proof):
                self.assertIs(memo.edge(start, target), False)
                self.assertIs(memo.edge(start, target), False)
                self.assertEqual(edge.call_count, 5)

    def test_default_capability_memo_preserves_plan_and_cost(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Memo", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        rules = replace(RULES, allow_swimming=True, allow_parkour=True,
                        allow_sprinting=True, max_digs=1, max_placements=0,
                        edit_policy="cost", search_radius=5, max_expansions=128)
        goal = FootGoal((3, 66, 0))
        calls = []

        class RecordingMemo(_OrdinaryPlanEdgeMemo):
            def edge(self, source, destination):
                calls.append((source, destination))
                return super().edge(source, destination)

        with patch.object(NavigationInteractions, "resources", return_value=_NavigationEditResources(can_dig=lambda _: True)):
            with patch("endpilot._navigation_search._OrdinaryPlanEdgeMemo", return_value=None):
                baseline = bot.plan_navigation(goal, rules=rules)
            with patch("endpilot._navigation_search._OrdinaryPlanEdgeMemo", RecordingMemo):
                result = bot.plan_navigation(goal, rules=rules)
        self.assertTrue(calls)
        self.assertEqual((result.status, result.nodes, result.cost, result.edits),
                         (baseline.status, baseline.nodes, baseline.cost, baseline.edits))
        self.assertEqual(result.expanded, baseline.expanded)

    def test_walk_memo_respects_terrain_collectors_and_revisions(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        start, target = (0, 66, 0), (1, 66, 0)
        graph = actor._navigation_graph(blocks, start, replace(RULES, max_digs=1))
        memo = _OrdinaryPlanEdgeMemo(graph)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        first, second = blocks.terrain_proof(), blocks.terrain_proof()
        with patch.object(type(graph), "edge", wraps=graph.edge) as edge:
            with blocks._track_navigation_terrain(first):
                self.assertIs(memo.edge(start, target), True)
                self.assertIs(memo.edge(start, target), True)
                self.assertEqual(edge.call_count, 1)
                with blocks._track_missing_sections():
                    self.assertIs(memo.edge(start, target), True)
                self.assertEqual(edge.call_count, 2)
            with blocks._track_navigation_terrain(second):
                self.assertIs(memo.edge(start, target), True)
                self.assertEqual(edge.call_count, 3)
                put_block(blocks, (*target, 0), dirt)
                self.assertIs(memo.edge(start, target), False)
            self.assertFalse(first.current)
            self.assertFalse(second.current)

    def test_last_dig_still_allows_walking_but_no_more_edit_probes(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Miner", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        for z in range(-2, 3):
            put_block(blocks, (1, 66, z, 0), dirt)
        rules = replace(RULES, search_radius=2, max_expansions=500, max_digs=1,
                        max_placements=0, dig_blocks=("minecraft:dirt",))
        stock = _NavigationEditResources(can_dig=lambda _: True)
        prepare = GraphEdits._prepare_edit

        def probe(window, graph, source, destination, edits, *args, **kwargs):
            self.assertEqual(edits.dig_count, 0)
            return prepare(window, graph, source, destination, edits, *args, **kwargs)

        goal = FootGoal((2, 66, 0))
        with (patch.object(NavigationInteractions, "resources", return_value=stock),
              patch.object(GraphEdits, "_prepare_edit", probe)):
            with blocks._track_navigation_terrain(blocks.terrain_proof()):
                route = bot.plan_navigation(goal, rules=rules)
            self.assertEqual((route.status, route.cost), ("found", 10))
            self.assertEqual([edit.position for edit in route.edits], [(1, 66, 0)])
            put_block(blocks, (*goal.position, 0), dirt)
            self.assertEqual(bot.plan_navigation(goal, rules=rules).status, "unreachable")
        with patch.object(NavigationInteractions, "resources", return_value=stock):
            both = bot.plan_navigation(goal, rules=replace(rules, max_digs=2))
        self.assertEqual((both.status, both.cost, len(both.edits)), ("found", 18, 2))

    def test_any_foot_goal_bound_with_authorized_dig(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Miner", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        targets = ((4, 66, 0), (0, 66, 5))
        for position in targets:
            put_block(blocks, (*position, 0), dirt)
        goal = AnyGoal(tuple(FootGoal(position) for position in targets))
        rules = replace(RULES, search_radius=5, vertical_radius=0, max_expansions=1500,
                        max_digs=1, max_placements=0, dig_blocks=("minecraft:dirt",))
        stock = _NavigationEditResources(can_dig=lambda _: True)
        with (patch.object(NavigationInteractions, "resources", return_value=stock),
              patch.object(actor, "_send_typed_input") as send):
            full = bot.plan_navigation(goal, rules=rules)
            tight = bot.plan_navigation(goal, rules=replace(rules, max_expansions=210))
        send.assert_not_called()
        self.assertEqual(full.status, "found")
        self.assertEqual((full.goal, full.endpoint, full.cost), (goal, targets[0], 12))
        self.assertEqual([(edit.kind, edit.position) for edit in full.edits], [("dig", targets[0])])
        self.assertEqual(tight.status, "found")
        self.assertEqual((tight.goal, tight.endpoint, tight.cost, tight.edits),
                         (full.goal, full.endpoint, full.cost, full.edits))
        self.assertLessEqual(tight.expanded, 210)

    def test_survival_placement_uses_reach_after_an_earlier_planned_edit(self):
        for protocol in (2193, 2225, 2259):
            with self.subTest(protocol=protocol):
                self.check_tower_plan(protocol)

    def check_tower_plan(self, protocol):
        actor, blocks = RegionNativeModel().fixture(protocol)
        bot = Client("ContractBot", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        for layer in (0, 1):
            put_block(blocks, (0, 71, 0, layer), HASHED_AIR_RUNTIME_ID)
        rules = NavigationRules(search_radius=1, vertical_radius=3, allow_swimming=False,
                                allow_parkour=False, allow_sprinting=False, max_digs=0,
                                max_placements=2, support_block="minecraft:dirt")

        def plan(count, *, selected_rules=rules):
            stock = _NavigationEditResources(placement_materials=(("minecraft:dirt", count),))
            with patch.object(NavigationInteractions, "resources", return_value=stock):
                return bot.plan_navigation(FootGoal((0, 68, 0)), rules=selected_rules)

        route = plan(2)
        self.assertEqual(route.status, "found")
        self.assertEqual([(edit.kind, edit.position) for edit in route.edits],
                         [("place", (0, 66, 0)), ("place", (0, 67, 0))])
        self.assertIs(bot.observed_block((0, 66, 0)).is_air, True)
        self.assertNotEqual(plan(1).status, "found")
        self.assertTrue(rules.allow_tower)
        self.assertNotEqual(plan(2, selected_rules=replace(rules, allow_tower=False)).status, "found")
        with self.assertRaises(TypeError):
            replace(rules, allow_tower=0)

    def test_pillar_through_a_ceiling_charges_each_break_and_reuses_cleared_space(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Climb", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for layer in (0, 1):
            put_block(blocks, (0, 71, 0, layer), HASHED_AIR_RUNTIME_ID)
        for x, z in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            for y in range(66, 70):
                put_block(blocks, (x, y, z, 0), stone)
        for y in (68, 69):
            put_block(blocks, (0, y, 0, 0), dirt)
        goal = FootGoal((0, 69, 0))
        rules = replace(RULES, search_radius=1, vertical_radius=3, max_digs=2, max_placements=3,
                        support_block="minecraft:dirt", dig_blocks=("minecraft:dirt",))
        stock = _NavigationEditResources(placement_materials=(("minecraft:dirt", 3),), can_dig=lambda _: True)
        with patch.object(NavigationInteractions, "resources", return_value=stock):
            plan = bot.plan_navigation(goal, rules=rules)
            self.assertEqual(plan.status, "found")
            self.assertEqual([(e.kind, e.position[1]) for e in plan.edits],
                             [("dig", 68), ("dig", 69), ("place", 66), ("place", 67), ("place", 68)])
            for limited in (replace(rules, max_digs=1), replace(rules, protected_digs=((0, 69, 0),)),
                            replace(rules, allow_tower=False)):
                self.assertNotEqual(bot.plan_navigation(goal, rules=limited).status, "found")
            forget_block(blocks, (0, 69, 0, 0))
            unresolved = bot.plan_navigation(FootGoal((0, 67, 0)), rules=rules)
            self.assertEqual(unresolved.status, "unknown")
            self.assertFalse(unresolved.edits)

    def test_disabling_towers_keeps_adjacent_placement(self):
        for protocol in (2193, 2225, 2259):
            with self.subTest(protocol=protocol):
                self.check_adjacent_placement(protocol)

    def check_adjacent_placement(self, protocol):
        actor, blocks = RegionNativeModel().fixture(protocol)
        bot = Client("ContractBot", protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        put_block(blocks, (1, 65, 0, 0), HASHED_AIR_RUNTIME_ID)
        rules = NavigationRules(search_radius=1, vertical_radius=1, max_digs=0,
                                max_placements=1, allow_tower=False, support_block="minecraft:dirt",
                                allow_swimming=False, allow_sprinting=False, allow_parkour=False)
        stock = _NavigationEditResources(placement_materials=(("minecraft:dirt", 1),))
        with patch.object(NavigationInteractions, "resources", return_value=stock):
            plan = bot.plan_navigation(FootGoal((1, 66, 0)), rules=rules)
        self.assertEqual(plan.status, "found")
        self.assertEqual([(e.kind, e.position) for e in plan.edits], [("place", (1, 65, 0))])

    def test_support_resources_require_supported_palette_and_version(self):
        material=object()
        for protocol,readable,expected in ((2193,True,True),(2193,False,False),
                                           (2259,True,True),(2259,False,False),
                                           (2225,False,True),(2169,True,False),(1001,True,False)):
            with self.subTest(protocol=protocol,readable=readable):
                blocks=NS(_protocol=protocol,_can_read_block_state=Mock(return_value=readable),
                          _navigation_support_state=Mock(return_value=material))
                graph=NS(blocks=blocks,rules=NS(support_blocks=None,support_block="minecraft:dirt"))
                result=GraphEdits._supports_to_place(graph,(("minecraft:dirt",2),))
                self.assertEqual(result,((material,2),) if expected else ())

    def test_unmodeled_actor_blocks_2193_placement_handoff(self):
        box=(((1,64,0),(2,65,1)),)
        for protocol in (2193,2259):
            with self.subTest(protocol=protocol):
                actor=NS(_navigation_placement_boxes=Mock(return_value=box))
                owner=NS(world=NS(blocks=NS(_protocol=protocol)),actor=actor,callbacks=NS(guard=None),
                         edits=NS(edit_submitted=False),budget=NS(remaining=4))
                attempt=EditAttempt(owner)
                attempt.tower_launch=None
                attempt.tower=None
                attempt.required_frames=1
                attempt.edit=NS(kind="place",position=(1,64,0))
                attempt.dig_is_protected=Mock(return_value=False)
                attempt.validate_edit=Mock(return_value=True)
                self.assertFalse(attempt.mark_submitted(None))
                self.assertFalse(owner.edits.edit_submitted)
                actor._navigation_placement_boxes.assert_called_once_with(
                    owner.world.blocks,unresolved_near=(1,64,0))

    async def test_backward_detour_to_a_dig(self):
        await self.mixed_detour("dig")

    async def test_backward_detour_to_a_support_placement(self):
        await self.mixed_detour("place")

    async def test_backward_detour_loses_its_edit_before_launch(self):
        await self.mixed_detour("dig", invalidate=True)

    async def mixed_detour(self, kind, *, invalidate=False):
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            bot, wire = await self.play(protocol=2259)
        b = self.b
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        dig = kind == "dig"
        target = (0, 100 if dig else 99, 0)
        goal = FootGoal((2, 100, 0)) if dig else BoxGoal((0, 100, 0), (0, 100, 0))

        def stack(count):
            return b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0,
                item=b.SerializedNetworkItemStackDescriptor(id=core.DIRT, stack_size=count, net_id_variant=7))

        # Start at (-3,100,3). The only way out leads west, then north
        # around the wall. The edit is on the eastbound return corridor.
        def block(x, y, z):
            if (x, y, z) == target:
                return dirt if dig else HASHED_AIR_RUNTIME_ID
            corridor = (z == 3 and -6 <= x <= -3 or x == -6 and 0 <= z <= 3 or z == 0 and -6 <= x <= 2)
            return HASHED_AIR_RUNTIME_ID if y == 98 or (y > 99 and corridor) else stone

        if not dig:
            await self.applied(bot, wire, stack(2))
        await self.applied(bot, wire,
            *(self.block((x, y, z), block(x, y, z) if layer == 0 else HASHED_AIR_RUNTIME_ID, layer=layer)
              for x in range(-7, 4) for z in range(-1, 5) for y in range(98, 104) for layer in (0, 1)),
            b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
                target_player=core.PLAYER, layers=[b.SerializedAbilitiesData.SerializedLayer(
                    abilities_set=1 << int(b.AbilitiesIndex.WALK_SPEED), ability_values=0, walk_speed=.1)])))
        rules = NavigationRules(search_radius=2, vertical_radius=0, max_expansions=128,
                                max_digs=int(dig), max_placements=int(not dig), dig_blocks=("minecraft:dirt",),
                                support_block="minecraft:dirt", allow_swimming=False,
                                allow_parkour=False, allow_sprinting=False)
        plans, submissions, xs = [], [], []

        def adopted(plan):
            plans.append(plan)
            if invalidate and len(plans) == 1:
                bot._live.blocks._on_packet(wire.protocol.encode(self.block(target, stone)))

        async def confirm(packet):
            if isinstance(packet, b.InventoryTransactionPacket):
                submissions.append(("place", min(xs)))
                await self.applied(bot, wire, self.block(target, dirt), stack(1))
            if isinstance(packet, b.PlayerAuthInputPacket):
                xs.append(packet.pos.x)
                if ("START_DESTROY_BLOCK", target) in core.block_changes(packet):
                    submissions.append(("dig", min(xs)))
                    await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID))

        wire.on_send = confirm
        result = await bot.navigate(goal, rules=rules, ticks=240, timeout=22, on_plan=adopted)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertEqual(plans[0].endpoint, (-5, 100, 3))
        self.assertFalse(plans[0].edits)
        if invalidate:
            self.assertFalse(result.arrived)
            self.assertFalse(result.movement_attempted)
            self.assertFalse(submissions or result.edit_receipts)
            return
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, (2 if dig else 0, 100, 0))
        self.assertLessEqual(result.budget_ticks_charged, 240)
        (submitted, west), = submissions
        self.assertEqual(submitted, kind)
        self.assertLess(west, -5)
        self.assertEqual([(r.edit.kind, r.edit.position, r.effect) for r in result.edit_receipts],
                         [(kind, target, "confirmed")])
        self.assertTrue(any(plan.reused and plan.status == "partial" for plan in plans))
        self.assertTrue(all(not plan.edits and plan.expanded == 0 for plan in plans if plan.reused))
        self.assertTrue(any(plan.edits and not plan.reused for plan in plans))

    async def test_two_digs_preserve_partial_effects_on_stop_and_cancellation(self):
        for ending in ("stop", "cancel", "cancel_after_effect"):
            with self.subTest(ending=ending):
                bot, wire = await core.CoreContracts.pickup_world(self)
                dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
                target = (-2, 100, 3)
                head = (-2, 101, 3)
                await self.applied(bot, wire, self.block(target, dirt), self.block(head, dirt))
                rules = NavigationRules(search_radius=1, vertical_radius=0, max_digs=2, max_placements=0,
                                        dig_blocks=("minecraft:dirt",), allow_swimming=False,
                                        allow_parkour=False, allow_sprinting=False)
                started = []
                second = asyncio.Event()
                finish_release = asyncio.Event()

                async def observe(packet):
                    if not isinstance(packet, self.b.PlayerAuthInputPacket):
                        return
                    for action, pos in core.block_changes(packet):
                        if action == "START_DESTROY_BLOCK":
                            started.append(pos)
                            if len(started) == 1 or ending == "cancel_after_effect":
                                await self.applied(bot, wire, self.block(pos, HASHED_AIR_RUNTIME_ID))
                            else:
                                second.set()
                        if (ending == "cancel_after_effect" and len(started) == 2
                                and action == "STOP_DESTROY_BLOCK"):
                            second.set()
                            await finish_release.wait()

                wire.on_send = observe
                nav = asyncio.create_task(bot.navigate(FootGoal(target), rules=rules, ticks=80, timeout=5))
                try:
                    await asyncio.wait_for(second.wait(), timeout=4)
                    if ending != "stop":
                        nav.cancel()
                        finish_release.set()
                        try:
                            await nav
                        except asyncio.CancelledError as error:
                            receipts = error.navigation_edit_receipts
                        else:
                            self.fail("navigation swallowed task cancellation")
                    else:
                        await bot.stop_moving()
                        result = await nav
                        self.assertEqual(result.status, "stopped")
                        receipts = result.edit_receipts
                finally:
                    finish_release.set()
                    if not nav.done():
                        nav.cancel()
                        await asyncio.gather(nav, return_exceptions=True)

                self.assertCountEqual(started, (target, head))
                last_effect = "confirmed" if ending == "cancel_after_effect" else "unconfirmed"
                self.assertEqual([(r.edit.position, r.dimension_id, r.effect) for r in receipts],
                                 [(started[0], 0, "confirmed"), (started[1], 0, last_effect)])

    async def test_actual_mining_input_handoff_is_billed_once(self):
        await self.check_mining_handoff()

    async def test_two_confirmed_adjacent_digs_reuse_each_suffix(self):
        await self.check_two_adjacent_digs(change_second=False)

    async def test_two_adjacent_digs_do_not_replay_changed_second(self):
        await self.check_two_adjacent_digs(change_second=True)

    async def check_two_adjacent_digs(self, *, change_second):
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            bot, wire = await self.play(protocol=2259)
        b = self.b
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        target, head = (-2, 100, 3), (-2, 101, 3)
        await self.applied(bot, wire,
            *(self.block((x, y, z), stone if y == 99 else HASHED_AIR_RUNTIME_ID)
              for x in range(-5, 2) for y in range(99, 104) for z in range(0, 7)),
            *(self.block((x, y, z), HASHED_AIR_RUNTIME_ID, layer=1)
              for x in range(-5, 2) for y in range(99, 104) for z in range(0, 7)),
            self.block(target, dirt), self.block(head, dirt),
            b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
                target_player=core.PLAYER, layers=[b.SerializedAbilitiesData.SerializedLayer(
                    abilities_set=1 << int(b.AbilitiesIndex.WALK_SPEED), ability_values=0, walk_speed=.1)])))
        rules = NavigationRules(search_radius=1, vertical_radius=0, max_expansions=80 if change_second else 2,
                                max_digs=2, max_placements=0, dig_blocks=("minecraft:dirt",),
                                allow_swimming=False, allow_parkour=False, allow_sprinting=False,
                                edit_policy="adjacent")
        plans, starts, changed = [], [], []

        async def confirm(packet):
            if not isinstance(packet, b.PlayerAuthInputPacket):
                return
            for action, position in core.block_changes(packet):
                if action == "START_DESTROY_BLOCK":
                    starts.append(position)
                    await self.applied(bot, wire, self.block(position, HASHED_AIR_RUNTIME_ID))

        def event(event):
            if change_second and event.kind == "transition_completed" and not changed:
                remaining = next(position for position in (target, head) if position not in starts)
                changed.append(remaining)
                bot._live.blocks._on_packet(wire.protocol.encode(self.block(remaining, stone)))

        wire.on_send = confirm
        result = await bot.navigate(FootGoal(target), rules=rules, ticks=100, timeout=8,
                                    on_plan=plans.append, on_event=event)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertLessEqual(result.budget_ticks_charged, 100)
        if change_second:
            self.assertEqual(len(starts), 1)
            self.assertEqual(len(changed), 1)
            self.assertFalse(result.arrived)
            self.assertEqual([(r.edit.position, r.effect) for r in result.edit_receipts],
                             [(starts[0], "confirmed")])
            self.assertFalse(any(plan.reused for plan in plans[1:]))
        else:
            self.assertTrue(result.arrived, result)
            self.assertEqual(result.stand_position, target)
            self.assertEqual(len(starts), 2)
            self.assertEqual(set(starts), {target, head})
            self.assertEqual([(r.edit.position, r.effect) for r in result.edit_receipts],
                             [(position, "confirmed") for position in starts])
            self.assertEqual(len(plans), 3, plans)
            original, second, walk = plans
            self.assertEqual([edit.position for edit in original.edits], starts)
            self.assertEqual([edit.position for edit in second.edits], starts[1:])
            self.assertEqual(walk.edits, ())
            self.assertTrue(second.reused and walk.reused)
            self.assertEqual((second.expanded, walk.expanded), (0, 0))
            self.assertEqual(result.expanded, original.expanded)
            self.assertLessEqual(result.expanded, rules.max_expansions)

    async def test_confirmed_final_dig_continues_without_replanning(self):
        await self.check_confirmed_final_dig(block_next=False)

    async def test_confirmed_final_dig_does_not_reuse_blocked_next_step(self):
        await self.check_confirmed_final_dig(block_next=True)

    async def test_final_dig_opens_a_rise_to_one_of_two_stands(self):
        await self.check_confirmed_final_dig(block_next=False, rise=True)

    async def test_guard_can_decline_a_reused_post_edit_walk(self):
        await self.check_confirmed_final_dig(block_next=False, veto=True)

    async def test_prepared_dig_requires_explicit_edit_permission(self):
        await self.check_confirmed_final_dig(block_next=False, prepared=True)

    async def test_prepared_stair_narrows_to_the_chosen_landing(self):
        await self.check_confirmed_final_dig(block_next=False, rise=True, prepared=True)

    async def test_prepared_gap_before_dig_reuses_search_cost_and_honors_veto(self):
        await self.check_stride_before_dig(drop=False)

    async def test_prepared_ledge_before_dig_reuses_search_cost_and_honors_veto(self):
        await self.check_stride_before_dig(drop=True)

    async def check_stride_before_dig(self, *, drop):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("StrideBeforeDig", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        put_block(blocks, (0, 65, 0, 0), dirt)
        if drop:
            actor._positions.observe((.5, 69.62, .5), "Respawn")
            actor._positions.set_origin(actor.position)
            put_block(blocks, (0, 66, 0, 0), stone)
            put_block(blocks, (0, 67, 0, 0), stone)
        else:
            put_block(blocks, (1, 65, 0, 0), air)
        for x in range(-8, 10):
            for z in (-1, 1):
                for y in range(66, 70):
                    put_block(blocks, (x, y, z, 0), stone)
        target = (3, 66, 0)
        put_block(blocks, (*target, 0), dirt)
        rules = replace(RULES, vertical_radius=2 if drop else 0, max_digs=1, dig_blocks=("minecraft:dirt",))
        with patch.object(NavigationInteractions, "resources",
                          return_value=_NavigationEditResources(can_dig=lambda _: True)):
            attempt = bot.navigation_attempt(rules=rules)
            proposal = await attempt.prepare(FootGoal(target))
        self.assertEqual(proposal.plan.status, "found")
        start = ((0, 68, 0), (1, 66, 0)) if drop else ((0, 66, 0),)
        self.assertEqual(proposal.plan.nodes, (*start, (2, 66, 0), target))
        self.assertEqual([edit.position for edit in proposal.plan.edits], [target])
        self.assertFalse(proposal.executable)
        self.assertTrue(proposal.can_execute_with_edits)
        adopted = []

        def guard(view):
            if view.phase == "adopted":
                adopted.append(view.plan)
                return False
            return True

        with patch.object(NavigationInteractions, "resources",
                          return_value=_NavigationEditResources(can_dig=lambda _: True)):
            result = await attempt.execute(proposal, allow_edits=True, route_guard=guard)
        self.assertEqual(result.status, "stopped", result)
        self.assertFalse(result.input_attempted)
        self.assertEqual(result.edit_receipts, ())
        self.assertEqual(result.expanded, proposal.plan.expanded)
        self.assertEqual(len(adopted), 1)
        self.assertTrue(adopted[0].reused)
        self.assertEqual(adopted[0].cost, proposal.plan.cost)

    async def check_confirmed_final_dig(self, *, block_next, rise=False, veto=False, prepared=False):
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            bot, wire = await self.play(protocol=2259)
        b = self.b
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        target = (-2, 101 if rise else 100, 3)
        await self.applied(bot, wire,
            *(self.block((x, y, z), stone if y == 99 else HASHED_AIR_RUNTIME_ID)
              for x in range(-5, 2) for y in range(99, 104) for z in range(0, 7)),
            *(self.block((x, y, z), HASHED_AIR_RUNTIME_ID, layer=1)
              for x in range(-5, 2) for y in range(99, 104) for z in range(0, 7)),
            *((self.block((-2, 100, 3), stone), self.block((-3, 100, 2), stone),
               self.block((-3, 101, 2), stone)) if rise else ()),
            self.block(target, dirt),
            b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
                target_player=core.PLAYER, layers=[b.SerializedAbilitiesData.SerializedLayer(
                    abilities_set=1 << int(b.AbilitiesIndex.WALK_SPEED), ability_values=0, walk_speed=.1)])))
        rules = NavigationRules(search_radius=1, vertical_radius=int(rise), max_expansions=80 if rise or block_next else 2,
                                max_digs=1, max_placements=0, dig_blocks=("minecraft:dirt",),
                                allow_swimming=False, allow_parkour=False, allow_sprinting=False,
                                edit_policy="adjacent")
        rules = replace(rules, costs=replace(rules.costs, up=2))
        plans, breaks, blocked, movement_after_block = [], [], [], []

        async def confirm(packet):
            if not isinstance(packet, b.PlayerAuthInputPacket):
                return
            if (rise and packet.pos.x >= -2 and abs(packet.pos.y - 102.62) < .001
                    and abs(packet.pos.z - 3.5) < .2):
                # The typed peer echoes a grounded landing only after the
                # submitted feet have reached the observed upper surface.
                await self.applied(bot, wire, b.CorrectPlayerMovePredictionPacket(
                    pos=packet.pos, pos_delta=b.Vec3(x=0., y=0., z=0.),
                    tick=packet.client_tick, on_ground=True))
            if blocked and (packet.move.x or packet.move.y):
                movement_after_block.append(packet)
            if ("START_DESTROY_BLOCK", target) in core.block_changes(packet):
                breaks.append(packet.client_tick)
                await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID))

        def event(event):
            if block_next and event.kind == "transition_completed" and not blocked:
                blocked.append(target)
                bot._live.blocks._on_packet(wire.protocol.encode(self.block(target, stone)))

        adoptions = []

        def guard(view):
            if view.phase == "adopted":
                adoptions.append(view)
            if veto and view.phase == "adopted" and view.plan.reused:
                blocked.append(target)
                return False
            return True

        wire.on_send = confirm
        goal = AnyGoal((FootGoal(target), FootGoal((-3, 101, 2)))) if rise else FootGoal(target)
        if prepared:
            await self.reject_unapproved_prepared_edit(bot, goal, rules)
            denied = bot.navigation_attempt(rules=rules, ticks=80, timeout=8)
            preview = await denied.prepare(goal)
            denial = await denied.execute(
                preview, allow_edits=True, goal=goal.goals[1] if rise else goal,
                route_guard=lambda view: rise or view.phase != "adopted")
            self.assertFalse(denial.arrived)
            self.assertEqual(denial.edit_receipts, ())
            self.assertEqual(breaks, [])
            attempt = bot.navigation_attempt(rules=rules, ticks=80, timeout=8)
            proposal = await attempt.prepare(goal)
            self.assertTrue(proposal.can_execute_with_edits)
            self.assertFalse(proposal.executable)
            self.assertEqual([(e.kind, e.position) for e in proposal.plan.edits], [("dig", target)])
            self.assertEqual(breaks, [])
            result = await attempt.execute(proposal, goal=FootGoal(target), allow_edits=True, on_plan=plans.append,
                                           on_event=event, route_guard=guard)
        else:
            result = await bot.navigate(goal, rules=rules, ticks=80, timeout=8,
                                        on_plan=plans.append, on_event=event, route_guard=guard)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(len(breaks), 1)
        self.assertEqual([(receipt.edit.position, receipt.effect) for receipt in result.edit_receipts],
                         [(target, "confirmed")])
        self.assertLessEqual(result.budget_ticks_charged, 80)
        self.assertEqual(adoptions[0].edit_receipts, ())
        if veto:
            self.assertEqual(adoptions[-1].edit_receipts, result.edit_receipts)
            self.assertEqual(blocked, [target])
            self.assertEqual(result.status, "stopped")
            self.assertFalse(movement_after_block)
        elif block_next:
            self.assertEqual(blocked, [target])
            self.assertFalse(result.arrived)
            self.assertFalse(movement_after_block)
            self.assertFalse(any(plan.reused and not plan.edits for plan in plans[1:]))
        else:
            self.assertTrue(result.arrived, result)
            self.assertEqual(result.stand_position, target)
            original, continuation, *settling = plans
            # A corrected rise can require a separate centering plan. Never
            # redo the approach or the edit when settling the landing.
            if rise:
                self.assertLessEqual(len(settling), 1)
                for plan in settling:
                    self.assertEqual((plan.nodes, plan.edits, plan.cost), ((target,), (), 0))
            else:
                self.assertFalse(settling)
            if prepared:
                self.assertTrue(original.reused)
                self.assertEqual(original.goal, FootGoal(target))
                self.assertEqual(original.expanded, proposal.plan.expanded)
            self.assertEqual(len(original.edits), 1)
            self.assertEqual(continuation.edits, ())
            self.assertTrue(continuation.reused)
            self.assertEqual(continuation.expanded, 0)
            self.assertEqual(continuation.cost, rules.costs.up if rise else rules.costs.walk)
            self.assertEqual(continuation.nodes, original.nodes)
            self.assertEqual(result.expanded, original.expanded + sum(p.expanded for p in settling))

    async def test_grounded_correction_during_break_retains_the_original_submission(self):
        await self.check_mining_handoff(correct=True)

    async def test_break_aborts_on_coast_beyond_the_support_without_replaying_start(self):
        await self.check_mining_handoff(correct=True, unsafe=True)

    async def test_mining_handoff_checks_live_route_policy(self):
        for mode in ("allow", "deny", "exception"):
            with self.subTest(mode=mode):
                await self.check_mining_handoff(guard_mode=mode)

    async def check_mining_handoff(self, *, correct=False, unsafe=False, guard_mode=None):
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            bot,wire=await self.play(protocol=2259)
        b=self.b
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        dirt=_hashes_for_name("minecraft:dirt",protocol=2259)[0]
        target=(-2,100,3)
        await self.applied(bot,wire,
            *(self.block((x,y,z),stone if y==99 else HASHED_AIR_RUNTIME_ID)
              for x in range(-5,2) for y in range(99,104) for z in range(0,7)),
            *(self.block((x,y,z),HASHED_AIR_RUNTIME_ID,layer=1)
              for x in range(-5,2) for y in range(99,104) for z in range(0,7)),
            self.block(target,dirt),
            b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
               target_player=core.PLAYER,layers=[b.SerializedAbilitiesData.SerializedLayer(
               abilities_set=1<<int(b.AbilitiesIndex.WALK_SPEED),ability_values=0,walk_speed=.1)])))
        rules=NavigationRules(search_radius=1,vertical_radius=0,max_digs=1,max_placements=0,
            dig_blocks=("minecraft:dirt",),allow_swimming=False,allow_parkour=False,allow_sprinting=False)
        start=len(wire.sent)
        plan=await bot.plan_navigation_async(FootGoal(target),rules=rules)
        self.assertEqual(plan.status,"found")
        self.assertEqual([e.position for e in plan.edits],[target])
        self.assertEqual(len(wire.sent),start)
        result=await bot.navigate(FootGoal(target),rules=rules,ticks=2,timeout=2,route_guard=lambda _:False)
        self.assertEqual(result.frames,0)
        self.assertEqual(result.budget_ticks_charged,0)
        self.assertEqual(result.edit_receipts, ())
        self.assertFalse(any(core.block_changes(q) for q in wire.sent[start:]))
        if unsafe:
            await self.applied(bot, wire, self.block((-4, 99, 3), HASHED_AIR_RUNTIME_ID))
        corrected = False
        async def observe_break(q):
            nonlocal corrected
            if not isinstance(q, b.PlayerAuthInputPacket):
                return
            if ("START_DESTROY_BLOCK",target) in core.block_changes(q):
                if correct:
                    corrected = True
                    await self.applied(bot, wire, b.CorrectPlayerMovePredictionPacket(
                        pos=b.Vec3(x=-2.764, y=101.62, z=3.5),
                        pos_delta=b.Vec3(x=-.02 if unsafe else .0066, y=-.0784, z=0),
                        tick=q.client_tick, on_ground=True))
                    return
                await self.applied(bot,wire,self.block(target,HASHED_AIR_RUNTIME_ID))
            elif corrected and not core.block_changes(q):
                await self.applied(bot,wire,self.block(target,HASHED_AIR_RUNTIME_ID))
        wire.on_send=observe_break
        ticks = 4 if correct else 2
        if guard_mode is None:
            result=await bot.navigate(FootGoal(target),rules=rules,ticks=ticks,timeout=3)
        else:
            handed_off = checked = False
            mark = EditAttempt.mark_submitted
            fault = RuntimeError("route policy unavailable")

            def at_handoff(attempt, owned_request):
                nonlocal handed_off
                handed_off = True
                return mark(attempt, owned_request)

            def guard(_view):
                nonlocal checked
                if not handed_off:
                    return True
                checked = True
                if guard_mode == "exception":
                    raise fault
                return guard_mode == "allow"

            with (patch.object(EditAttempt, "mark_submitted", at_handoff),
                  patch.object(asyncio.get_running_loop(), "call_exception_handler") as errors):
                result = await bot.navigate(FootGoal(target), rules=rules, ticks=ticks, timeout=3, route_guard=guard)
            self.assertTrue(handed_off)
            self.assertTrue(checked)
            if guard_mode == "exception":
                self.assertIs(errors.call_args.args[0]["exception"], fault)
            else:
                errors.assert_not_called()
            if guard_mode != "allow":
                self.assertEqual(result.status, "stopped")
                self.assertFalse(any(core.block_changes(q) for q in wire.sent[start:]))
                self.assertEqual(bot.observed_block_name(target), "minecraft:dirt")
                self.assertFalse(result.input_release_unconfirmed)
                self.assertFalse(result.mining_release_unconfirmed)
                return
        frames=[q for q in wire.sent[start:] if isinstance(q,b.PlayerAuthInputPacket)]
        self.assertEqual(sum(("START_DESTROY_BLOCK",target) in core.block_changes(q) for q in frames),1)
        self.assertTrue(any(("STOP_DESTROY_BLOCK",(0,0,0)) in core.block_changes(q) for q in frames))
        self.assertEqual(result.input_frames_handed_off,len(frames))
        self.assertEqual(result.charged_ticks,len(frames))
        self.assertLessEqual(result.budget_ticks_charged,ticks)
        self.assertFalse(result.mining_release_unconfirmed)
        self.assertEqual(bot.observed_block_state(target).name, "minecraft:dirt" if unsafe else "minecraft:air")
        self.assertNotEqual(result.status,"reached")

    async def test_tower_sneaks_through_one_placement_and_releases_before_arrival(self):
        await self.tower_click(remove_support=False)

    async def test_confirmed_support_placement_reuses_flat_walk(self):
        await self.check_confirmed_support_placement(prepared=False)

    async def test_prepared_placement_requires_explicit_edit_permission(self):
        await self.check_confirmed_support_placement(prepared=True)

    async def reject_unapproved_prepared_edit(self, bot, goal, rules):
        attempt = bot.navigation_attempt(rules=rules, ticks=80, timeout=8)
        proposal = await attempt.prepare(goal)
        self.assertTrue(proposal.can_execute_with_edits)
        self.assertFalse(proposal.executable)
        result = await attempt.execute(proposal)
        self.assertFalse(result.arrived)
        self.assertFalse(result.input_attempted)
        self.assertEqual(result.edit_receipts, ())

    async def check_confirmed_support_placement(self, *, prepared):
        bot, wire = await core.CoreContracts.pickup_world(self)
        b = self.b
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        target, support = (-2, 100, 3), (-2, 99, 3)

        def stack(count):
            return b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0,
                item=b.SerializedNetworkItemStackDescriptor(id=core.DIRT, stack_size=count, net_id_variant=7))

        await self.applied(bot, wire, stack(2), self.block(support, HASHED_AIR_RUNTIME_ID),
                           *(self.block((x, 98, z), HASHED_AIR_RUNTIME_ID, layer=layer)
                             for x in range(-4, 0) for z in range(2, 5) for layer in (0, 1)))
        rules = NavigationRules(search_radius=1, vertical_radius=0, max_expansions=80,
                                max_digs=0, max_placements=1, support_block="minecraft:dirt",
                                allow_swimming=False, allow_parkour=False, allow_sprinting=False)
        clicks, plans = [], []

        async def placement(packet):
            if isinstance(packet, b.InventoryTransactionPacket):
                clicks.append(packet)
                await self.applied(bot, wire, self.block(support, dirt), stack(1))

        wire.on_send = placement
        goal = FootGoal(target)
        if prepared:
            await self.reject_unapproved_prepared_edit(bot, goal, rules)
            self.assertEqual(clicks, [])
            attempt = bot.navigation_attempt(rules=rules, ticks=80, timeout=8)
            proposal = await attempt.prepare(goal)
            self.assertTrue(proposal.can_execute_with_edits)
            self.assertFalse(proposal.executable)
            self.assertEqual([(e.kind, e.position) for e in proposal.plan.edits], [("place", support)])
            self.assertEqual(clicks, [])
            result = await attempt.execute(proposal, allow_edits=True, on_plan=plans.append)
        else:
            result = await bot.navigate(goal, rules=rules, ticks=80, timeout=8, on_plan=plans.append)
        self.assertTrue(result.arrived, result)
        self.assertEqual(result.stand_position, target)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(len(clicks), 1)
        self.assertEqual(bot.inventory_count(core.DIRT), 1)
        self.assertEqual([(r.edit.kind, r.edit.position, r.effect) for r in result.edit_receipts],
                         [("place", support, "confirmed")])
        self.assertEqual(len(plans), 2, plans)
        original, continuation = plans
        if prepared:
            self.assertTrue(original.reused)
            self.assertEqual(original.expanded, proposal.plan.expanded)
        stance = original.edits[0].stance
        self.assertEqual(continuation.nodes, original.nodes[original.nodes.index(stance):])
        self.assertEqual(continuation.edits, ())
        self.assertTrue(continuation.reused)
        self.assertEqual(continuation.expanded, 0)
        self.assertEqual(continuation.cost, rules.costs.walk)
        self.assertEqual(result.expanded, original.expanded)
        self.assertLessEqual(result.budget_ticks_charged, 80)

    async def test_tower_losing_support_releases_sneak_without_clicking(self):
        await self.tower_click(remove_support=True)

    async def test_repeated_jump_placement_rechecks_the_remaining_column(self):
        await self.tower_click(remove_support=False, height=3)

    async def tower_click(self, *, remove_support, height=1):
        bot, wire = await core.CoreContracts.pickup_world(self)
        b = self.b
        dirt = _hashes_for_name("minecraft:dirt", protocol=2259)[0]

        def stack(count):
            return b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0,
                item=b.SerializedNetworkItemStackDescriptor(id=core.DIRT, stack_size=count, net_id_variant=7))

        # Resolve the underside of the support for the placement ray.
        await self.applied(bot, wire, stack(height+1),
            *(self.block((x, y, z), HASHED_AIR_RUNTIME_ID, layer=l)
              for x in range(-4, -1) for z in range(2, 5) for y in range(104, 103+height) for l in (0, 1)),
            *(self.block((x, 98, z), HASHED_AIR_RUNTIME_ID, layer=l)
            for x in range(-4, -1) for z in range(2, 5) for l in (0, 1)))
        rules = NavigationRules(search_radius=1, vertical_radius=height, max_digs=0, max_placements=height,
                                support_block="minecraft:dirt", allow_swimming=False, allow_parkour=False,
                                allow_sprinting=False)
        events, plans = [], []

        async def placement(packet):
            if isinstance(packet, b.PlayerAuthInputPacket):
                for name in ("START_SNEAKING", "STOP_SNEAKING"):
                    if getattr(b.PlayerAuthInputPacket.InputData, name) in packet.input_data:
                        events.append(name)
                        if remove_support and name == "START_SNEAKING":
                            await self.applied(bot, wire, self.block((-3, 99, 3), HASHED_AIR_RUNTIME_ID))
            elif isinstance(packet, b.InventoryTransactionPacket):
                events.append("click")
                placed = events.count("click")
                await self.applied(bot, wire, self.block((-3, 99+placed, 3), dirt), stack(height+1-placed))

        wire.on_send = placement
        result = await bot.navigate(FootGoal((-3, 100+height, 3)), rules=rules,
                                    ticks=28*height, timeout=5*height, on_plan=plans.append)
        if remove_support:
            self.assertEqual(events, ["START_SNEAKING", "STOP_SNEAKING"], result)
            self.assertNotEqual(result.status, "reached")
        else:
            self.assertEqual(events, ["START_SNEAKING", "click", "STOP_SNEAKING"] * height, result)
            self.assertEqual(result.status, "reached")
            self.assertEqual(result.frames, height)
            self.assertEqual([(r.edit.position, r.effect) for r in result.edit_receipts],
                             [((-3, y, 3), "confirmed") for y in range(100, 100+height)])
            self.assertEqual([(p.reused, p.expanded) for p in plans[1:] if p.edits], [(True, 0)] * (height-1))
        if remove_support:
            self.assertEqual(result.edit_receipts, ())
        self.assertFalse(bot.movement_state.sneaking)
        self.assertFalse(result.input_release_unconfirmed)
