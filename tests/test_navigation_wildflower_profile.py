"""Grounded +X or +Z contact with stock wildflowers from matched ordinary walks."""

import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_terrain import TerrainFit, dry_calibrated_crossing, fit_roles, fit_standing, standing_box
from endpilot.block_data import _lookup_state_ids
from endpilot.navigation import NearXZGoal, XZGoal
from endpilot._navigation_frontier import finish_near_frontier
from endpilot._navigation_plan import DryWorkBudget
from test_navigation_dry_contract import _VirtualInputClock, sand_reply
import test_navigation_dry_contract as stock

AIR, GRASS, STONE, DIRT, BEDROCK = 3690217760, 3727763636, 2150698529, 2186211206, 4121722107
START, END = (2, -60, 3), (20, -60, 3)
READY = (2.5, -58.37998962402344, 3.5)
LOOK = (0., 0.)
STATES = tuple(_lookup_state_ids("minecraft:wildflowers",
              {"minecraft:cardinal_direction": direction, "growth": growth})[1]
               for direction in ("north", "east", "south", "west") for growth in range(8))


def plain(owners):
    return {pos: ({-64: BEDROCK, -63: DIRT, -62: DIRT, -61: GRASS}.get(pos[1], AIR), None)
            for pos in owners}


def flowers(arm):
    return {(x, START[1], START[2]): (runtime, None)
            for x, runtime in enumerate(STATES[arm*16:(arm+1)*16], START[0]+1)}


class WildflowerProfiles(TestCase):
    def test_exact_states_only_with_grounded_directed_scope(self):
        roles = standing_box(START, END)
        base = plain(roles.owners)
        point = (3, -60, 3)
        self.assertEqual((len(STATES), len(set(STATES))), (32, 32))
        for runtime in STATES:
            with self.subTest(runtime=runtime):
                rows = base | {point: (runtime, None)}
                scope = dry_calibrated_crossing(START, END, rows)
                self.assertEqual(scope, {point})
                self.assertIs(fit_standing(START, point, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
                self.assertIsNot(fit_standing(point, START, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
                self.assertIsNot(fit_standing(point, point, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
                self.assertIsNot(fit_roles(roles, rows), TerrainFit.CLEAR)
        for arm in (0, 1):
            contacts = flowers(arm)
            rows = base | contacts
            self.assertEqual(dry_calibrated_crossing(START, END, rows), contacts.keys())
            self.assertEqual(dry_calibrated_crossing(START, END, rows | {point: (contacts[point][0], AIR)}),
                             contacts.keys())
            for bad in (
                rows | {START: contacts[point]}, rows | {END: contacts[point]},
                rows | {(3, -61, 3): (STONE, None)}, rows | {(20, -61, 3): (STONE, None)},
                rows | {point: (contacts[point][0], STONE)}, rows | {point: (contacts[point][0], 1)},
                rows | {(3,-59,3): contacts[point]}, rows | {(3,-60,4): contacts[point]},
                rows | {point: (1203451821, None), (3,-59,3): (148145250, None)},
                {p:r for p,r in rows.items() if p != (4,-59,3)},
            ):
                self.assertEqual(dry_calibrated_crossing(START, END, bad), frozenset())
            self.assertEqual(dry_calibrated_crossing(END, START, rows), frozenset())
            self.assertEqual(dry_calibrated_crossing(START, (20,-59,3), rows), frozenset())
            self.assertEqual(dry_calibrated_crossing(START, (20,-60,4), rows), frozenset())
            bad = rows | {point: (1, None)}
            bad_scope = dry_calibrated_crossing(START, END, bad)
            self.assertIsNot(fit_standing(START, point, bad, _calibrated_feet=bad_scope), TerrainFit.CLEAR)
            side = (2, -60, 4)
            sideways = plain(standing_box(START, side).owners) | {side: contacts[point]}
            self.assertEqual(dry_calibrated_crossing(START, side, sideways), frozenset())


    def test_composed_opening_uses_directional_body_contacts_not_halo(self):
        start,end=(3,-60,3),(3,-60,9)
        later=(3,-60,5)
        opening,passage=2504505247,3295291654
        halo={(2,-60,2),(3,-60,2),(4,-60,3),(4,-60,4)}
        roles=standing_box(start,end)
        base=plain(roles.owners)
        rows=base|{start:(opening,None),later:(passage,None)}|dict.fromkeys(halo,(passage,None))
        scope=dry_calibrated_crossing(start,end,rows,allow_composed_opening=True)
        self.assertEqual(scope,{start,later})
        self.assertFalse(scope & halo)
        self.assertIs(fit_standing(start,start,rows,_calibrated_feet=scope),TerrainFit.UNKNOWN)
        self.assertIs(fit_standing(start,(3,-60,4),rows,_calibrated_feet=scope,
                                   _calibrated_direction=(0,1)),TerrainFit.CLEAR)
        self.assertIsNot(fit_standing(start,(2,-60,3),rows,_calibrated_feet=scope,
                                      _calibrated_direction=(0,1)),TerrainFit.CLEAR)
        self.assertFalse(dry_calibrated_crossing(start,end,rows))
        for bad in (
                rows|{start:(passage,None)}, rows|{start:(AIR,None)},
                rows|{later:(passage,STONE)}, rows|{(2,-60,2):(passage,STONE)},
                rows|{(3,-61,3):(DIRT,None)}, rows|{(3,-59,5):(passage,None)},
                rows|{(4,-60,4):(3699616834,None)},
                {p:r for p,r in rows.items() if p!=(2,-59,4)},
        ):
            self.assertFalse(dry_calibrated_crossing(start,end,bad,allow_composed_opening=True))
        for target in ((9,-60,3),(3,-59,9),(4,-60,9),(3,-60,1)):
            self.assertFalse(dry_calibrated_crossing(start,target,rows,allow_composed_opening=True))

    def test_second_cardinal_direction_keeps_exact_grass_and_empty_endpoints(self):
        start, end, point = START[::-1], END[::-1], (3,-60,3)
        roles = standing_box(start,end)
        base = plain(roles.owners)
        for runtime in STATES:
            with self.subTest(runtime=runtime):
                rows = base|{point:(runtime,None)}
                scope = dry_calibrated_crossing(start,end,rows)
                self.assertEqual(scope,{point})
                self.assertIs(fit_standing(start,point,rows,_calibrated_feet=scope),TerrainFit.CLEAR)
                self.assertIsNot(fit_standing(point,start,rows,_calibrated_feet=scope),TerrainFit.CLEAR)
                self.assertIsNot(fit_standing(point,point,rows,_calibrated_feet=scope),TerrainFit.CLEAR)
                self.assertIsNot(fit_roles(roles,rows),TerrainFit.CLEAR)
                # The prior north0 singleton exception is +X-only.
                self.assertEqual(dry_calibrated_crossing(start,end,rows|{(3,-61,3):(STONE,None)}),frozenset())
        for arm in (0,1):
            contacts = {pos[::-1]:r for pos,r in flowers(arm).items()}
            rows = base|contacts
            self.assertEqual(dry_calibrated_crossing(start,end,rows),contacts.keys())
            self.assertEqual(dry_calibrated_crossing(start,end,rows|{point:(contacts[point][0],AIR)}),contacts.keys())
            for bad in (
                rows|{start:contacts[point]}, rows|{end:contacts[point]},
                rows|{(3,-61,3):(STONE,None)}, rows|{(3,-61,20):(DIRT,None)},
                rows|{point:(contacts[point][0],STONE)}, rows|{point:(contacts[point][0],1)},
                rows|{(3,-59,3):contacts[point]}, rows|{(4,-60,3):contacts[point]},
                rows|{point:(3699616834,None)}, rows|{point:(1203451821,None),(3,-59,3):(148145250,None)},
                {p:r for p,r in rows.items() if p!=(3,-59,4)},
            ):
                self.assertEqual(dry_calibrated_crossing(start,end,bad,allow_opening=True),frozenset())
            self.assertEqual(dry_calibrated_crossing(end,start,rows),frozenset())
            self.assertEqual(dry_calibrated_crossing(start,(4,-60,20),rows),frozenset())
            self.assertEqual(dry_calibrated_crossing(start,(3,-59,20),rows),frozenset())
            self.assertIsNot(fit_standing(point,(2,-60,3),rows,_calibrated_feet=contacts.keys()),TerrainFit.CLEAR)

    def test_near_wide_detour_cannot_switch_contact_axes(self):
        start, end, point = (3,-60,2), (3,-60,6), (3,-60,4)
        rows = plain((x,y,z) for x in range(1,5) for y in range(-61,-57) for z in range(1,8))
        rows.update({point:(STATES[1],None), (3,-60,3):(STONE,None), (2,-60,5):(STONE,None)})
        self.assertEqual(dry_calibrated_crossing(start,end,rows),{point})
        def finish(view):
            return finish_near_frontier(view,NearXZGoal(end[::2],.1),start,(3.5,-58.37998962402344,2.5),
                                        LOOK,terminal=None,forward_history=(),budget=DryWorkBudget(),
                                        max_frames=160,allow_calibrated_crossing=True)
        # A +Z contact proof cannot be borrowed by the only +X entrance
        # on the wider detour. Without the flower the same path is legal.
        self.assertIsNone(finish(rows))
        clear = finish(rows|{point:(AIR,None)})
        self.assertEqual(clear.route.cells, ((3,-60,2),(2,-60,2),(2,-60,3),(2,-60,4),
                                             (3,-60,4),(3,-60,5),(3,-60,6)))
        self.assertEqual(len(clear.frames),49)

class WildflowerProfileSession(IsolatedAsyncioTestCase):
    async def test_public_near_composes_observed_opening_and_directional_passage(self):
        start=(3,-60,3)
        ready=(3.5,-58.37998962402344,3.5)
        goal=NearXZGoal((3,9),1)
        contacts={start:(2504505247,None),(3,-60,5):(3295291654,None)}
        halo={(2,-60,2),(3,-60,2),(4,-60,3),(4,-60,4)}
        for fault in (None,"dirty","changed","halo_changed","missing","wet","wrong_opening","air_start"):
            with self.subTest(fault=fault):
                bot,wire,_,_,_=await stock.OwnedDrySessionContracts.make_bot(
                    self,opening_ready=ready,near_goal=goal,public_experimental=True)
                driver=bot._owned_dry_session
                p,b=bot.protocol,bot.protocol.binding
                plan=DryActionPlan.from_opening(ready,LOOK,goal)
                rows=plain(plan.read_stages[0].query.owners)
                _,air=plan.compile(p,p.encode(sand_reply(p,plan,depth=1,plants={k:v[0] for k,v in rows.items()})))
                plants=rows|contacts|dict.fromkeys(halo,(3295291654,None))
                if fault in ("wrong_opening","air_start"):
                    plants[start]=(3295291654 if fault=="wrong_opening" else AIR,None)
                response=sand_reply(p,plan,depth=1,plants={k:v[0] for k,v in plants.items()},
                                    actor=(3,-60,5) if fault=="missing" else None,
                                    wet=(4,-60,3) if fault=="wet" else None)
                seen=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:seen.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault=="dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=4,y=-60,z=3),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(contacts.keys()|halo <= driver._watched_owners)
                        if fault in ("changed","halo_changed") and packet.client_tick==1:
                            x,y,z=(3,-60,5) if fault=="changed" else (4,-60,3)
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x,y=y,z=z),runtime_id=AIR))
                            await seen.wait()
                wire.on_send=send
                clock=_VirtualInputClock()
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,ticks=80,timeout=8)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                expected=38 if fault is None else 1 if fault in ("changed","halo_changed") else 0
                expected_frames=air[:expected]
                if fault=="air_start":
                    # The original AIR opening can legally detour around
                    # the direct refused contact line; retain that route.
                    route,expected_frames=plan.compile(p,p.encode(response))
                    self.assertEqual(route.cells,((3,-60,3),(2,-60,3),(2,-60,4),
                        (2,-60,5),(2,-60,6),(2,-60,7),(2,-60,8),(2,-60,9),(3,-60,9)))
                    expected=52
                self.assertEqual((result.frames,result.stand_position),(expected,None))
                self.assertEqual([p.encode(q) for q in inputs],
                    [p.encode(frame.packet(p,i)) for i,frame in enumerate(expected_frames,1)])
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                elif fault in ("changed","halo_changed"):
                    self.assertEqual(result.reason,"terrain_cell_changed")
                await bot.close()

    async def test_public_two_actual_state_sequences_match_air_motion(self):
        for along_z in (False, True):
            end = END[::-1] if along_z else END
            ready = READY[::-1] if along_z else READY
            columns = ((0,0),(0,1)) if along_z else ((0,0),(1,0))
            goal = XZGoal(end[::2])
            for arm, fault in ((0, None), (1, None), (1, "missing"), (1, "wet"), (1, "dirty"), (1, "unknown"), (1, "changed"), (1, "floor_changed")):
                with self.subTest(along_z=along_z, arm=arm, fault=fault):
                    bot, wire, _, _, _ = await stock.OwnedDrySessionContracts.make_bot(
                        self, opening_ready=ready, dynamic_goal=goal.position, dynamic_columns=columns,
                        public_experimental=True)
                    p, b = bot.protocol, bot.protocol.binding
                    driver = bot._owned_dry_session
                    plan = DryActionPlan.from_opening(ready, LOOK, goal)
                    self.assertFalse(plan.stages)
                    self.assertEqual((len(plan.read_stages[0].query.owners), plan.query.keys),
                                     (567, tuple((x,-4,z) for x,z in columns)))
                    materials = plain(plan.query.owners)
                    contacts = {pos[::-1] if along_z else pos:r for pos,r in flowers(arm).items()}
                    air = plan.compile(p, p.encode(sand_reply(p, plan, depth=1,
                                       plants={pos:r[0] for pos,r in materials.items()})))
                    all_rows = materials | contacts
                    if fault == "unknown":
                        all_rows[(3,-60,3)] = (1, None)
                    response = sand_reply(p, plan, depth=1, plants={pos:r[0] for pos,r in all_rows.items()},
                                          actor=(3,-60,3) if fault=="missing" else None,
                                          wet=(3,-60,3) if fault=="wet" else None)
                    observed = asyncio.Event()
                    bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                    async def on_send(packet):
                        if type(packet) is b.SubChunkRequestPacket:
                            if fault == "dirty":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=-60,z=3),runtime_id=AIR))
                            wire.emit(response)
                        elif type(packet) is b.PlayerAuthInputPacket:
                            self.assertTrue(contacts.keys() <= driver._watched_owners)
                            if fault in ("changed", "floor_changed") and packet.client_tick == 1:
                                y, runtime = (-60, AIR) if fault == "changed" else (-61, DIRT)
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=y,z=3),runtime_id=runtime))
                                await observed.wait()

                    wire.on_send = on_send
                    clock = _VirtualInputClock()
                    with (patch.object(bot._session, "clock", clock),
                          patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                          patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                        result = await bot.navigate(goal, ticks=160, timeout=20)
                    inputs = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                    expected = 93 if fault is None else 1 if fault in ("changed", "floor_changed") else 0
                    self.assertEqual((result.status,result.frames,result.stand_position), ("unknown",expected,None))
                    self.assertEqual([p.encode(q) for q in inputs],
                                     [p.encode(f.packet(p,i)) for i,f in enumerate(air[1][:expected],1)])
                    self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                    if fault is None:
                        self.assertEqual(result.reason,"effect_unobserved")
                    elif fault in ("changed", "floor_changed"):
                        self.assertEqual(result.reason,"terrain_cell_changed")
                    else:
                        self.assertNotEqual(result.reason,"effect_unobserved")
                    await bot.close()
