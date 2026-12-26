"""Actual 240 observed dry cells, modeled owner state and packet timing.
The observed origin and two support hashes were taken from the 2259 leaf
control; unknown outside this capture remains unknown.
"""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
from endpilot.navigation import FootGoal
from test_navigation_unreported_leaf_drop_2259 import UnreportedLeafDrop2259,SOURCE,TARGETS,RULES,LEAF

# 5 x 8 x 6 capture; each row lists x=40..44, successive rows z=78..83.
LAYERS=(
 ('LLLLL','LLLL.','.LL..','.....','.....','.....'),
 ('LLLLL','LLLLL','.LLL.','..L..','.....','.....'),
 ('LLLLL','LLLL.','.LL..','.....','.....','.....'),
 ('LLL..','LLL..','.....','.....','.....','.....'),
 ('.LL..','.....','.....','.....','.....','.....'),
 ('.....',)*6,('.....',)*6,('.....',)*6)
GOAL=FootGoal(TARGETS[0])

class ReadonlyLeafIdle(IsolatedAsyncioTestCase):
    def fixture(self):
        owner,blocks=UnreportedLeafDrop2259().fixture(TARGETS[0])
        air,=_hashes_for_name('minecraft:air',protocol=2259)
        blocks._updates.clear()
        for iy,rows in enumerate(LAYERS):
            for iz,row in enumerate(rows):
                for ix,c in enumerate(row):
                    pos=(40+ix,85+iy,78+iz)
                    blocks._updates[(*pos,0)]=LEAF if c=='L' else air
                    blocks._updates[(*pos,1)]=air
        # Actual live trace: respawn leaves stop latch; clear swim metadata
        # arrives asynchronously after initial planning pose snapshot.
        owner._stop_requested=True
        owner._swimming=None
        owner._actor_flag_words={0:0,92:0}
        return owner,blocks

    def swim_packet(self,owner,swimming=False):
        p=owner.packets.protocol;b=p.binding
        owner._on_packet(p.encode(b.SetActorDataPacket(id=owner.player_id,
            packed_items=b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=0,payload=b.DataItemInt64Payload(value=(1<<int(b.ActorFlags.SWIMMING)) if swimming else 0)),
                b.DataItemEntry(id=92,payload=b.DataItemInt64Payload(value=0))]),tick=owner._tick)))

    async def test_old_stop_and_non_swimming_report_leave_readonly_dry_plan_valid(self):
        owner,blocks=self.fixture()
        self.assertIsNone(owner._settled_ordinary_drop_start(blocks,SOURCE)) # action guard unchanged
        expected=owner.plan_navigation(blocks,GOAL,RULES)
        self.assertEqual((expected.status,expected.nodes),('found',(SOURCE,TARGETS[0])))
        with patch('endpilot.movement._NAVIGATION_SEARCH_SLICE_NS',1),patch.object(owner,'_send_typed_input') as send:
            action=asyncio.create_task(owner.plan_navigation_async(blocks,GOAL,RULES,timeout=2))
            await asyncio.sleep(0);self.assertFalse(action.done())
            self.swim_packet(owner)
            self.assertIs(owner._swimming,False)
            result=await action
            send.assert_not_called()
        self.assertEqual(result,expected)
        self.assertTrue(owner._stop_requested) # read-only did not clear execution latch
        self.assertIsNone(owner.state.on_ground)

    async def test_owned_stop_is_not_treated_as_idle(self):
        owner,blocks=self.fixture()
        async with owner._action_lock:
            self.assertIsNone(owner._settled_ordinary_drop_start(blocks,SOURCE,readonly=True))
        owner._active_done=asyncio.Event()
        self.assertIsNone(owner._settled_ordinary_drop_start(blocks,SOURCE,readonly=True))

    async def test_real_changes_discard_readonly_search(self):
        for fault in ('water_rules','swim','move','force','ground','ride','terrain','owner','cancel'):
            with self.subTest(fault=fault):
                owner,blocks=self.fixture();p=owner.packets.protocol;b=p.binding
                rules=replace(RULES,allow_swimming=True) if fault=='water_rules' else RULES
                if fault=='cancel':owner._stop_requested=False;owner._active_done=asyncio.Event()
                with patch('endpilot.movement._NAVIGATION_SEARCH_SLICE_NS',1),patch.object(owner,'_send_typed_input') as send:
                    task=asyncio.create_task(owner.plan_navigation_async(blocks,GOAL,rules,timeout=2))
                    await asyncio.sleep(0);self.assertFalse(task.done())
                    if fault in ('water_rules','swim'):self.swim_packet(owner,swimming=fault=='swim')
                    elif fault in ('move','ground'):
                        x,y,z=owner._input_position
                        owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=owner._tick-1,
                            pos=b.Vec3(x=x+(0.05 if fault=='move' else 0),y=y,z=z),pos_delta=b.Vec3(),on_ground=True)))
                    elif fault=='force':owner._on_packet(p.encode(b.SetActorMotionPacket(runtime_id=owner.player_id,motion=b.Vec3(x=.1))))
                    elif fault=='ride':owner._observed_feet_ride_epoch=None
                    elif fault=='terrain':blocks._on_packet(p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=42,y=87,z=80),runtime_id=_hashes_for_name('minecraft:air',protocol=2259)[0])))
                    elif fault=='owner':owner._active_done=asyncio.Event()
                    elif fault=='cancel':owner._stop_requested=True
                    result=await task
                    send.assert_not_called()
                self.assertEqual((result.status,result.nodes),('unknown',()))
