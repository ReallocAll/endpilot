import unittest
from dataclasses import replace
from math import hypot

from endpilot._navigation_motion import NoDryMotion, _wire_center
from endpilot._navigation_waypoints import LevelWaypoint, compile_level_waypoints, waypoint_owners
from endpilot.block_data import _lookup_state_ids
from endpilot._navigation_terrain import standing_box


def _state(name, props=None):
    return _lookup_state_ids("minecraft:" + name, props or {})[1]


class ContinuousLevelWaypointsTest(unittest.TestCase):
    ready = (.5, 65.62, .5)
    look = (0., 0.)
    legs = (
        LevelWaypoint((.5, 1.), ((0,64,0), (0,64,1))),
        LevelWaypoint((3.5, 1.), ((0,64,0), (3,64,1)), (.38,.80,3.62,1.25)),
        LevelWaypoint((3.5, 1.5), ((3,64,0), (3,64,1))),
    )

    def rows(self, legs=None):
        owners = waypoint_owners(legs or self.legs)
        return {p: (_state("stone" if p[1] == 63 else "air"), None) for p in owners}, owners

    def compile(self, *, legs=None, rows=None, owners=None, ready=None, look=None, max_frames=160):
        if rows is None:
            rows, actual = self.rows(legs)
            if owners is None:
                owners = actual
        return compile_level_waypoints(legs or self.legs, rows, owners, ready or self.ready,
                                       look or self.look, max_frames=max_frames)

    def test_offset_turns_keep_one_nominal_and_packed_clear_sweep(self):
        frames = self.compile()
        self.assertEqual(len(frames), 34)
        self.assertEqual(len(waypoint_owners(self.legs)), 96)
        self.assertTrue(all(f.position == self.ready and not f.effort and f.look == self.look for f in frames[:4]))
        self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0.,0.,0.)))
        self.assertLess(hypot(frames[-1].position[0]-3.5, frames[-1].position[2]-1.5), .12)
        # Independently reconstruct nominal carry/center and check all
        # four points of each segment in its own convex center rectangle.
        lanes = ((.38,.38,.62,1.62),(.38,.8,3.62,1.25),(3.38,.38,3.62,1.62))
        axes = {0.: (0,1),-90.: (1,0)}
        s = (0.,0.)
        carry = (0.,0.)
        yaw, leg = 0., 0
        last_rise, previous = -14, False
        for tick, f in enumerate(frames[4:]):
            if f.look[1] != yaw:
                self.assertNotEqual(carry, (0.,0.))
                leg += 1
                yaw = f.look[1]
            p = tuple(.5 + v for v in s)
            step = tuple(v + .098 * d * f.effort for v,d in zip(carry, axes[yaw], strict=True))
            s = tuple(a+b for a,b in zip(s,step,strict=True))
            q = tuple(.5 + v for v in s)
            carry = tuple(0. if abs(v*.55)<.003 else v*.55 for v in step)
            self.assertEqual(f.position[::2], _wire_center(q))
            lane = lanes[leg]
            self.assertTrue(all(lane[0]<=x<=lane[2] and lane[1]<=z<=lane[3]
                                for x,z in (p,q,_wire_center(p),_wire_center(q))))
            forward = f.effort > .70710677
            if forward and not previous:
                self.assertGreaterEqual(tick-last_rise,7)
                last_rise = tick
            previous=forward
            self.assertEqual(f.jump_edge,0)
        self.assertEqual(leg,2)

    def test_level_waypoints_are_consistent_under_direction_changes(self):
        original_rows, original_owners = self.rows()
        cases = (
            ("rotate_90", ((0, -1), (1, 0)), 90.),
            ("rotate_180", ((-1, 0), (0, -1)), 180.),
            ("mirror_x", ((-1, 0), (0, 1)), 0.),
        )
        for name, matrix, yaw in cases:
            with self.subTest(transform=name):
                def transform(x, z):
                    return tuple(a*x + b*z for a, b in matrix)

                def cell(pos):
                    x, y, z = pos
                    tx, tz = transform(x, z)
                    return tx, y, tz

                def point(x, z):
                    tx, tz = transform(x-.5, z-.5)
                    return tx+.5, tz+.5

                def bounds(box):
                    if box is None:
                        return None
                    x0, z0, x1, z1 = box
                    xs, zs = zip(*(point(x, z) for x in (x0, x1) for z in (z0, z1)))
                    return min(xs), min(zs), max(xs), max(zs)

                legs = tuple(LevelWaypoint(point(*leg.target),
                                           tuple(cell(p) for p in leg.footprint),
                                           bounds(leg.limits)) for leg in self.legs)
                rows = {cell(pos): row for pos, row in original_rows.items()}
                owners = frozenset(cell(pos) for pos in original_owners)
                self.assertEqual(waypoint_owners(legs), owners)
                look = (0., yaw)
                frames = self.compile(legs=legs, rows=rows, owners=owners, look=look)
                self.assertTrue(all(f.position == self.ready and not f.effort
                                    and f.look == look for f in frames[:4]))
                target_x, target_z = legs[-1].target
                self.assertLess(hypot(frames[-1].position[0]-target_x,
                                      frames[-1].position[2]-target_z), .12)
                self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0.,0.,0.)))
                missing = cell((2, 63, 1))
                self.assertIn(missing, standing_box(*legs[1].footprint).support)
                with self.assertRaisesRegex(NoDryMotion, "geometry"):
                    self.compile(legs=legs, rows={p:r for p,r in rows.items() if p!=missing},
                                 owners=owners, look=look)

    def test_fractional_terminal_and_guard_refusals(self):
        legs=(LevelWaypoint((2.1,.5),((0,64,0),(2,64,0))),)
        frames=self.compile(legs=legs,look=(0.,-90.))
        self.assertEqual(len(frames),18)
        self.assertLess(abs(frames[-1].position[0]-2.1),.12)
        rows,owners=self.rows()
        roles=standing_box(*self.legs[0].footprint)
        for pos in (next(iter(roles.support)),next(iter(roles.body)),
                    next(iter(roles.owners-roles.support-roles.body))):
            with self.subTest(missing=pos), self.assertRaisesRegex(NoDryMotion,"geometry"):
                self.compile(rows={p:r for p,r in rows.items() if p!=pos},owners=owners)
        body=(0,64,0)
        for row in ((_state("stone"),None),(_state("air"),_state("water",{"liquid_depth":0})),
                    (_state("spruce_door",{"door_hinge_bit":0,"minecraft:cardinal_direction":"south",
                                         "open_bit":1,"upper_block_bit":0}),None)):
            with self.subTest(row=row),self.assertRaisesRegex(NoDryMotion,"geometry"):
                self.compile(rows={**rows,body:row},owners=owners)
        with self.assertRaisesRegex(NoDryMotion,"owner_scope"):
            self.compile(rows=rows,owners=owners-{body})
        with self.assertRaisesRegex(NoDryMotion,"owner_scope"):
            self.compile(rows={**rows,(99,64,99):(_state("air"),None)},owners=owners)
        with self.assertRaisesRegex(NoDryMotion,"lane"):
            self.compile(legs=(self.legs[0],replace(self.legs[1],limits=(.38,.99,3.62,1.01)),self.legs[2]))
        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
            self.compile(max_frames=8)
        with self.assertRaisesRegex(NoDryMotion,"owner_work_budget"):
            waypoint_owners((LevelWaypoint((1.5,.5),((0,64,0),(18,64,18))),)*3)
        with self.assertRaisesRegex(NoDryMotion,"level_corridor"):
            waypoint_owners((self.legs[0],LevelWaypoint((3.5,1.),((0,65,0),(3,65,1)))))
        with self.assertRaisesRegex(NoDryMotion,"turn"):
            self.compile(look=(0.,180.))
        large=2**24
        coarse=(LevelWaypoint((large+1.5,.5),((large,64,0),(large+1,64,0))),)
        with self.assertRaisesRegex(NoDryMotion,"target_outside_corridor"):
            self.compile(legs=coarse,ready=(large+.5,65.62,.5),look=(0.,-90.))


    def test_single_fractional_turn_requires_its_exact_signed_read(self):
        from types import SimpleNamespace
        from endpilot._navigation_sections import SectionQuery, UnusableSectionReply
        from endpilot.protocol import Protocol
        from test_navigation_dry_contract import dry_reply

        legs=self.legs[:2]
        owners=waypoint_owners(legs)
        protocol=Protocol(2225)
        query=SectionQuery(owners)
        self.assertEqual(len(query.keys), 8)
        request=protocol.encode(query.packet(protocol))
        self.assertEqual(request.header, 175)
        test_plan=SimpleNamespace(query=query, start=(0,64,0))
        reply=dry_reply(protocol,test_plan)
        raw=protocol.encode(reply)
        self.assertEqual(raw.header, 174)
        rows=query.decode(protocol,raw)
        self.assertEqual(set(rows),owners)
        frames=self.compile(legs=legs,rows=rows,owners=owners)
        self.assertEqual({f.look[1] for f in frames},{0.,-90.})
        self.assertLess(hypot(frames[-1].position[0]-3.5,frames[-1].position[2]-1.),.12)
        self.assertEqual(frames[-1].delta,(0.,0.,0.))
        extra=(5,64,0)
        with self.assertRaisesRegex(NoDryMotion,"owner_scope"):
            self.compile(legs=legs,rows=rows,owners=owners|{extra})
        reply.sub_chunk_data=reply.sub_chunk_data[1:]
        with self.assertRaises(UnusableSectionReply):
            query.decode(protocol,protocol.encode(reply))
        for block in ("chest","tall_dry_grass"):
            props={"minecraft:cardinal_direction":"north"} if block=="chest" else None
            with self.subTest(block=block),self.assertRaisesRegex(NoDryMotion,"geometry"):
                changed=dry_reply(protocol,test_plan,material=((0,64,1),_state(block,props)))
                self.compile(legs=legs,rows=query.decode(protocol,protocol.encode(changed)),owners=owners)
        actor=dry_reply(protocol,test_plan,actor=(0,64,1))
        with self.assertRaisesRegex(NoDryMotion,"geometry"):
            self.compile(legs=legs,rows=query.decode(protocol,protocol.encode(actor)),owners=owners)
        with self.assertRaisesRegex(NoDryMotion,"footprint"):
            waypoint_owners((LevelWaypoint((1.5,.5),((0,64,0),(2**29,64,2**29))),))
        with self.assertRaisesRegex(NoDryMotion,"opening"):
            self.compile(look=(0.,float("nan")))


if __name__ == "__main__":
    unittest.main()
