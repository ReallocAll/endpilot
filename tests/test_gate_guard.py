from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal, NavigationRules
from endpilot._navigation_interactions import NavigationInteractions
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
from endpilot.block_data import _hashes_for_name, _vanilla_state_properties
import test_public_wire_receipts as core


class PassageGuardHandoff(IsolatedAsyncioTestCase):
    bot,peer,connect,task,applied=(core.CoreContracts.bot,core.CoreContracts.peer,
        core.CoreContracts.connect,core.CoreContracts.task,core.CoreContracts.applied)
    play,block,slot=core.CoreContracts.play,core.CoreContracts.block,core.CoreContracts.slot

    async def test_gate_guard_at_open_handoff(self):
        for mode in ("allow", "deny", "restore"):
            with self.subTest(mode=mode):
                await self.check_gate(mode)

    async def check_gate(self, mode):
        with patch("endpilot.login.matches_vanilla_palette",return_value=True):
            bot,wire=await self.play(protocol=2225)
        b=self.b
        gate=(-2,100,3)
        target=(-1,100,3)
        stone,=_hashes_for_name("minecraft:stone",protocol=2225)
        states={}
        for runtime in _hashes_for_name("minecraft:fence_gate",protocol=2225):
            p=_vanilla_state_properties("minecraft:fence_gate",runtime,hashed=True,protocol=2225)
            if p["minecraft:cardinal_direction"]=="east" and p["in_wall_bit"]==0:
                states[p["open_bit"]]=runtime
        await self.applied(bot,wire,
            *(self.block((x,y,z),stone if y==99 or (z in (2,4) and y<=103) else HASHED_AIR_RUNTIME_ID)
              for x in range(-6,2) for y in range(99,105) for z in range(1,6)),
            *(self.block((x,y,z),HASHED_AIR_RUNTIME_ID,layer=1)
              for x in range(-6,2) for y in range(99,105) for z in range(1,6)),
            *(self.slot(index=index) for index in range(9)),
            self.block(gate,states[0]),
            b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
                target_player=core.PLAYER,layers=[b.SerializedAbilitiesData.SerializedLayer(
                abilities_set=(1<<int(b.AbilitiesIndex.WALK_SPEED))|(1<<int(b.AbilitiesIndex.FLYING)),ability_values=0,walk_speed=.1)])))
        rules=NavigationRules(search_radius=2,vertical_radius=0,max_digs=0,max_placements=0,
            open_passages=(gate,),allow_swimming=False,allow_sprinting=False,allow_parkour=False)
        plan=await bot.plan_navigation_async(FootGoal(target),rules=rules,timeout=2)
        self.assertTrue(plan.passages,(plan.status,plan.nodes))
        denied=False
        opened=False
        clicks=[]
        original=NavigationInteractions.click_passage

        async def at_handoff(service,hit,authorize,watch):
            def authorize_while_denied():
                nonlocal denied
                denied = mode=="deny" or (mode=="restore" and opened)
                return authorize()
            return await original(service,hit,authorize_while_denied,watch)

        async def receive(packet):
            nonlocal opened
            if isinstance(packet,b.InventoryTransactionPacket):
                opened=not opened
                clicks.append(opened)
                await self.applied(bot,wire,self.block(gate,states[int(opened)]))
        wire.on_send=receive
        with patch.object(NavigationInteractions,"click_passage",at_handoff):
            result=await bot.navigate(FootGoal(target),rules=rules,ticks=100,timeout=3,route_guard=lambda _:not denied)
        self.assertEqual(denied, mode!="allow")
        self.assertEqual(clicks, [] if mode=="deny" else [True,False], result)
        self.assertEqual(bot.observed_block_state(gate).properties["open_bit"],0)
        if mode=="allow":
            self.assertTrue(result.arrived,result)
        elif mode=="deny":
            self.assertEqual(result.status,"stopped")
