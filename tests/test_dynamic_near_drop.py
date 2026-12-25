"""Typed dynamic region goals reuse the existing single-drop continuation."""
import asyncio
from math import hypot
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.navigation import NearXZGoal
from endpilot._navigation_frontier import initial_frontier, propose_frontier, finish_near_frontier, _route_owners
from endpilot._navigation_plan import DryWorkBudget
from endpilot._navigation_motion import forward_tail
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock
from test_navigation_unit_height import _terrain_reply

READY=(3.5,85.62001037597656,3.5)
START=(3,84,3)
LOWER=(5,82,17)
AIR=3690217760


class DynamicNearDropContracts(IsolatedAsyncioTestCase):
    def test_single_drop_after_turn_can_soften_a_guarded_departure(self):
        from struct import pack, unpack
        from endpilot._navigation_motion import DryFrame, NoDryMotion, compile_dry_resume
        from endpilot._navigation_plan import DryRoute
        from endpilot.protocol import Protocol

        protocol = Protocol(2225)
        history = (1., 0., 0., 0., 0., 0., 0., 0.)
        route = ((0, 72, 0), (0, 72, 1), (0, 72, 2),
                 *((x, 72, 2) for x in range(1, 6)),
                 *((x, 71, 2) for x in range(6, 11)))
        for sign in (1, -1):
            with self.subTest(sign=sign):
                def cell(n):
                    return n if sign == 1 else -n - 1

                turn = DryRoute(tuple((cell(x), y, cell(z)) for x, y, z in route), ((7, 2),))
                x, z = unpack("<2f", pack("<2f", sign * .46, sign * .54))
                look = (0., -90. if sign == 1 else 90.)
                neutral = DryFrame(look, (x, 73.62, z), (0., 0., 0.), 0.)
                with self.assertRaisesRegex(NoDryMotion, "continuation departure timing is unproved"):
                    compile_dry_resume(turn, neutral, max_frames=154, forward_history=history)
                frames = compile_dry_resume(turn, neutral, max_frames=154, forward_history=history,
                                            allow_soft_departure=True)
                wire = [protocol.decode(protocol.encode(frame.packet(protocol, i)))
                        for i, frame in enumerate(frames, 1)]
                departure = next(i for i, packet in enumerate(wire) if packet.pos_delta.y < 0.)
                before, after = wire[departure - 1:departure + 1]
                self.assertEqual((before.move.y, after.move.y), (.5, .5))
                # The entire encoded .04 envelope agrees on the departure.
                self.assertLessEqual(sign * before.pos.x + .04, 6.3)
                self.assertGreater(sign * after.pos.x - .04, 6.3)
                self.assertEqual(len(frames), 75)
                self.assertAlmostEqual(wire[-1].pos.y, 72.62, places=4)
                self.assertEqual((int(wire[-1].pos.x // 1), int(wire[-1].pos.z // 1)),
                                 turn.cells[-1][::2])
                self.assertEqual((wire[-1].move.y, wire[-1].pos_delta.x,
                                  wire[-1].pos_delta.y, wire[-1].pos_delta.z), (0., 0., 0., 0.))
                # Another valid nominal source still cannot prove a departure
                # with the one available alternate input profile.
                uncertain = DryFrame(look, (sign * .5, 73.62, sign * .5), (0., 0., 0.), 0.)
                with self.assertRaisesRegex(NoDryMotion, "continuation departure timing is unproved"):
                    compile_dry_resume(turn, uncertain, max_frames=154, forward_history=history,
                                       allow_soft_departure=True)
                with self.assertRaisesRegex(NoDryMotion, "continuation departure timing is unproved"):
                    compile_dry_resume(turn, neutral, max_frames=74, forward_history=history,
                                       allow_soft_departure=True)

    async def run_fixture(self, center, *, near=True, fault=None):
        area=NearXZGoal((5,center),2) if near else None
        bot,wire,_,_,goal=await stock.OwnedDrySessionContracts.make_bot(
            self,dynamic_goal=(5,center),dynamic_columns=((0,0),(0,1),(0,2)),
            near_goal=area,opening_ready=READY)
        p,b=bot.protocol,bot.protocol.binding
        driver=bot._owned_dry_session
        reader,owner=bot.packets._reader_task,bot.packets._input_owner
        clock=_VirtualInputClock()
        cuts,receipts,handoffs,reads,entries=[],[],[],[],[]
        observed=asyncio.Event()
        bot.packets.subscribe_raw(lambda raw:observed.set() if raw.packet_id in
            (b.UpdateBlockPacket.ID,b.CorrectPlayerMovePredictionPacket.ID) else None)
        async def on_send(packet):
            self.assertIs(bot.packets._reader_task,reader)
            self.assertIs(bot.packets._input_owner,owner)
            if type(packet) is b.SubChunkRequestPacket:
                query=driver._query
                self.assertEqual(p.encode(packet),p.encode(query.packet(p)))
                self.assertTrue(all(set(q.keys).isdisjoint(query.keys) for q in cuts))
                cuts.append(query);reads.append(clock.now_ns)
                index=len(cuts)-1
                if index:
                    preceding=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                    self.assertEqual((preceding.move.y,preceding.pos_delta.x,
                                      preceding.pos_delta.y,preceding.pos_delta.z),(0.,0.,0.,0.))
                    handoffs.append(preceding.client_tick)
                top=83 if index==0 else 81 if index==2 and fault=="consecutive" else 82
                solids={q for q in query.owners if q[1]<=top and
                        not (index==1 and fault=="runout" and q[1]==82 and q[2]==17)}
                response=_terrain_reply(p,SimpleNamespace(query=query),solids)
                receipts.append(p.encode(response))
                if index==1 and fault=="dirty":
                    wire.emit(*(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=82,z=17),runtime_id=AIR)
                                for x in range(2,9)))
                wire.emit(response)
            elif type(packet) is b.PlayerAuthInputPacket:
                entries.append(clock.now_ns)
                if packet.client_tick==72 and fault=="correction":
                    observed.clear()
                    wire.emit(b.CorrectPlayerMovePredictionPacket())
                    await observed.wait()
                elif packet.client_tick==73 and fault=="changed":
                    self.assertIn(LOWER,driver._watched_owners)
                    observed.clear()
                    wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=LOWER[0],y=LOWER[1],z=LOWER[2]),runtime_id=AIR))
                    await observed.wait()
        wire.on_send=on_send
        with (patch.object(bot._session,"clock",clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
              patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
            result=await bot.navigate(goal,ticks=80 if fault=="budget" else 400,timeout=30)
        frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
        self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,len(frames)))
        self.assertEqual([q.client_tick for q in frames],list(range(1,len(frames)+1)))
        self.assertLessEqual(sum(len(q.owners) for q in cuts),4096)
        self.assertTrue(all(b-a>=50_000_000 for a,b in zip(entries,entries[1:])))
        self.assertEqual(tuple(cuts[0].keys),((0,5,0),))
        self.assertEqual(len(cuts[0].owners),840)
        if len(cuts)>1:
            self.assertEqual(tuple(cuts[1].keys),((0,5,1),))
            self.assertEqual(len(cuts[1].owners),896)
            self.assertEqual(handoffs[0],72)
            if len(frames)>72:
                self.assertGreaterEqual(entries[72]-reads[1],200_000_000)
        if near and center==32 and fault is None:
            self.assertEqual((result.reason,len(cuts),handoffs,result.frames),("effect_unobserved",2,[72],161))
            self.assertEqual(frames[-1].move.y,0.)
            self.assertAlmostEqual(frames[-1].pos.y,84.62,places=4)
            self.assertLess(hypot(frames[-1].pos.x-5.5,frames[-1].pos.z-30.5),.12)
            self.assertTrue(goal._contains_column((int(frames[-1].pos.x),int(frames[-1].pos.z))))
            self.assertNotIn((5,82,32),driver._registered_owners)
            self.assertIn(LOWER,driver._watched_owners)
            # Check actual selected route dependencies against the two typed
            # receipts, without changing the product plan or its real reader.
            opening=initial_frontier(READY,(0.,0.),goal)
            self.assertEqual(opening.query,cuts[0])
            rows0=cuts[0].decode(p,receipts[0])
            budget=DryWorkBudget()
            head=propose_frontier(rows0,(cuts[0],),driver.publication.allows,goal,START,READY,(0.,0.),
                                  visited=frozenset(),budget=budget,remaining_frames=400,remaining_ns=30_000_000_000)
            self.assertEqual(head.next_query,cuts[1])
            rows=rows0|cuts[1].decode(p,receipts[1])
            final=finish_near_frontier(rows,goal,head.route.cells[-1],READY,(0.,0.),
                                       terminal=head.frames[-1],forward_history=forward_tail((),head.frames),
                                       budget=budget,max_frames=160,resume_drop=True)
            self.assertEqual(final.route.cells[-1],(5,83,30))
            self.assertEqual(final.route.proved_drop_runouts,((1,2),))
            self.assertTrue(_route_owners(final.route)<=final.dependencies<=driver._watched_owners)
            self.assertEqual(len(final.dependencies),240)
            self.assertEqual([p.encode(q) for q in frames],
                             [p.encode(frame.packet(p,i)) for i,frame in enumerate(head.frames+final.frames,1)])
        encoded=(tuple(p.encode(q) for q in frames),
                 tuple(p.encode(q.packet(p)) for q in cuts))
        await bot.close()
        return result,frames,cuts,handoffs,encoded

    async def test_second_cut_can_finish_at_lower_column_inside_region(self):
        for fault in (None,"runout","dirty","changed","correction","budget"):
            with self.subTest(fault=fault):
                result,frames,cuts,handoffs,_=await self.run_fixture(32,fault=fault)
                if fault is None:
                    continue
                expected=73 if fault=="changed" else 72
                self.assertEqual(result.frames,expected)
                self.assertEqual(len(cuts),1 if fault=="correction" else 2)
                self.assertNotEqual(result.reason,"effect_unobserved")
                if fault=="changed":
                    self.assertEqual(result.reason,"terrain_cell_changed")
                elif fault=="correction":
                    self.assertEqual(result.reason,"navigation_prediction_corrected")

    async def test_lower_frontier_keeps_existing_exact_goal_frames_and_local_second_drop(self):
        exact,_,old_cuts,old_handoffs,old_bytes=await self.run_fixture(35,near=False)
        near,frames,cuts,handoffs,new_bytes=await self.run_fixture(35)
        self.assertEqual((exact.reason,near.reason),("effect_unobserved","effect_unobserved"))
        self.assertEqual(len(cuts),3)
        self.assertEqual(handoffs,[72,161])
        self.assertEqual(handoffs,old_handoffs)
        self.assertEqual(new_bytes,old_bytes)
        self.assertTrue(NearXZGoal((5,35),2)._contains_column((int(frames[-1].pos.x),int(frames[-1].pos.z))))
        result,_,cuts,handoffs,_=await self.run_fixture(35,fault="consecutive")
        self.assertEqual((result.frames,len(cuts),handoffs),(200,3,[72,161]))
        self.assertEqual(result.reason,"effect_unobserved")

    async def test_two_ordinary_drops_finish_in_one_observed_continuation(self):
        from endpilot._navigation_motion import compile_dry_resume, NoDryMotion
        from endpilot._navigation_plan import DryRoute

        area = NearXZGoal((5,32),2)
        for fault in (None, "early", "missing", "dirty", "unpublished", "budget", "changed"):
            with self.subTest(fault=fault):
                bot,wire,_,_,goal=await stock.OwnedDrySessionContracts.make_bot(
                    self,dynamic_goal=area.position,near_goal=area,opening_ready=READY,
                    dynamic_columns=((0,0),) if fault=="unpublished" else ((0,0),(0,1),(0,2)),
                    public_experimental=True)
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                clock=_VirtualInputClock()
                cuts,receipts=[],[]
                observed=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:observed.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        query=driver._query
                        self.assertTrue(all(set(q.keys).isdisjoint(query.keys) for q in cuts))
                        cuts.append(query)
                        # Complete stone platform, no corridor walls or route
                        # forcing. The second slope belongs to this same cut.
                        lip=19 if fault=="early" else 20
                        solids={(x,y,z) for x,y,z in query.owners
                                if y<=83-(z>15)-(z>lip)
                                and not (fault=="missing" and y==81 and z==22)}
                        response=_terrain_reply(p,SimpleNamespace(query=query),solids)
                        receipts.append(p.encode(response))
                        if len(cuts)==2 and fault=="dirty":
                            wire.emit(*(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=81,z=22),runtime_id=AIR)
                                        for x in range(16)))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick==73 and fault=="changed":
                        target=(5,81,22)
                        self.assertIn(target,driver._watched_owners)
                        observed.clear()
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5,y=81,z=22),runtime_id=AIR))
                        await observed.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=100 if fault=="budget" else 400,timeout=30)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,len(frames)))
                self.assertEqual([q.client_tick for q in frames],list(range(1,len(frames)+1)))
                self.assertEqual((cuts[0].keys,len(cuts[0].owners)),(((0,5,0),),840))
                self.assertEqual(len(cuts),1 if fault=="unpublished" else 2)
                if len(cuts)==2:
                    self.assertEqual((cuts[1].keys,len(cuts[1].owners)),(((0,5,1),),896))
                if fault is None:
                    self.assertEqual((result.reason,len(frames)),("effect_unobserved",171))
                    self.assertTrue(goal._contains_column((int(frames[-1].pos.x),int(frames[-1].pos.z))))
                    self.assertEqual((frames[-1].move.y,frames[-1].pos_delta.x,frames[-1].pos_delta.y,
                                      frames[-1].pos_delta.z),(0.,0.,0.,0.))
                    y=frames[71].pos.y
                    self.assertAlmostEqual(frames[-1].pos.y,y-2.,places=5)
                    self.assertTrue(any(q.pos.y==y-1. for q in frames[72:]))
                    self.assertTrue(all(a.pos.y>=b.pos.y for a,b in zip(frames[71:],frames[72:])))
                    self.assertIn((5,81,22),driver._watched_owners)
                    # No silent use of the opt-in profile by the existing
                    # public continuation compiler.
                    rows0=cuts[0].decode(p,receipts[0])
                    budget=DryWorkBudget()
                    head=propose_frontier(rows0,(cuts[0],),driver.publication.allows,goal,START,READY,(0.,0.),
                        visited=frozenset(),budget=budget,remaining_frames=400,remaining_ns=30_000_000_000)
                    self.assertEqual((len(head.frames),head.route.cells[-1]),(72,(5,84,14)))
                    rows=rows0|cuts[1].decode(p,receipts[1])
                    history=forward_tail((),head.frames)
                    route=DryRoute(tuple((5,84-(z>15)-(z>20),z) for z in range(14,31)),((1,2),(6,2)))
                    with self.assertRaisesRegex(NoDryMotion,"one proved cardinal drop"):
                        compile_dry_resume(route,head.frames[-1],max_frames=160,forward_history=history)
                    tail=finish_near_frontier(rows,goal,head.route.cells[-1],READY,(0.,0.),
                        terminal=head.frames[-1],forward_history=history,budget=budget,max_frames=160,
                        resume_drop=True,resume_double_drop=True)
                    self.assertEqual((tail.route,len(tail.frames),len(tail.dependencies)),(route,99,252))
                    self.assertTrue(_route_owners(route)<=tail.dependencies<=driver._watched_owners)
                    self.assertEqual([p.encode(q) for q in frames],
                        [p.encode(frame.packet(p,i)) for i,frame in enumerate(head.frames+tail.frames,1)])
                    # A different heading uses the same continuous error
                    # envelope; geometric clearance alone cannot admit it.
                    from endpilot._navigation_frontier import _route_phases
                    from endpilot._navigation_terrain import fit_roles, TerrainFit
                    turn=DryRoute(tuple((5,84-(z>15),z) for z in range(14,20))
                                  +tuple((x,83-(x>8),19) for x in range(6,13)),((1,2),(8,2)))
                    turn_rows={pos:(2150698529 if y<=83-(z>15)-(z>15 and x>8) else AIR,None)
                               for pos in _route_owners(turn) for x,y,z in (pos,)}
                    self.assertTrue(all(fit_roles(phase,turn_rows) is TerrainFit.CLEAR
                                        for phase in _route_phases(turn)))
                    with self.assertRaisesRegex(NoDryMotion,"continuation departure timing is unproved"):
                        compile_dry_resume(turn,head.frames[-1],max_frames=160,forward_history=history,
                                           allow_double_drop=True)
                    for limit in (1,98):
                        with self.assertRaisesRegex(NoDryMotion,"input_budget"):
                            compile_dry_resume(route,head.frames[-1],max_frames=limit,forward_history=history,
                                               allow_double_drop=True)
                else:
                    self.assertEqual(len(frames),0 if fault=="unpublished" else 73 if fault=="changed" else 72)
                    self.assertNotEqual(result.reason,"effect_unobserved")
                    if fault=="changed":
                        self.assertEqual(result.reason,"terrain_cell_changed")
                    elif fault=="early":
                        self.assertEqual(result.reason,"continuation departure timing is unproved")
                    elif fault=="budget":
                        self.assertEqual(result.reason,"input_budget")
                await bot.close()

    async def test_opening_multi_rise_to_ordinary_level_continuation(self):
        from bisect import bisect_left
        from test_navigation_dry_contract import sand_reply
        for fault in (None, "missing", "dirty", "launch", "unpublished", "changed", "budget"):
            with self.subTest(fault=fault):
                ready = (3.5, 70.62001037597656, -.5)
                area = NearXZGoal((4, 18), 2)
                bot, wire, _, _, goal = await stock.OwnedDrySessionContracts.make_bot(
                    self, dynamic_goal=(4,18), dynamic_columns=((0,-1),(0,0)) if fault=="unpublished"
                    else ((0,-1),(0,0),(0,1)), near_goal=area, opening_ready=ready)
                p,b = bot.protocol, bot.protocol.binding
                driver=bot._owned_dry_session
                cuts=[]
                high=(3,75,13)
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        query=driver._query
                        cuts.append(query)
                        lips=(1,4,7,10) if fault=="launch" else (1,5,8,11)
                        materials={pos: (3727763636 if pos[0]==3 else 2150698529)
                                   if pos[1] <= (68+bisect_left(lips,pos[2]) if pos[0]==3 else 75)
                                   else AIR for pos in query.owners}
                        if len(cuts)==1 and fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=high[0],y=high[1],z=high[2])))
                        wire.emit(sand_reply(p,SimpleNamespace(query=query,start=(3,69,-1)),depth=1,plants=materials,
                                            actor=high if len(cuts)==1 and fault=="missing" else None))
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick==153 and fault=="changed":
                        seen.clear()
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=72,z=17),runtime_id=AIR))
                        await seen.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=160 if fault=="budget" else 200,timeout=20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(result.frames,len(frames))
                self.assertEqual(cuts[0].keys,((0,4,-1),(0,4,0)))
                self.assertEqual(len(cuts[0].owners),1332)
                if fault is None:
                    self.assertEqual((result.reason,len(frames)),("effect_unobserved",177))
                    self.assertEqual(cuts[1].keys,((0,4,1),))
                    self.assertEqual(len(cuts[1].owners),896)
                    self.assertIn(high,driver._watched_owners)
                    self.assertAlmostEqual(frames[-1].pos.y,74.62,places=4)
                elif fault in ("budget","changed"):
                    self.assertEqual(len(frames),152 if fault=="budget" else 153)
                    self.assertNotEqual(result.reason,"effect_unobserved")
                else:
                    self.assertEqual(len(frames),0)
                await bot.close()

    async def test_centered_opening_composes_with_high_cut_and_level_continuation(self):
        from test_navigation_dry_contract import sand_reply
        for fault in (None, "missing", "dirty", "low", "unpublished", "settled", "miss", "reentry", "changed", "budget"):
            with self.subTest(fault=fault):
                area = NearXZGoal((18,5),2)
                bot,wire,_,_,goal=await stock.OwnedDrySessionContracts.make_bot(
                    self,dynamic_goal=(18,5),dynamic_columns=((-1,0),(0,0)) if fault=="unpublished"
                    else ((-1,0),(0,0),(1,0)),near_goal=area,opening_ready=(-.5,70.62001037597656,3.5))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                cuts=[]
                high=(14,74,4)
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        query=driver._query
                        cuts.append(query)
                        steps={"settled":(0,2,6),"changed":(0,2,6),"miss":(0,3,6),"reentry":(0,4,7)}.get(fault,(0,2,5))
                        def walkway(pos):
                            return pos[2]==4 or pos[0]==-1 and pos[2]==3
                        materials={pos:(3727763636 if walkway(pos) else 2150698529)
                                   if pos[1] <= (68+sum(pos[0]>=v for v in steps) if walkway(pos) else 75)
                                   else AIR for pos in query.owners}
                        if len(cuts)==1 and fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=high[0],y=high[1],z=high[2])))
                        actor=high if fault=="missing" else (0,69,4) if fault=="low" else None
                        wire.emit(sand_reply(p,SimpleNamespace(query=query,start=(-1,69,3)),depth=1,
                                            plants=materials,actor=actor if len(cuts)==1 else None))
                    elif type(packet) is b.PlayerAuthInputPacket and packet.client_tick==151 and fault=="changed":
                        seen.clear()
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=17,y=71,z=4),runtime_id=AIR))
                        await seen.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=100 if fault=="budget" else 200,timeout=20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(result.frames,len(frames))
                self.assertEqual((cuts[0].keys,len(cuts[0].owners)),(((-1,4,0),(0,4,0)),1332))
                if fault in (None, "settled"):
                    self.assertEqual((result.reason,len(frames)),("effect_unobserved",175 if fault=="settled" else 166))
                    self.assertEqual((cuts[1].keys,len(cuts[1].owners)),(((1,4,0),),896))
                    self.assertIn(high,driver._watched_owners)
                    self.assertAlmostEqual(frames[149 if fault=="settled" else 140].pos.y,73.62,places=4)
                    self.assertAlmostEqual(frames[-1].pos.y,73.62,places=4)
                    self.assertEqual(frames[-1].move.y,0.)
                    if fault=="settled":
                        # The former synthetic rejection remains explicit for
                        # its old centered-only profile, not a physical verdict.
                        from endpilot._navigation_motion import compile_dry_motion, NoDryMotion
                        from endpilot._navigation_plan import DryRoute
                        cells=((-1,69,3),(-1,69,4))+tuple(
                            (x,68+sum(x>=v for v in (0,2,6))+1,4)
                            for x in range(0,15))
                        with self.assertRaisesRegex(NoDryMotion,"no calibrated rise launch"):
                            compile_dry_motion(DryRoute(cells),(-.5,70.62001037597656,3.5),(0.,0.),
                                               allow_centered_rise=True)
                elif fault=="changed":
                    self.assertEqual((result.reason,len(frames)),("terrain_cell_changed",151))
                else:
                    self.assertEqual(frames,[])
                await bot.close()

    async def test_registered_sand_support_reuses_exact_current_chain_across_cuts(self):
        from test_navigation_dry_contract import sand_reply
        for fault in (None, "missing", "cap", "wrong_cap", "mixed", "wet", "dirty", "unpublished", "changed", "changed_later"):
            with self.subTest(fault=fault):
                area=NearXZGoal((4,18),2)
                bot,wire,_,_,goal=await stock.OwnedDrySessionContracts.make_bot(
                    self,dynamic_goal=(4,18),dynamic_columns=((0,-1),(0,0)) if fault=="unpublished"
                    else ((0,-1),(0,0),(0,1)),near_goal=area,
                    opening_ready=(3.5,73.62001037597656,-.5))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                cuts=[]
                cap=(3,69,5)
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        query=driver._query
                        cuts.append(query)
                        materials={pos:(2754680827 if pos[1]<=69 else 138639715 if pos[1]<=71 else AIR)
                                   if pos[0]==3 else 2150698529 if pos[1]<=74 else AIR
                                   for pos in query.owners}
                        if len(cuts)==1 and fault=="cap":
                            materials[cap]=AIR
                        if len(cuts)==1 and fault=="wrong_cap":
                            materials[cap]=2150698529
                        if len(cuts)==1 and fault=="mixed":
                            materials[(3,70,5)]=1529044762
                        if len(cuts)==1 and fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=69,z=5)))
                        wire.emit(sand_reply(p,SimpleNamespace(query=query,start=(3,72,-1)),depth=1,
                                            plants=materials,
                                            actor=cap if len(cuts)==1 and fault=="missing" else None,
                                            wet=cap if len(cuts)==1 and fault=="wet" else None))
                    elif type(packet) is b.PlayerAuthInputPacket:
                        changed_at = {"changed":1,"changed_later":81}.get(fault)
                        if packet.client_tick==changed_at:
                            target=cap if fault=="changed" else (3,69,18)
                            self.assertIn(target,driver._watched_owners)
                            seen.clear()
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=target[0],y=target[1],z=target[2]),runtime_id=AIR))
                            await seen.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=200,timeout=20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(result.frames,len(frames))
                self.assertEqual((cuts[0].keys,len(cuts[0].owners)),(((0,4,-1),(0,4,0)),1332))
                if fault is None:
                    self.assertEqual((result.reason,len(frames)),("effect_unobserved",105))
                    self.assertEqual((cuts[1].keys,len(cuts[1].owners)),(((0,4,1),),896))
                    self.assertIn(cap,driver._watched_owners)
                    self.assertIn((3,69,18),driver._watched_owners)
                    self.assertAlmostEqual(frames[-1].pos.y,73.62,places=4)
                    self.assertEqual(frames[-1].move.y,0.)
                elif fault in ("changed","changed_later"):
                    self.assertEqual((result.reason,len(frames)),("terrain_cell_changed",1 if fault=="changed" else 81))
                else:
                    self.assertEqual(frames,[])
                await bot.close()


    async def test_second_descent_can_only_finish_in_current_third_cut(self):
        for fault in (None, "early", "missing", "dirty", "unpublished", "changed", "budget", "next_cut"):
            with self.subTest(fault=fault):
                area = NearXZGoal((5,64 if fault == "next_cut" else 48),2)
                columns = ((0,0),(0,1)) if fault == "unpublished" else ((0,0),(0,1),(0,2),(0,3))
                bot,wire,_,_,goal = await stock.OwnedDrySessionContracts.make_bot(
                    self,dynamic_goal=area.position,near_goal=area,opening_ready=READY,
                    dynamic_columns=columns,public_experimental=True)
                p,b = bot.protocol,bot.protocol.binding
                driver = bot._owned_dry_session
                clock = _VirtualInputClock()
                cuts, receipts, handoffs, reads, entries = [], [], [], [], []
                owner, reader = bot.packets._input_owner, bot.packets._reader_task
                seen = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: seen.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    self.assertIs(bot.packets._input_owner,owner)
                    self.assertIs(bot.packets._reader_task,reader)
                    if type(packet) is b.SubChunkRequestPacket:
                        query = driver._query
                        self.assertTrue(all(set(query.keys).isdisjoint(q.keys) for q in cuts))
                        cuts.append(query)
                        reads.append(clock.now_ns)
                        if len(cuts) > 1:
                            previous=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket][-1]
                            handoffs.append(previous.client_tick)
                            self.assertEqual((previous.move.y,previous.pos_delta.x,previous.pos_delta.y,
                                              previous.pos_delta.z),(0.,0.,0.,0.))
                        lip = 32 if fault == "early" else 31
                        solids = {q for q in query.owners if q[1] <= 83-(q[2]>15)-(q[2]>lip)
                                  and not (fault == "missing" and q[1]==81 and q[2]==33)}
                        response = _terrain_reply(p,SimpleNamespace(query=query),solids)
                        receipts.append(p.encode(response))
                        if len(cuts)==3 and fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5,y=81,z=33),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        entries.append(clock.now_ns)
                        if packet.client_tick==162 and fault=="changed":
                            self.assertIn((5,81,33),driver._watched_owners)
                            seen.clear()
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5,y=81,z=33),runtime_id=AIR))
                            await seen.wait()

                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result = await bot.navigate(goal,ticks=180 if fault=="budget" else 400,timeout=30)
                frames = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                expected = 250 if fault is None else 72 if fault=="unpublished" else 162 if fault=="changed" else 161
                self.assertEqual((result.frames,len(frames),result.stand_position),(expected,expected,None),result)
                self.assertEqual(result.status,"unknown")
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                else:
                    self.assertNotEqual(result.reason,"effect_unobserved")
                self.assertEqual([(q.keys,len(q.owners)) for q in cuts],
                    [(((0,5,i),),840 if i==0 else 896) for i in range(2 if fault=="unpublished" else 3)])
                self.assertEqual(handoffs,[72] if fault=="unpublished" else [72,161])
                self.assertEqual([q.client_tick for q in frames],list(range(1,expected+1)))
                if fault is None:
                    self.assertEqual(sum(len(q.owners) for q in cuts),2632)
                    self.assertAlmostEqual(frames[-1].pos.y,83.62,places=4)
                    self.assertTrue(area._contains_column((int(frames[-1].pos.x),int(frames[-1].pos.z))))
                    self.assertEqual((frames[-1].move.y,frames[-1].pos_delta.x,frames[-1].pos_delta.y,
                                      frames[-1].pos_delta.z),(0.,0.,0.,0.))
                    self.assertGreaterEqual(entries[72]-reads[1],200_000_000)
                    self.assertGreaterEqual(entries[161]-reads[2],200_000_000)
                    rows=dict(cuts[0].decode(p,receipts[0]))
                    budget=DryWorkBudget()
                    head=propose_frontier(rows,(cuts[0],),driver.publication.allows,goal,START,READY,(0.,0.),
                        visited=frozenset(),budget=budget,remaining_frames=400,remaining_ns=30_000_000_000)
                    rows.update(cuts[1].decode(p,receipts[1]))
                    middle=propose_frontier(rows,tuple(cuts[:2]),driver.publication.allows,goal,
                        head.route.cells[-1],READY,(0.,0.),visited=frozenset((START,)),budget=budget,
                        remaining_frames=328,remaining_ns=25_000_000_000,terminal=head.frames[-1],
                        forward_history=forward_tail((),head.frames),resume_drop=True)
                    rows.update(cuts[2].decode(p,receipts[2]))
                    last=finish_near_frontier(rows,goal,middle.route.cells[-1],READY,(0.,0.),
                        terminal=middle.frames[-1],forward_history=forward_tail((),head.frames+middle.frames),
                        budget=budget,max_frames=160,resume_drop=True)
                    self.assertEqual(len(last.dependencies),240)
                    self.assertTrue(_route_owners(last.route)<=last.dependencies<=driver._watched_owners)
                    self.assertEqual([p.encode(q) for q in frames],
                        [p.encode(f.packet(p,i)) for i,f in enumerate(head.frames+middle.frames+last.frames,1)])
                await bot.close()
