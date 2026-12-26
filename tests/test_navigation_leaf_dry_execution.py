"""Real observed leaf topology and first two typed positions; modeled packet timing.
A valid non-swim report must not invalidate the local dry proof. Actual
motion/terrain/pose denials still require the original bounded release path.
"""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
import test_navigation_readonly_leaf_idle as leaf
GOAL,RULES,TARGETS=leaf.GOAL,leaf.RULES,leaf.TARGETS
from endpilot.block_data import _hashes_for_name

FIRST=([0.0,0.6499999761581421],[42.572513580322266,89.62000274658203,80.64236450195312],[-0.005476382095366716,-1.0375976671639364e-05,0.06476890295743942],['UP'])
HOLD=([0.0,0.0],FIRST[1],[0.0,0.0,0.0],[])
class DryLeafExecution(IsolatedAsyncioTestCase):
    async def trial(self,fault):
        case=leaf.ReadonlyLeafIdle();owner,blocks=case.fixture();sent=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            p=owner.packets.protocol;b=p.binding
            q=p.decode(p.encode(packet))
            sent.append(([q.move.x,q.move.y],[q.pos.x,q.pos.y,q.pos.z],[q.pos_delta.x,q.pos_delta.y,q.pos_delta.z],[a.name for a in q.input_data]))
            if len(sent)==1:
                if fault in ('clear_swim','swim'):case.swim_packet(owner,swimming=fault=='swim')
                elif fault=='force':owner._on_packet(p.encode(b.SetActorMotionPacket(runtime_id=owner.player_id,motion=b.Vec3(x=.1))))
                elif fault=='terrain':blocks._on_packet(p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=42,y=87,z=80),runtime_id=_hashes_for_name('minecraft:air',protocol=2259)[0])))
                elif fault=='ride':owner._observed_feet_ride_epoch=None
                elif fault=='cancel':owner._stop_requested=True
                elif fault in ('pose','ground'):
                    x,y,z=owner._input_position
                    owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=owner._tick-1,pos=b.Vec3(x=x+.1 if fault=='pose' else x,y=y,z=z),pos_delta=b.Vec3(),on_ground=False)))
        with patch.object(owner,'_send_typed_input',side_effect=send):
            result=await owner.navigate(blocks,GOAL,RULES,ticks=80,timeout=10)
        return owner,result,sent

    async def test_actual_same_non_swim_report_preserves_dry_modeled_release(self):
        base,r0,frames0=await self.trial(None)
        owner,r,frames=await self.trial('clear_swim')
        self.assertEqual(frames,frames0)
        self.assertEqual(frames[0],FIRST)
        self.assertEqual((r.status,r.stand_position,r.frames),('reached',TARGETS[0],6))
        self.assertEqual(len(frames),16)
        self.assertEqual((owner.state.on_ground,owner.state.moving,owner.state.feet_position[1]),(None,False,87.))
        self.assertIsNone(owner._unconfirmed_ground_release_tick)
        self.assertIs(owner._swimming,False)

    async def test_motion_and_terrain_still_have_actual_failure_signature(self):
        for fault in ('force','terrain'):
            with self.subTest(fault=fault):
                owner,r,frames=await self.trial(fault)
                self.assertEqual((r.status,r.reason,r.frames),('unknown','input_release_unconfirmed',1))
                self.assertEqual(frames,[FIRST,HOLD])
                self.assertTrue(owner.state.moving)
                self.assertIsNotNone(owner._unconfirmed_ground_release_tick)

    async def test_real_state_change_or_cancel_never_reaches(self):
        for fault in ('swim','ride','cancel','pose','ground'):
            with self.subTest(fault=fault):
                owner,r,frames=await self.trial(fault)
                self.assertNotEqual(r.status,'reached',r)
                self.assertEqual(frames[0],FIRST)
                self.assertFalse(any(q[0]!=[0.,0.] for q in frames[1:]),(fault,frames))
