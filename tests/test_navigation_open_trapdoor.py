from types import SimpleNamespace
from unittest import TestCase

from endpilot.block_data import _lookup_state_ids
from endpilot.blocks import Blocks, BlockObservation
from endpilot.navigation import NavigationRules, _StandingGraph
from endpilot.stair_motion import traversal_stance, traversal_sweep


def runtime(name, **properties):
    return _lookup_state_ids("minecraft:" + name, properties)[1]


AIR = runtime("air")
STONE = runtime("stone")
WATER = runtime("water", liquid_depth=0)
P = (0, 64, 0)


class ObservedFloor(Blocks):
    def __init__(self, primary, extra=AIR):
        super().__init__(SimpleNamespace(protocol=SimpleNamespace(number=2225)),
                         None, None, hashed_runtime_ids=True)
        self.primary = {P: primary}
        self.extra = {P: extra}

    def observed_block(self, position, *, layer=0):
        value = (self.extra.get(position, AIR) if layer else self.primary.get(
            position, STONE if position[1] == 63 else AIR))
        return None if value is None else BlockObservation(position, value, layer, value == AIR)


def trapdoor(direction, *, opened=True, upside_down=False):
    return runtime("poplar_trapdoor", direction=direction, open_bit=int(opened),
                   upside_down_bit=int(upside_down))


def graph(blocks):
    return _StandingGraph(blocks, (-1, 64, 0), NavigationRules(
        max_digs=0, max_placements=0, allow_open_doors=False, allow_swimming=False),
        allow_vertical=True, allow_gap=True, allow_door=True, grass_path_walking=lambda: True)


class OpenTrapdoor(TestCase):
    def test_both_halves_all_actual_panel_orientations(self):
        for direction in range(4):
            for upside_down in (False, True):
                with self.subTest(direction=direction, upside_down=upside_down):
                    blocks = ObservedFloor(trapdoor(direction, upside_down=upside_down))
                    panel = blocks._open_trapdoor_panel(P)
                    self.assertEqual(((), (panel,)), blocks._static_traversal_shapes(P))
                    self.assertEqual(panel, blocks.observed_block_collision_boxes(P)[0])
                    self.assertEqual(traversal_stance(blocks, P), 64)
                    axis = 0 if panel[3] - panel[0] < .5 else 2
                    along = 2 - axis
                    clear = [.5, .5]
                    clear[along // 2] = 1.5
                    self.assertEqual(traversal_sweep(blocks, (.5, 64., .5), tuple(clear)), 64)
                    blocked = [.5, .5]
                    blocked[axis // 2] = -.5 if panel[axis] == 0 else 1.5
                    self.assertIs(traversal_sweep(blocks, (.5, 64., .5), tuple(blocked)), False)

    def test_closed_unknown_and_water_still_rejected(self):
        for primary, extra, expected in (
            (trapdoor(3, opened=False), AIR, False),
            (None, AIR, None),
            (trapdoor(3), None, None),
            (trapdoor(3), WATER, False),
        ):
            with self.subTest(primary=primary, extra=extra):
                blocks = ObservedFloor(primary, extra)
                self.assertIs(blocks._static_traversal_shapes(P), expected)
                self.assertIs(traversal_stance(blocks, P), expected)

    def test_adjacent_open_door_requires_parallel_trapdoor_panel(self):
        door = (-1, 64, 0)
        for direction in (3, 1):
            with self.subTest(direction=direction):
                blocks = ObservedFloor(trapdoor(direction))
                for index in (0, 1):
                    blocks.primary[(-1, 64 + index, 0)] = runtime(
                        "poplar_door", open_bit=1, upper_block_bit=index,
                        door_hinge_bit=index, **{"minecraft:cardinal_direction": "south"})
                g = graph(blocks)
                self.assertTrue(g.walk_stance(door))
                self.assertTrue(g.walk_stance(P))
                panel = blocks._open_trapdoor_panel(P)
                self.assertIs(g.edge(door, P), panel[5] - panel[2] < .5)


def door_state(kind, facing, upper, *, opened=True, hinge=False):
    return runtime(kind, open_bit=int(opened), upper_block_bit=int(upper),
                   door_hinge_bit=int(hinge), **{"minecraft:cardinal_direction": facing})


class OpenWoodDoorCollision(TestCase):
    def test_paired_panel_geometry_all_stock_wood_door_families(self):
        upper = (0, 65, 0)
        names = ("acacia_door", "bamboo_door", "cherry_door", "crimson_door",
                 "dark_oak_door", "jungle_door", "mangrove_door", "pale_oak_door",
                 "poplar_door", "spruce_door", "warped_door", "wooden_door", "birch_door")
        for kind in names:
            for facing in ("south", "west", "north", "east"):
                for hinge in (False, True):
                    with self.subTest(kind=kind, facing=facing, hinge=hinge):
                        blocks = ObservedFloor(door_state(kind, facing, False, hinge=not hinge))
                        # Only lower open/facing and upper hinge specify panel position.
                        blocks.primary[upper] = door_state(kind, facing, True, opened=False, hinge=hinge)
                        axis, low = blocks._open_door_panel(P)
                        expected = [0., 0., 0., 1., 1., 1.]
                        expected[axis + 3 if low else axis] = 3 / 16 if low else 13 / 16
                        for cell in (P, upper):
                            self.assertEqual(blocks.observed_block_collision_boxes(cell), (tuple(expected),))
                        forward = [.5, 64., .5]
                        forward[2 - axis] = 1.5
                        blocked = [.5, 64., .5]
                        blocked[axis] = -.5 if low else 1.5
                        self.assertIs(blocks._level_walk_clearance((.5, 64., .5), tuple(forward)), True)
                        self.assertIs(blocks._level_walk_clearance((.5, 64., .5), tuple(blocked)), False)

    def test_pair_updates_and_missing_or_non_dry_layers(self):
        upper = (0, 65, 0)
        blocks = ObservedFloor(door_state("poplar_door", "south", False))
        top = door_state("poplar_door", "south", True, hinge=True)
        blocks.primary[upper] = top
        self.assertIsNotNone(blocks.observed_block_collision_boxes(P))
        for change in (None, AIR, door_state("spruce_door", "south", True),
                       door_state("poplar_door", "north", True),
                       door_state("poplar_door", "south", False)):
            with self.subTest(upper_change=change):
                blocks.primary[upper] = change
                self.assertIsNone(blocks.observed_block_collision_boxes(P))
        blocks.primary[upper] = top
        for cell in (P, upper):
            for extra in (None, WATER):
                blocks.extra[cell] = extra
                self.assertIsNone(blocks.observed_block_collision_boxes(P))
                self.assertIsNone(blocks.observed_block_collision_boxes(upper))
            blocks.extra[cell] = AIR
        blocks.primary[P] = door_state("poplar_door", "south", False, opened=False)
        self.assertIsNone(blocks.observed_block_collision_boxes(P))
        blocks.primary[P] = door_state("poplar_door", "south", False)
        blocks.primary[upper] = door_state("poplar_door", "south", True, hinge=False)
        self.assertEqual(blocks.observed_block_collision_boxes(P), ((0, 0, 0, 1, 1, 3 / 16),))
