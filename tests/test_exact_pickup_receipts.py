"""Common fixed/current START handoff and exact typed pickup item attribution."""
import asyncio
from unittest.mock import patch

from endpilot import MiningTarget
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
import test_public_wire_receipts as core
import test_collection_authority as round4


# Reuse the peer methods without inheriting its test set.
from unittest import IsolatedAsyncioTestCase
class Round5CollectionReceipts(IsolatedAsyncioTestCase):
    bot,peer,connect,task,applied=(core.CoreContracts.bot,core.CoreContracts.peer,
        core.CoreContracts.connect,core.CoreContracts.task,core.CoreContracts.applied)
    play,stationary_collect_world=core.CoreContracts.play,core.CoreContracts.stationary_collect_world
    block,slot,drop,start_break=(core.CoreContracts.block,core.CoreContracts.slot,
        core.CoreContracts.drop,core.CoreContracts.start_break)
    make_current=round4.Round4Peer.make_current

    async def test_fixed_pickup_phase_rejects_invalid_and_obeys_action_deadline(self):
        bot,wire,p=await self.make_current()
        args=dict(stand_position=(-3,100,3),expected_item_id=21)
        target=MiningTarget(p,bot.mining_face(p).face)
        for invalid in (-1,float('inf'),float('nan'),True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    await bot.collect_target_at_stance(target,**args,pickup_wait_timeout=invalid)
        action=self.task(bot.collect_target_at_stance(target,**args,timeout=.6,pickup_wait_timeout=5))
        await self.start_break(wire,p)
        drop=self.drop(position=(-1.5,100.125,4.5))
        drop.item=self.b.SerializedNetworkItemStackDescriptor(id=21,stack_size=1)
        await self.applied(bot,wire,self.block(p,HASHED_AIR_RUNTIME_ID),drop)
        result=await asyncio.wait_for(action,1.5)
        self.assertEqual(result.status,'pickup_unconfirmed')
        self.assertTrue(result.timed_out)
        self.assertIsNotNone(result.pending_pickup)

    async def test_fixed_pickup_phase_preserves_break_and_late_actor(self):
        for early in (False, True):
            with self.subTest(early=early):
                bot,wire,p=await self.make_current()
                b=self.b
                action=self.task(bot.collect_target_at_stance(
                    MiningTarget(p,bot.mining_face(p).face),stand_position=(-3,100,3),
                    expected_item_id=21,timeout=2,pickup_wait_timeout=.12))
                await self.start_break(wire,p)
                await asyncio.sleep(.18)  # The pickup limit must not expire during mining.
                self.assertFalse(action.done())
                drop=self.drop(position=(-1.5,100.125,4.5))
                drop.item=b.SerializedNetworkItemStackDescriptor(id=21,stack_size=1)
                await self.applied(bot,wire,self.block(p,HASHED_AIR_RUNTIME_ID))
                await asyncio.sleep(.18)  # A late drop still gets the original action deadline.
                self.assertFalse(action.done())
                await self.applied(bot,wire,drop)
                if early:
                    await asyncio.sleep(.03)
                    await self.applied(bot,wire,b.TakeItemActorPacket(item_id=drop.runtime_id,actor_id=core.PLAYER))
                    await asyncio.sleep(.18)  # Own take ends passive waiting, even with inventory lag.
                    await self.applied(bot,wire,self.slot(21,1))
                result=await asyncio.wait_for(action,1)
                self.assertTrue(result.block_after.is_air)
                self.assertFalse(result.mining_release_unconfirmed)
                if early:
                    self.assertEqual(result.status,"collected")
                    self.assertTrue(result.pickup_confirmed)
                else:
                    self.assertEqual(result.status,"pickup_unconfirmed")
                    self.assertTrue(result.timed_out)
                    self.assertIsNotNone(result.pending_pickup)
                    await self.applied(bot,wire,b.TakeItemActorPacket(item_id=drop.runtime_id,actor_id=core.PLAYER),
                                       self.slot(21,1))
                    self.assertEqual(result.pending_pickup.own_take.item_runtime_id,drop.runtime_id)

    def collect(self,bot,target,kind):
        if kind=="fixed":
            return bot.collect_target_at_stance(MiningTarget(target,bot.mining_face(target).face),
                stand_position=(-3,100,3),expected_item_id=21,timeout=2)
        return bot.collect_block(target,prefer_current=True,ticks=40,timeout=2)

    async def test_fixed_and_current_prepared_start_recheck_current_typed_pose(self):
        for kind in ("fixed","ordinary"):
            with self.subTest(kind=kind):
                bot,wire,target=await self.make_current()
                movement=bot._live.movement
                original=movement._send_typed_input
                attempted=[]
                async def send(packet,before_send=None):
                    if ("START_DESTROY_BLOCK",target) in core.block_changes(packet):
                        attempted.append(packet)
                        self.assertIsNotNone(before_send)
                        await self.applied(bot,wire,self.b.MovePlayerPacket(player_id=core.PLAYER,
                            pos=self.b.Vec3(x=-3.5,y=101.62,z=3.5),rot=self.b.Vec2(),on_ground=True,reset_position=0))
                    return await original(packet,before_send=before_send)
                with patch.object(movement,"_send_typed_input",side_effect=send):
                    result=await self.collect(bot,target,kind)
                self.assertEqual(len(attempted),1)
                self.assertFalse(any(("START_DESTROY_BLOCK",target) in core.block_changes(q) for q in wire.sent))
                self.assertFalse(result.pickup_confirmed)
                self.assertEqual(result.confirmed_item_count(21),0)
                self.assertFalse(result.mining_release_unconfirmed)
                self.assertIsNone(bot.mining_target)

    async def test_own_exact_item_receipt_not_equal_quantity_of_other_inventory(self):
        for kind in ("fixed","ordinary"):
            for collector in (core.PLAYER,12):
                with self.subTest(kind=kind,collector=collector):
                    bot,wire,target=await self.make_current()
                    b=self.b
                    await self.applied(bot,wire,self.slot(index=3))
                    pending=self.task(self.collect(bot,target,kind))
                    await self.start_break(wire,target)
                    drop=self.drop(position=(-1.5,100.125,4.5))
                    drop.item=b.SerializedNetworkItemStackDescriptor(id=21,stack_size=1)
                    # Same quantity of a second item enters inventory without
                    # an attributed actor Take. Its count is not this receipt.
                    await self.applied(bot,wire,self.block(target,HASHED_AIR_RUNTIME_ID),drop,
                        b.TakeItemActorPacket(item_id=drop.runtime_id,actor_id=collector),
                        self.slot(21,1),self.slot(core.DIRT,1,index=3))
                    result=await asyncio.wait_for(pending,2)
                    self.assertEqual(bot.inventory_count(21),1)
                    self.assertEqual(bot.inventory_count(core.DIRT),1)
                    self.assertEqual(result.confirmed_item_count(21),int(collector==core.PLAYER),repr(result))
                    self.assertEqual(result.confirmed_item_count(21,item_name="minecraft:oak_log"),int(collector==core.PLAYER))
                    self.assertEqual(result.confirmed_item_count(core.DIRT),0)
                    self.assertEqual(result.confirmed_item_count(21,item_name="minecraft:dirt"),0)
                    self.assertFalse(result.mining_release_unconfirmed)
                    self.assertIsNone(bot.mining_target)
                    if collector==core.PLAYER:
                        if result.pickup_drop is not None:
                            self.assertEqual((result.pickup_drop.runtime_id,result.pickup_drop.entity_id),
                                             (drop.runtime_id,drop.id))
                        self.assertTrue(result.pickup_confirmed)
                    else:
                        self.assertFalse(result.pickup_confirmed)

    async def test_pending_pickup_observer_is_bound_to_original_actor_instance(self):
        for mode in ("moving_original","same_ids_replaced","foreign"):
            with self.subTest(mode=mode):
                bot,wire,p=await self.make_current()
                b=self.b
                pending=self.task(bot.collect_target_at_stance(
                    MiningTarget(p,bot.mining_face(p).face),stand_position=(-3,100,3),expected_item_id=21,timeout=.65))
                await self.start_break(wire,p)
                drop=self.drop(position=(-1.5,100.125,4.5))
                drop.item=b.SerializedNetworkItemStackDescriptor(id=21,stack_size=1)
                await self.applied(bot,wire,self.block(p,HASHED_AIR_RUNTIME_ID),drop)
                receipt=await asyncio.wait_for(pending,1.5)
                self.assertTrue(receipt.block_after.is_air)
                self.assertFalse(receipt.pickup_confirmed)
                self.assertIsNotNone(receipt.pending_pickup)
                original=receipt.pending_pickup
                events=[]
                unsubscribe=bot.subscribe_item_pickups(events.append)
                try:
                    if mode=="same_ids_replaced":
                        await self.applied(bot,wire,b.RemoveActorPacket(entity_id=drop.id),drop)
                    elif mode=="moving_original":
                        await self.applied(bot,wire,b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                            runtime_id=drop.runtime_id,new_position_x=-1.4,new_position_y=100.125,
                            new_position_z=4.5,is_on_ground=True)))
                    collector=9 if mode=="foreign" else core.PLAYER
                    await self.applied(bot,wire,b.TakeItemActorPacket(item_id=drop.runtime_id,actor_id=collector),
                                       self.slot(21,1))
                    if mode=="same_ids_replaced":
                        self.assertEqual(len(events),1)
                        self.assertIsNotNone(events[0].item)
                        self.assertFalse(original.item.same_actor(events[0].item))
                        self.assertIsNone(original.take)
                        self.assertIsNone(original.live_item)
                    else:
                        self.assertEqual(len(events),1)
                        event=events[0]
                        self.assertEqual((event.item_runtime_id,event.item_entity_id,event.collector_runtime_id),
                                         (drop.runtime_id,drop.id,collector))
                        self.assertIs(original.take,event)
                        self.assertIsNone(original.live_item)
                        if mode=="moving_original":
                            self.assertNotEqual(event.item.position,original.item.position)
                            self.assertIs(original.own_take,event)
                        else:
                            self.assertIsNone(original.own_take)
                        # Native observer reports a foreign Take honestly;
                        # it is not itself a fabricated own receipt.
                    await self.applied(bot,wire,b.TakeItemActorPacket(item_id=drop.runtime_id,actor_id=collector))
                    self.assertEqual(len(events),2)
                    self.assertIsNone(events[1].item)
                    self.assertIs(original.take,None if mode=="same_ids_replaced" else events[0])
                finally:unsubscribe()


    async def test_native_collection_lifecycle_cutoff_does_not_create_a_follow_capability(self):
        bot,wire,target=await self.make_current()
        b=self.b
        action=self.task(bot.collect_block(target,prefer_current=True,ticks=0,timeout=2))
        await self.start_break(wire,target)
        drop=self.drop(position=(-1.5,100.125,4.5))
        drop.item=b.SerializedNetworkItemStackDescriptor(id=21,stack_size=1)
        await self.applied(bot,wire,self.block(target,HASHED_AIR_RUNTIME_ID),drop)
        await self.applied(bot,wire,b.RespawnPacket(runtime_id=core.PLAYER,
            pos=b.Vec3(x=-2.5,y=101.62,z=3.5),state=b.PlayerRespawnState.READY_TO_SPAWN))
        result=await asyncio.wait_for(action,2)
        self.assertTrue(result.block_after.is_air)
        self.assertFalse(result.pickup_confirmed)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.status,"pickup_unconfirmed")
        self.assertIsNone(result.pending_pickup)
