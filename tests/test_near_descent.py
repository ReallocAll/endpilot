"""Local region goals reuse the ordinary, predeclared lower height proof."""
import asyncio
from dataclasses import replace
from math import hypot
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan, _reserve_floor_backing
from endpilot._navigation_terrain import standing_box, fit_standing, TerrainFit
from endpilot._navigation_sections import SectionQuery
from endpilot.navigation import NearXZGoal
from endpilot.protocol import Protocol
import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock, sand_reply

AIR, STONE = 3690217760, 2150698529
READY = (3.5,71.62001037597656,3.5)
LOWER = (3,68,6)


class NearDescentScope(TestCase):
    def test_ordinary_height_band_is_declared_with_original_scope(self):
        p=Protocol(2225)
        for feet,expected in ((70,(68,71)),(66,(65,67)),(65,(65,66))):
            with self.subTest(feet=feet):
                ready=(3.5,feet+1.62001037597656,3.5)
                plan=DryActionPlan.from_opening(ready,(0.,0.),NearXZGoal((3,8),1))
                flat=standing_box(plan.start,plan.target).owners
                first=SectionQuery(flat)
                query,_=_reserve_floor_backing(first,frozenset(pos for pos in flat if pos[1]==feet-1))
                self.assertEqual(plan.extended_upper,77)
                upper=plan._height_owners(plan.extended_upper)
                self.assertEqual(plan.incumbent_query.owners,query.owners|upper)
                self.assertEqual(plan.read_stages[0].required_owners,flat)
                self.assertEqual(p.encode(first.packet(p)),p.encode(plan.query.packet(p)))
                self.assertEqual(plan.height_bounds,expected)
                self.assertEqual(plan.ordinary_owners,plan._height_owners(expected[0])|upper)
                self.assertTrue(plan.ordinary_owners.isdisjoint(plan.sand_extra))
                self.assertEqual(plan.ordinary_owners|plan.sand_extra,plan.incumbent_query.owners)
                self.assertTrue(plan.query.opening_fringe.isdisjoint(plan.incumbent_query.owners))
                self.assertEqual(len(plan.query.opening_fringe),84)
                self.assertLessEqual(len(plan.query.owners),4096)


class NearDescentOwnedContracts(IsolatedAsyncioTestCase):
    async def exercise(self, fixture, fault=None):
        center=10 if fixture=="double" else 8
        goal=NearXZGoal((3,center),1)
        bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
            self,near_goal=goal,opening_ready=READY)
        p,b=bot.protocol,bot.protocol.binding
        driver=bot._owned_dry_session
        stage=plan.read_stages[0]
        self.assertEqual(plan.height_bounds,(68,71))
        self.assertIn(LOWER,plan.ordinary_owners-stage.required_owners)
        # Every typed row in the original registered query is from this synthetic
        # fixed geometry. The locations below the flat band are declared before
        # the original request and not recovered from any later observation.
        def top(z):
            return 69 if fixture=="flat" or z<=4 else 68 if fixture!="double" or z<=7 else 67
        materials={pos:STONE if pos[1]<=top(pos[2]) else AIR for pos in plan.query.owners}
        if fault=="gap":
            materials.update({pos:AIR for pos in materials if pos[2] in (5,6)})
        if fault=="alternate":
            materials[(3,68,center)]=AIR
        reply=sand_reply(p,plan,depth=1,plants=materials,
                         wet=LOWER if fault=="wet" else None,
                         actor=LOWER if fault=="missing" else None)
        rows=stage.query.decode(p,p.encode(reply))
        if fault=="gap":
            self.assertEqual(fit_standing((3,69,center),(3,69,center),rows),TerrainFit.CLEAR)
        old=replace(plan,base_owners=None,height_bounds=None,
                    sand_extra=plan.query.owners-stage.required_owners)
        result_frames=None
        if fixture=="flat":
            old_route,result_frames=old.compile(p,p.encode(reply))
        elif fault in (None,"alternate","changed"):
            route,result_frames=plan.compile(p,p.encode(reply))
            self.assertEqual(route.cells[-1], (3,68,10) if fixture=="double" else
                             (3,69,7 if fault=="alternate" else 8))
            self.assertTrue(goal._contains_column(route.cells[-1][::2]))
            self.assertIn(LOWER,plan.single_dependencies(route))
            self.assertTrue(plan.single_dependencies(route)<=plan.ordinary_owners)
            self.assertEqual(len(result_frames),61 if fixture=="double" else 32 if fault=="alternate" else 43)
        observed=asyncio.Event()
        bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
        clock=_VirtualInputClock()
        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                self.assertEqual(p.encode(packet),p.encode(old.query.packet(p)))
                self.assertIn(LOWER,driver._registered_owners)
                self.assertNotIn(LOWER,driver._watched_owners)
                if fault=="dirty":
                    wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=LOWER[0],y=LOWER[1],z=LOWER[2]),runtime_id=AIR))
                wire.emit(reply)
            elif type(packet) is b.PlayerAuthInputPacket:
                self.assertEqual(LOWER in driver._watched_owners,fixture!="flat")
                if fault=="changed" and packet.client_tick==1:
                    wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=LOWER[0],y=LOWER[1],z=LOWER[2]),runtime_id=AIR))
                    await observed.wait()
        wire.on_send=on_send
        with (patch.object(bot._session,"clock",clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
              patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
            result=await bot.navigate(goal,ticks=160,timeout=20)
        frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
        self.assertEqual(len([q for q in wire.sent if type(q) is b.SubChunkRequestPacket]),1)
        self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,len(frames)))
        if result_frames is not None:
            count=1 if fault=="changed" else len(result_frames)
            self.assertEqual(result.frames,count)
            self.assertEqual(result.reason,"terrain_cell_changed" if fault=="changed" else "effect_unobserved")
            self.assertEqual([p.encode(q) for q in frames],
                             [p.encode(frame.packet(p,i)) for i,frame in enumerate(result_frames[:count],1)])
            if fault!="changed":
                terminal=result_frames[-1]
                self.assertEqual((terminal.effort,terminal.jump_edge,terminal.delta),(0.,0,(0.,0.,0.)))
                z=7 if fault=="alternate" else center
                self.assertLess(hypot(frames[-1].pos.x-3.5,frames[-1].pos.z-z-.5),.12)
        else:
            self.assertEqual(result.frames,0)
            self.assertEqual(result.reason,"geometry_unproven")
        await bot.close()

    async def test_original_flat_packets_ignore_unused_height_observations(self):
        for fault in (None,"dirty","missing","wet"):
            with self.subTest(fault=fault):
                await self.exercise("flat",fault)

    async def test_single_and_double_descent_and_radius_alternative(self):
        for fixture,fault in (("single",None),("double",None),("single","alternate"),("single","changed")):
            with self.subTest(fixture=fixture,fault=fault):
                await self.exercise(fixture,fault)

    async def test_lower_stance_alone_is_not_a_path(self):
        for fault in ("gap","missing","wet","dirty"):
            with self.subTest(fault=fault):
                await self.exercise("single",fault)

    async def test_shallow_valley_requires_complete_ordinary_band_and_calibrated_motion(self):
        cases = (None, "missing", "wet", "dirty", "wide", "signed_boundary")
        for fault in cases:
            with self.subTest(fault=fault):
                y = 65 if fault == "signed_boundary" else 69
                end = 6 if fault == "wide" else 5
                center = end + 5
                goal = NearXZGoal((0, center), 0 if fault == "wide" else 1)
                ready = (.5, y + 1.62001037597656, .5)
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=goal,opening_ready=ready,unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                support=(0,y-2,3)
                grass=3727763636
                materials={pos:grass if pos[1]<=y-1-int(1<pos[2]<=end) else AIR
                           for pos in plan.query.owners}
                reply=sand_reply(p,plan,depth=1,plants=materials,
                                 wet=support if fault=="wet" else None,
                                 actor=support if fault=="missing" else None)
                query=plan.read_stages[0].base_query
                self.assertEqual(p.encode(query.packet(p)),p.encode(plan.query.packet(p)))
                self.assertEqual(support in plan.ordinary_owners, fault!="signed_boundary")
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=support[0],y=support[1],z=support[2])))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(support,driver._watched_owners)
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=160,timeout=20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(len([q for q in wire.sent if type(q) is b.SubChunkRequestPacket]),1)
                self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,len(frames)))
                if fault is None:
                    self.assertEqual((result.reason,result.frames),("effect_unobserved",83))
                    self.assertLess(hypot(frames[-1].pos.x-.5,frames[-1].pos.z-10.5),.12)
                    self.assertAlmostEqual(frames[-1].pos.y,y+1.62,places=4)
                    self.assertEqual(frames[-1].move.y,0.)
                else:
                    self.assertEqual(frames,[])
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()

    async def test_shallow_valley_does_not_reserve_beyond_owner_cap(self):
        goal=NearXZGoal((14,14),0)
        bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
            self,near_goal=goal,opening_ready=(-14.5,70.62001037597656,-14.5),
            unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
        p,b=bot.protocol,bot.protocol.binding
        self.assertEqual(len(plan.query.owners),4096)
        self.assertIsNone(plan.height_bounds)
        lower=plan._height_owners(68)
        self.assertGreater(len(plan.query.owners|lower),4096)
        materials={pos:3727763636 if pos[1]<=68-int(-10<=pos[2]<=-7) else AIR
                   for pos in plan.query.owners}
        reply=sand_reply(p,plan,depth=1,plants=materials)
        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(reply)
        wire.on_send=on_send
        result=await bot.navigate(goal,ticks=160,timeout=20)
        self.assertEqual(result.frames,0)
        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
        self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
        await bot.close()

    async def test_ordinary_height_band_can_finish_at_a_nonmonotone_endpoint(self):
        for fault in (None,"missing","wet","dirty","wide","signed_boundary","budget"):
            with self.subTest(fault=fault):
                y=65 if fault=="signed_boundary" else 69
                goal=NearXZGoal((3,17),1)
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=goal,opening_ready=(3.5,y+1.62001037597656,2.5),
                    unit_columns=((0,0),(0,1)))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                support=(3,y-3,10)
                def top(z):
                    d=z-2
                    return y-1 if d<=2 else y-2 if d<=6 else y-3 if d<=(12 if fault=="wide" else 11) else y-2
                materials={pos:3727763636 if pos[1]<=top(pos[2]) else AIR for pos in plan.query.owners}
                reply=sand_reply(p,plan,depth=1,plants=materials,
                                 wet=support if fault=="wet" else None,
                                 actor=support if fault=="missing" else None)
                query=plan.read_stages[0].base_query
                self.assertEqual(p.encode(query.packet(p)),p.encode(plan.query.packet(p)))
                self.assertEqual(support in plan.ordinary_owners, fault!="signed_boundary")
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=support[0],y=support[1],z=support[2])))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(support,driver._watched_owners)
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=5 if fault=="budget" else 160,timeout=20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(len([q for q in wire.sent if type(q) is b.SubChunkRequestPacket]),1)
                self.assertEqual((result.status,result.stand_position,result.frames),("unknown",None,len(frames)))
                if fault is None:
                    self.assertEqual((result.reason,result.frames),("effect_unobserved",116))
                    self.assertLess(hypot(frames[-1].pos.x-3.5,frames[-1].pos.z-17.5),.12)
                    self.assertAlmostEqual(frames[-1].pos.y,y+.62,places=4)
                    self.assertEqual(frames[-1].move.y,0.)
                    from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
                    budget=DryWorkBudget()
                    route,expected=plan.compile(p,p.encode(reply),work_budget=budget)
                    short=DryWorkBudget(2048-budget.remaining-1)
                    with self.assertRaisesRegex(NoDryRoute,"planning_budget"):
                        plan.compile(p,p.encode(reply),work_budget=short)
                    self.assertEqual(short.remaining,0)
                    self.assertEqual(sorted(set(cell[1] for cell in route.cells)),[67,68,69])
                    self.assertEqual(tuple(b[1]-a[1] for a,b in zip(route.cells,route.cells[1:])
                                           if a[1]!=b[1]),(-1,-1,1))
                    self.assertEqual([p.encode(q) for q in frames],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(expected,1)])
                else:
                    self.assertEqual(frames,[])
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()

    async def test_local_ordinary_rises_use_only_the_original_signed_sections(self):
        from bisect import bisect_left

        for fault in (None, "three", "missing", "wet", "dirty", "launch", "signed_boundary", "budget"):
            with self.subTest(fault=fault):
                y = 75 if fault == "signed_boundary" else 69
                lips, center = ((1, 5, 8), 11) if fault == "three" else (
                    ((1, 4, 7, 10), 13) if fault == "launch" else ((1, 5, 8, 11), 14))
                goal = NearXZGoal((3, center), 1)
                bot, wire, plan, _, _ = await stock.OwnedDrySessionContracts.make_bot(
                    self, near_goal=goal, opening_ready=(3.5, y + 1.62001037597656, -.5),
                    unit_columns=((0, -1), (0, 0)))
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                high = (3, y + 6, 13)
                support = (3, y + 3, 13)
                materials = {pos: 3727763636 if pos[1] <= y - 1 + bisect_left(lips, pos[2]) else AIR
                             for pos in plan.query.owners}
                reply = sand_reply(p, plan, depth=1, plants=materials,
                                   wet=support if fault == "wet" else None,
                                   actor=high if fault == "missing" else None)
                query = plan.read_stages[0].base_query
                self.assertEqual(p.encode(query.packet(p)), p.encode(plan.query.packet(p)))
                if fault == "signed_boundary":
                    self.assertNotIn(high, plan.query.owners)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault == "dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=high[0], y=high[1], z=high[2])))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket and fault is None:
                        self.assertIn(high, driver._watched_owners)

                wire.on_send = on_send
                clock = _VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=80 if fault == "budget" else 160, timeout=20)
                frames = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent), 1)
                self.assertEqual((result.status, result.stand_position, result.frames),
                                 ("unknown", None, len(frames)))
                if fault in (None, "three"):
                    self.assertEqual((result.reason, len(frames)),
                                     ("effect_unobserved", 119 if fault == "three" else 152))
                    self.assertAlmostEqual(frames[-1].pos.y, y + len(lips) + 1.62, places=4)
                    self.assertEqual(frames[-1].move.y, 0.)
                else:
                    self.assertEqual(frames, [])
                    self.assertNotEqual(result.reason, "effect_unobserved")
                await bot.close()

    async def test_centered_original_aligned_rise_needs_no_lower_runway(self):
        from endpilot._navigation_frontier import _route_owners
        from endpilot._navigation_motion import compile_dry_motion, NoDryMotion
        from endpilot._navigation_plan import DryRoute
        goal = NearXZGoal((5,11),1)
        ready = (5.5,72.62001037597656,5.5)
        source, support, roof = (5,71,5), (5,71,6), (5,74,6)
        expected = (source, *tuple((5,72,z) for z in range(6,12)))
        for fault in ("air", "grass", "wet", "missing", "roof", "dirty", "changed"):
            with self.subTest(fault=fault):
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=goal,opening_ready=ready,unit_columns=((0,0),))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                materials={pos:3727763636 if pos[1] <= (70 if pos[2]<=5 else 71) else AIR
                           for pos in plan.query.owners}
                raw_air=p.encode(sand_reply(p,plan,depth=1,plants=materials))
                route,model=plan.compile(p,raw_air,max_frames=80)
                self.assertEqual((route.cells,len(model),len(_route_owners(route))),(expected,57,117))
                self.assertEqual(tuple(f.jump_edge for f in model if f.jump_edge),(1,-1))
                self.assertFalse(any(f.effort for f in model[:11]))
                self.assertEqual((model[-1].effort,model[-1].delta),(0.,(0.,0.,0.)))
                with self.assertRaises(NoDryMotion):
                    compile_dry_motion(route,ready,(0.,-90.),allow_centered_rise=True)
                with self.assertRaises(NoDryMotion):
                    compile_dry_motion(DryRoute((source,(6,72,5),(7,72,5))),ready,(0.,-90.),
                                       allow_centered_rise=True)
                if fault != "air":
                    materials[source]=2827903781  # already supported dry ordinary grass feet
                if fault=="roof":
                    materials[roof]=STONE
                reply=sand_reply(p,plan,depth=1,plants=materials,
                                 actor=support if fault=="missing" else None,
                                 wet=support if fault=="wet" else None)
                changed=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: changed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)
                def change():
                    wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=5,y=71,z=6),runtime_id=AIR))
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            change()
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(_route_owners(route)<=driver._watched_owners)
                        if fault=="changed" and packet.client_tick==1:
                            change()
                            await changed.wait()
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=80,timeout=10)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                count=57 if fault in ("air","grass") else 1 if fault=="changed" else 0
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",count,None))
                self.assertEqual([p.encode(q) for q in frames],[p.encode(f.packet(p,i)) for i,f in enumerate(model[:count],1)])
                if count:
                    self.assertEqual(result.reason,"effect_unobserved" if count==57 else "terrain_cell_changed")
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                await bot.close()

    async def test_original_right_angle_rise_reuses_centered_launch(self):
        from endpilot._navigation_frontier import _route_owners
        from endpilot._navigation_motion import compile_dry_motion, NoDryMotion
        from endpilot._navigation_plan import DryRoute
        ready = (3.5,70.62001037597656,3.5)
        source = (3,69,3)
        for dx in (-1,1):
            goal = NearXZGoal((3+dx,7),1)
            support = (3+dx,69,3)
            expected = (source,*tuple((3+dx,70,z) for z in range(3,8)))
            for fault in ("ordinary", "missing", "wet", "roof", "dirty", "changed", "budget"):
                with self.subTest(dx=dx,fault=fault):
                    bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                        self,near_goal=goal,opening_ready=ready,unit_columns=((0,0),))
                    p,b=bot.protocol,bot.protocol.binding
                    driver=bot._owned_dry_session
                    floor={(3,68,3),*((3+dx,69,z) for z in range(3,8))}
                    materials={pos:3727763636 if pos in floor else AIR for pos in plan.query.owners}
                    route,model=plan.compile(p,p.encode(sand_reply(p,plan,depth=1,plants=materials)),max_frames=80)
                    self.assertEqual((route.cells,len(model),len(_route_owners(route))),(expected,52,105))
                    self.assertEqual(tuple(f.jump_edge for f in model if f.jump_edge),(1,-1))
                    self.assertTrue(all(not f.effort for f in model[:11]))
                    self.assertEqual((model[-1].effort,model[-1].delta),(0.,(0.,0.,0.)))
                    self.assertTrue(all(f.look==(0.,90. if dx<0 else -90.) for f in model[4:11]))
                    with self.assertRaises(NoDryMotion):
                        compile_dry_motion(route,ready,(0.,0.),allow_centered_rise=True)
                    with self.assertRaises(NoDryMotion):
                        compile_dry_motion(route,ready,(0.,90. if dx<0 else -90.),
                                           allow_centered_rise=True,turn_opening_rise=True)
                    reverse=DryRoute((source,(3,70,2),(3,70,1)))
                    with self.assertRaises(NoDryMotion):
                        compile_dry_motion(reverse,ready,(0.,0.),allow_centered_rise=True,turn_opening_rise=True)
                    with self.assertRaises(NoDryMotion):
                        compile_dry_motion(route,(3.6,ready[1],3.5),(0.,0.),
                                           allow_centered_rise=True,turn_opening_rise=True)
                    if fault=="roof":
                        materials[(3+dx,72,3)]=STONE
                    reply=sand_reply(p,plan,depth=1,plants=materials,
                                     actor=support if fault=="missing" else None,
                                     wet=support if fault=="wet" else None)
                    changed=asyncio.Event()
                    bot.packets.subscribe_raw(lambda raw: changed.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                    def change():
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=support[0],y=support[1],z=support[2]),runtime_id=AIR))
                    async def send(packet):
                        if type(packet) is b.SubChunkRequestPacket:
                            if fault=="dirty":
                                change()
                            wire.emit(reply)
                        elif type(packet) is b.PlayerAuthInputPacket:
                            self.assertTrue(_route_owners(route)<=driver._watched_owners)
                            if fault=="changed" and packet.client_tick==1:
                                change()
                                await changed.wait()
                    wire.on_send=send
                    clock=_VirtualInputClock()
                    with (patch.object(bot._session,"clock",clock),
                          patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                          patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                        result=await bot.navigate(goal,ticks=10 if fault=="budget" else 80,timeout=10)
                    frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                    count=52 if fault=="ordinary" else 1 if fault=="changed" else 0
                    self.assertEqual((result.status,result.frames,result.stand_position),("unknown",count,None))
                    self.assertEqual([p.encode(q) for q in frames],[p.encode(f.packet(p,i)) for i,f in enumerate(model[:count],1)])
                    if count:
                        self.assertEqual(result.reason,"effect_unobserved" if count==52 else "terrain_cell_changed")
                    self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                    await bot.close()

    async def test_centered_rise_after_perpendicular_flat_approach(self):
        for fault in (None, "missing", "dirty", "wet", "budget"):
            with self.subTest(fault=fault):
                goal = NearXZGoal((3,1),1)
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=goal,opening_ready=(.5,70.62001037597656,.5),
                    unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                support=(1,69,1)
                materials={pos:3727763636 if pos[1] <= (68 if pos[0]<=0 else 69) else AIR
                           for pos in plan.query.owners}
                reply=sand_reply(p,plan,depth=1,plants=materials,
                                 actor=support if fault=="missing" else None,
                                 wet=support if fault=="wet" else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=1,y=69,z=1)))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(support,driver._watched_owners)
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=10 if fault=="budget" else 160,timeout=20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                self.assertEqual(result.frames,len(frames))
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                    self.assertAlmostEqual(frames[-1].pos.y,71.62,places=4)
                    self.assertEqual(frames[-1].move.y,0.)
                    route,compiled=plan.compile(p,p.encode(reply))
                    self.assertEqual(route.cells[:3],((0,69,0),(0,69,1),(1,70,1)))
                    self.assertEqual([p.encode(q) for q in frames],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(compiled,1)])
                    self.assertEqual(len(frames),54)
                    from endpilot._navigation_motion import compile_dry_motion, NoDryMotion
                    from endpilot._navigation_plan import DryRoute
                    with self.assertRaisesRegex(NoDryMotion, "same-heading"):
                        compile_dry_motion(route,plan.ready,plan.look)
                    direct=DryRoute(((0,69,0),(1,70,0),(2,70,0)))
                    with self.assertRaises(NoDryMotion):
                        compile_dry_motion(direct,plan.ready,plan.look,allow_centered_rise=True)
                else:
                    self.assertEqual(frames,[])
                await bot.close()

    async def test_centered_opening_composes_with_later_ordinary_rises(self):
        for fault in (None, "missing", "dirty", "wet", "launch", "budget"):
            with self.subTest(fault=fault):
                goal = NearXZGoal((5,1),1)
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=goal,opening_ready=(.5,70.62001037597656,.5),
                    unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                support=(3,70,1)
                edge=4 if fault=="launch" else 3
                materials={pos:3727763636 if pos[1] <= (68 if pos[0]<=0 else 69 if pos[0]<edge else 70) else AIR
                           for pos in plan.query.owners}
                self.assertEqual(len(plan.incumbent_query.owners),512)
                self.assertEqual(len(plan.query.opening_fringe),52)
                self.assertEqual(len(plan._height_owners(71)),192)
                reply=sand_reply(p,plan,depth=1,plants=materials,
                                 actor=support if fault=="missing" else None,
                                 wet=support if fault=="wet" else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertEqual(p.encode(packet),p.encode(plan.read_stages[0].base_query.packet(p)))
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=70,z=1)))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(support,driver._watched_owners)
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=40 if fault=="budget" else 160,timeout=20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                self.assertEqual(result.frames,len(frames))
                if fault is None:
                    self.assertEqual((result.reason,len(frames)),("effect_unobserved",78))
                    self.assertAlmostEqual(frames[-1].pos.y,72.62,places=4)
                    self.assertEqual(frames[-1].move.y,0.)
                    route,compiled=plan.compile(p,p.encode(reply))
                    self.assertEqual(route.cells,((0,69,0),(0,69,1),(1,70,1),(2,70,1),
                                                  (3,71,1),(4,71,1),(5,71,1)))
                    self.assertEqual([p.encode(q) for q in frames],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(compiled,1)])
                    from endpilot._navigation_motion import compile_dry_motion, NoDryMotion
                    from endpilot._navigation_plan import DryRoute
                    second=DryRoute(((0,69,0),(0,69,1),(1,70,1),(2,70,1),(2,71,2),(2,71,3)))
                    with self.assertRaisesRegex(NoDryMotion,"same-heading"):
                        compile_dry_motion(second,plan.ready,plan.look,allow_centered_rise=True)
                else:
                    self.assertEqual(frames,[])
                await bot.close()

    async def test_ordinary_multi_rise_can_reuse_a_continuously_settled_launch(self):
        from bisect import bisect_left
        for fault in (None, "missing", "dirty", "wet", "budget", "reentry", "too_many"):
            with self.subTest(fault=fault):
                lips, center = (((4,7,10),13) if fault=="reentry" else
                                ((4,7,10,13),16) if fault=="too_many" else ((4,7),10))
                goal=NearXZGoal((3,center),1)
                bot,wire,plan,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,near_goal=goal,opening_ready=(3.5,70.62001037597656,2.5),
                    unit_columns=((0,0),(0,1)))
                p,b=bot.protocol,bot.protocol.binding
                driver=bot._owned_dry_session
                support=(3,70,8)
                materials={pos:3727763636 if pos[1] <= 68+bisect_left(lips,pos[2]) else AIR
                           for pos in plan.query.owners}
                reply=sand_reply(p,plan,depth=1,plants=materials,
                                 actor=support if fault=="missing" else None,
                                 wet=support if fault=="wet" else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertEqual(p.encode(packet),p.encode(plan.read_stages[0].base_query.packet(p)))
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=70,z=8)))
                        wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn(support,driver._watched_owners)
                wire.on_send=on_send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=40 if fault=="budget" else 160,timeout=20)
                frames=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                self.assertEqual(result.frames,len(frames))
                if fault is None:
                    self.assertEqual((result.reason,len(frames)),("effect_unobserved",94))
                    self.assertAlmostEqual(frames[-1].pos.y,72.62,places=4)
                    self.assertEqual(frames[-1].move.y,0.)
                    route,compiled=plan.compile(p,p.encode(reply))
                    self.assertEqual([p.encode(q) for q in frames],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(compiled,1)])
                    from endpilot._navigation_motion import compile_dry_motion, NoDryMotion
                    with self.assertRaisesRegex(NoDryMotion,"no calibrated rise launch"):
                        compile_dry_motion(route,plan.ready,plan.look)
                else:
                    self.assertEqual(frames,[])
                await bot.close()
