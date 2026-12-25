"""Public opt-in and stop contracts for the experimental original input owner."""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import Bot
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock


class ExperimentalNavigationContracts(IsolatedAsyncioTestCase):
    async def make_bot(self):
        return await stock.OwnedDrySessionContracts.make_bot(self, public_experimental=True)

    async def stop_after(self, event, bot, task):
        await asyncio.wait_for(event.wait(), 1)
        await asyncio.wait_for(bot.stop_moving(), 1)
        self.assertTrue(task.done())
        return await task

    async def test_join_opt_in_default_and_legacy_alias(self):
        transport = SimpleNamespace(send=AsyncMock(),recv=AsyncMock(),close=AsyncMock())
        for flags,expected in (({},False),({"experimental_dry_navigation":False},False),
                ({"experimental_dry_navigation":True},True),({"_owned_dry_navigation":True},True),
                ({"_owned_dry_navigation":False},False),
                ({"experimental_dry_navigation":True,"_owned_dry_navigation":True},True)):
            with self.subTest(flags=flags):
                bot=Bot("Test",protocol=2225)
                with patch.object(bot,"_join_session",new_callable=AsyncMock) as join:
                    await bot.join_transport(transport,server_address="localhost",**flags)
                    self.assertIs(join.call_args.kwargs["_owned_dry_navigation"],expected)
        bot=Bot("Test",protocol=2225)
        with patch.object(bot,"_join_session",new_callable=AsyncMock) as join:
            with self.assertRaisesRegex(ValueError,"conflicting"):
                await bot.join_transport(transport,server_address="localhost",
                    experimental_dry_navigation=False,_owned_dry_navigation=True)
            with self.assertRaises(TypeError):
                await bot.join_transport(transport,server_address="localhost",experimental_dry_navigation=1)
            join.assert_not_called()

    async def test_complete_submission_exposes_model_endpoint_not_arrival(self):
        bot,wire,plan,response,goal=await self.make_bot()
        b=bot.protocol.binding

        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)

        wire.on_send=on_send
        refused=await bot.navigate(goal,ticks=1)
        self.assertEqual((refused.frames,refused.predicted_end_position),(0,None))
        self.assertFalse(any(type(packet) in (b.SubChunkRequestPacket,b.PlayerAuthInputPacket)
                             for packet in wire.sent))
        result=await bot.navigate(goal,timeout=3)
        self.assertEqual((result.status,result.reason,result.stand_position),("unknown","effect_unobserved",None))
        self.assertIsNone(bot.position_observation)
        self.assertIsNone(bot.navigation_observation)
        sent=[packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
        self.assertEqual(len(sent),result.frames)
        terminal=sent[-1].pos
        for predicted,actual in zip(result.predicted_end_position,(terminal.x,terminal.y,terminal.z),strict=True):
            self.assertAlmostEqual(predicted,actual,places=5)
        await bot.close()

    async def test_cancelled_partial_program_has_no_endpoint_result(self):
        bot,wire,plan,response,goal=await self.make_bot()
        b=bot.protocol.binding
        pending=asyncio.Event()
        count=0

        async def on_send(packet):
            nonlocal count
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)
            elif type(packet) is b.PlayerAuthInputPacket:
                count+=1
                if count==2:
                    pending.set()
                    await asyncio.Future()

        wire.on_send=on_send
        task=asyncio.create_task(bot.navigate(goal,timeout=3))
        await asyncio.wait_for(pending.wait(),1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        retired=await bot.navigate(goal)
        self.assertEqual((retired.reason,retired.predicted_end_position),("owned_navigation_retired",None))
        await bot.close()

    async def test_unused_and_repeated_stop_do_not_retire_opening(self):
        bot,wire,plan,response,goal=await self.make_bot()
        b=bot.protocol.binding
        await bot.stop_moving()
        self.assertIsNotNone(bot.navigation_start)
        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)
            elif type(packet) is b.PlayerAuthInputPacket:
                await bot.stop_moving()
                await bot.stop_moving()
        wire.on_send=on_send
        result=await bot.navigate(goal,timeout=3)
        self.assertEqual((result.status,result.frames,result.reason,result.stand_position),
                         ("stopped",1,"navigation_stopped",None))
        before=len(wire.sent)
        await bot.stop_moving()
        self.assertEqual(len(wire.sent),before)
        self.assertEqual((await bot.navigate(goal)).reason,"owned_navigation_retired")
        await bot.close()

    async def test_stop_interrupts_lock_reader_and_clock_waits(self):
        for boundary in ("lock","reader","clock"):
            with self.subTest(boundary=boundary):
                bot,wire,plan,response,goal=await self.make_bot()
                b=bot.protocol.binding
                entered=asyncio.Event()
                driver=bot._owned_dry_session
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)
                wire.on_send=on_send
                async def stall(*args):
                    entered.set()
                    await asyncio.Future()
                clock=_VirtualInputClock()
                if boundary=="lock":
                    await bot._movement._action_lock.acquire()
                    original=bot._movement._action_lock.acquire
                    async def wait_lock():
                        entered.set()
                        return await original()
                    with patch.object(bot._movement._action_lock,"acquire",new=wait_lock):
                        task=asyncio.create_task(bot.navigate(goal,timeout=5))
                        result=await self.stop_after(entered,bot,task)
                    self.assertTrue(bot._movement._action_lock.locked())
                    bot._movement._action_lock.release()
                elif boundary=="reader":
                    with (patch.object(bot.packets,"_navigation_boundary_clear",return_value=False),
                          patch.object(bot.packets,"_wait_navigation_reader_idle",new=stall)):
                        task=asyncio.create_task(bot.navigate(goal,timeout=5))
                        result=await self.stop_after(entered,bot,task)
                else:
                    with (patch.object(bot._session,"clock",clock),
                          patch.object(clock,"wait_until_tick",new=stall),
                          patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now)):
                        task=asyncio.create_task(bot.navigate(goal,timeout=5))
                        result=await self.stop_after(entered,bot,task)
                self.assertEqual((result.status,result.frames,result.reason),("stopped",0,"navigation_stopped"))
                self.assertFalse(bot._movement._action_lock.locked())
                self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                self.assertIs(bot.packets._input_owner,driver.owner)
                await bot.close()

    async def test_stop_waits_in_flight_and_preserves_definite_results(self):
        for fault in (None,"uncertain","child_reentry","prior_reason"):
            with self.subTest(fault=fault):
                bot,wire,plan,response,goal=await self.make_bot()
                b=bot.protocol.binding
                entered,release,observed=asyncio.Event(),asyncio.Event(),asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:observed.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        if fault=="child_reentry":
                            await asyncio.create_task(bot.stop_moving())
                            return
                        if fault=="prior_reason":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=84,z=4)))
                            await observed.wait()
                        entered.set()
                        await release.wait()
                        if fault=="uncertain":
                            raise ConnectionError("unconfirmed link write")
                wire.on_send=on_send
                task=asyncio.create_task(bot.navigate(goal,timeout=5))
                if fault!="child_reentry":
                    await asyncio.wait_for(entered.wait(),1)
                    stop=asyncio.create_task(bot.stop_moving())
                    await asyncio.sleep(0)
                    self.assertFalse(stop.done())
                    release.set()
                    await asyncio.wait_for(stop,1)
                result=await asyncio.wait_for(task,1)
                self.assertEqual(result.status,"unknown" if fault=="prior_reason" else "stopped")
                self.assertIsNone(result.predicted_end_position)
                self.assertEqual(result.frames,0 if fault=="uncertain" else 1)
                self.assertEqual(result.reason,"terrain_cell_changed" if fault=="prior_reason" else "navigation_stopped")
                self.assertEqual(len([q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]),1)
                await bot.close()
