"""Checked lateral recentering before an ordinary one-block gap."""
import unittest
from time import perf_counter

from endpilot import FootGoal, NavigationRules
import test_navigation as navigation

class RootedFourCellGapTests(unittest.IsolatedAsyncioTestCase):
    AIR = navigation.BlockApproachTests.AIR
    STONE = navigation.BlockApproachTests.STONE
    asyncSetUp = navigation.BlockApproachTests.asyncSetUp
    asyncTearDown = navigation.BlockApproachTests.asyncTearDown
    set_position = navigation.BlockApproachTests.set_position
    set_block = navigation.BlockApproachTests.set_block
    jump_input = navigation.BlockApproachTests.jump_input

    def prepare(self, lateral=40.2):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(37, 44):
            for z in range(95, 116):
                for y in range(159, 164):
                    supported = y == 159 and x in (39,40,41) and z != 105 and 96 <= z <= 112
                    self.set_block((x,y,z), self.STONE if supported else self.AIR)
                    self.set_block((x,y,z), self.AIR, layer=1)
        goal=FootGoal((40,160,108))
        rules=NavigationRules(search_radius=16,vertical_radius=5,max_expansions=2300,
                              allow_parkour=True,allow_sprinting=False,allow_swimming=False,
                              max_digs=0,max_placements=0)
        self.set_position(lateral, 99.0, y=161.62001037597656, on_ground=True)
        return goal, rules

    async def test_mirrored_entry_preserves_original_observation(self):
        for x in (40.2, 40.8):
            with self.subTest(x=x):
                goal, rules = self.prepare(x)
                before = self.bot.position_observation
                self.stream.sent.clear()
                result = await self.bot.navigate(goal, rules=rules, ticks=112)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertEqual(len(self.jump_input()), 1)
                self.assertIs(self.bot.position_observation, before)

    async def test_unknown_side_support_does_not_allow_jump(self):
        goal, rules = self.prepare()
        self.set_block((39, 159, 98), self.AIR)
        result = await self.bot.navigate(goal, rules=rules, ticks=120)
        self.assertNotEqual(result.status, "reached")
        self.assertEqual(self.jump_input(), [])

    async def test_support_write_guard(self):
        await self.exercise("support_at_transport")

    async def test_roof_write_guard(self):
        await self.exercise("roof_at_transport")

    async def test_superseded_pose_write_guard(self):
        await self.exercise("superseded_pose")

    async def test_stop_during_transport(self):
        await self.exercise("stop_at_transport")

    async def test_lateral_inputs_are_paced(self):
        g, r = self.prepare()
        stamps=[]
        old_send=self.stream.send
        async def timestamp(packet, *, _before_send=None):
            if (isinstance(packet,self.binding.PlayerAuthInputPacket)
                    and abs(packet.pos.z - 99.0) < 1e-5 and abs(packet.move.y)<1e-6):
                stamps.append((perf_counter(), float(packet.move.x)))
            return await old_send(packet,_before_send=_before_send)
        self.stream.send=timestamp
        try:
            out=await self.bot.navigate(g,rules=r,ticks=90)
        finally:
            self.stream.send=old_send
        self.assertEqual((out.status,len(self.jump_input())),("reached",1))
        self.assertGreaterEqual(len(stamps),3)
        self.assertTrue(any(abs(direction)>.01 for _, direction in stamps))
        self.assertEqual(stamps[-1][1],0.)
        intervals=[round(y[0]-x[0],4) for x,y in zip(stamps,stamps[1:])]
        self.assertTrue(all(x>=.035 for x in intervals), intervals)

    async def test_short_budget(self):
        await self.exercise("budget")

    async def exercise(self, case):
        g,r=self.prepare()
        self.stream.sent.clear()
        old_send=self.stream.send
        bump=[]
        async def mutate(packet, *, _before_send=None):
            if (isinstance(packet,self.binding.PlayerAuthInputPacket)
                    and abs(packet.move.x) > .01 and not bump and case!="budget"):
                bump.append(int(packet.client_tick))
                if case=="support_at_transport":
                    self.set_block((39,159,98), self.AIR)
                elif case=="roof_at_transport":
                    self.set_block((39,162,99), self.STONE)
                elif case=="stop_at_transport":
                    self.movement._stop_requested = True
                else:
                    self.set_position(40.2,99.,y=161.62001037597656,on_ground=True)
            return await old_send(packet,_before_send=_before_send)
        self.stream.send=mutate
        try:
            out=await self.bot.navigate(g,rules=r,ticks=1 if case=="budget" else 90)
        finally:
            self.stream.send=old_send
        self.assertEqual(len(self.jump_input()),0)
        self.assertEqual(out.status,{"budget":"budget","stop_at_transport":"stopped"}.get(case,"unknown"))
        if case!="budget":
            self.assertEqual(len(bump),1)
            self.assertEqual(out.frames,0)
