"""Same ordinary dry-contact route; only verified ground-cover types differ.

The actual 2259 final stretch x43--47 z158 y66 alternates air and leaf_litter
over grass, observed by the independent short-control server. The seven-cell
comparison below models that topology with an explicit dry auxiliary layer.
"""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name,_lookup_state_ids,_ORDINARY_STATE_FREE_DRY_VEGETATION
from endpilot.movement import _dry_cruise_stance
from endpilot.navigation import NavigationRules, NearXZGoal
import test_navigation_window_transition as window


class CruiseVegetation2259(IsolatedAsyncioTestCase):
    def fixture(self, plant="air"):
        owner,blocks=window.WindowTransition().fixture(stale_fall=True)
        blocks._updates.clear()
        air,=_hashes_for_name("minecraft:air",protocol=2259)
        grass=_hashes_for_name("minecraft:grass_block",protocol=2259)[0]
        if plant=="leaf_litter":
            # An exact server observer state from (46,66,158).
            cover=_lookup_state_ids("minecraft:leaf_litter",{"minecraft:cardinal_direction":"south","growth":0},
                                    protocol=2259)[1]
        else:
            cover=_hashes_for_name("minecraft:"+plant,protocol=2259)[0]
        for x in range(31,46):
            for z in range(156,163):
                for y in range(63,72):
                    blocks._updates[x,y,z,0]=grass if y<66 else cover if y==66 and x%2 else air
                    blocks._updates[x,y,z,1]=air
        owner._input_position=(34.5,67.62,159.5)
        owner._remember_idle_contact(blocks,owner._input_position,owner._ordinary_prediction_pose(),
                                     full_footprint=True)
        return owner,blocks,air,grass

    async def trial(self,plant):
        owner,blocks,_,_=self.fixture(plant)
        packets=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)
        with patch.object(owner,"_send_typed_input",side_effect=send):
            r=await owner.navigate(blocks,NearXZGoal((42,159),1),
                NavigationRules(search_radius=8,max_digs=0,max_placements=0,allow_sprinting=False,
                                allow_parkour=False,allow_swimming=False),ticks=150,timeout=15)
        self.assertEqual(r.status,"reached",r)
        self.assertEqual(r.stand_position,(41,66,159))
        self.assertAlmostEqual(owner.state.feet_position[0],41.5,delta=.12)
        self.assertFalse(owner.state.on_ground)
        self.assertTrue(owner.state.predicted_support_contact)
        return len(packets),r.frames

    async def test_continuous_cruise_across_verified_leaf_litter_matches_air(self):
        ordinary=await self.trial("air")
        self.assertEqual(ordinary,(40,32))
        for plant in ("leaf_litter","short_grass","fern"):
            with self.subTest(plant=plant):
                self.assertEqual(await self.trial(plant),ordinary)

    def test_shared_verified_vegetation_and_conservative_exclusions(self):
        _,blocks,air,grass=self.fixture()
        pos=(35,66,159)
        for name in sorted(_ORDINARY_STATE_FREE_DRY_VEGETATION):
            with self.subTest(name=name):
                blocks._updates[*pos,0]=_hashes_for_name(name,protocol=2259)[0]
                self.assertTrue(_dry_cruise_stance(blocks,pos))
        for name in ("minecraft:fire","minecraft:web","minecraft:water","minecraft:grass_block"):
            with self.subTest(name=name):
                hashes=_hashes_for_name(name,protocol=2259)
                self.assertTrue(hashes,name)
                blocks._updates[*pos,0]=hashes[0]
                self.assertFalse(_dry_cruise_stance(blocks,pos))
        blocks._updates[*pos,0]=0x1234abcd
        self.assertFalse(_dry_cruise_stance(blocks,pos))
        blocks._updates[*pos,0]=_hashes_for_name("minecraft:leaf_litter",protocol=2259)[0]
        water=_hashes_for_name("minecraft:water",protocol=2259)[0]
        for bad_pos,layer,bad in ((pos,1,water),((35,65,159),1,water),
                                 ((35,67,159),0,grass),(pos,1,None)):
            with self.subTest(position=bad_pos,layer=layer,value=bad):
                key=(*bad_pos,layer);prior=blocks._updates[key]
                if bad is None:del blocks._updates[key]
                else:blocks._updates[key]=bad
                self.assertFalse(_dry_cruise_stance(blocks,pos))
                blocks._updates[key]=prior
        blocks._verified_vanilla_palette_protocol=None
        self.assertFalse(_dry_cruise_stance(blocks,pos))
