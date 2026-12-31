"""Controlled native entity observations and public pickup receipts, not BDS pickup simulation."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import UUID
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
import test_public_wire_receipts as core

class PickupLifecycle(IsolatedAsyncioTestCase):
    bot, peer, connect, task, applied = (core.CoreContracts.bot,core.CoreContracts.peer,
        core.CoreContracts.connect,core.CoreContracts.task,core.CoreContracts.applied)
    pickup_world=core.CoreContracts.pickup_world
    play, block, slot, drop = (core.CoreContracts.play,core.CoreContracts.block,
                              core.CoreContracts.slot,core.CoreContracts.drop)

    async def fixture(self):
        bot,wire=await self.pickup_world()
        spawn=self.drop(position=(8.5,100.125,3.5))
        await self.applied(bot,wire,spawn)
        return bot,wire,spawn

    async def test_delayed_take_cannot_remove_a_villager_reusing_the_runtime_id(self):
        bot, wire, spawn = await self.fixture()
        b = self.b
        await self.applied(bot, wire, b.RemoveActorPacket(entity_id=spawn.id),
                           b.AddActorPacket(entity_id=711, runtime_id=191, actor_type="minecraft:villager_v2",
                                            pos=b.Vec3(x=8.5, y=100., z=3.5)),
                           b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER))
        self.assertEqual(bot._live.entities.get(191).entity_id, 711)

    def move(self,x):
        return self.b.MoveActorDeltaPacket(move_data=self.b.MoveActorDeltaData(
            runtime_id=191,new_position_x=x,new_position_y=100.125,new_position_z=3.5,is_on_ground=True))

    def auth(self,wire):
        return [q for q in wire.sent if isinstance(q,self.b.PlayerAuthInputPacket)]

    async def test_movement_subscription_and_wait_share_the_applied_actor_but_not_a_replacement(self):
        bot, wire, spawn = await self.fixture()
        seen = []
        unsubscribe = bot.subscribe_entity_movement(seen.append)
        try:
            moving = self.task(bot.wait_for_entity_movement_matching(
                spawn.runtime_id, lambda actor: actor.position[0] > 8.6, entity_id=spawn.id, timeout=.8))
            await asyncio.sleep(0)
            await self.applied(bot, wire, self.move(8.75))
            applied = await asyncio.wait_for(moving, 1.)
            self.assertIs(applied, seen[-1].entity)

            old = self.task(bot.wait_for_entity_movement_matching(
                spawn.runtime_id, lambda actor: actor.position[0] > 9., entity_id=spawn.id, timeout=.8))
            await asyncio.sleep(0)
            await self.applied(bot, wire, self.b.RemoveActorPacket(entity_id=spawn.id), spawn, self.move(9.5))
            with self.assertRaises(LookupError):
                await asyncio.wait_for(old, 1.)
            self.assertEqual(seen[-1].entity.position[0], 9.5)
        finally:
            unsubscribe()

    async def test_equipment_wait_consumes_actual_packet_before_callback_can_drop_its_view(self):
        bot, wire, _ = await self.fixture()
        entities, b = bot._live.entities, self.b
        runtime = 88
        await self.applied(bot, wire, b.AddPlayerPacket(runtime_id=runtime, name="First",
                                                       uuid=UUID(int=801), pos=b.Vec3(x=9, y=100, z=4)))
        notified = []
        def drop_view(event):
            notified.append(event)
            entities.actors.live[runtime].player_equipment = None
        unsubscribe = bot.subscribe_player_equipment_changes(drop_view, runtime_id=runtime)
        try:
            pending = self.task(bot.wait_for_player_equipment_change(runtime, timeout=.8))
            await asyncio.sleep(0)
            await self.applied(bot, wire, b.MobEquipmentPacket(runtime_id=runtime,
                item=b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1),
                slot=2, selected_slot=2, container_id=b.ContainerID.INVENTORY))
            receipt = await asyncio.wait_for(pending, 1.)
            self.assertIs(receipt, notified[0])
            self.assertEqual((receipt.selected_slot, receipt.main_hand.item_id), (2, 21))
            self.assertIsNone(bot.observed_player_equipment(runtime))
        finally:
            unsubscribe()

    async def test_same_runtime_replacement_cannot_keep_old_equipment_or_its_wait(self):
        bot, wire, _ = await self.fixture()
        b = self.b
        runtime = 88
        await self.applied(bot, wire, b.AddPlayerPacket(runtime_id=runtime, name="First", uuid=UUID(int=801),
                                                       pos=b.Vec3(x=9, y=101, z=4)))
        initial = bot.observed_player_equipment(runtime)
        self.assertEqual(initial.name, "First")
        waiting = self.task(bot.wait_for_player_equipment_change(runtime, timeout=.8))
        await asyncio.sleep(0)
        await self.applied(bot, wire, b.AddPlayerPacket(runtime_id=runtime, name="Next", uuid=UUID(int=802),
                                                       pos=b.Vec3(x=11, y=98, z=5)))
        with self.assertRaises(LookupError):
            await waiting
        replacement = bot.observed_player_equipment(runtime)
        self.assertEqual(replacement.name, "Next")
        self.assertIsNot(replacement, initial)
        self.assertEqual([state.position for state in bot.observed_entities if state.runtime_id == runtime],
                         [(11., 98., 5.)])

    async def test_unknown_anchor_stays_quiet_through_unchanged_actual_updates(self):
        bot,wire,spawn=await self.fixture()
        baseline=len(self.auth(wire))
        pending=self.task(bot.collect_drop(191,ticks=30,timeout=.35))
        for _ in range(4):
            await asyncio.sleep(.04)
            await self.applied(bot,wire,self.move(8.5))
        with self.assertRaises(TimeoutError) as caught:
            await pending
        self.assertEqual(len(self.auth(wire)),baseline)
        self.assertIsNone(caught.exception.pickup_progress.take)
        for route in caught.exception.pickup_progress.pickup_routes:
            self.assertEqual((route.result.expanded,route.result.charged_ticks),(0,0))
        self.assertEqual(bot.inventory_count(core.DIRT),0)

    async def test_drop_approach_waits_for_landing_before_first_input(self):
        await self.approach_in_air(cancel=False)

    async def test_cancelled_airborne_pickup_cannot_move_after_landing(self):
        await self.approach_in_air(cancel=True)

    async def approach_in_air(self, *, cancel):
        bot, wire, spawn = await self.fixture()
        b = self.b

        def pose(grounded):
            return b.MovePlayerPacket(player_id=core.PLAYER, pos=b.Vec3(x=-2.5, y=101.62, z=3.5),
                                      rot=b.Vec2(x=0, y=0), on_ground=grounded, reset_position=0)

        await self.applied(bot, wire, pose(False), self.move(1.5))
        baseline = len(self.auth(wire))
        sampled = asyncio.Event()
        movement = bot._live.movement
        pickup_cell = movement._pickup_cell

        def observe(blocks):
            cell = pickup_cell(blocks)
            if cell is None:
                sampled.set()
            return cell

        with patch.object(movement, "_pickup_cell", observe):
            pending = self.task(bot.collect_drop(191, ticks=60, timeout=4))
            await asyncio.wait_for(sampled.wait(), 1)
            self.assertEqual(len(self.auth(wire)), baseline)
            if cancel:
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError) as caught:
                    await pending
                progress = caught.exception.pickup_progress
                self.assertIs(progress.input_release_unconfirmed, False)
                self.assertEqual(progress.charged_ticks, 0)
                self.assertIsNone(progress.take)
                await self.applied(bot, wire, pose(True))
                self.assertEqual(len(self.auth(wire)), baseline)
                self.assertIsNotNone(bot.stationary_supported_feet())
                return
            await self.applied(bot, wire, pose(True))
            await asyncio.wait_for(wire.writing(lambda q: isinstance(q, b.PlayerAuthInputPacket)
                                   and max(abs(q.move.x), abs(q.move.y)) > .001), 1)
        self.assertFalse(pending.done())
        await self.applied(bot, wire, b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER))
        self.assertEqual((await pending).item_entity_id, spawn.id)

    async def test_same_instance_resumes_after_actual_move_but_needs_matching_take(self):
        bot,wire,spawn=await self.fixture()
        baseline=len(self.auth(wire))
        pending=self.task(bot.collect_drop(191,ticks=60,timeout=4))
        await asyncio.sleep(.08)
        self.assertEqual(len(self.auth(wire)),baseline)
        await self.applied(bot,wire,self.move(1.5))
        await wire.writing(lambda q:isinstance(q,self.b.PlayerAuthInputPacket) and
                           max(abs(q.move.x),abs(q.move.y))>.001)
        await wire.writing(lambda q:isinstance(q,self.b.PlayerAuthInputPacket) and
                           max(abs(q.move.x),abs(q.move.y))<=.001)
        await asyncio.sleep(.12)
        self.assertFalse(pending.done(), "route arrival is not a Take")
        self.assertEqual(bot.inventory_count(core.DIRT),0)
        await self.applied(bot,wire,self.b.TakeItemActorPacket(item_id=191,actor_id=core.PLAYER),self.slot(core.DIRT,1))
        picked=await pending
        self.assertEqual((picked.item_runtime_id,picked.item_entity_id),(191,5191))
        self.assertEqual(bot.inventory_count(core.DIRT),1)
        frames=self.auth(wire)[baseline:]
        self.assertTrue(any(max(abs(q.move.x),abs(q.move.y))>.001 for q in frames))
        self.assertLessEqual(len(frames),62)
        self.assertEqual((frames[-1].move.x, frames[-1].move.y),(0.,0.))

    async def test_same_ids_replacement_never_reactivates_old_wait_or_credits_take(self):
        bot,wire,spawn=await self.fixture()
        baseline=len(self.auth(wire))
        pending=self.task(bot.collect_drop(191,ticks=60,timeout=.5))
        await asyncio.sleep(.08)
        await self.applied(bot,wire,self.b.RemoveActorPacket(entity_id=5191),
                           self.drop(position=(1.5,100.125,3.5)),self.move(1.5))
        await self.applied(bot,wire,self.b.TakeItemActorPacket(item_id=191,actor_id=core.PLAYER),self.slot(core.DIRT,1))
        with self.assertRaises((TimeoutError,RuntimeError)) as caught:
            await pending
        self.assertEqual(len(self.auth(wire)),baseline)
        self.assertIsNone(caught.exception.pickup_progress.take)
        self.assertEqual(bot.inventory_count(core.DIRT),1)

    async def test_unknown_route_reports_zero_search_and_input_budget(self):
        bot,wire,spawn=await self.fixture()
        movement,blocks,entities=bot._live.movement,bot._live.blocks,bot._live.entities
        actor=entities.get(191)
        bound=entities._bind_drop(actor)
        self.assertIsNotNone(bound)
        reports=[]
        baseline=len(self.auth(wire))
        # Use the same actual route entry as public collect_drop, with its
        # absolute deadline but without an outer receipt waiter racing it.
        pending=self.task(movement._approach_drop(blocks,entities,actor,
            lambda selected:bound.live_item if selected==191 else None,
            ticks=30,deadline=asyncio.get_running_loop().time()+.35,
            on_route_result=lambda result,endpoint:reports.append(result)))
        for _ in range(4):
            await asyncio.sleep(.04)
            await self.applied(bot,wire,self.move(8.5))
        await pending
        self.assertEqual(len(reports),1)
        result=reports[0]
        self.assertEqual((result.expanded,result.charged_ticks,result.frames),(0,0,0))
        self.assertFalse(result.input_release_unconfirmed)
        self.assertIsNone(result.stand_position)
        self.assertEqual(len(self.auth(wire)),baseline)
