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


FLOWER = state("wildflowers", **{"minecraft:cardinal_direction": "north", "growth": 0})
AIR = state("air")
STONE = state("stone")
WATER = state("water", liquid_depth=0)
A, B, P = (0, 64, 0), (3, 64, 0), (2, 64, 0)


def rows_for(roles):
    return {p: (STONE if p in roles.support else AIR, None) for p in roles.owners}


class WildflowerFeet(TestCase):
    def test_exact_ordinary_level_action_matches_air(self):
        self.assertEqual(FLOWER, 558810419)
        self.assertIsNone(vanilla_block_state(FLOWER, hashed=True).collision_boxes)
        protocol = Protocol(2225)
        plan = DryActionPlan.from_opening((.5, 65.62001037597656, .5), (0., -90.), XZGoal((3, 0)))
        air = plan.compile(protocol, protocol.encode(dry_reply(protocol, plan)))
        raw = protocol.encode(dry_reply(protocol, plan, material=(P, FLOWER)))
        self.assertEqual(plan.compile(protocol, raw), air)
        self.assertIn(P, (plan.base_owners or plan.ordinary_owners) | plan.single_dependencies(air[0]))
        with self.assertRaises(NoDryRoute):
            plan.compile(protocol, raw, dirty=frozenset((P,)))
        for states in ({"minecraft:cardinal_direction": "south", "growth": 0},
                       {"minecraft:cardinal_direction": "north", "growth": 1}):
            with self.subTest(states=states), self.assertRaises(NoDryRoute):
                plan.compile(protocol, protocol.encode(dry_reply(
                    protocol, plan, material=(P, state("wildflowers", **states)))))

    def test_feet_only_and_missing_or_wet_evidence_does_not_pass(self):
        roles = standing_box(A, B)
        clean = rows_for(roles)
        a, b = (1, 64, 0), P
        good = clean | {P: (FLOWER, None)}
        scope = dry_calibrated_crossing(A, B, good)
        self.assertEqual(scope, {P})
        self.assertIs(fit_standing(a, b, good, _calibrated_feet=scope), TerrainFit.CLEAR)
        self.assertIs(fit_standing(b, a, good, _calibrated_feet=scope), TerrainFit.UNKNOWN)
        self.assertIs(fit_standing(b, b, good, _calibrated_feet=scope), TerrainFit.UNKNOWN)
        self.assertIs(fit_roles(roles, good), TerrainFit.UNKNOWN)
        halo = (2, 64, 1)
        self.assertIs(fit_roles(roles, clean | {halo: (FLOWER, None)}), TerrainFit.CLEAR)
        for contact in ((2, 65, 0), (2, 63, 0)):
            self.assertIs(fit_standing(a, b, clean | {contact: (FLOWER, None)},
                                      _calibrated_feet={contact}), TerrainFit.UNKNOWN)
        explicit = clean | {P: (FLOWER, AIR)}
        self.assertEqual(dry_calibrated_crossing(A, B, explicit), scope)
        self.assertIs(fit_standing(a, b, explicit, _calibrated_feet=scope), TerrainFit.CLEAR)
        for rows in (clean | {P: (FLOWER, WATER)}, clean | {P: (FLOWER, STONE)},
                     {p: r for p, r in good.items() if p != P},
                     {p: r for p, r in good.items() if p != halo},
                     good | {(1, 64, 0): (FLOWER, None)}):
            with self.subTest(rows=rows.get(P)):
                contact = dry_calibrated_crossing(A, B, rows)
                self.assertIsNot(fit_standing(a, b, rows, _calibrated_feet=contact), TerrainFit.CLEAR)

    def test_airborne_fit_keeps_real_feet_occupancy_unproved(self):
        lip, land = (0, 64, 0), (1, 65, 0)
        rows = rows_for(rise_envelope(lip, land))
        self.assertIs(fit_rise(lip, land, rows), TerrainFit.CLEAR)
        self.assertIs(fit_rise(lip, land, rows | {land: (FLOWER, None)}), TerrainFit.UNKNOWN)
