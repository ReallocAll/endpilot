"""Ordinary navigation derives support and clearance from the observed geometry."""

from itertools import product
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import (
    AnyGoal, BlockFaceGoal, BlockInteractionGoal, BlockPlacementGoal, FootGoal, NavigationRules, NearGoal,
    vanilla_block_state_from_properties,
)
import test_navigation


def runtime_id(name, **properties):
    return vanilla_block_state_from_properties(f"minecraft:{name}", properties, hashed=True).runtime_id


LILY = runtime_id("waterlily")
WATER = runtime_id("water", liquid_depth=0)
CARPET = runtime_id("white_carpet")
SLAB = runtime_id("oak_slab", **{"minecraft:vertical_half": "bottom"})
MAGMA = runtime_id("magma")
TORCH = runtime_id("torch", torch_facing_direction="top")
DRIPLEAF = runtime_id("big_dripleaf", **{"minecraft:cardinal_direction": "south", "big_dripleaf_head": True,
                                        "big_dripleaf_tilt": "none"})


class TraversalPlanTests(IsolatedAsyncioTestCase):
    AIR = test_navigation.BlockApproachTests.AIR
    STONE = test_navigation.BlockApproachTests.STONE
    asyncSetUp = test_navigation.BlockApproachTests.asyncSetUp
    asyncTearDown = test_navigation.BlockApproachTests.asyncTearDown
    set_block = test_navigation.BlockApproachTests.set_block
    set_position = test_navigation.BlockApproachTests.set_position

    RULES = NavigationRules(search_radius=6, vertical_radius=1, max_digs=0, max_placements=0,
                            allow_swimming=False, allow_sprinting=False, allow_parkour=False)

    def corridor(self, length):
        for x, y, z in product(range(-2, length + 2), range(98, 105), range(-2, 3)):
            cell = x, y, z
            open_space = 0 <= x < length and 0 <= z < 1 and 100 <= y <= 103
            self.set_block(cell, self.AIR if open_space else self.STONE)
            self.set_block(cell, self.AIR, layer=1)
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        self.set_position(.5, .5, on_ground=True)

    def bridge(self, *, missing=()):
        self.corridor(7)
        for x in range(1, 6):
            self.set_block((x, 99, 0), WATER)
            if x not in missing:
                self.set_block((x, 100, 0), LILY)

    def plan(self, goal):
        return self.bot.plan_navigation(goal, rules=self.RULES)

    async def test_stable_raised_surfaces_connect_the_two_banks(self):
        self.bridge()
        plan = self.plan(FootGoal((6, 100, 0)))
        self.assertEqual((plan.status, plan.nodes), ("found", tuple((x, 100, 0) for x in range(7))))

    async def test_stable_surface_can_be_the_actual_height_at_the_goal(self):
        self.bridge()
        x, y, z = cell = (3, 100, 0)
        surfaces = self.blocks.observed_block_collision_boxes(cell)
        self.assertTrue(surfaces)
        top = y + max(box[4] for box in surfaces)
        goal = NearGoal((x + .5, top, z + .5), .001)
        plan = self.plan(goal)
        self.assertEqual((plan.status, plan.endpoint), ("found", cell))

    async def test_traversal_does_not_establish_a_stance_for_block_goals(self):
        self.bridge()
        face = BlockFaceGoal((3, 100, 1))
        for goal in (face, BlockInteractionGoal(face.position, max_distance=1.2),
                     BlockPlacementGoal((3, 102, 0), max_distance=1.2)):
            with self.subTest(goal=goal):
                plan = self.plan(goal)
                self.assertEqual((plan.status, plan.nodes, plan.matches), ("unreachable", (), ()))

        standing = FootGoal((3, 100, 0))
        plan = self.plan(AnyGoal((standing, face)))
        self.assertEqual((plan.status, plan.endpoint, plan.matches), ("found", standing.position, ()))

        self.set_block((3, 100, 0), 0xFFFFFFFE)
        plan = self.plan(face)
        self.assertEqual((plan.status, plan.nodes, plan.matches), ("unknown", (), ()))

    async def test_offset_start_uses_the_actual_footprint_on_the_adjacent_surface(self):
        self.bridge()
        adjacent = (1, 100, 0)
        height = 100 + max(box[4] for box in self.blocks.observed_block_collision_boxes(adjacent))
        goal = FootGoal((2, 100, 0))
        start = (0, 100, 0)
        graph = self.movement._navigation_graph(self.blocks, start, self.RULES)
        prepared = self.movement._navigation_goal(self.blocks, goal)
        unsupported = FootGoal((-1, 100, 0))
        for y in range(100, 104):
            self.set_block((-1, y, 0), self.AIR)
        unsupported_goal = self.movement._navigation_goal(self.blocks, unsupported)
        for floor in (self.AIR, WATER):
            with self.subTest(floor=floor):
                self.set_block((0, 99, 0), floor)
                for x, expected in ((.78, ("found", (start, adjacent, goal.position))),
                                    (.75, ("unreachable", ()))):
                    with self.subTest(x=x):
                        eye = (x, height + 1.62, .5)
                        self.set_position(x, .5, y=eye[1], on_ground=True)
                        direct = graph.plan(start, prepared, limit=100, start_eye=eye)
                        self.assertEqual((direct.status, direct.nodes), expected)
                        public = self.plan(goal)
                        self.assertEqual((public.status, public.nodes), expected)
                        if x == .78:
                            blocked = graph.plan(start, unsupported_goal, limit=100, start_eye=eye)
                            self.assertIn(blocked.status, ("unknown", "unreachable"))
                            self.assertEqual(blocked.nodes, ())

    async def test_gap_is_not_walkable_without_observed_support(self):
        self.bridge(missing=(2, 3, 4))
        plan = self.plan(FootGoal((6, 100, 0)))
        self.assertEqual((plan.status, plan.nodes), ("unreachable", ()))

    async def test_unknown_bridge_shape_is_not_treated_as_empty_or_walkable(self):
        self.bridge()
        boxes = self.blocks.observed_block_collision_boxes
        with patch.object(self.blocks, "observed_block_collision_boxes", side_effect=(
                lambda cell, **kwargs: None if cell == (3, 100, 0) else boxes(cell, **kwargs))):
            plan = self.plan(FootGoal((6, 100, 0)))
        self.assertEqual((plan.status, plan.nodes), ("unknown", ()))

    async def test_another_stable_thin_shape_uses_its_actual_foot_height(self):
        self.corridor(3)
        cell = (1, 100, 0)
        self.set_block(cell, CARPET)
        height = 100 + max(box[4] for box in self.blocks.observed_block_collision_boxes(cell))
        plan = self.plan(NearGoal((1.5, height, .5), .001))
        self.assertEqual((plan.status, plan.endpoint), ("found", cell))

    async def test_support_at_both_ends_does_not_prove_a_swept_head_clearance(self):
        self.corridor(2)
        target = (1, 100, 0)
        self.set_block(target, SLAB)
        self.assertEqual(self.plan(FootGoal(target)).status, "found")
        self.set_block((0, 102, 0), self.STONE)
        plan = self.plan(FootGoal(target))
        self.assertEqual((plan.status, plan.nodes), ("unreachable", ()))

    async def test_empty_shape_is_passable_with_support_and_hazard_remains_blocked(self):
        self.corridor(3)
        self.set_block((1, 100, 0), TORCH)
        goal = FootGoal((2, 100, 0))
        self.assertEqual(self.blocks.observed_block_collision_boxes((1, 100, 0)), ())
        self.assertEqual(self.plan(goal).status, "found")
        self.set_block((1, 99, 0), self.AIR)
        self.assertEqual(self.plan(FootGoal((1, 100, 0))).status, "unreachable")
        self.set_block((1, 99, 0), MAGMA)
        self.assertEqual(self.plan(goal).status, "unreachable")

    async def test_unproved_drooping_leaf_is_not_a_stop(self):
        self.bridge()
        self.set_block((3, 100, 0), DRIPLEAF)
        plan = self.plan(FootGoal((3, 100, 0)))
        self.assertIn(plan.status, ("unknown", "unreachable"))
        self.assertEqual(plan.nodes, ())
