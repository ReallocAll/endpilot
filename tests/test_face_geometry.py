from unittest import TestCase

from endpilot.block_raycast import trace_mining_face


class TargetGeometryContracts(TestCase):
    def test_same_target_rechecks_screen_and_outline(self):
        eye, target, screen = (.5, 1.5, .5), (3, 1, 0), (1, 1, 0)
        full = (0, 0, 0, 1, 1, 1)
        inset = (.25, 0, 0, .75, 1, 1)
        bounds = {target: (full, False)}

        def trace():
            return trace_mining_face(eye, target, dimension_id=0, max_distance=5.0,
                                     outline_at=lambda cell: bounds.get(cell, ((), False)))

        full_hit = trace()
        self.assertEqual(full_hit.status, "hit")
        bounds[screen] = (full, False)
        self.assertNotEqual(trace().status, "hit")
        bounds[screen] = (None, True)
        self.assertEqual(trace().status, "unknown")
        bounds.pop(screen)
        bounds[target] = (inset, False)
        shifted_hit = trace()
        self.assertEqual(shifted_hit.status, "hit")
        self.assertGreater(shifted_hit.distance, full_hit.distance)
        bounds[target] = (full, False)
        self.assertEqual(trace(), full_hit)
