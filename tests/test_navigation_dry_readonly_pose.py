"""Dry read-only planning retains valid evidence on first non-swim report."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot.block_data import _hashes_for_name
import test_navigation_async_plan as baseline
from endpilot.movement import PositionObservation
from endpilot.navigation import FootGoal
GOAL=FootGoal((16,66,159))
RULES=baseline.RULES

class DryReadonlyPose(IsolatedAsyncioTestCase):
    def fixture(self):
        owner,blocks=baseline.AsyncPlan().fixture()
        # Actual observed 2259 sequence: flags already clear, swim bit initial
        # None and later a normal SetActorData admits False.
        owner._actor_flag_words={0:0,92:0}
        owner._swimming=None
        owner._idle_fall_contact=None
        owner._observed_ground=None
        owner._server_grounding=None
        owner.position=owner._input_position
        owner._position_observation=PositionObservation(owner.position,'Respawn',owner._position_sequence)
        return owner,blocks

    def metadata(self,owner,swimming=False):
        p=owner.packets.protocol;b=p.binding
        owner._on_packet(p.encode(b.SetActorDataPacket(id=owner.player_id,
            packed_items=b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=0,payload=b.DataItemInt64Payload(value=(1<<int(b.ActorFlags.SWIMMING)) if swimming else 0)),
                b.DataItemEntry(id=92,payload=b.DataItemInt64Payload(value=0))]),tick=owner._tick)))

    async def test_public_dry_search_keeps_first_non_swimming_report(self):
        owner,blocks=self.fixture()
        expected=owner.plan_navigation(blocks,GOAL,RULES)
        self.assertEqual(expected.status,'found')
        with patch('endpilot.movement._NAVIGATION_SEARCH_SLICE_NS',1),patch.object(owner,'_send_typed_input') as send:
            task=asyncio.create_task(owner.plan_navigation_async(blocks,GOAL,RULES))
            await asyncio.sleep(0);self.assertFalse(task.done())
            self.metadata(owner)
            self.assertIs(owner._swimming,False)
            result=await task
            send.assert_not_called()
        self.assertEqual(result,expected)

    async def test_water_and_true_swimming_and_real_changes_still_invalidate(self):
        for fault in ('water_rules','swim','force','pose','terrain','cancel'):
            with self.subTest(fault=fault):
                owner,blocks=self.fixture();p=owner.packets.protocol;b=p.binding
                rules=replace(RULES,allow_swimming=True) if fault=='water_rules' else RULES
                with patch('endpilot.movement._NAVIGATION_SEARCH_SLICE_NS',1),patch.object(owner,'_send_typed_input') as send:
                    task=asyncio.create_task(owner.plan_navigation_async(blocks,GOAL,rules))
                    await asyncio.sleep(0);self.assertFalse(task.done())
                    if fault in ('water_rules','swim'):self.metadata(owner,swimming=fault=='swim')
                    elif fault=='force':owner._on_packet(p.encode(b.SetActorMotionPacket(runtime_id=owner.player_id,motion=b.Vec3(x=.1))))
                    elif fault=='pose':owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=owner._tick-1,pos=b.Vec3(x=18.4,y=67.62,z=159.5),pos_delta=b.Vec3(),on_ground=True)))
                    elif fault=='terrain':blocks._on_packet(p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=18,y=65,z=159),runtime_id=_hashes_for_name('minecraft:air',protocol=2259)[0])))
                    elif fault=='cancel':
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):await task
                        send.assert_not_called()
                        continue
                    result=await task
                    self.assertEqual((result.status,result.nodes),('unknown',()))
                    send.assert_not_called()
