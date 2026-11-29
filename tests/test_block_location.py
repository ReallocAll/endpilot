from dataclasses import FrozenInstanceError
from itertools import product
from math import inf, nan, nextafter
import unittest

from endpilot import BlockLocation, locate_block


class BlockLocationTests(unittest.TestCase):
    def test_negative_fractional_location_is_an_independent_snapshot(self):
        point = [-11.25, -12.01, -8.25]
        location = locate_block(point)
        point[:] = [0, 0, 0]
        self.assertIsInstance(location, BlockLocation)
        self.assertEqual(location.position, (-12, -13, -9))
        self.assertEqual(location.column, (-1, -1))
        self.assertEqual(location.section_y, -1)
        self.assertEqual(location.section_origin, (-16, -16, -16))
        self.assertEqual(location.local, (4, 3, 7))
        self.assertEqual(location.storage_index, 1139)
        self.assertEqual(location, locate_block(location.position))
        with self.assertRaises(FrozenInstanceError):
            location.position = (0, 0, 0)

    def test_floor_at_signed_section_boundaries(self):
        cases = (
            (nextafter(-16.0, -inf), -17, -2, 15),
            (-16.0, -16, -1, 0),
            (nextafter(-16.0, inf), -16, -1, 0),
            (nextafter(0.0, -inf), -1, -1, 15),
            (-0.0, 0, 0, 0),
            (nextafter(0.0, inf), 0, 0, 0),
            (nextafter(16.0, -inf), 15, 0, 15),
            (16.0, 16, 1, 0),
        )
        for point, block, section, local in cases:
            with self.subTest(point=point):
                location = locate_block((point, point, point))
                self.assertEqual(location.position, (block,) * 3)
                self.assertEqual(location.column, (section, section))
                self.assertEqual(location.section_y, section)
                self.assertEqual(location.section_origin, (section * 16,) * 3)
                self.assertEqual(location.local, (local,) * 3)

    def test_storage_index_follows_x_z_y_order_for_the_whole_section(self):
        for index, (x, z, y) in enumerate(product(range(16), repeat=3)):
            location = locate_block((x - 16, y + 48, z - 32))
            self.assertEqual(location.storage_index, index, (x, y, z))

    def test_preserves_integers_larger_than_float_range(self):
        large = 10**400
        point = (large + 1, -large + 2, -large - 3)
        location = locate_block(point)
        self.assertEqual(location.position, point)
        self.assertEqual(location.section_origin, (large, -large, -large - 16))
        self.assertEqual(location.local, (1, 2, 13))

    def test_rejects_invalid_shapes_types_and_nonfinite_coordinates(self):
        cases = (
            None, 5, "123", b"123", {0: 0, 1: 1, 2: 2}, (), (1, 2), (1, 2, 3, 4),
            (1, True, 2), (0, "1", 2), (0, 0, 2j), ((0,), 1, 2),
            (nan, 0, 0), (0, inf, 0), (0, 0, -inf),
        )
        for point in cases:
            with self.subTest(point=point):
                with self.assertRaises(ValueError):
                    locate_block(point)
