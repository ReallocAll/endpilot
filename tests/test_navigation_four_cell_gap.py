"""Checked lateral recentering before an ordinary one-block gap."""
import asyncio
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

    def prepare(self, lateral=40.2, *, rotated=False):
        self.blocks._player_game_type = "SURVIVAL"
        self.movement._gap_jump_allowed = lambda: True
        for x in range(37, 44):
            for z in range(95, 116):
                for y in range(159, 164):
                    supported = y == 159 and x in (39,40,41) and z != 105 and 96 <= z <= 112
                    pos = (z,y,x) if rotated else (x,y,z)
                    self.set_block(pos, self.STONE if supported else self.AIR)
                    self.set_block(pos, self.AIR, layer=1)
        goal=FootGoal((108,160,40) if rotated else (40,160,108))
        rules=NavigationRules(search_radius=16,vertical_radius=5,max_expansions=2300,
                              allow_parkour=True,allow_sprinting=False,allow_swimming=False,
                              max_digs=0,max_placements=0)
        x, z = (99., lateral) if rotated else (lateral, 99.)
        self.set_position(x, z, y=161.62001037597656, on_ground=True)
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

    async def test_missing_side_support_does_not_allow_jump(self):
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

    async def test_rotated_axial_approach_preserves_original_observation(self):
        for lateral in (40.2, 40.8):
            with self.subTest(lateral=lateral):
                goal, rules = self.prepare(lateral, rotated=True)
                observed = self.bot.position_observation
                self.stream.sent.clear()
                result = await self.bot.navigate(goal,rules=rules,ticks=120)
                self.assertEqual((result.status, result.stand_position), ("reached",goal.position))
                self.assertIs(self.bot.position_observation, observed)
                self.assertEqual(len(self.jump_input()),1)

    async def test_cancel_before_transport_commit(self):
        await self.run_cancel(False)

    async def test_cancel_after_transport_commit(self):
        await self.run_cancel(True)

    async def run_cancel(self, commit_first):
        goal,rules=self.prepare()
        self.stream.sent.clear()
        original=self.stream.send
        interrupted=asyncio.Event()
        async def held(packet, *, _before_send=None):
            lateral=(isinstance(packet,self.binding.PlayerAuthInputPacket) and abs(packet.move.x)>.01)
            if not interrupted.is_set() and lateral:
                if commit_first:
                    await original(packet,_before_send=_before_send)
                interrupted.set()
                await asyncio.Future()
            else:
                await original(packet,_before_send=_before_send)
        self.stream.send=held
        task=asyncio.create_task(self.bot.navigate(goal,rules=rules,ticks=120))
        try:
            await asyncio.wait_for(interrupted.wait(),2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            self.stream.send=original
            if not task.done():
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        directions=[frame for frame in self.stream.sent if max(abs(frame.move.x),abs(frame.move.y))>.01]
        self.assertEqual(len(directions),1 if commit_first else 0)
        self.assertEqual(len(self.jump_input()),0)
        if commit_first:
            self.assertGreater(len(self.stream.sent),1)
            self.assertTrue(all(max(abs(frame.move.x),abs(frame.move.y))<=.01
                                for frame in self.stream.sent[self.stream.sent.index(directions[0])+1:]))

    async def test_new_report_after_adoption_cannot_reuse_entry_receipt(self):
        goal, rules = self.prepare()
        changes = []

        def replace_pose(plan):
            if not changes and plan.status == "found":
                changes.append(plan)
                self.set_position(40.2, 99., y=161.62001037597656, on_ground=True)

        result = await self.bot.navigate(goal, rules=rules, ticks=120, on_plan=replace_pose)
        self.assertTrue(changes)
        self.assertNotEqual(result.status, "reached")
        self.assertEqual(self.jump_input(), [])
