"""Navigation edits share the real input budget; the peer supplies observations."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal, NavigationRules
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
import test_public_wire_receipts as core


class EditReceipts(IsolatedAsyncioTestCase):
    bot, peer, connect, task, applied = (core.CoreContracts.bot,core.CoreContracts.peer,
        core.CoreContracts.connect,core.CoreContracts.task,core.CoreContracts.applied)
    play, block, slot = core.CoreContracts.play,core.CoreContracts.block,core.CoreContracts.slot

    async def test_actual_mining_input_handoff_is_billed_once(self):
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            bot,wire=await self.play(protocol=2259)
        b=self.b
        stone=_hashes_for_name("minecraft:stone",protocol=2259)[0]
        dirt=_hashes_for_name("minecraft:dirt",protocol=2259)[0]
        target=(-2,100,3)
        await self.applied(bot,wire,
            *(self.block((x,y,z),stone if y==99 else HASHED_AIR_RUNTIME_ID)
              for x in range(-5,2) for y in range(99,104) for z in range(0,7)),
            *(self.block((x,y,z),HASHED_AIR_RUNTIME_ID,layer=1)
              for x in range(-5,2) for y in range(99,104) for z in range(0,7)),
            self.block(target,dirt),
            b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
               target_player=core.PLAYER,layers=[b.SerializedAbilitiesData.SerializedLayer(
               abilities_set=1<<int(b.AbilitiesIndex.WALK_SPEED),ability_values=0,walk_speed=.1)])))
        rules=NavigationRules(search_radius=1,vertical_radius=0,max_digs=1,max_placements=0,
            dig_blocks=("minecraft:dirt",),allow_swimming=False,allow_parkour=False,allow_sprinting=False)
        start=len(wire.sent)
        plan=await bot.plan_navigation_async(FootGoal(target),rules=rules)
        self.assertEqual(plan.status,"found")
        self.assertEqual([e.position for e in plan.edits],[target])
        self.assertEqual(len(wire.sent),start)
        result=await bot.navigate(FootGoal(target),rules=rules,ticks=2,timeout=2,route_guard=lambda _:False)
        self.assertEqual(result.frames,0)
        self.assertEqual(result.budget_ticks_charged,0)
        self.assertFalse(any(core.block_changes(q) for q in wire.sent[start:]))
        async def observe_break(q):
            if ("START_DESTROY_BLOCK",target) in core.block_changes(q):
                await self.applied(bot,wire,self.block(target,HASHED_AIR_RUNTIME_ID))
        wire.on_send=observe_break
        result=await bot.navigate(FootGoal(target),rules=rules,ticks=2,timeout=3)
        frames=[q for q in wire.sent[start:] if isinstance(q,b.PlayerAuthInputPacket)]
        self.assertEqual(sum(("START_DESTROY_BLOCK",target) in core.block_changes(q) for q in frames),1)
        self.assertTrue(any(("STOP_DESTROY_BLOCK",(0,0,0)) in core.block_changes(q) for q in frames))
        self.assertEqual(result.input_frames_handed_off,len(frames))
        self.assertEqual(result.charged_ticks,len(frames))
        self.assertLessEqual(result.budget_ticks_charged,2)
        self.assertFalse(result.mining_release_unconfirmed)
        self.assertEqual(bot.observed_block_state(target).name,"minecraft:air")
        self.assertNotEqual(result.status,"reached")
