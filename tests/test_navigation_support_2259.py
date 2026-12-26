"""Verified 2259 ordinary support edits; synthetic route/observations."""
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import NavigationRules, FootGoal, _GoalState, _StandingGraph, _NO_EDITS
import test_navigation_contact_ascent as contact
from endpilot.movement import _NavigationEditResources

START=(0,64,0)
GOAL=(1,64,0)
FLOOR=(1,63,0)
class Support2259(TestCase):
    def fixture(self, fault=None):
        owner,b=contact.ContactAscent().fixture()
        b._updates.clear()
        air,=_hashes_for_name("minecraft:air",protocol=2259)
        stone,=_hashes_for_name("minecraft:stone",protocol=2259)
        water=_hashes_for_name("minecraft:water",protocol=2259)[0]
        for x in range(-4,6):
            for y in range(61,69):
                for z in range(-4,5):
                    # Nearby perpendicular side provides a visible click face
                    # for one bridge support, with no standing head obstruction.
                    solid=(x,z)==(0,0) and y==63 or (x,z)==(1,1) and y==63
                    b._updates[x,y,z,0]=stone if solid else air
                    b._updates[x,y,z,1]=air
        if fault=="wet": b._updates[*FLOOR,1]=water
        if fault=="missing": del b._updates[*FLOOR,1]
        if fault=="unverified": b._verified_vanilla_palette_protocol=None
        return owner,b

    def trial(self,fault=None,material="minecraft:cobblestone",count=1,limit=1,boxes=()):
        _,b=self.fixture(fault)
        rules=NavigationRules(search_radius=2,vertical_radius=0,max_digs=0,max_placements=limit,
            allow_swimming=False,allow_parkour=False,support_block=material)
        graph=_StandingGraph(b,START,rules,allow_vertical=False)
        return graph.plan(START,_GoalState(FootGoal(GOAL)),limit=128,
            start_eye=(.5,65.62,.5),window_origins=frozenset({START}),
            place_count=count,placement_materials=((material,count),),placement_boxes=boxes)

    def test_one_verified_bridge_support(self):
        plan=self.trial()
        self.assertEqual((plan.status,plan.nodes),("found",(START,GOAL)),plan)
        edit,=plan.edits
        self.assertEqual((edit.kind,edit.stance,edit.position,edit.block_name),
                         ("place",START,FLOOR,"minecraft:cobblestone"))

    def test_tower_stays_outside_2259_scope(self):
        _,b=self.fixture()
        graph=_StandingGraph(b,START,NavigationRules(max_digs=0,max_placements=1),
                             allow_vertical=True,allow_gap=True)
        with patch("endpilot.navigation._tower_column") as prove:
            self.assertIsNone(graph._tower_step(graph,START,_NO_EDITS,(),1,(),(.5,65.62,.5)))
            prove.assert_not_called()

    def test_unproved_or_unavailable_support(self):
        for options in (dict(fault="wet"),dict(fault="missing"),dict(fault="unverified"),
                        dict(count=0),dict(limit=0),dict(material="minecraft:sand"),
                        dict(boxes=((FLOOR,tuple(x+1 for x in FLOOR)),))):
            with self.subTest(options=options):
                self.assertNotEqual(self.trial(**options).status,"found")

class SupportSubmission2259(IsolatedAsyncioTestCase):
    async def trial(self, obstruct=False, receipt_missing=False):
        owner,b=Support2259().fixture()
        p=owner.packets.protocol
        k=p.binding
        owner._tick=52
        owner._on_packet(p.encode(k.CorrectPlayerMovePredictionPacket(
            tick=50,pos=k.Vec3(x=.5,y=65.62,z=.5),pos_delta=k.Vec3(x=0,y=-.0784,z=0),on_ground=True)))
        owner._input_position=(.5,65.62,.5)
        owner._velocity=(0.,0.,0.)
        resource=1
        admitted=[]
        def snapshot(*_):
            return _NavigationEditResources(snapshot=resource,placement_materials=(("minecraft:cobblestone",resource),))
        async def apply(edit,valid,validate,mark,refresh,advance,deadline,record_mining_release):
            nonlocal resource
            self.assertEqual(edit.position,FLOOR)
            self.assertTrue(valid())
            self.assertTrue(await refresh())
            if not mark(None):
                return "unreachable"
            admitted.append(edit)
            if receipt_missing:
                return "unknown"
            # Model the confirmed ordinary world and inventory receipt;
            # the native BDS fixture will verify the actual placement transaction.
            b._updates[*FLOOR,0]=_hashes_for_name("minecraft:cobblestone",protocol=2259)[0]
            b._navigation_revision+=1
            resource-=1
            return "confirmed"
        packets=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)
        def occupants(*_,unresolved_near=None,**kw):
            return iter(((FLOOR,tuple(x+1 for x in FLOOR)),)) if obstruct and unresolved_near==FLOOR else iter(())
        rules=NavigationRules(search_radius=2,vertical_radius=0,max_digs=0,max_placements=1,
            allow_swimming=False,allow_parkour=False,support_block="minecraft:cobblestone")
        with patch.object(owner,"_send_typed_input",side_effect=send),patch.object(owner,"_navigation_placement_boxes",side_effect=occupants):
            result=await owner.navigate(b,FootGoal(GOAL),rules,ticks=80,timeout=4,
                edit_resources=snapshot,apply_edit=apply)
        return result,admitted,resource,packets
    async def test_observed_new_support_precedes_movement(self):
        result,admitted,stock,packets=await self.trial()
        self.assertEqual((result.status,len(admitted),stock),("reached",1,0),result)
        self.assertTrue(packets)
    async def test_near_unresolved_occupant_blocks_submission(self):
        result,admitted,stock,packets=await self.trial(obstruct=True)
        self.assertNotEqual(result.status,"reached")
        self.assertEqual((admitted,stock),([],1))
        self.assertFalse(any(p.move.x or p.move.y for p in packets))
    async def test_missing_receipt_never_walks_on_projected_support(self):
        result,admitted,stock,packets=await self.trial(receipt_missing=True)
        self.assertEqual((result.status,len(admitted),stock),("unknown",1,1))
        self.assertFalse(any(p.move.x or p.move.y for p in packets))
