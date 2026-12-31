import unittest

from endpilot._navigation_motion import NoDryMotion, _State, _ground_step
from endpilot.simulation import _horizontal_retention, _horizontal_velocity


class HorizontalRetentionTest(unittest.TestCase):
    def test_retention_preserves_model_and_threshold(self):
        for drag in (.55, .546, .91, .8918):
            for x, z in ((0., 0.), (.003 / drag, -.003 / drag),
                         (.002999 / drag, -.003001 / drag), (1.2, -.7)):
                expected = tuple(0.0 if abs(v * drag) < .003 else v * drag for v in (x, z))
                self.assertEqual(_horizontal_retention(x, z, drag, .003), expected)

    def test_simulation_retains_ground_air_and_ice_models(self):
        for grounded, ice, drag, rest in ((True, False, .546, .003),
                                          (False, False, .91, .003),
                                          (True, True, .8918, .001 * (1 - .8918))):
            self.assertEqual(_horizontal_velocity(.2, -.1, grounded, ice=ice),
                             _horizontal_retention(.2, -.1, drag, rest))

    def test_navigation_step_keeps_its_nominal_model_and_lane_check(self):
        state = _State((.1, -.1), (.02, -.01))
        result = _ground_step(state, (1, -1), .5, (0., 0.), (-1., -1., 1., 1.))
        dx, dz = .02 + .098 * .5, -.01 - .098 * .5
        self.assertEqual(result, _State((.1 + dx, -.1 + dz), (.55 * dx, .55 * dz)))
        with self.assertRaises(NoDryMotion):
            _ground_step(state, (1, -1), .5, (0., 0.), (-.1, -.1, .1, .1))


if __name__ == '__main__':
    unittest.main()
