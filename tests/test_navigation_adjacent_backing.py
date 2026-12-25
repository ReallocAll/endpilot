"""Adjacent backing-only read on the existing selected SDK session."""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan, NeedSandBacking, SandPathRead
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot._navigation_sand import adjacent_sand_need, prove_sand_backing, UnprovedSand
from endpilot._navigation_sections import SectionQuery
from endpilot._navigation_terrain import standing_box
from endpilot.client_clock import TICK_PERIOD_NS
from endpilot.navigation import NearXZGoal, XZGoal
import test_navigation_dry_contract as dry_contract
from test_navigation_dry_contract import _VirtualInputClock, sand_reply

_AIR = (3690217760, None)
_SAND = (138639715, None)


class AdjacentBackingContracts(IsolatedAsyncioTestCase):
    make_bot = dry_contract.OwnedDrySessionContracts.make_bot
    cancel_task = dry_contract.OwnedDrySessionContracts.cancel_task

    async def test_adjacent_backing_before_any_input(self):
        cells = tuple((3, 84, z) for z in range(3, 7))
        for fault in (None, "ordinary", "missing_prefix", "missing_backing",
                      "dirty_prefix", "dirty_backing", "changed_prefix",
                      "old_duplicate", "new_duplicate", "ambiguous", "early_second",
                      "publication_lost", "publication_lost_during_read", "correction", "cancelled",
                      "frame_budget", "time_budget", "late_second",
                      "partial_reply", "duplicate_offsets", "foreign_center"):
            with self.subTest(fault=fault):
                bot, wire, plan, ordinary_reply, goal = await self.make_bot(
                    unit_route=cells, xz_height=True)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                reader, owner = bot.packets._reader_task, bot.packets._input_owner
                clock = _VirtualInputClock()
                cuts, entered = [], []
                first_reply = second_reply = None
                second_started = asyncio.Event()
                prefix = (3, 80, 4)
                backing = (3, 78, 4)

                async def on_send(packet):
                    nonlocal first_reply, second_reply
                    self.assertIs(bot.packets._reader_task, reader)
                    self.assertIs(bot.packets._input_owner, owner)
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                        query = driver._query
                        self.assertTrue(driver.publication.allows(query))
                        self.assertEqual(p.encode(packet), p.encode(query.packet(p)))
                        cuts.append(query)
                        if len(cuts) == 1:
                            first_reply = (ordinary_reply if fault == "ordinary" else
                                           sand_reply(p, SimpleNamespace(query=query, start=plan.start),
                                                      unsupported=prefix if fault == "missing_prefix" else None))
                            if fault == "dirty_prefix":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=80, z=4)), first_reply)
                            elif fault == "early_second":
                                # A same-column lower reply before the
                                # matching request is not fresh evidence.
                                fake_query = SectionQuery(frozenset({(3, 78, 4)}))
                                early = sand_reply(p, SimpleNamespace(query=fake_query, start=plan.start))
                                wire.emit(first_reply, early)
                            elif fault == "publication_lost":
                                wire.emit(first_reply, b.NetworkChunkPublisherUpdatePacket(
                                    position=b.BlockPos(x=1024, y=84, z=1024), radius=0))
                            else:
                                wire.emit(first_reply)
                        else:
                            self.assertEqual(len(cuts), 2)
                            self.assertEqual(query.center, cuts[0].center)
                            self.assertNotEqual(query.offsets, cuts[0].offsets)
                            self.assertTrue(set(query.keys).isdisjoint(cuts[0].keys))
                            self.assertIn(prefix, driver._watched_owners)
                            self.assertIn(backing, driver._registered_owners)
                            self.assertNotIn(backing, driver._watched_owners)
                            self.assertFalse(driver._backing_ready)
                            second = sand_reply(p, SimpleNamespace(query=query, start=plan.start),
                                                unsupported=backing if fault == "missing_backing" else None)
                            second_reply = second
                            second_started.set()
                            if fault == "cancelled":
                                return
                            if fault == "late_second":
                                # Test-only remaining deadline after a valid
                                # second response; 24 frames need 1.2 seconds.
                                driver._deadline = asyncio.get_running_loop().time() + .75
                            if fault in ("dirty_backing", "changed_prefix"):
                                x, y, z = backing if fault == "dirty_backing" else prefix
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=y, z=z)), second)
                            elif fault == "old_duplicate":
                                wire.emit(first_reply, second)
                            elif fault == "new_duplicate":
                                wire.emit(second, second)
                            elif fault == "ambiguous":
                                entry = second.sub_chunk_data[0]
                                entry.sub_chunk_pos_offset = b.SubChunkPacket.SubChunkPosOffset(x=0, y=3, z=0)
                                second.sub_chunk_data = [entry]
                                wire.emit(second)
                            elif fault == "partial_reply":
                                second.sub_chunk_data = []
                                wire.emit(second)
                            elif fault == "duplicate_offsets":
                                entry = second.sub_chunk_data[0]
                                second.sub_chunk_data = [entry, entry]
                                wire.emit(second)
                            elif fault == "foreign_center":
                                # Same absolute section key, wrong original
                                # request center and relative offset.
                                second.center_pos = b.SubChunkPos(x=0, y=1, z=0)
                                entry = second.sub_chunk_data[0]
                                entry.sub_chunk_pos_offset = b.SubChunkPacket.SubChunkPosOffset(x=0, y=3, z=0)
                                second.sub_chunk_data = [entry]
                                wire.emit(second)
                            elif fault == "publication_lost_during_read":
                                wire.emit(b.NetworkChunkPublisherUpdatePacket(
                                    position=b.BlockPos(x=1024, y=84, z=1024), radius=0), second)
                            elif fault == "correction":
                                wire.emit(b.CorrectPlayerMovePredictionPacket(), second)
                            else:
                                wire.emit(second)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        entered.append(clock.now_ns)
                        if fault != "ordinary":
                            self.assertEqual(len(cuts), 2)
                            self.assertTrue(driver._backing_ready)
                            self.assertIn(backing, driver._watched_owners)
                            self.assertIn(prefix, driver._watched_owners)
                            if packet.client_tick == 1:
                                known = dict(cuts[0].decode(p, p.encode(first_reply)))
                                known.update(cuts[1].decode(p, p.encode(second_reply)))
                                proof = prove_sand_backing(standing_box(plan.start, plan.target), known,
                                                           registered=frozenset(driver._registered_owners))
                                self.assertEqual(len(proof.dependencies), 108)
                                self.assertTrue(proof.dependencies <= driver._watched_owners)

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    if fault == "cancelled":
                        task = asyncio.create_task(bot.navigate(goal, timeout=5))
                        self.addAsyncCleanup(self.cancel_task, task)
                        await asyncio.wait_for(second_started.wait(), 2)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        late = sand_reply(p, SimpleNamespace(query=cuts[1], start=plan.start))
                        wire.emit(late)
                        await asyncio.sleep(0)
                        result = None
                    else:
                        result = await bot.navigate(goal, ticks=8 if fault == "frame_budget" else 160,
                                                    timeout=1 if fault == "time_budget" else 5)
                expected = 24 if fault in (None, "ordinary") else 0
                inputs = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual(len(inputs), expected)
                self.assertEqual([q.client_tick for q in inputs], list(range(1, expected + 1)))
                self.assertTrue(all(b-a >= TICK_PERIOD_NS for a, b in zip(entered, entered[1:])))
                count = 1 if fault in ("ordinary", "missing_prefix", "dirty_prefix",
                                       "early_second", "publication_lost", "frame_budget", "time_budget") else 2
                self.assertEqual(len(cuts), count)
                self.assertLessEqual(len(driver._registered_owners), 4096)
                if result is not None:
                    self.assertEqual((result.status, result.frames, result.stand_position),
                                     ("unknown", expected, None))
                    if fault in (None, "ordinary"):
                        self.assertEqual(result.reason, "effect_unobserved")
                        _, ordinary_frames = plan.compile(p, p.encode(ordinary_reply))
                        self.assertEqual([p.encode(q) for q in inputs],
                                         [p.encode(f.packet(p, i)) for i, f in enumerate(ordinary_frames, 1)])
                    elif fault in ("old_duplicate", "new_duplicate", "ambiguous", "early_second",
                                   "changed_prefix", "correction", "publication_lost", "publication_lost_during_read",
                                   "partial_reply", "duplicate_offsets", "foreign_center"):
                        self.assertEqual(result.reason, {
                            "old_duplicate": "terrain_receipt_replaced", "new_duplicate": "terrain_receipt_replaced",
                            "ambiguous": "terrain_receipt_replaced", "early_second": "terrain_receipt_replaced",
                            "partial_reply": "terrain_receipt_replaced", "duplicate_offsets": "terrain_receipt_replaced",
                            "foreign_center": "terrain_receipt_replaced",
                            "changed_prefix": "terrain_cell_changed", "correction": "navigation_prediction_corrected",
                            "publication_lost": "terrain_publication_lost",
                            "publication_lost_during_read": "terrain_publication_lost"}[fault])
                    elif fault == "late_second":
                        self.assertEqual(result.reason, "sand_backing_time_budget")
                    else:
                        self.assertNotEqual(result.reason, "effect_unobserved")
                self.assertIs(bot.packets._input_owner, bot._movement._input_owner)
                self.assertEqual((await bot.navigate(goal)).reason, "owned_navigation_retired")
                await bot.close()


    async def test_near_goal_uses_adjacent_backing_only_as_final_center_fallback(self):
        opening = (.5, 68.62001037597656, .5)
        prefix, backing = (0, 64, 2), (0, 63, 2)
        for fault in (None, "ordinary_edge", "shallow_edge", "missing", "wet", "dirty",
                      "changed", "late_second", "nonaxial"):
            with self.subTest(fault=fault):
                goal = NearXZGoal((1, 4) if fault == "nonaxial" else (0, 4), 1)
                bot, wire, plan, _, _ = await self.make_bot(near_goal=goal, opening_ready=opening,
                    unit_columns=((-1,-1),(-1,0),(0,-1),(0,0)))
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                clock = _VirtualInputClock()
                cuts = []
                if fault == "ordinary_edge":
                    first = dry_contract.dry_reply(p, plan, obstacle=plan.target)
                else:
                    first = sand_reply(p, plan, depth=1 if fault == "shallow_edge" else 3,
                                       plants={plan.target: dry_contract._STONE} if fault == "shallow_edge" else None)
                raw = p.encode(first)
                if fault in ("ordinary_edge", "shallow_edge"):
                    route, frames = plan.compile(p, raw, allow_adjacent_backing=True)
                    self.assertNotEqual(route.cells[-1][::2], goal.position)
                    self.assertTrue(goal._contains_column(route.cells[-1][::2]))
                    expected_cut = None
                elif fault == "nonaxial":
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p, raw, allow_adjacent_backing=True)
                    frames, expected_cut = (), None
                else:
                    # The existing exact center contract and its boundary
                    # remain the only source of additional query authority.
                    with self.assertRaises(NoDryRoute):
                        plan.compile(p, raw)
                    with self.assertRaises(NeedSandBacking) as needed:
                        plan.compile(p, raw, allow_adjacent_backing=True)
                    read = needed.exception.read
                    exact = DryActionPlan.from_opening(opening, (0.,0.), XZGoal(goal.position))
                    with self.assertRaises(NeedSandBacking) as exact_needed:
                        exact.compile(p, raw, allow_adjacent_backing=True)
                    self.assertEqual(read, exact_needed.exception.read)
                    expected_cut = read.query
                    second = sand_reply(p, SimpleNamespace(query=expected_cut, start=plan.start), depth=3)
                    route, frames, _ = plan.compile_backed(p, raw, read, p.encode(second), max_frames=160,
                        dirty=frozenset(), work_budget=DryWorkBudget())
                    self.assertEqual((route, frames), exact.compile_backed(p, raw, read, p.encode(second),
                        max_frames=160, dirty=frozenset(), work_budget=DryWorkBudget())[:2])
                    self.assertEqual((len(frames), len(route.sand_dependencies)), (29,84))
                    self.assertEqual(route.cells[-1][::2], goal.position)
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                        query = driver._query
                        cuts.append(query)
                        if len(cuts) == 1:
                            self.assertEqual(query, plan.query)
                            wire.emit(first)
                        else:
                            self.assertEqual((len(cuts), query), (2, expected_cut))
                            self.assertIn(prefix, driver._watched_owners)
                            self.assertIn(backing, driver._registered_owners)
                            self.assertFalse(driver._backing_ready)
                            reply = sand_reply(p, SimpleNamespace(query=query,start=plan.start), depth=3,
                                unsupported=backing if fault == "missing" else None,
                                wet=backing if fault == "wet" else None)
                            if fault == "dirty":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=63,z=2)),reply)
                            else:
                                if fault == "late_second":
                                    driver._deadline = asyncio.get_running_loop().time() + .75
                                wire.emit(reply)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        if expected_cut is not None:
                            self.assertTrue(driver._backing_ready)
                            self.assertTrue(route.sand_dependencies <= driver._watched_owners)
                        if fault == "changed" and packet.client_tick == 1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=63,z=2)))
                            await observed.wait()

                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=5)
                count = (len(frames) if fault in (None,"ordinary_edge","shallow_edge")
                         else 1 if fault == "changed" else 0)
                self.assertEqual((result.status,result.frames,result.stand_position), ("unknown",count,None))
                self.assertEqual(cuts, [plan.query] if expected_cut is None else [plan.query,expected_cut])
                self.assertEqual([p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(frames[:count],1)])
                if fault in (None,"ordinary_edge","shallow_edge"):
                    self.assertEqual(result.reason,"effect_unobserved")
                elif fault == "late_second":
                    self.assertEqual(result.reason,"sand_backing_time_budget")
                elif fault == "changed":
                    self.assertEqual(result.reason,"terrain_cell_changed")
                await bot.close()


    async def test_bottom_of_section_side_halo_uses_existing_backing_read(self):
        opening=(3.5,66.62001037597656,3.5)
        goal=NearXZGoal((3,7),1)
        side=(2,65,5); cap=(2,61,5)
        for fault in (None, "missing", "wet", "dirty_prefix", "changed_prefix", "changed"):
            with self.subTest(fault=fault):
                bot,wire,plan,_,_=await self.make_bot(near_goal=goal,opening_ready=opening,
                                                    unit_columns=((0,0),))
                p,b=bot.protocol,bot.protocol.binding; driver=bot._owned_dry_session
                self.assertEqual(plan.sand_extra,frozenset())
                first=sand_reply(p,plan,depth=3,plants={side:_SAND[0]})
                raw=p.encode(first)
                with self.assertRaises(NoDryRoute):
                    plan.compile(p,raw)
                with self.assertRaises(NeedSandBacking) as needed:
                    plan.compile(p,raw,allow_adjacent_backing=True)
                read=needed.exception.read
                self.assertEqual(read.query.keys,((0,3,0),))
                self.assertIn(side,read.known)
                self.assertIn(cap,read.query.owners)
                self.assertTrue(set(read.query.keys).isdisjoint(plan.query.keys))
                second=sand_reply(p,SimpleNamespace(query=read.query,start=plan.start),depth=3,
                                  unsupported=cap if fault=="missing" else None,
                                  wet=cap if fault=="wet" else None)
                if fault in (None,"changed"):
                    route,frames,_=plan.compile_backed(p,raw,read,p.encode(second),max_frames=160,
                                                       dirty=frozenset(),work_budget=DryWorkBudget())
                    self.assertIn(side,route.sand_dependencies)
                    self.assertIn(cap,route.sand_dependencies)
                    self.assertTrue(goal._contains_column(route.cells[-1][::2]))
                    self.assertEqual((frames[-1].effort,frames[-1].delta),(0.,(0.,0.,0.)))
                cuts=[]; clock=_VirtualInputClock(); updated=asyncio.Event()
                bot.packets.subscribe_raw(lambda raw:updated.set() if raw.packet_id==b.UpdateBlockPacket.ID else None)
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                        cuts.append(driver._query)
                        if len(cuts)==1:
                            self.assertEqual(cuts[0],plan.query)
                            if fault=="dirty_prefix":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=2,y=65,z=5),runtime_id=_AIR[0]),first)
                            else:
                                wire.emit(first)
                        else:
                            self.assertEqual((len(cuts),cuts[-1]),(2,read.query))
                            self.assertIn(side,driver._watched_owners)
                            self.assertIn(cap,driver._registered_owners)
                            self.assertFalse(driver._backing_ready)
                            if fault=="changed_prefix":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=2,y=65,z=5),runtime_id=_AIR[0]),second)
                            else:
                                wire.emit(second)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(driver._backing_ready)
                        self.assertIn(side,driver._watched_owners)
                        self.assertIn(cap,driver._watched_owners)
                        if fault=="changed" and packet.client_tick==1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=2,y=61,z=5),runtime_id=_AIR[0]))
                            await updated.wait()
                wire.on_send=on_send
                with (patch.object(bot._session,"clock",clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns",new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep",new=clock.sleep)):
                    result=await bot.navigate(goal,timeout=5)
                inputs=[q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                count=len(frames) if fault is None else 1 if fault=="changed" else 0
                self.assertEqual((result.status,result.frames,result.stand_position),("unknown",count,None))
                self.assertEqual(len(cuts),1 if fault=="dirty_prefix" else 2)
                self.assertLessEqual(len(driver._registered_owners),4096)
                if fault in (None,"changed"):
                    self.assertEqual(result.reason,"effect_unobserved" if fault is None else "terrain_cell_changed")
                    self.assertEqual([p.encode(q) for q in inputs],[p.encode(f.packet(p,i)) for i,f in enumerate(frames[:count],1)])
                else:
                    self.assertFalse(inputs)
                await bot.close()


class PendingBackingContracts(TestCase):
    def test_observation_request_respects_roles_and_budgets(self):
        roles = standing_box((3, 84, 3), (3, 84, 6))
        registered = frozenset((x, y, z) for x in range(16) for y in range(80, 96) for z in range(16))
        rows = {pos: _SAND if pos[1] < 84 else _AIR for pos in registered}
        self.assertIsNone(adjacent_sand_need(roles, rows, registered=registered))
        small = frozenset((x, y, z) for x in range(2, 5) for y in range(80, 87) for z in range(2, 8))
        rows = {pos: _SAND if pos[1] < 84 else _AIR for pos in small}
        pending = adjacent_sand_need(roles, rows, registered=small)
        self.assertIsNotNone(pending)
        self.assertEqual(len(pending.owners), 288)
        self.assertTrue(pending.known <= small)
        for invalid in (rows | {(3, 84, 4): (1208577191, None)},
                        rows | {(3, 80, 4): _AIR},
                        {p: r for p, r in rows.items() if p != (3, 80, 4)}):
            self.assertIsNone(adjacent_sand_need(roles, invalid, registered=small))
        with self.assertRaises(NoDryRoute):
            adjacent_sand_need(roles, rows, registered=small, charge=DryWorkBudget(1).spend)

    def test_same_height_side_is_only_an_observation_request_until_complete_chain(self):
        roles=standing_box((3,65,3),(3,65,7))
        registered=roles.owners
        rows={p:_SAND if p[1]==64 else _AIR for p in registered}
        side=(2,65,5); rows[side]=_SAND
        pending=adjacent_sand_need(roles,rows,registered=registered)
        self.assertIsNotNone(pending)
        self.assertIn(side,pending.known)
        self.assertEqual({p[1] for p in pending.owners},set(range(48,64)))
        self.assertEqual(pending.known,registered)
        with self.assertRaises(UnprovedSand):
            prove_sand_backing(roles,rows,registered=registered)
        lower={p:_SAND if p[1]==63 else (2754680827,None) if p[1]==62 else _AIR for p in pending.owners}
        extended=registered|pending.owners
        proof=prove_sand_backing(roles,rows|lower,registered=extended)
        self.assertIn(side,proof.halo)
        self.assertNotIn(side,proof.support)
        self.assertIn((2,62,5),proof.dependencies)
        with self.assertRaises(UnprovedSand):
            prove_sand_backing(roles,rows|{p:_SAND for p in lower},registered=extended)
        for invalid in (rows|{(3,65,5):_SAND},rows|{(3,65,8):_SAND},
                        rows|{(2,66,5):_SAND},rows|{side:(_SAND[0],0)}):
            self.assertIsNone(adjacent_sand_need(roles,invalid,registered=registered))

class AdjacentPathContracts(IsolatedAsyncioTestCase):
    make_bot = dry_contract.OwnedDrySessionContracts.make_bot
    cancel_task = dry_contract.OwnedDrySessionContracts.cancel_task

    async def test_original_height_route_wins_before_observation_search(self):
        opening = (3.5, 69.62001037597656, 3.5)
        goal = NearXZGoal((7, 7), 1)
        bot, wire, plan, _, _ = await self.make_bot(
            near_goal=goal, opening_ready=opening, unit_columns=((0,0),))
        p, b = bot.protocol, bot.protocol.binding
        # The destination is one higher after a normal approach; a sand
        # owner elsewhere in the original floor makes the backing fallback eligible.
        raised = frozenset((x,68,z) for x in range(2,9) for z in range(6,9))
        sand = (8,67,2)
        first = dry_contract.dry_reply(p, plan, extra_obstacles=raised, material=(sand,_SAND[0]))
        raw = p.encode(first)
        self.assertIn(sand, plan.base_owners)
        rise_extra = frozenset(pos for pos in plan.ordinary_owners if pos[1] >= 71)
        self.assertNotEqual(plan.incumbent_query.owners - rise_extra, plan.base_owners)
        original, enabled = DryWorkBudget(), DryWorkBudget()
        expected = plan.compile(p, raw, work_budget=original)
        self.assertEqual(expected[0].cells[-1][1], 69)
        with patch.object(DryActionPlan, "_adjacent_path", side_effect=AssertionError("unnecessary observation")):
            self.assertEqual(plan.compile(p, raw, allow_adjacent_backing=True, work_budget=enabled), expected)
            self.assertEqual(enabled.remaining, original.remaining)
            cuts = []
            clock = _VirtualInputClock()
            async def on_send(packet):
                if type(packet) is b.SubChunkRequestPacket:
                    cuts.append(bot._owned_dry_session._query)
                    self.assertEqual(cuts, [plan.query])
                    wire.emit(first)
            wire.on_send = on_send
            with (patch.object(bot._session, "clock", clock),
                  patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                  patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                result = await bot.navigate(goal, timeout=10)
            self.assertEqual(cuts, [plan.query])
            self.assertEqual(result.frames, len(expected[1]))
        await bot.close()

    async def test_same_height_path_reuses_adjacent_observation(self):
        opening = (3.5, 66.62001037597656, 3.5)
        goal = NearXZGoal((7, 7), 1)
        for fault in (None, "missing_cap", "wet_cap", "dirty_prefix"):
            with self.subTest(fault=fault):
                bot, wire, plan, _, _ = await self.make_bot(
                    near_goal=goal, opening_ready=opening, unit_columns=((0,0),))
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                # Ordinary same-height mixed terrain, with an actual turn.
                grass = {(x, 64, z): 3727763636 for x in range(3,9) for z in range(6,9)}
                first = sand_reply(p, plan, depth=3, plants=grass)
                raw = p.encode(first)
                with self.assertRaises(NoDryRoute):
                    plan.compile(p, raw)
                if fault is None:
                    with self.assertRaisesRegex(NoDryRoute, "planning_budget"):
                        plan._adjacent_path(plan.incumbent_query.decode(p, raw), max_frames=160,
                                            work_budget=DryWorkBudget(1))
                    blocked = sand_reply(p, plan, depth=3, plants={plan.start: _SAND[0]})
                    with self.assertRaises(NoDryRoute) as blocked_error:
                        plan.compile(p, p.encode(blocked), allow_adjacent_backing=True)
                    self.assertNotIsInstance(blocked_error.exception, NeedSandBacking)
                budget = DryWorkBudget()
                with self.assertRaises(NeedSandBacking) as needed:
                    plan.compile(p, raw, allow_adjacent_backing=True, work_budget=budget)
                read = needed.exception.read
                self.assertIs(type(read), SandPathRead)
                self.assertTrue(set(read.query.keys).isdisjoint(plan.query.keys))
                self.assertEqual(read.cells[0], plan.start)
                self.assertTrue(goal._contains_column(read.cells[-1][::2]))
                self.assertEqual({c[1] for c in read.cells}, {plan.start[1]})
                self.assertGreater(len({(b[0]-a[0], b[2]-a[2]) for a,b in zip(read.cells,read.cells[1:])}), 1)
                cap = (3,61,4)
                self.assertIn(cap, read.query.owners)
                second = sand_reply(p, SimpleNamespace(query=read.query, start=plan.start), depth=3,
                    unsupported=cap if fault == "missing_cap" else None,
                    wet=cap if fault == "wet_cap" else None)
                if fault is None:
                    route, frames, _ = plan.compile_backed(p, raw, read, p.encode(second),
                        max_frames=160, dirty=frozenset(), work_budget=budget)
                    self.assertEqual(route.cells, read.cells)
                    self.assertIn(cap, route.sand_dependencies)
                    self.assertEqual(len(frames), read.frame_count)
                    self.assertGreater(budget.remaining, 0)
                elif fault in ("missing_cap", "wet_cap"):
                    with self.assertRaises(NoDryRoute):
                        plan.compile_backed(p, raw, read, p.encode(second),
                            max_frames=160, dirty=frozenset(), work_budget=budget)
                else:
                    with self.assertRaises(NoDryRoute):
                        plan.compile_backed(p, raw, read, p.encode(second),
                            max_frames=160, dirty=frozenset({(3,64,4)}), work_budget=budget)
                cuts = []
                clock = _VirtualInputClock()
                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        self.assertFalse(any(type(q) is b.PlayerAuthInputPacket for q in wire.sent))
                        cuts.append(driver._query)
                        if len(cuts) == 1:
                            wire.emit(first)
                        else:
                            self.assertEqual(cuts, [plan.query, read.query])
                            self.assertTrue(read.known <= driver._watched_owners)
                            self.assertFalse(driver._backing_ready)
                            if fault == "dirty_prefix":
                                wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=64, z=4), runtime_id=_AIR[0]), second)
                            else:
                                wire.emit(second)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(driver._backing_ready)
                        self.assertTrue(route.sand_dependencies <= driver._watched_owners)
                wire.on_send = on_send
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, timeout=10)
                self.assertEqual(cuts, [plan.query, read.query])
                self.assertEqual(result.frames, len(frames) if fault is None else 0)
                self.assertEqual(result.status, "unknown")
                await bot.close()
