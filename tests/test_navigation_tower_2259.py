"""Synthetic 2259 grounded jump + ordinary placement receipt contract."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import FootGoal, NavigationRules, _tower_top_probe
from endpilot.movement import _NavigationEditResources
import test_navigation_support_2259 as support

START=(0,64,0)
TARGET=(0,65,0)

class Tower2259(IsolatedAsyncioTestCase):
    async def trial(self, fault=None):
        owner,blocks=support.Support2259().fixture(fault="unverified" if fault=="unverified" else None)
        p=owner.packets.protocol
        binding=p.binding
        owner._tick=52
        owner._on_packet(p.encode(binding.CorrectPlayerMovePredictionPacket(
            tick=50,pos=binding.Vec3(x=.5,y=65.62,z=.5),pos_delta=binding.Vec3(x=0,y=-.0784,z=0),on_ground=True)))
        owner._input_position=(.5,65.62,.5)
        owner._velocity=(0.,0.,0.)
        if fault=="ground_unknown":
            owner._server_grounding=owner._observed_ground=None
        if fault=="ground_false":
            owner._server_grounding=None
            owner._observed_ground=False
        if fault=="active_fall":
            owner._fall_velocity=-.2
        if fault=="wet":
            blocks._updates[*START,1]=_hashes_for_name("minecraft:water",protocol=2259)[0]
        if fault=="roof":
            blocks._updates[0,67,0,0]=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        stock=0 if fault=="no_inventory" else 1
        admissions=[];packets=[];phases=[]
        def resources(*_):
            return _NavigationEditResources(snapshot=stock,build_denied=fault=="permission",
                placement_materials=(("minecraft:cobblestone",stock),) if stock else ())
        async def apply(edit,valid,validate,mark,refresh,advance,deadline):
            nonlocal stock
            self.assertEqual((edit.stance,edit.position,edit._tower_landing),(START,START,TARGET))
            if not await refresh():
                return "unknown"
            for i in range(4):
                await advance(takeoff=(lambda:True) if i==0 else None)
                phases.append(owner.state.feet_position)
            self.assertGreater(phases[-1][1],TARGET[1]+.01)
            hit=_tower_top_probe(blocks,START)(owner.input_position)
            self.assertEqual((hit.status,hit.position,hit.face),("hit",(0,63,0),1))
            if fault=="new_occupant":
                # The mark must recheck the actual column; emulate a late
                # unresolved nearby observation after normal launch.
                blocked[0]=True
            if not mark(None):
                return "unknown"
            admissions.append(edit)
            if fault=="missing_receipt":
                return "unknown"
            # Only model the already known stock2259 placement receipt family;
            # real BDS airborne click is a distinct future verification.
            blocks._updates[*START,0]=_hashes_for_name("minecraft:cobblestone",protocol=2259)[0]
            blocks._navigation_revision+=1
            stock-=1
            while owner._jump_floor_y is not None:
                await advance()
                phases.append(owner.state.feet_position)
            await advance()
            await advance()
            return "confirmed"
        blocked=[False]
        def occupants(*_,unresolved_near=None,**kw):
            return iter(((START,tuple(v+1 for v in START)),)) if blocked[0] and unresolved_near==START else iter(())
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)
        rules=NavigationRules(search_radius=1,vertical_radius=1,max_digs=0,
            max_placements=0 if fault=="limit" else 1,
            allow_swimming=False,allow_sprinting=False,allow_parkour=False,support_block="minecraft:cobblestone")
        with patch.object(owner,"_send_typed_input",side_effect=send),patch.object(owner,"_navigation_placement_boxes",side_effect=occupants):
            result=await owner.navigate(blocks,FootGoal(TARGET),rules,ticks=13 if fault=="frame_budget" else 80,timeout=5,
                edit_resources=resources,apply_edit=apply)
        return result,owner,stock,admissions,packets,phases

    async def test_grounded_jump_waits_for_height_and_receipts(self):
        result,owner,stock,admissions,packets,phases=await self.trial()
        self.assertEqual((result.status,result.stand_position,stock,len(admissions)),("reached",TARGET,0,1))
        self.assertEqual(owner.state.feet_position,(.5,65.,.5))
        self.assertGreater(len(packets),7)
        self.assertTrue(all(x==.5 and z==.5 for x,y,z in phases))
        self.assertTrue(all(not packet.move.x and not packet.move.y for packet in packets))

    async def test_tower_needs_real_ground_and_clear_known_column(self):
        for fault in ("ground_unknown","ground_false","active_fall","unverified","wet","roof","no_inventory","permission","limit","frame_budget"):
            with self.subTest(fault=fault):
                result,owner,stock,admissions,packets,phases=await self.trial(fault)
                self.assertNotEqual(result.status,"reached",result)
                self.assertFalse(admissions)
                self.assertFalse(phases)

    async def test_missing_receipt_or_late_occupant_never_reports_new_level(self):
        for fault in ("missing_receipt","new_occupant"):
            with self.subTest(fault=fault):
                result,owner,stock,admissions,packets,phases=await self.trial(fault)
                self.assertNotEqual(result.status,"reached",result)
                self.assertEqual((stock,len(admissions)),(1,int(fault=="missing_receipt")))
                self.assertTrue(all(not packet.move.x and not packet.move.y for packet in packets))
