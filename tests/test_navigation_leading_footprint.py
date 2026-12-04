"""A checked reverse-to-center before a leading-pair ordinary gap approach."""
import unittest

import test_navigation_four_cell_gap as four_cells


class LeadingFootprintGapTests(unittest.IsolatedAsyncioTestCase):
    Fixture = four_cells.RootedFourCellGapTests
    AIR, STONE = Fixture.AIR, Fixture.STONE
    asyncSetUp, asyncTearDown = Fixture.asyncSetUp, Fixture.asyncTearDown
    set_position, set_block, jump_input = Fixture.set_position, Fixture.set_block, Fixture.jump_input

    def prepare(self, *, lateral=40.5, longitudinal=98.986, rotated=False):
        goal, rules = self.Fixture.prepare(self, lateral, rotated=rotated)
        x, z = (longitudinal, lateral) if rotated else (lateral, longitudinal)
        self.set_position(x, z, y=161.62001037597656, on_ground=True)
        self.stream.sent.clear()
        return goal, rules

    async def test_center_route_releases_before_forward_in_both_axes(self):
        for rotated in (False, True):
            with self.subTest(rotated=rotated):
                g,r=self.prepare(rotated=rotated)
                original=self.bot.position_observation
                outcome=await self.bot.navigate(g,rules=r,ticks=120)
                samples=[float(packet.move.y) for packet in self.stream.sent]
                reverse=next(i for i,m in enumerate(samples) if m<-.01)
                forward=next(i for i,m in enumerate(samples) if m>.01)
                self.assertLess(reverse,forward)
                self.assertIn(0.,samples[reverse+1:forward])
                self.assertIs(self.bot.position_observation,original)
                self.assertEqual((outcome.status,len(self.jump_input())),("reached",1))

    async def test_leading_support_loss_at_first_reverse_write(self):
        await self.check_write("support")

    async def test_leading_roof_change_at_first_reverse_write(self):
        await self.check_write("roof")

    async def test_same_position_report_replacement_does_not_authorize_reverse(self):
        await self.check_write("pose")

    async def check_write(self, which):
        goal,rules=self.prepare()
        original=self.stream.send
        entered=[]
        async def change(packet, *, _before_send=None):
            if isinstance(packet,self.binding.PlayerAuthInputPacket) and packet.move.y<-.01 and not entered:
                entered.append(packet.client_tick)
                if which=="support":
                    self.set_block((40,159,99),self.AIR)
                elif which=="roof":
                    self.set_block((40,162,99),self.STONE)
                else:
                    self.set_position(40.5,98.986,y=161.62001037597656,on_ground=True)
            return await original(packet,_before_send=_before_send)
        self.stream.send=change
        try:
            outcome=await self.bot.navigate(goal,rules=rules,ticks=120)
        finally:
            self.stream.send=original
        self.assertEqual(len(entered),1)
        self.assertEqual(outcome.frames,0)
        self.assertNotEqual(outcome.status,"reached")
        self.assertEqual(self.jump_input(),[])

    async def test_budget_does_not_turn_recenter_into_a_jump(self):
        goal,rules=self.prepare()
        outcome=await self.bot.navigate(goal,rules=rules,ticks=1)
        self.assertEqual((outcome.status,self.jump_input()),("budget",[]))

    async def test_leading_sideways_outside_checked_band_remains_out_of_scope(self):
        goal,rules=self.prepare(lateral=40.1)
        outcome=await self.bot.navigate(goal,rules=rules,ticks=120)
        self.assertEqual((outcome.status,self.jump_input()),("unknown",[]))

    async def test_trailing_entry_stays_on_standard_path(self):
        goal,rules=self.prepare(longitudinal=99.014)
        outcome=await self.bot.navigate(goal,rules=rules,ticks=120)
        directed=[float(p.move.y) for p in self.stream.sent if abs(float(p.move.y))>.01]
        self.assertGreater(directed[0],0)
        self.assertEqual((outcome.status,len(self.jump_input())),("reached",1))
