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
