"""Operation-specific geometry for planning normal block use, not a server receipt."""
import unittest

from endpilot.blocks import Blocks
from endpilot.bot import Bot


class OrdinaryUseOnGeometry(unittest.TestCase):
    def fixture(self, protocol=2259, mode="SURVIVAL"):
        blocks = object.__new__(Blocks)
        blocks._protocol = protocol
        blocks._player_game_type = mode
        bot = object.__new__(Bot)
        bot._blocks = blocks
        return bot

    def test_same_selection_distance_differs_by_integer_target(self):
        clicked = (11, 202, 10)
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                bot = self.fixture(protocol)
                self.assertEqual(bot.ordinary_use_on_selection_range, 6.7)
                # Both hits are 6.6999 away; east is too far from integer B.
                self.assertTrue(bot.ordinary_use_on_candidate(
                    (4.3251, 202.5, 10.5), clicked, (11.025, 202.5, 10.5), max_distance=6.7))
                self.assertFalse(bot.ordinary_use_on_candidate(
                    (18.6749, 202.5, 10.5), clicked, (11.975, 202.5, 10.5), max_distance=6.7))

    def test_boundary_includes_height_and_oblique_displacement(self):
        import math
        clicked = (11, 202, 10)
        hit = (11.975, 202.5, 10.5)
        for protocol in (2225, 2259):
            bot = self.fixture(protocol)
            for dy, dz in ((0.5, 0.5), (1.5, 2.3), (-.5, 2.3)):
                for length, accepted in ((7.195, True), (7.205, False)):
                    with self.subTest(protocol=protocol, dy=dy, dz=dz, length=length):
                        eye = (11 + math.sqrt(length**2 - dy**2 - dz**2), 202 + dy, 10 + dz)
                        self.assertLess(math.dist(eye, hit), 6.7)
                        self.assertEqual(bot.ordinary_use_on_candidate(
                            eye, clicked, hit, max_distance=6.7), accepted)

    def test_hit_budget_and_smaller_explicit_selection_are_independent(self):
        bot = self.fixture()
        clicked = (0, 64, 0)
        hit = (0., 64.5, .5)
        self.assertFalse(bot.ordinary_use_on_candidate(
            (-6.71, 64.5, .5), clicked, hit, max_distance=7.2))
        self.assertFalse(bot.ordinary_use_on_candidate(
            (-4.01, 64.5, .5), clicked, hit, max_distance=4.0))
        self.assertTrue(bot.ordinary_use_on_candidate(
            (-4., 64.5, .5), clicked, hit, max_distance=4.0))

    def test_other_modes_or_protocols_only_apply_existing_caller_budget(self):
        for protocol, mode in ((2225, "CREATIVE"), (2259, None), (2259, "ADVENTURE"),
                               (2193, "SURVIVAL")):
            with self.subTest(protocol=protocol, mode=mode):
                bot = self.fixture(protocol, mode)
                self.assertEqual(bot.ordinary_use_on_selection_range, 4.0)
                self.assertTrue(bot.ordinary_use_on_candidate(
                    (18.2, 202.5, 10.5), (11, 202, 10), (11.975, 202.5, 10.5), max_distance=6.7))
                self.assertFalse(bot.ordinary_use_on_candidate(
                    (18.2, 202.5, 10.5), (11, 202, 10), (11.975, 202.5, 10.5), max_distance=4.5))

    def test_integer_target_not_replaced_by_center_or_rounded(self):
        bot = self.fixture()
        with self.assertRaises(ValueError):
            bot.ordinary_use_on_candidate((18., 202.5, 10.5), (11.5, 202.5, 10.5),
                                           (11.975, 202.5, 10.5), max_distance=6.7)
        with self.assertRaises(ValueError):
            bot.ordinary_use_on_candidate((float("nan"), 202., 10.), (11, 202, 10),
                                           (11.975, 202.5, 10.5), max_distance=6.7)



class OrdinaryUseOnHit(unittest.TestCase):
    target = (11, 202, 10)
    point = (11.5, 202.5, 10.5)

    def fixture(self, eye, *, protocol=2259, blocker=None, missing=None):
        from types import SimpleNamespace
        from endpilot.block_raycast import _UNIT_BOX
        blocks = object.__new__(Blocks)
        blocks._protocol = protocol
        blocks._player_game_type = "SURVIVAL"
        blocks.dimension_id = 0
        # Different stored/observed pose values must never replace raycast_pose.
        blocks.movement = SimpleNamespace(
            raycast_pose=(eye, (0., 0.)), input_position=(100., 100., 100.),
            position_observation=SimpleNamespace(position=(100., 100., 100.)),
        )
        def outline_at(cell):
            if cell == missing:
                return None, False
            if cell in (self.target, blocker):
                return _UNIT_BOX, False
            return (), False
        blocks._public_raycast_outline_at = outline_at
        bot = object.__new__(Bot)
        bot._blocks = blocks
        return bot

    def test_real_first_hit_and_integer_geometry_from_input_eye(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                west = self.fixture((4.3001, 202.5, 10.5), protocol=protocol)
                hit = west.ordinary_use_on_hit(self.target, self.point, max_distance=6.7)
                self.assertEqual((hit.status, hit.position, hit.face, hit.click_pos),
                                 ("hit", self.target, 4, (0., .5, .5)))
                self.assertAlmostEqual(hit.distance, 6.6999)
                # Same point distance on the opposite side, but B is farther.
                east = self.fixture((18.6999, 202.5, 10.5), protocol=protocol)
                self.assertEqual(east.ordinary_use_on_hit(
                    self.target, self.point, max_distance=6.7).status, "miss")
                near = self.fixture((18.15, 202.5, 10.5), protocol=protocol)
                hit = near.ordinary_use_on_hit(self.target, self.point, max_distance=6.7)
                self.assertEqual((hit.status, hit.position, hit.face, hit.click_pos),
                                 ("hit", self.target, 5, (1., .5, .5)))

    def test_blocker_and_unknown_are_not_target_hits(self):
        eye = (4.3001, 202.5, 10.5)
        blocker = (7, 202, 10)
        bot = self.fixture(eye, blocker=blocker)
        hit = bot.ordinary_use_on_hit(self.target, self.point, max_distance=6.7)
        self.assertEqual((hit.status, hit.position, hit.face), ("hit", blocker, 4))
        for bot in (self.fixture(None), self.fixture(eye, missing=blocker)):
            with self.subTest(bot=bot):
                hit = bot.ordinary_use_on_hit(self.target, self.point, max_distance=6.7)
                self.assertEqual(hit.status, "unknown")

    def test_target_and_ray_budgets_are_not_reconstructed(self):
        bot = self.fixture((4.3001, 202.5, 10.5))
        self.assertEqual(bot.ordinary_use_on_hit(self.target, self.point, max_distance=4.).status, "miss")
        with self.assertRaises(ValueError):
            bot.ordinary_use_on_hit((11.0, 202, 10), self.point, max_distance=6.7)
        with self.assertRaises(ValueError):
            bot.ordinary_use_on_hit(self.target, self.point, max_distance=float("inf"))
