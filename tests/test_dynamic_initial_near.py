"""A complete regional endpoint inside the original signed opening group."""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_frontier import initial_frontier, propose_frontier, finish_frontier, finish_near_frontier
from endpilot._navigation_plan import DryWorkBudget
from endpilot._navigation_sections import SectionQuery
from endpilot._navigation_terrain import standing_box, signed_section
from endpilot.navigation import NearXZGoal
from endpilot.protocol import Protocol
from test_navigation_dry_contract import _VirtualInputClock
from test_navigation_unit_height import _terrain_reply
import test_navigation_dry_contract as stock

READY=(4.5,64.62001037597656,48.5)
LOOK=(0.,0.)
START=(4,63,48)
GOAL=NearXZGoal((12,63),2)
KEYS=((0,3,2),(0,3,3),(0,4,2),(0,4,3))
TARGET=(11,63,62)
NEW_SUPPORT=(11,62,62)
UNUSED_NEW=(12,65,48)
AIR=3690217760


class InitialNearScope(TestCase):
    def test_original_signed_scope_and_reserved_continuation_budget(self):
        p=Protocol(2225)
        cut=initial_frontier(READY,LOOK,GOAL)
        self.assertEqual((cut.query.keys,len(cut.query.owners),len(cut.query.opening_fringe)),
                         (KEYS,1360,136))
        old=SectionQuery(cut.query.owners-cut.near_finish_owners,cut.query.opening_fringe)
        self.assertEqual((len(old.owners),len(cut.near_finish_owners),cut.near_finish_column),
                         (1088,272,TARGET[::2]))
        band=standing_box(START,TARGET).owners
        self.assertEqual(cut.near_finish_owners,band-old.owners)
        self.assertEqual(len(band),680)
        self.assertTrue(all(signed_section(pos) in KEYS for pos in band))
        self.assertEqual(p.encode(cut.query.packet(p)),p.encode(old.packet(p)))
        self.assertEqual(cut.required_owners,standing_box(START,START).owners)
        self.assertLessEqual(len(cut.query.owners)+3*896,4096)
        for goal,owners in ((NearXZGoal((14,63),2),1088),(NearXZGoal((12,66),1),1326)):
            with self.subTest(goal=goal):
                refused=initial_frontier(READY,LOOK,goal)
                self.assertEqual(len(refused.query.owners),owners)
                self.assertFalse(refused.near_finish_owners)
                self.assertIsNone(refused.near_finish_column)
        far=initial_frontier((3.5,85.62001037597656,3.5),LOOK,NearXZGoal((5,35),1))
        self.assertFalse(far.near_finish_owners)


class InitialNearOwned(IsolatedAsyncioTestCase):
    async def test_public_same_signed_regional_finish_or_incumbent(self):
        for fault in (None,"no_next","missing","dirty","blocked","changed","budget",
                      "old_budget","unpublished","incumbent"):
            with self.subTest(fault=fault):
                goal=NearXZGoal(GOAL.position,6) if fault=="incumbent" else GOAL
                columns=((0,3),) if fault=="unpublished" else ((0,2),(0,3)) if fault=="no_next" else ((0,2),(0,3),(0,4))
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(self,dynamic_goal=goal.position,
                    near_goal=goal,opening_ready=READY,dynamic_columns=columns,public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                cut=initial_frontier(READY,LOOK,goal)
                clock=_VirtualInputClock()
                cuts,receipts,proposals,attempts=[],[],[],[]
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda r:observed.set() if r.packet_id==b.UpdateBlockPacket.ID else None)
                async def send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        q=driver._query
                        self.assertTrue(all(set(k.keys).isdisjoint(q.keys) for k in cuts))
                        cuts.append(q)
                        solids={pos for pos in q.owners if pos[1]<=62}
                        if fault=="blocked":
                            solids.add(TARGET)
                        response=_terrain_reply(p,SimpleNamespace(query=q),solids,
                            actor=UNUSED_NEW if fault=="missing" and len(cuts)==1 else None)
                        receipts.append(p.encode(response))
                        if fault=="dirty" and len(cuts)==1:
                            x,y,z=UNUSED_NEW
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        if fault in (None,"no_next","changed"):
                            self.assertIn(NEW_SUPPORT,driver._watched_owners)
                        else:
                            self.assertFalse(cut.near_finish_owners & driver._watched_owners)
                        if fault=="changed" and packet.client_tick==1:
                            x,y,z=NEW_SUPPORT
                            observed.clear()
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z),runtime_id=AIR))
                            await observed.wait()
                def propose(rows,*args,**kw):
                    self.assertFalse(rows.keys() & cut.near_finish_owners)
                    if kw.get("higher_rows") is not None:
                        self.assertFalse(kw["higher_rows"].keys() & cut.near_finish_owners)
                    r=propose_frontier(rows,*args,**kw)
                    proposals.append((r,kw["budget"],kw["budget"].remaining))
                    return r
                def exact(rows,*args,**kw):
                    if rows.keys() & cut.near_finish_owners:
                        attempts.append((kw["budget"],kw["budget"].remaining))
                        self.assertEqual(frozenset(rows),standing_box(START,TARGET).owners)
                    return finish_frontier(rows,*args,**kw)
                wire.on_send=send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep),
                      patch("endpilot._navigation_owned_session.propose_frontier",new=propose),
                      patch("endpilot._navigation_owned_session.finish_frontier",new=exact)):
                    result=await bot.navigate(goal,ticks=100 if fault=="budget" else 40 if fault=="old_budget" else 160,
                                              timeout=.2 if fault=="unpublished" else 20)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",len(inputs),None))
                self.assertEqual([q.client_tick for q in inputs],list(range(1,len(inputs)+1)))
                if cuts:
                    self.assertEqual(cuts[0],cut.query)
                if fault in (None,"no_next","changed"):
                    count=1 if fault=="changed" else 109
                    self.assertEqual((result.reason,len(inputs),len(cuts)),
                        ("terrain_cell_changed" if fault=="changed" else "effect_unobserved",count,1))
                    self.assertEqual(len(attempts),1)
                    if fault!="no_next":
                        self.assertEqual(len(proposals),1)
                        self.assertIs(attempts[0][0],proposals[0][1])
                        self.assertEqual(attempts[0][1],proposals[0][2]-1)
                    else:
                        self.assertFalse(proposals)
                    scope=standing_box(START,TARGET).owners
                    view=SectionQuery(scope).decode(p,receipts[0])
                    candidate=finish_frontier(view,TARGET[::2],START,READY,LOOK,terminal=None,
                                              forward_history=(),budget=DryWorkBudget(),max_frames=160,_same_height=True)
                    self.assertEqual((len(candidate.frames),len(candidate.dependencies)),(109,288))
                    self.assertTrue(goal._contains_column(candidate.route.cells[-1][::2]))
                    self.assertEqual(driver._watched_owners,cut.required_owners|candidate.dependencies)
                    self.assertEqual([p.encode(q) for q in inputs],
                        [p.encode(f.packet(p,i)) for i,f in enumerate(candidate.frames[:count],1)])
                elif fault=="incumbent":
                    self.assertEqual((result.reason,len(inputs),len(cuts)),("effect_unobserved",90,1))
                    self.assertFalse(attempts or proposals)
                    old=SectionQuery(cut.query.owners-cut.near_finish_owners,cut.query.opening_fringe)
                    finish=finish_near_frontier(old.decode(p,receipts[0]),goal,START,READY,LOOK,terminal=None,
                        forward_history=(),budget=DryWorkBudget(),max_frames=160)
                    self.assertEqual([p.encode(q) for q in inputs],
                        [p.encode(f.packet(p,i)) for i,f in enumerate(finish.frames,1)])
                elif fault in ("missing","dirty","blocked","budget"):
                    self.assertEqual((len(inputs),len(cuts)),(86,2))
                    self.assertEqual(len(proposals),1)
                    self.assertEqual(len(attempts),1 if fault=="budget" else 0)
                    self.assertEqual([p.encode(q) for q in inputs],
                        [p.encode(f.packet(p,i)) for i,f in enumerate(proposals[0][0].frames,1)])
                    self.assertNotEqual(result.reason,"effect_unobserved")
                else:
                    self.assertFalse(inputs or attempts)
                    self.assertEqual(len(cuts),0 if fault=="unpublished" else 1)
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()
