from unittest import TestCase

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_plan import NoDryRoute
from endpilot._navigation_terrain import (
    TerrainFit, dry_calibrated_crossing, fit_roles, fit_rise, fit_standing,
    rise_envelope, standing_box,
)
from endpilot.block_data import _lookup_state_ids, vanilla_block_state
from endpilot.navigation import XZGoal
from endpilot.protocol import Protocol
from test_navigation_dry_contract import dry_reply


def state(name, **properties):
    return _lookup_state_ids("minecraft:" + name, properties)[1]


SNOW = state("snow_layer", height=0, covered_bit=False)
AIR = state("air")
GRASS = state("grass_block")
STONE = state("stone")
WATER = state("water", liquid_depth=0)
A, B, P = (0, 64, 0), (0, 64, 3), (0, 64, 2)


def rows_for(roles):
    return {p: (GRASS if p in roles.support else AIR, None) for p in roles.owners}


class ThinSnowFeet(TestCase):
    def test_exact_ordinary_crossing_matches_air_on_grass(self):
        self.assertEqual(SNOW, 3699616834)
        self.assertEqual(vanilla_block_state(SNOW, hashed=True).collision_boxes, ())
        protocol = Protocol(2225)
        plan = DryActionPlan.from_opening((.5, 65.62001037597656, .5), (0., 0.), XZGoal((0, 3)))
        air = plan.compile(protocol, protocol.encode(dry_reply(protocol, plan, solid_runtime=GRASS)))
        raw = protocol.encode(dry_reply(protocol, plan, material=(P, SNOW), solid_runtime=GRASS))
        self.assertEqual(plan.compile(protocol, raw), air)
        self.assertIn(P, (plan.base_owners or plan.ordinary_owners) | plan.single_dependencies(air[0]))
        with self.assertRaises(NoDryRoute):
            plan.compile(protocol, raw, dirty=frozenset((P,)))
        for contact in (A, B):
            with self.subTest(contact=contact), self.assertRaises(NoDryRoute):
                plan.compile(protocol, protocol.encode(dry_reply(protocol, plan, material=(contact, SNOW),
                                                                 solid_runtime=GRASS)))
        with self.assertRaises(NoDryRoute):
            plan.compile(protocol, protocol.encode(dry_reply(protocol, plan, material=(P, SNOW),
                                                             solid_runtime=STONE)))

    def test_only_exact_dry_feet_with_known_grass_are_clear(self):
        roles = standing_box(A, B)
        clean = rows_for(roles)
        a, b = (0, 64, 1), P
        good = clean | {P: (SNOW, None)}
        scope = dry_calibrated_crossing(A, B, good)
        self.assertEqual(scope, {P})
        self.assertIs(fit_standing(a, b, good, _calibrated_feet=scope), TerrainFit.CLEAR)
        self.assertIs(fit_standing(b, a, good, _calibrated_feet=scope), TerrainFit.UNKNOWN)
        self.assertIs(fit_standing(b, b, good, _calibrated_feet=scope), TerrainFit.UNKNOWN)
        self.assertIs(fit_roles(roles, good), TerrainFit.UNKNOWN)
        self.assertEqual(dry_calibrated_crossing(B, A, good), frozenset())
        side = (3, 64, 0)
        cross = rows_for(standing_box(A, side)) | {(2, 64, 0): (SNOW, None)}
        self.assertEqual(dry_calibrated_crossing(A, side, cross), frozenset())
        for pos in ((0, 65, 2), (0, 63, 2)):
            self.assertIsNot(fit_standing(a, b, clean | {pos: (SNOW, None)},
                                         _calibrated_feet={pos}), TerrainFit.CLEAR)
        for rows in (
                clean | {P: (state("snow_layer", height=1, covered_bit=False), None)},
                clean | {P: (state("snow_layer", height=0, covered_bit=True), None)},
                clean | {P: (SNOW, WATER)}, clean | {P: (SNOW, AIR)},
                good | {(0, 63, 2): (STONE, None)},
                {p: r for p, r in good.items() if p != (0, 63, 1)},
                good | {(0, 64, 1): (SNOW, None)},
                good | {(0, 64, 1): (WATER, None)}):
            with self.subTest(rows=rows.get(P)):
                scope = dry_calibrated_crossing(A, B, rows)
                self.assertIsNot(fit_standing(a, b, rows, _calibrated_feet=scope), TerrainFit.CLEAR)

    def test_airborne_roles_remain_unproved(self):
        lip, land = (0, 64, 0), (0, 65, 1)
        rows = rows_for(rise_envelope(lip, land))
        self.assertIs(fit_rise(lip, land, rows), TerrainFit.CLEAR)
        self.assertIs(fit_rise(lip, land, rows | {land: (SNOW, None)}), TerrainFit.UNKNOWN)
