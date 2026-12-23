"""Test-only Bedrock spruce-door reference used to challenge the generic seam.

State/shape facts were independently compared with LiteLDev/bedboo 1d8d2ae4
(Bedrock 1.26.60/p2225, collision data from CloudburstMC/Data, Apache-2.0).
The older live observation about stale upper fields is not native proof for
1.26.65.1. This arithmetic is an independent test fixture, not a product resolver.
"""
from dataclasses import replace
from functools import cache
from itertools import product
import unittest

from endpilot._navigation_motion import NoDryMotion
from endpilot._navigation_waypoints import (
    LevelWaypoint, LocalShapeHalf, compile_level_waypoints, waypoint_owners,
)
from endpilot.block_data import _lookup_state_ids


def _stock(name, **states):
    return _lookup_state_ids("minecraft:"+name, states)[1]


def spruce(facing, opened, hinge, upper, *, kind="spruce_door"):
    return _stock(kind, **{"minecraft:cardinal_direction": facing, "open_bit": int(opened),
                           "door_hinge_bit": int(hinge), "upper_block_bit": int(upper)})


@cache
def spruce_states():
    states={spruce(f,o,h,u):(f,o,h,u)
            for f,o,h,u in product(("south","west","north","east"),(False,True),(False,True),(False,True))}
    assert len(states)==32
    return states


def reference_spruce_pairs(rows):
    """Only exact dry local halves; lower facing/open and upper hinge."""
    states=spruce_states()
    found=[]
    for pos,(runtime,second) in sorted(rows.items()):
        lower=states.get(runtime)
        if lower is None or lower[3] or second is not None:
            continue
        x,y,z=pos
        top=(x,y+1,z)
        upper_runtime,upper_secondary=rows.get(top,(None,None))
        upper=states.get(upper_runtime)
        if upper is None or not upper[3] or upper_secondary is not None:
            continue
        facing,opened,_,_=lower
        hinge=upper[2]
        axis,positive = ({"south":(2,False),"west":(0,True),"north":(2,True),"east":(0,False)}
                         if opened else {"south":(0,False),"west":(2,False),"north":(0,True),"east":(2,True)})[facing]
        positive ^= opened and hinge
        box=[0.,0.,0.,1.,1.,1.]
        box[axis if positive else axis+3]=.8125 if positive else .1875
        shape=(tuple(box),)
        found.append((LocalShapeHalf(pos,runtime,shape),LocalShapeHalf(top,upper_runtime,shape)))
    return tuple(found)


class LocalShapeContracts(unittest.TestCase):
    ready=(.5,65.62001037597656,.5)
    legs=(
        LevelWaypoint((.5,1.),((0,64,0),(0,64,1))),
        LevelWaypoint((3.5,1.),((0,64,0),(3,64,1)),(.38,.8,3.62,1.25)),
    )
    left=(2,64,0)
    right=(2,64,1)

    def rows(self, legs=None):
        owners=waypoint_owners(self.legs if legs is None else legs)
        return {p:(_stock("grass_block" if p[1]==63 else "air"),None) for p in owners}

    def doors(self, *, opened=True, left_hinge=False, right_hinge=True, stale=False):
        out=self.rows()
        for (x,y,z),hinge in ((self.left,left_hinge),(self.right,right_hinge)):
            out[x,y,z]=(spruce("south",opened,not hinge,False),None)
            out[x,y+1,z]=(spruce("east" if stale else "south",not opened if stale else opened,hinge,True),None)
        return out

    def compile(self, rows, *, legs=None, resolver=reference_spruce_pairs, registered=None):
        legs=self.legs if legs is None else legs
        return compile_level_waypoints(legs,rows,
             waypoint_owners(legs) if registered is None else registered,self.ready,(0.,0.),local_pairs=resolver)

    def test_outward_double_leaf_crosses_seam_after_turn_without_box_relaxation(self):
        air=self.compile(self.rows(),resolver=None)
        for stale in (False,True):
            rows=self.doors(stale=stale)
            self.assertEqual(len(rows),96)
            with self.assertRaisesRegex(NoDryMotion,"geometry"):
                self.compile(rows,resolver=None)
            self.assertEqual(self.compile(rows),air)
            self.assertEqual(len(air),30)
            self.assertEqual({frame.look[1] for frame in air},{0.,-90.})

    def test_wall_inward_leaf_and_single_cell_lane_refuse(self):
        for rows in (self.doors(opened=False),self.doors(left_hinge=True),self.doors(right_hinge=False)):
            with self.subTest(rows=rows),self.assertRaisesRegex(NoDryMotion,"local_shape_collision"):
                self.compile(rows)
        # Existing .38 inset cannot fit between a full-body sidewall and
        # the .1875 door leaf within a one-cell-wide stock corridor.
        legs=(LevelWaypoint((3.5,.5),((0,64,0),(3,64,0))),)
        one=self.rows(legs)
        one[self.left]=self.doors()[self.left]
        one[(2,65,0)]=self.doors()[(2,65,0)]
        with self.assertRaisesRegex(NoDryMotion,"local_shape_collision"):
            self.compile(one,legs=legs)

    def test_missing_unpaired_or_changed_half_wet_unknown_and_unregistered_refuse(self):
        clean=self.doors()
        top=(2,65,0)
        air=_stock("air")
        water=_stock("water",liquid_depth=0)
        wrong={
            "missing":{p:r for p,r in clean.items() if p!=top},
            "half_air":clean|{top:(air,None)},
            "half_species":clean|{top:(spruce("south",True,False,True,kind="birch_door"),None)},
            "half_duplicate":clean|{top:(spruce("south",True,False,False),None)},
            "wet_upper":clean|{top:(clean[top][0],water)},
            "secondary_air":clean|{top:(clean[top][0],air)},
            "unknown":clean|{top:(0,None)},
            "missing_floor":clean|{(2,63,0):(air,None)},
        }
        for name,rows in wrong.items():
            with self.subTest(name=name),self.assertRaises(NoDryMotion):
                self.compile(rows)
        with self.assertRaisesRegex(NoDryMotion,"owner_scope"):
            self.compile(clean,registered=waypoint_owners(self.legs)-{top})

    def test_resolver_cannot_change_runtime_reach_outside_owner_or_replace_support(self):
        rows=self.doors()
        first,*rest=reference_spruce_pairs(rows)
        a,b=first
        faults=(
            (replace(a,runtime=1),b),
            (replace(a,owner=(4,64,0)),replace(b,owner=(4,65,0))),
            (replace(a,owner=(2,63,0),runtime=_stock("grass_block")),replace(b,owner=(2,64,0),runtime=a.runtime)),
            (replace(a,boxes=((-.01,0.,0.,1.,1.,1.),)),b),
            (replace(a,boxes=()),b),
        )
        for bad in faults:
            with self.subTest(bad=bad),self.assertRaises(NoDryMotion):
                self.compile(rows,resolver=lambda _: (bad,*rest))
        with self.assertRaisesRegex(NoDryMotion,"unproved"):
            self.compile(rows,resolver=lambda _: (first,first,*rest))
