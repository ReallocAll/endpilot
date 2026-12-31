"""Collision queries on a controlled dry terrain capture."""
from dataclasses import replace
from unittest import TestCase

from endpilot.simulation import _Terrain, _CAPTURE_HEIGHT, _CAPTURE_WIDTH


class SweepTests(TestCase):
    def test_reuse_is_local_to_the_captured_cells_and_swept_span(self):
        cells = [((), True)] * (_CAPTURE_WIDTH ** 2 * _CAPTURE_HEIGHT)
        def cell(x):
            return (x * _CAPTURE_HEIGHT + 1) * _CAPTURE_WIDTH + 2

        floor = (2., 1., 2., 3., 2., 3.)
        cells[cell(2)] = ((floor,), True)
        cells[cell(3)] = None
        cells[cell(1)] = False
        terrain = _Terrain((0, 0, 0), .3, 1.8, tuple(cells))
        original = replace(terrain)
        body = terrain.body((2.5, 2., 2.5))
        shapes = terrain.boxes(body)
        self.assertEqual(shapes, ((floor, True),))
        self.assertIs(terrain.boxes(body, (.1, 0, 0)), shapes)
        self.assertEqual(original, terrain)
        self.assertEqual(hash(original), hash(terrain))
        self.assertIsNone(terrain.boxes(body, (.5, 0, 0)))
        self.assertIs(terrain.boxes(body, (-.5, 0, 0)), False)
        self.assertIsNone(terrain.boxes(body, (0, 0, 4)))

        cells[cell(2)] = ((), True)
        edited = replace(terrain, cells=tuple(cells))
        self.assertEqual(edited.boxes(body), ())
        self.assertEqual(terrain.boxes(body), ((floor, True),))
