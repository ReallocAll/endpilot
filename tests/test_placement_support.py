"""A usable floor need not accept a standing placement click."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import AllGoal, AnyGoal, BlockInteractionGoal, BlockPlacementGoal, Client, FootGoal, NearXZGoal, NavigationCosts
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class PlacementSupport(IsolatedAsyncioTestCase):
    def test_placement_search_respects_session_reach_and_shorter_explicit_limit(self):
        bot = Client("Builder", protocol=2259)
        bot._live.movement, bot._live.blocks = RegionNativeModel().fixture(2259)
        targets = ((10, 66, 0), (10, 66, 3), (10, 66, -3))
        rules = replace(RULES, search_radius=10, max_expansions=28)
        for reach, distance in ((None, 4), (3.25, 8)):
            choices = tuple(BlockPlacementGoal(p, max_distance=reach, center_faces=(1,)) for p in targets)
            for goal in (choices[0], AnyGoal(choices)):
                with self.subTest(goal=goal):
                    plan = bot.plan_navigation(goal, rules=rules)
                    self.assertEqual((plan.status, plan.cost, plan.endpoint),
                                     ("found", distance, (distance, 66, 0)))
                    match, = plan.matches
                    self.assertEqual((match.destination, match.position, match.face),
                                     (targets[0], (10, 65, 0), 1))

    def test_live_placement_ray_uses_input_and_checks_neighbor_overlap(self):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Builder", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        goal = BlockPlacementGoal((1, 66, 0), center_faces=(1,))
        hit = bot.placement_ray(goal)
        self.assertEqual((hit.status, hit.position, hit.face), ("hit", (1, 65, 0), 1))
        actor._positions.set_origin((.8, 67.62, .5))
        self.assertNotEqual(bot.input_position, bot.last_server_position)
        self.assertEqual(bot.placement_ray(goal).status, "miss")
        actor._positions.set_origin((.6, 67.62, .5))
        self.assertEqual(bot.placement_ray(goal).status, "hit")
        actor._ray_pose_current = False
        self.assertEqual(bot.placement_ray(goal).status, "unknown")

    def test_region_mismatch_skips_rays_and_keeps_match_order_at_a_valid_stand(self):
        from endpilot._navigation_goals import _resolve_goal

        _, blocks = RegionNativeModel().fixture(2259)
        targets = ((0, 66, 1), (1, 66, 0))
        placements = tuple(BlockPlacementGoal(p, center_faces=(1,)) for p in targets)
        group = AllGoal((*placements, NearXZGoal((0, 0), radius=0)))
        state = _resolve_goal(group, blocks, self.fail, None)
        with patch("endpilot._navigation_goals._interaction_probe", side_effect=self.fail):
            self.assertEqual(state.check((2, 66, 0), edited_blocks=blocks), (False, ()))
        valid, hits = state.check((0, 66, 0))
        self.assertTrue(valid)
        self.assertEqual(tuple(hit.destination for hit in hits), targets)

    def test_alternative_stands_keep_shared_hits_and_filtered_membership(self):
        from endpilot._navigation_goals import _GoalState, _resolve_goal

        _, blocks = RegionNativeModel().fixture(2259)
        stand = (0, 66, 0)
        other = (2, 66, 0)
        targets = ((0, 66, 1), (1, 66, 0))
        choices = tuple(AllGoal((BlockPlacementGoal(p, center_faces=(1,)), FootGoal(stand)))
                        for p in targets)
        group = AnyGoal((*choices, FootGoal(other)))
        state = _resolve_goal(group, blocks, self.fail, None)
        self.assertEqual(state.check(other), (True, ()))
        self.assertEqual(state.check(other, eye=(2.5, 67.62, .5), edge_pose=True), (False, ()))
        filtered = state._filtered(lambda child: child.goal != FootGoal(other))
        self.assertEqual(filtered.check(other), (False, ()))
        self.assertEqual(filtered.check((0, 67, 0)), (False, ()))
        valid, hits = filtered.check(stand)
        self.assertTrue(valid)
        self.assertEqual(tuple(hit.destination for hit in hits), targets)

        check = _GoalState.check

        def check_selected(child, cell, **kwargs):
            self.assertNotEqual(child.goal, FootGoal(other))
            return check(child, cell, **kwargs)

        with patch.object(_GoalState, "check", check_selected):
            self.assertEqual(state.check(stand), (True, hits))
        self.assertEqual(state.check(stand, edited_blocks=blocks), (True, hits))

    def test_stand_pricing_keeps_independent_bounds(self):
        from endpilot._navigation_goals import _GoalBounds

        stand = _GoalBounds((3, 1), (), None, heights=(66, 66))
        click = _GoalBounds(None, (), None, columns=(1, 5, -1, 3))
        far = replace(stand, goal_xz=(18, 0))
        for other in (click, replace(click, columns=(8, 10, 0, 2)),
                      replace(click, heights=(70, 70)),
                      replace(click, near_bound=NearXZGoal((3, 1), radius=2))):
            group = _GoalBounds(None, (), None, (stand, other), True)
            alternatives = _GoalBounds(None, (), None, (group, far))
            prices = (1, 3, 2, 1, False)
            estimate = alternatives._estimate(*prices)
            a, b, c = (bound._estimate(*prices) for bound in (stand, other, far))
            for cell in ((3, 66, 1), (4, 66, 5), (0, 68, 0), (14, 67, 2)):
                self.assertEqual(estimate(cell), min(max(a(cell), b(cell)), c(cell)))

    def test_level_search_prices_only_possible_moves_to_required_stands(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Builder", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        choices = tuple(
            AllGoal((FootGoal((x, 66, z)), BlockPlacementGoal((x + 1, 66, z), center_faces=(1,))))
            for x, z in ((5, 0), (0, 6))
        )
        rules = replace(RULES, max_expansions=6, costs=NavigationCosts(up=.25, down=.25))
        for goal in (choices[0], AnyGoal(choices), AnyGoal(tuple(g.goals[0] for g in choices))):
            with self.subTest(goal=goal):
                plan = bot.plan_navigation(goal, rules=rules)
                self.assertEqual((plan.status, plan.cost, plan.endpoint), ("found", 5, (5, 66, 0)))

        # A region alternative need not visit any of the fixed stands.
        mixed = AnyGoal((*choices, NearXZGoal((-2, 0), radius=0)))
        plan = bot.plan_navigation(mixed, rules=RULES)
        self.assertEqual((plan.status, plan.cost, plan.endpoint), ("found", 2, (-2, 66, 0)))

    async def test_prepared_placement_alternatives_execute_selected_child(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Builder", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        children = tuple(
            AllGoal((FootGoal(stand), BlockPlacementGoal(destination, center_faces=(1,))))
            for stand, destination in (((2, 66, 0), (3, 66, 0)), ((0, 66, 3), (0, 66, 4)))
        )
        goal = AnyGoal(children)
        packets, plans = [], []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(packet)

        actor._send_typed_input = send
        attempt = bot.navigation_attempt(rules=RULES, ticks=120, timeout=12)
        try:
            proposal = await attempt.prepare(goal)
            self.assertTrue(proposal.executable, proposal)
            self.assertEqual(proposal.plan.goal, goal)
            self.assertEqual(len(proposal.plan.matches), 1)
            selected = next(child for child in children if child.goals[0].position == proposal.plan.endpoint)
            match, = proposal.plan.matches
            destination = selected.goals[1].destination
            self.assertEqual(match.destination, destination)
            self.assertEqual(match.position, (destination[0], destination[1] - 1, destination[2]))
            self.assertEqual((match.face, match.click_pos), (1, (.5, 1., .5)))
            self.assertEqual(packets, [])

            result = await attempt.execute(proposal, goal=selected, max_expansions=0, on_plan=plans.append)
            self.assertTrue(result.arrived, result)
            self.assertEqual(result.stand_position, selected.goals[0].position)
            self.assertEqual(result.matches, proposal.plan.matches)
            self.assertFalse(result.input_release_unconfirmed)
            self.assertEqual(len(plans), 1)
            self.assertTrue(plans[0].reused)
            self.assertEqual(plans[0].goal, selected)
            self.assertEqual(plans[0].nodes, proposal.plan.nodes)
            self.assertEqual(result.expanded, proposal.plan.expanded)
            self.assertTrue(packets)
        finally:
            attempt.close()

    async def test_placement_can_use_another_face_beside_a_workbench(self):
        for version in (2225, 2259):
            with self.subTest(protocol=version):
                actor, blocks = RegionNativeModel().fixture(version)
                bot = Client("Builder", protocol=version)
                bot._live.movement, bot._live.blocks = actor, blocks
                floor, side = (1, 65, 0), (2, 66, 0)
                goal = BlockPlacementGoal((1, 66, 0))
                self.assertTrue(bot.observed_placement_support(floor))
                self.assertIsNone(bot.observed_placement_support((48, 65, 0)))
                for name in ("barrel", "furnace", "lit_furnace", "crafting_table"):
                    rid = _hashes_for_name("minecraft:" + name, protocol=version)[0]
                    put_block(blocks, (*floor, 0), rid)
                    self.assertIs(bot.observed_placement_support(floor), False)
                self.assertTrue(bot.observed_dry_stance(goal.destination))
                plan = await bot.plan_navigation_async(goal, rules=RULES)
                self.assertNotEqual(plan.status, "found")
                stone, = _hashes_for_name("minecraft:stone", protocol=version)
                put_block(blocks, (*side, 0), stone)
                plan = await bot.plan_navigation_async(goal, rules=RULES)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.matches[0].position, side)
                self.assertNotEqual(plan.matches[0].face, 1)

                # The same destination has a usable side but its workbench
                # floor cannot be used for a standing placement click.
                top_only = BlockPlacementGoal(goal.destination, center_faces=(1,))
                plan = await bot.plan_navigation_async(top_only, rules=RULES)
                self.assertNotEqual(plan.status, "found")

                # A sibling with a genuine top support remains eligible.
                other = BlockPlacementGoal((3, 66, 2), center_faces=(1,))
                either = AnyGoal((top_only, other))
                plan = await bot.plan_navigation_async(either, rules=RULES)
                self.assertEqual(plan.status, "found")
                self.assertEqual(plan.goal, either)
                self.assertEqual(plan.matches[0].destination, other.destination)
                self.assertEqual(plan.matches[0].position, (3, 65, 2))
                self.assertEqual(plan.matches[0].face, 1)
                self.assertEqual(plan.matches[0].click_pos, (.5, 1., .5))

    def test_center_faces_validation_is_shared(self):
        for goal in (BlockInteractionGoal, BlockPlacementGoal):
            self.assertEqual(goal((0, 66, 0), center_faces=(1, 1, 2)).center_faces, (1, 2))
            self.assertIsNone(goal((0, 66, 0)).center_faces)
            for faces in ((), (-1,), (6,), (True,), (1.0,)):
                with self.subTest(goal=goal, faces=faces), self.assertRaises(ValueError):
                    goal((0, 66, 0), center_faces=faces)
