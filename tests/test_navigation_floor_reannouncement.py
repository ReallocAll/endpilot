"""A watched prior cut may retain only proven level-floor semantics."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_navigation_dry_contract as stock
from endpilot._navigation_motion import forward_tail
from endpilot.block_data import _lookup_state_ids


class PriorLevelDependencyContracts(IsolatedAsyncioTestCase):
    async def test_old_base_only_floor_prefers_proved_state_and_never_adds_a_write(self):
        grass=_lookup_state_ids("minecraft:grass_block",{})[1]
        dirt=_lookup_state_ids("minecraft:dirt",{})[1]
        stone=_lookup_state_ids("minecraft:stone",{})[1]
        water=_lookup_state_ids("minecraft:water",{"liquid_depth":0})[1]
        pos=(12,83,2)
        wall=frozenset((12,84,z) for z in (2,3,4))
        clean_tape=None
        for scenario in ("unchanged","grass_dirt","unknown_prior","different","secondary","changed_again"):
            with self.subTest(scenario=scenario):
                bot,wire,plan,_,goal=await stock.OwnedDrySessionContracts.make_bot(self,staged_goal=(45,3))
                driver=bot._owned_dry_session
                p,b=bot.protocol,bot.protocol.binding
                responses=(stock.dry_reply(p,plan.stages[0],extra_obstacles=wall,
                            material=(pos,1 if scenario=="unknown_prior" else grass)),
                           stock.dry_reply(p,plan.stages[1]))
                rows=plan.stages[0].query.decode(p,p.encode(responses[0]))
                route,leading=plan.compile_stage(rows,0,None,(),max_frames=160)
                head=len(leading)
                self.assertIn(pos,plan.stages[0].required_owners)
                self.assertNotIn(pos,plan.stage_dependencies(0,route))
                self.assertNotIn(pos,plan.stages[1].query.owners)
                edits=0
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:observed.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                index=0

                async def on_send(packet):
                    nonlocal index,edits
                    if type(packet) is b.SubChunkRequestPacket:
                        if index==1 and scenario!="unchanged":
                            self.assertIsNone(driver._reply)
                            prior=driver._level_dependencies.get(pos)
                            if scenario=="unknown_prior":
                                self.assertIsNone(prior)
                            else:
                                self.assertEqual((prior.primary,prior.role),(grass,"base-only"))
                            layer=1 if scenario=="secondary" else 0
                            runtime={"different":stone,"secondary":water}.get(scenario,dirt)
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=pos[0],y=pos[1],z=pos[2]),
                                                         layer=layer,runtime_id=runtime))
                            edits+=1
                            await observed.wait()
                            if scenario in ("grass_dirt","changed_again"):
                                self.assertEqual(driver._level_dependencies[pos].primary,dirt)
                            if scenario=="changed_again":
                                observed.clear()
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=pos[0],y=pos[1],z=pos[2]),
                                                             runtime_id=stone))
                                edits+=1
                                await observed.wait()
                        wire.emit(responses[index])
                        index+=1

                clock=stock._VirtualInputClock()
                wire.on_send=on_send
                try:
                    with (patch.object(bot._session,"clock",clock),
                          patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                          patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                        result=await bot.navigate(goal,ticks=320,timeout=8)
                    tape=[p.encode(q) for q in wire.sent if type(q) in (b.SubChunkRequestPacket,b.PlayerAuthInputPacket)]
                    self.assertEqual(index,2)
                    self.assertEqual(edits,0 if scenario=="unchanged" else 2 if scenario=="changed_again" else 1)
                    if scenario in ("unchanged","grass_dirt"):
                        self.assertEqual(result.reason,"effect_unobserved")
                        self.assertIsNone(result.terrain_update)
                        if scenario=="unchanged":
                            clean_tape=tape
                        else:
                            self.assertEqual(tape,clean_tape)
                    else:
                        self.assertEqual((result.frames,result.reason),(head,"terrain_cell_changed"))
                        update=result.terrain_update
                        self.assertEqual(update.position,pos)
                        if scenario in ("unknown_prior","secondary"):
                            self.assertIsNone(update.before)
                        else:
                            self.assertEqual(update.before.runtime_id,dirt if scenario=="changed_again" else grass)
                finally:
                    await bot.close()
