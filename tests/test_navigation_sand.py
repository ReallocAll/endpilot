"""Offline backing contracts; sand never grants a movement effect."""

from unittest import TestCase

from endpilot._navigation_sand import (
    UnprovedSand, prove_sand_backing, reserve_sand_descendants,
)
from endpilot._navigation_terrain import TerrainFit, TerrainRoles, RegisteredHalo, fit_standing, standing_box, signed_section

_AIR = (3690217760, None)
_SAND = (138639715, None)
_SANDSTONE = (2754680827, None)
_RED_SAND = (4228105555, None)
_STONE = (2150698529, None)
_DIRT = (2186211206, None)
_GRAVEL = (1529044762, None)


class SandBackingContracts(TestCase):
    def setup_strip(self):
        roles = standing_box((0, 77, 0), (0, 77, 1))
        rows = dict.fromkeys(roles.owners, _AIR)
        floors = frozenset(p for p in roles.owners if p[1] == 76)
        extra = reserve_sand_descendants(roles.owners, floors, global_remaining=200)
        self.assertTrue(extra.isdisjoint(roles.owners))
        registered = roles.owners | extra
        self.assertEqual({signed_section(p) for p in registered},
                         {signed_section(p) for p in roles.owners})
        for x, y, z in floors:
            for depth in range(5):
                rows[x, y - depth, z] = _SAND
            rows[x, y - 5, z] = _SANDSTONE
        return roles, rows, registered, floors

    def test_backing_depth_is_evidence_bounded_not_a_fixed_depth(self):
        roles, rows, registered, floors = self.setup_strip()
        proof = prove_sand_backing(roles, rows, registered=registered)
        self.assertEqual(proof.support, roles.support)
        self.assertEqual(proof.halo, floors - roles.support)
        self.assertEqual(proof.dependencies, frozenset(
            (x, y - d, z) for x, y, z in floors for d in range(6)))
        self.assertTrue(proof.dependencies <= registered)
        # Same code handles shallower and deeper observed backing.
        x, y, z = next(iter(roles.support))
        for depth in (1, 8):
            alternate = rows | {(x, y - d, z): _SAND for d in range(depth)}
            alternate[x, y - depth, z] = _SANDSTONE
            result = prove_sand_backing(roles, alternate, registered=registered)
            self.assertIn((x, y - depth, z), result.dependencies)

    def test_grounded_side_sand_uses_same_observed_backing_not_contact(self):
        source,rows,registered,_ = self.setup_strip()
        for swap in (False,True):
            for sign in (-1,1):
                with self.subTest(swap=swap,sign=sign):
                    def rotate(p):
                        x,y,z=p
                        return (sign*z if swap else sign*x,y,sign*x if swap else sign*z)
                    start,goal=rotate((0,77,0)),rotate((0,77,1))
                    roles=standing_box(start,goal)
                    view={rotate(p):row for p,row in rows.items()}
                    scope=frozenset(rotate(p) for p in registered)
                    side=rotate((1,77,0))
                    base=rotate((1,71,0))
                    observed=view|{side:_SAND}
                    backing=RegisteredHalo.from_owners(scope,ordinary_sand_support=True)
                    proof=prove_sand_backing(roles,observed,registered=backing)
                    self.assertIn(side,proof.halo)
                    self.assertTrue({side,base}<=proof.dependencies)
                    self.assertNotIn(side,proof.support)
                    self.assertEqual(fit_standing(start,goal,observed,sand_registered=backing),TerrainFit.CLEAR)
                    self.assertEqual(fit_standing(start,start,observed,sand_registered=backing),TerrainFit.CLEAR)
                    for bad in (start,rotate((0,77,2)),rotate((1,78,0))):
                        with self.assertRaises(UnprovedSand):
                            prove_sand_backing(roles,observed|{bad:_SAND},registered=backing)
                    for view_bad,scope_bad,dirty in (
                        (observed|{base:_AIR},scope,frozenset()),
                        (observed,scope-{base},frozenset()),
                        (observed,scope,frozenset({base})),
                    ):
                        with self.assertRaises(UnprovedSand):
                            prove_sand_backing(roles,view_bad,
                                registered=RegisteredHalo.from_owners(scope_bad,ordinary_sand_support=True),
                                dirty=dirty)
                    self.assertEqual(fit_standing(start,goal,observed|{side:_GRAVEL},sand_registered=backing),TerrainFit.UNKNOWN)
                    # A partial owner projection is not a complete centerline
                    # proof, even when the candidate's own chain is intact.
                    omitted=rotate((-1,79,-1))
                    projection=TerrainRoles(roles.owners-{omitted},roles.support,roles.body)
                    with self.assertRaises(UnprovedSand):
                        prove_sand_backing(projection,observed,registered=backing)

    def test_gravel_requires_observed_low_halo_backing(self):
        start, goal = (0, 77, 0), (0, 77, 1)
        roles = standing_box(start, goal)
        rows = dict.fromkeys(roles.owners, _AIR) | dict.fromkeys(roles.support, _STONE)
        halo, base = (1, 76, 0), (1, 75, 0)
        rows.update({halo: _GRAVEL, base: _SANDSTONE})
        registered = frozenset(rows)
        self.assertEqual(fit_standing(start, goal, rows), TerrainFit.UNKNOWN)
        proof = prove_sand_backing(roles, rows, registered=registered, allow_gravel_halo=True)
        self.assertEqual((proof.support, proof.halo, proof.dependencies),
                         (frozenset(), frozenset({halo}), frozenset({halo, base})))
        self.assertEqual(fit_standing(start, goal, rows, sand_registered=registered,
                                     allow_gravel_halo=True), TerrainFit.CLEAR)
        for cap in (_SANDSTONE, _STONE):
            with self.subTest(cap=cap):
                view = rows | {base: cap}
                proof = prove_sand_backing(roles, view, registered=registered, allow_gravel_halo=True)
                self.assertEqual(proof.dependencies, frozenset({halo, base}))
                self.assertEqual(fit_standing(start, goal, view, sand_registered=registered,
                                              allow_gravel_halo=True), TerrainFit.CLEAR)
        for changed in ({base: _AIR}, {base: _DIRT}, {base: _SAND},
                        {base: (_SANDSTONE[0], 0x483b8b2a)}, {base: (_STONE[0], 0x483b8b2a)},
                        {halo: (_GRAVEL[0], 0x483b8b2a)},
                        {start: _GRAVEL}, {(0,76,0): _GRAVEL}, {(1,77,0): _GRAVEL}):
            with self.subTest(changed=changed), self.assertRaises(UnprovedSand):
                prove_sand_backing(roles, rows | changed, registered=registered, allow_gravel_halo=True)
        for view, owners, dirty in (({p:v for p,v in rows.items() if p != base}, registered, frozenset()),
                                    (rows, registered - {base}, frozenset()),
                                    (rows, registered, frozenset({base}))):
            with self.assertRaises(UnprovedSand):
                prove_sand_backing(roles, view, registered=owners, dirty=dirty, allow_gravel_halo=True)

    def test_registered_halo_projects_accumulated_cut_owners(self):
        start, goal = (0,77,0), (0,77,1)
        roles = standing_box(start,goal)
        halo, base = (1,76,0), (1,75,0)
        rows = dict.fromkeys(roles.owners,_AIR) | dict.fromkeys(roles.support,_STONE)
        rows.update({halo:_GRAVEL,base:_SANDSTONE})
        # A retained far read is not part of this edge's signed group.
        registered = frozenset(rows) | {(64,76,0)}
        backing = RegisteredHalo.from_owners(registered)
        for cap in (_SANDSTONE, _STONE):
            self.assertEqual(prove_sand_backing(roles,rows | {base:cap},registered=backing).dependencies,
                             frozenset({halo,base}))
        with self.assertRaises(UnprovedSand):
            prove_sand_backing(roles,rows,registered=RegisteredHalo.from_owners(registered-{base}))
        with self.assertRaises(UnprovedSand):
            prove_sand_backing(roles,rows | {next(iter(roles.support)):_GRAVEL},registered=backing)

    def test_unknown_dirty_wet_mixed_and_budget_refuse(self):
        roles, rows, registered, floors = self.setup_strip()
        x, y, z = next(iter(roles.support))
        deep = (x, y - 2, z)
        base = (x, y - 5, z)
        for bad in (_AIR, _RED_SAND, _STONE, (_SAND[0], 0x483b8b2a),
                    (0xffffffff, None)):
            with self.subTest(bad=bad):
                with self.assertRaises(UnprovedSand):
                    prove_sand_backing(roles, rows | {deep: bad}, registered=registered)
        red = prove_sand_backing(roles, rows | {(x, y, z): _RED_SAND},
                                 registered=registered)
        self.assertNotIn((x, y, z), red.support)
        for pos in (deep, base):
            with self.assertRaises(UnprovedSand):
                prove_sand_backing(roles, {p: v for p, v in rows.items() if p != pos},
                                   registered=registered)
            with self.assertRaises(UnprovedSand):
                prove_sand_backing(roles, rows, registered=registered - {pos})
            with self.assertRaises(UnprovedSand):
                prove_sand_backing(roles, rows, registered=registered, dirty=frozenset({pos}))
        with self.assertRaises(UnprovedSand):
            prove_sand_backing(roles, rows | {base: (_SANDSTONE[0], 0x483b8b2a)},
                               registered=registered)
        with self.assertRaises(UnprovedSand):
            prove_sand_backing(roles, rows | {next(iter(roles.body)): _SAND},
                               registered=registered)
        with self.assertRaises(UnprovedSand):
            reserve_sand_descendants(roles.owners, floors, global_remaining=1)
        # Actual registered section bottom is the cap; no new section is
        # silently added even if every retained lower owner is sand.
        exhausted = rows | {p: _SAND for p in registered - roles.owners}
        with self.assertRaises(UnprovedSand):
            prove_sand_backing(roles, exhausted, registered=registered)
