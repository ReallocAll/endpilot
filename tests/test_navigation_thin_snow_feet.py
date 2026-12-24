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
DIRT = state("dirt")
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
        with self.assertRaises(NoDryRoute):
            plan.compile(protocol, protocol.encode(dry_reply(protocol, plan, material=(B, SNOW),
                                                             solid_runtime=GRASS)))
        with self.assertRaises(NoDryRoute):
            plan.compile(protocol, protocol.encode(dry_reply(protocol, plan, material=(P, SNOW),
                                                             solid_runtime=STONE)))

    def test_dirt_crossing_and_opening_match_grass_contract(self):
        protocol = Protocol(2225)
        ready = (.5, 65.62001037597656, .5)
        plan = DryActionPlan.from_opening(ready, (0., 0.), XZGoal((0, 3)))
        self.assertEqual(DIRT, 2186211206)
        for contact in (P, A):
            with self.subTest(contact=contact):
                grass = plan.compile(protocol, protocol.encode(dry_reply(
                    protocol, plan, material=(contact, SNOW), solid_runtime=GRASS)))
                raw = protocol.encode(dry_reply(protocol, plan, material=(contact, SNOW), solid_runtime=DIRT))
                self.assertEqual(plan.compile(protocol, raw), grass)
                with self.assertRaises(NoDryRoute):
                    plan.compile(protocol, raw, dirty=frozenset((contact,)))
        # Mixed grass/dirt is an inference from identical local support and
        # ordinary friction, not a distinct native calibration.
        clean = rows_for(standing_box(A, B))
        for contact, first, before, after in ((P, (0, 64, 1), (0, 63, 1), (0, 63, 3)),
                                              (A, A, (0, 63, -1), (0, 63, 1))):
            end = P if contact == P else (0, 64, 1)
            floor = (contact[0], contact[1] - 1, contact[2])
            rows = clean | {contact: (SNOW, None), floor: (DIRT, None),
                            before: (GRASS, None), after: (DIRT, None)}
            scope = dry_calibrated_crossing(A, B, rows, allow_opening=True)
            self.assertEqual(scope, {contact})
            self.assertIs(fit_standing(first, end, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
            self.assertIs(fit_standing(contact, contact, rows, _calibrated_feet=scope), TerrainFit.UNKNOWN)
            explicit = rows | {floor: (DIRT, AIR)}
            self.assertEqual(dry_calibrated_crossing(A, B, explicit, allow_opening=True), scope)
            self.assertIs(fit_standing(first, end, explicit, _calibrated_feet=scope), TerrainFit.CLEAR)
            for refusal in (rows | {floor: (DIRT, STONE)}, rows | {floor: (DIRT, WATER)},
                            rows | {floor: (STONE, None)}, {p: r for p, r in rows.items() if p != before}):
                self.assertEqual(dry_calibrated_crossing(A, B, refusal, allow_opening=True), frozenset())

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
        explicit = clean | {P: (SNOW, AIR)}
        self.assertEqual(dry_calibrated_crossing(A, B, explicit), scope)
        self.assertIs(fit_standing(a, b, explicit, _calibrated_feet=scope), TerrainFit.CLEAR)
        for rows in (
                clean | {P: (state("snow_layer", height=1, covered_bit=False), None)},
                clean | {P: (state("snow_layer", height=0, covered_bit=True), None)},
                clean | {P: (SNOW, WATER)}, clean | {P: (SNOW, STONE)},
                good | {(0, 63, 2): (STONE, None)},
                {p: r for p, r in good.items() if p != (0, 63, 1)},
                good | {(0, 64, 1): (WATER, None)}):
            with self.subTest(rows=rows.get(P)):
                scope = dry_calibrated_crossing(A, B, rows)
                self.assertIsNot(fit_standing(a, b, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
        # Later five-cell native contact on grass proves this repeated
        # ordinary crossing. The old singleton/opening rule remains separate.
        repeated = good | {(0, 64, 1): (SNOW, None)}
        scope = dry_calibrated_crossing(A, B, repeated)
        self.assertEqual(scope, {P, (0, 64, 1)})
        self.assertIs(fit_standing(a,b,repeated,_calibrated_feet=scope),TerrainFit.CLEAR)
        self.assertEqual(dry_calibrated_crossing(A,B,repeated|{(0,63,1):(DIRT,None)}),frozenset())

    def test_exact_opening_departure_matches_air_without_stationary_permission(self):
        protocol = Protocol(2225)
        ready = (.5, 65.62001037597656, .5)
        plan = DryActionPlan.from_opening(ready, (0., 0.), XZGoal((0, 3)))
        raw = protocol.encode(dry_reply(protocol, plan, material=(A, SNOW), solid_runtime=GRASS))
        air = plan.compile(protocol, protocol.encode(dry_reply(protocol, plan, solid_runtime=GRASS)))
        self.assertEqual(plan.compile(protocol, raw), air)
        self.assertEqual(air[0].cells[:2], (A, (0, 64, 1)))
        with self.assertRaises(NoDryRoute):
            plan.compile(protocol, raw, dirty=frozenset((A,)))
        for material, floor in (
                (state("snow_layer", height=1, covered_bit=False), GRASS),
                (state("snow_layer", height=0, covered_bit=True), GRASS),
                (SNOW, STONE)):
            with self.subTest(material=material, floor=floor), self.assertRaises(NoDryRoute):
                plan.compile(protocol, protocol.encode(dry_reply(protocol, plan, material=(A, material),
                                                                 solid_runtime=floor)))
        for target, look in (((3, 0), (0., 0.)), ((0, -3), (0., 0.)),
                             ((0, 3), (0., -90.))):
            other = DryActionPlan.from_opening(ready, look, XZGoal(target))
            with self.subTest(target=target, look=look), self.assertRaises(NoDryRoute):
                other.compile(protocol, protocol.encode(dry_reply(protocol, other, material=(A, SNOW),
                                                                   solid_runtime=GRASS)))
        roles = standing_box(A, B)
        clean = rows_for(roles) | {A: (SNOW, None), (0, 63, -1): (GRASS, None)}
        self.assertEqual(dry_calibrated_crossing(A, B, clean), frozenset())
        scope = dry_calibrated_crossing(A, B, clean, allow_opening=True)
        self.assertEqual(scope, {A})
        self.assertIs(fit_standing(A, A, clean, _calibrated_feet=scope), TerrainFit.UNKNOWN)
        self.assertIs(fit_standing(A, (0, 64, 1), clean, _calibrated_feet=scope), TerrainFit.CLEAR)
        self.assertEqual(dry_calibrated_crossing(A, A, clean, allow_opening=True), frozenset())
        explicit = clean | {A: (SNOW, AIR)}
        self.assertEqual(dry_calibrated_crossing(A, B, explicit, allow_opening=True), scope)
        self.assertIs(fit_standing(A, A, explicit, _calibrated_feet=scope), TerrainFit.UNKNOWN)
        self.assertIs(fit_standing(A, (0, 64, 1), explicit, _calibrated_feet=scope), TerrainFit.CLEAR)
        for rows in (clean | {A: (SNOW, WATER)},
                     clean | {A: (SNOW, STONE)},
                     clean | {(0, 63, 0): (AIR, None)},
                     {p: row for p, row in clean.items() if p != (0, 63, 0)}):
            scoped = dry_calibrated_crossing(A, B, rows, allow_opening=True)
            self.assertIsNot(fit_standing(A, (0, 64, 1), rows, _calibrated_feet=scoped), TerrainFit.CLEAR)

    def test_opening_departure_can_turn_after_first_proved_edge(self):
        protocol = Protocol(2225)
        ready = (.5, 65.62001037597656, .5)
        target = (1, 64, 3)
        plan = DryActionPlan.from_opening(ready, (0., 0.), XZGoal(target[::2]))
        raw = protocol.encode(dry_reply(protocol, plan, material=(A, SNOW), solid_runtime=GRASS))
        route, frames = plan.compile(protocol, raw)
        self.assertEqual(route.cells[:2], (A, (0, 64, 1)))
        self.assertEqual(route.cells[-1], target)
        self.assertGreater(len(route.spans), 1)
        self.assertNotIn(A, route.cells[1:])
        self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0., 0., 0.)))
        with self.assertRaises(NoDryRoute):
            plan.compile(protocol, raw, dirty=frozenset((A,)))
        roles = standing_box(A, target)
        rows = rows_for(roles) | {A: (SNOW, None), (0, 63, -1): (GRASS, None)}
        scope = dry_calibrated_crossing(A, target, rows, allow_opening=True)
        self.assertEqual(scope, {A})
        self.assertIs(fit_standing(A, (0, 64, 1), rows, _calibrated_feet=scope), TerrainFit.CLEAR)
        for a, b in ((A, A), (A, (1, 64, 0)), (A, (0, 64, -1)), ((0, 64, 1), A)):
            with self.subTest(sweep=(a, b)):
                self.assertIsNot(fit_standing(a, b, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
        self.assertEqual(dry_calibrated_crossing(A, (1, 65, 3), rows, allow_opening=True), frozenset())
        self.assertEqual(dry_calibrated_crossing(A, target, rows), frozenset())

    def test_airborne_roles_remain_unproved(self):
        lip, land = (0, 64, 0), (0, 65, 1)
        rows = rows_for(rise_envelope(lip, land))
        self.assertIs(fit_rise(lip, land, rows), TerrainFit.CLEAR)
        self.assertIs(fit_rise(lip, land, rows | {land: (SNOW, None)}), TerrainFit.UNKNOWN)
