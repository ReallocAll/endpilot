"""Two checked and separately neutralized phases for a lateral leading entry."""
import asyncio
import unittest

import test_navigation_leading_footprint as leading


class LeadingLateralEntryTests(unittest.IsolatedAsyncioTestCase):
    Fixture = leading.four_cells.RootedFourCellGapTests
    AIR, STONE = Fixture.AIR, Fixture.STONE
    asyncSetUp, asyncTearDown = Fixture.asyncSetUp, Fixture.asyncTearDown
    set_position, set_block, jump_input = Fixture.set_position, Fixture.set_block, Fixture.jump_input

    def prepare(self, lateral=40.193, *, rotated=False):
        return leading.LeadingFootprintGapTests.prepare(self,lateral=lateral,rotated=rotated)

    def sends(self):
        kinds = []
        fi = self.binding.PlayerAuthInputPacket.InputData
        for packet in self.stream.sent:
            if fi.START_JUMPING in packet.input_data:
                kinds.append("jump")
            elif abs(float(packet.move.x)) > .01:
                self.assertLessEqual(abs(float(packet.move.y)), .01)
                kinds.append("lateral")
            elif float(packet.move.y) < -.01:
                kinds.append("reverse")
            elif float(packet.move.y) > .01:
                kinds.append("forward")
            else:
                kinds.append("neutral")
        return kinds

    async def test_both_mirrors_keep_original_observation_through_two_releases(self):
        for rotated in (False,True):
            for x in (40.193,40.807):
                with self.subTest(rotated=rotated,lateral=x):
                    goal,rules=self.prepare(x,rotated=rotated)
                    observed=self.bot.position_observation
                    result=await self.bot.navigate(goal,rules=rules,ticks=140)
                    self.assertEqual((result.status,len(self.jump_input())),("reached",1))
                    self.assertIs(self.bot.position_observation,observed)
                    kinds=self.sends()
                    forward=kinds.index("forward")
                    reverse=kinds.index("reverse")
                    self.assertIn("neutral",kinds[reverse:forward])
                    self.assertIn("neutral",kinds[kinds.index("lateral"):reverse])
                    self.assertNotIn("lateral",kinds[reverse:forward])

    async def test_leading_wing_support_at_first_send_is_bound(self):
        await self.exercise_write("wing")

    async def test_leading_axis_roof_at_second_phase_start_is_bound(self):
        await self.exercise_write("roof")

    async def test_new_observation_at_second_phase_cannot_reuse_first_release(self):
        await self.exercise_write("observation")

    async def exercise_write(self, kind):
        goal,rules=self.prepare()
        original=self.stream.send
        changes=[]
        async def check(packet, *, _before_send=None):
            if isinstance(packet,self.binding.PlayerAuthInputPacket) and not changes:
                accept=(abs(packet.move.x)>.01 if kind=="wing" else packet.move.y<-.01)
                if accept:
                    changes.append(packet.client_tick)
                    if kind=="wing":
                        self.set_block((39,159,99),self.AIR)
                    elif kind=="roof":
                        self.set_block((40,162,99),self.STONE)
                    else:
                        self.set_position(40.5,98.986,y=161.62001037597656,on_ground=True)
            return await original(packet,_before_send=_before_send)
        self.stream.send=check
        try:
            result=await self.bot.navigate(goal,rules=rules,ticks=140)
        finally:
            self.stream.send=original
        self.assertEqual(len(changes),1)
        self.assertNotEqual(result.status,"reached")
        self.assertEqual(self.jump_input(),[])
        self.assertNotIn("reverse",self.sends())
        self.assertNotIn("forward",self.sends())
        if kind=="wing":
            self.assertEqual(result.frames,0)

    async def test_cancelling_between_phases_does_not_submit_reverse_or_jump(self):
        goal,rules=self.prepare()
        original=self.stream.send
        in_second=asyncio.Event()
        async def pause(packet, *, _before_send=None):
            if isinstance(packet,self.binding.PlayerAuthInputPacket) and packet.move.y < -.01:
                in_second.set()
                await asyncio.Future()
            return await original(packet,_before_send=_before_send)
        self.stream.send=pause
        action=asyncio.create_task(self.bot.navigate(goal,rules=rules,ticks=140))
        try:
            await asyncio.wait_for(in_second.wait(),3)
            action.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await action
        finally:
            self.stream.send=original
            if not action.done():
                action.cancel()
                await asyncio.gather(action,return_exceptions=True)
        kinds=self.sends()
        self.assertIn("lateral",kinds)
        self.assertNotIn("reverse",kinds)
        self.assertNotIn("forward",kinds)
        self.assertNotIn("jump",kinds)
