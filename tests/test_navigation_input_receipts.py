"""Actual pre-handoff refusal versus entered, uncertain and completed writes."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot import Client, FootGoal, NearXZGoal, NavigationEdit, NavigationEditReceipt, NavigationResult
from endpilot.block_data import _hashes_for_name
from endpilot._movement_intent import FrameIntent
from native_ground import RegionNativeModel,RULES,put_block
from test_public_wire_receipts import block_changes


def directional(packet):
    return max(abs(packet.move.x),abs(packet.move.y))>.001


class NavigationInputReceipts(IsolatedAsyncioTestCase):
    def test_unknown_edit_blocks_followup_even_without_movement(self):
        edit = NavigationEdit("place", (0, 66, 0), (1, 65, 0), "minecraft:dirt")
        pending = NavigationEditReceipt(edit, 0, "unconfirmed")
        nav = NavigationResult("unknown", 0, input_attempted=True, movement_attempted=False,
                               edit_receipts=(pending,))
        self.assertEqual(nav.hold_reason, "edit_effect_unconfirmed")
        self.assertFalse(replace(nav, status="reached").arrived)
        self.assertEqual(replace(nav, status="budget", frames=1, movement_attempted=True).motion_outcome, "hold")
        self.assertEqual(replace(nav, input_release_unconfirmed=True).hold_reason, "input_release_unconfirmed")
        self.assertIsNone(replace(nav, edit_receipts=(replace(pending, effect="confirmed"),)).hold_reason)

    def test_range_limit_after_travel_allows_observation_only(self):
        nav = NavigationResult("range_limited", 30, input_attempted=True, movement_attempted=True)
        self.assertEqual(nav.motion_outcome, "released_range_limit")
        self.assertTrue(nav.released_partial)
        self.assertFalse(nav.arrived)
        self.assertIsNotNone(nav.hold_reason)
        edit = NavigationEdit("place", (0, 66, 0), (1, 65, 0), "minecraft:dirt")
        for change in (dict(frames=0), dict(movement_attempted=None), dict(input_attempted=False),
                       dict(input_release_unconfirmed=True), dict(mining_release_unconfirmed=True),
                       dict(reason="effect_unobserved"),
                       dict(edit_receipts=(NavigationEditReceipt(edit, 0, "confirmed"),))):
            with self.subTest(change=change):
                self.assertEqual(replace(nav, **change).motion_outcome, "hold")

    def fixture(self):
        actor,blocks=RegionNativeModel().fixture()
        bot=Client("NativeHandoff",protocol=2259)
        bot._live.movement,bot._live.blocks=actor,blocks
        return actor,blocks,bot,replace(RULES,preserve_ordinary_route=True)

    async def test_dry_rise_reaches_under_tight_budget_and_honors_cleanup_reserve(self):
        for ticks, changed_support in ((16, False), (17, False), (17, True)):
            with self.subTest(ticks=ticks, changed_support=changed_support):
                actor, blocks, bot, _ = self.fixture()
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for x in range(1, 8):
                    for z in range(-3, 4):
                        put_block(blocks, (x, 66, z, 0), stone)
                rules = replace(RULES, vertical_radius=3, prefer_feasible_ordinary=True)
                attempts = []

                async def send(packet, before_send=None):
                    if changed_support and directional(packet) and not attempts:
                        attempts.append(packet)
                        air, = _hashes_for_name("minecraft:air", protocol=2259)
                        put_block(blocks, (1, 66, 0, 0), air)
                    if before_send:
                        before_send()

                with patch.object(actor, "_send_typed_input", side_effect=send):
                    result = await bot.navigate(FootGoal((1, 67, 0)), rules=rules,
                                                ticks=ticks, timeout=5)
                self.assertFalse(result.input_release_unconfirmed)
                if changed_support:
                    self.assertTrue(attempts)
                    self.assertFalse(result.arrived)
                    self.assertEqual(result.movement_frames_handed_off, 0)
                    self.assertEqual(result.frames, 0)
                    continue
                if ticks == 16:
                    self.assertEqual((result.status, result.charged_ticks), ("budget", 0))
                    self.assertFalse(result.input_attempted)
                else:
                    self.assertTrue(result.arrived)
                    self.assertEqual(result.stand_position, (1, 67, 0))
                    self.assertLessEqual(result.charged_ticks, ticks)
                    self.assertIsNotNone(bot.stationary_supported_feet())

    async def test_idle_and_block_payload_share_handoff_without_early_commit(self):
        actor, _, _, _ = self.fixture()
        protocol = actor.packets.protocol
        order, payloads = [], []

        def committed():
            order.append("commit")

        async def send(packet, before_send=None):
            self.assertIsNotNone(before_send)
            packet = protocol.decode(protocol.encode(packet))
            self.assertFalse(directional(packet))
            order.append("encoded")
            before_send()
            order.append("handed_off")
            payloads.append(block_changes(packet))

        async def reject_before_handoff(packet, before_send=None):
            self.assertIsNotNone(before_send)
            raise ValueError("encoder rejected")

        with patch.object(actor, "_send_typed_input", side_effect=reject_before_handoff):
            with self.assertRaises(ValueError):
                await actor._send_block_actions_owned([("STOP_DESTROY_BLOCK", (0, 65, 0), 1)], before_send=committed)
        self.assertEqual(order, [])
        with patch.object(actor, "_send_typed_input", side_effect=send):
            await actor._send_input(FrameIntent())
            await actor._send_block_actions_owned([("STOP_DESTROY_BLOCK", (0, 65, 0), 1)], before_send=committed)
        self.assertEqual(order, ["encoded", "handed_off", "encoded", "commit", "handed_off"])
        self.assertFalse(payloads[0])
        self.assertEqual(payloads[1], (("STOP_DESTROY_BLOCK", (0, 65, 0)),))

    async def test_pre_handoff_guard_owner_or_geometry_change_spends_no_direction(self):
        for fault in ("guard","owner","terrain"):
            with self.subTest(fault=fault):
                actor,blocks,bot,rules=self.fixture()
                p=actor.packets.protocol;b=p.binding
                packets,attempts=[],[]
                allowed=True
                async def send(packet,before_send=None):
                    nonlocal allowed
                    if directional(packet) and not attempts:
                        attempts.append(packet)
                        if fault=="guard":allowed=False
                        elif fault=="owner":actor._request_motion_stop(actor._active_done)
                        else:
                            blocks._on_packet(p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=0,y=65,z=0),
                                runtime_id=_hashes_for_name("minecraft:air",protocol=2259)[0])))
                    if before_send:before_send()
                    packets.append(p.decode(p.encode(packet)))
                with patch.object(actor,"_send_typed_input",side_effect=send):
                    result=await bot.navigate(FootGoal((3,66,0)),rules=rules,ticks=8,timeout=5,
                                              route_guard=lambda _:allowed)
                self.assertTrue(attempts)
                self.assertEqual(result.frames,0)
                self.assertEqual((result.charged_ticks,result.input_frames_handed_off,
                                  result.movement_frames_handed_off),(0,0,0))
                self.assertFalse(any(directional(q) for q in packets))
                self.assertIsNone(result.stand_position)
                self.assertFalse(result.input_release_unconfirmed)

    async def test_entered_transport_counts_once_but_unknown_does_not_certify_submission_or_release(self):
        actor,_,bot,rules=self.fixture()
        packets=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)
            if directional(packet):
                await asyncio.Future()
        with patch.object(actor,"_send_typed_input",side_effect=send):
            result=await bot.navigate(FootGoal((3,66,0)),rules=rules,ticks=8,timeout=1)
            self.assertEqual((result.status,result.frames),("budget",0))
            self.assertEqual((result.charged_ticks,result.input_frames_handed_off,
                              result.movement_frames_handed_off),(1,1,1))
            self.assertTrue(result.input_attempted)
            self.assertTrue(result.movement_attempted)
            self.assertTrue(result.input_release_unconfirmed)
            self.assertIsNone(bot.stationary_supported_feet())
            refusal=await bot.navigate(FootGoal((3,66,0)),rules=rules,ticks=8,timeout=2)
            self.assertEqual((refusal.status,refusal.frames,refusal.reason),
                             ("unknown",0,"input_release_unconfirmed"))
            self.assertEqual((refusal.charged_ticks,refusal.input_frames_handed_off,
                              refusal.movement_frames_handed_off),(0,0,0))
            self.assertEqual(sum(directional(q) for q in packets),1)

    async def test_completed_transport_keeps_actual_submission_even_when_pose_is_superseded(self):
        actor,_,bot,rules=self.fixture()
        p=actor.packets.protocol;b=p.binding
        packets=[];accepted=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            q=p.decode(p.encode(packet));packets.append(q)
            if not accepted and directional(q):
                x,y,z=actor.input_position
                actor._on_packet(p.encode(b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=x,y=y,z=z))))
                accepted.append(actor.position_observation)
                actor._request_motion_stop(actor._active_done)
        with patch.object(actor,"_send_typed_input",side_effect=send):
            result=await bot.navigate(FootGoal((3,66,0)),rules=rules,ticks=8,timeout=5)
        self.assertIs(actor.position_observation,accepted[0])
        self.assertEqual((result.status,result.frames),("stopped",1))
        self.assertEqual(result.movement_frames_handed_off,1)
        self.assertEqual(sum(directional(q) for q in packets),1)
        self.assertEqual(result.charged_ticks,result.input_frames_handed_off)
        self.assertIsNone(result.stand_position)
        self.assertAlmostEqual(actor.input_position[0],.5)

    async def test_stop_waits_for_entered_direction_and_neutral_release(self):
        for lose_release in (False, True):
            with self.subTest(lose_release=lose_release):
                actor, _, bot, rules = self.fixture()
                entered_direction, return_direction = asyncio.Event(), asyncio.Event()
                entered_release, return_release = asyncio.Event(), asyncio.Event()
                packets = []

                async def send(packet, before_send=None):
                    before_send()
                    packets.append(packet)
                    if directional(packet):
                        entered_direction.set()
                        await return_direction.wait()
                    else:
                        entered_release.set()
                        await return_release.wait()

                goal = FootGoal((3, 66, 0))
                with patch.object(actor, "_send_typed_input", side_effect=send):
                    nav = asyncio.create_task(bot.navigate(goal, rules=rules, ticks=8, timeout=1))
                    stop = None
                    try:
                        await asyncio.wait_for(entered_direction.wait(), 1)
                        stop = asyncio.create_task(bot.stop_moving())
                        await asyncio.sleep(0)
                        self.assertFalse(stop.done())
                        self.assertEqual(len(packets), 1)
                        return_direction.set()
                        await asyncio.wait_for(entered_release.wait(), 1)
                        self.assertFalse(stop.done())
                        if not lose_release:
                            return_release.set()
                        result = await asyncio.wait_for(nav, 2)
                        await asyncio.wait_for(stop, 1)
                    finally:
                        return_direction.set()
                        return_release.set()
                        tasks = (nav,) if stop is None else (nav, stop)
                        for task in tasks:
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)

                    self.assertEqual(result.frames, 1)
                    self.assertEqual(result.movement_frames_handed_off, 1)
                    self.assertEqual(result.release_frames_handed_off, len(packets) - 1)
                    self.assertEqual(result.charged_ticks, len(packets))
                    self.assertEqual(sum(map(directional, packets)), 1)
                    self.assertIsNone(result.stand_position)
                    self.assertEqual(result.input_release_unconfirmed, lose_release)
                    self.assertEqual(result.stop_confirmed, not lose_release)

                    count = len(packets)
                    if lose_release:
                        refused = await bot.navigate(goal, rules=rules, ticks=8, timeout=1)
                        self.assertEqual((refused.reason, refused.charged_ticks),
                                         ("input_release_unconfirmed", 0))
                    else:
                        stopped = await bot.navigate(goal, rules=rules, ticks=8, timeout=1,
                                                     route_guard=lambda _: False)
                        self.assertTrue(stopped.stop_confirmed)
                        self.assertEqual(stopped.charged_ticks, 0)
                    self.assertEqual(len(packets), count)

    async def test_rolling_exit_waits_for_a_delayed_ground_release_before_replanning(self):
        for case in ("late", "veto", "blocked", "stale", "tight", "cancel"):
            with self.subTest(case=case):
                await self.interrupted_exit(case)

    async def interrupted_exit(self, case):
        actor, blocks, bot, _ = self.fixture()
        binding = bot.protocol.binding
        rules = replace(RULES, search_radius=2, prefer_feasible_ordinary=True)
        goal = NearXZGoal((7, 0), 1)
        packets, plans = [], []
        crossing = False
        sent = None

        def guard(view):
            nonlocal crossing
            crossing = view.pending_exit is not None
            return not (case == "veto" and sent is not None and view.phase == "adopted")

        def correction(packet, grounded):
            at_rest = binding.Vec3(x=1.5, y=67.62, z=.5)
            actor._on_packet(bot.protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                tick=packet.client_tick, on_ground=grounded, pos=at_rest if grounded else packet.pos,
                pos_delta=binding.Vec3(x=0., y=0., z=0.))))

        async def send(packet, before_send=None):
            nonlocal sent
            if before_send:
                before_send()
            packets.append(packet)
            if sent is None:
                if crossing and directional(packet):
                    sent = len(packets)
                    correction(packet, False)
            elif case == "cancel" and len(packets) == sent + 3:
                task.cancel()
            elif len(packets) == sent + 5 and case in ("late", "stale", "veto", "blocked"):
                if case == "blocked":
                    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                    put_block(blocks, (1, 66, 0, 0), stone)
                # An echo of the direction itself cannot confirm a neutral.
                correction(packets[sent - 1 if case == "stale" else sent], True)

        actor._send_typed_input = send
        ticks = 15 if case == "tight" else 90
        task = asyncio.create_task(bot.navigate(goal, rules=rules, ticks=ticks, timeout=8,
                                                on_plan=plans.append, route_guard=guard))
        if case == "cancel":
            with self.assertRaises(asyncio.CancelledError):
                await task
        else:
            result = await task
            self.assertEqual(result.charged_ticks, len(packets))
            self.assertLessEqual(result.charged_ticks, ticks)
            self.assertEqual(result.cleanup_ticks_charged, 0)
            self.assertEqual(result.arrived, case == "late", result)
            if case == "veto":
                self.assertEqual(result.status, "stopped")
                self.assertTrue(result.stop_confirmed)
            if case in ("stale", "tight"):
                self.assertEqual(result.release_failure, "input_release_unconfirmed")
        self.assertIsNotNone(sent)
        self.assertFalse(any(map(directional, packets[sent:sent + 5])))
        if case in ("late", "veto"):
            self.assertGreater(len(plans), 1)
            self.assertEqual(plans[1].start, (1, 66, 0))
        if case != "late":
            self.assertFalse(any(map(directional, packets[sent:])))
        if case in ("stale", "tight", "cancel"):
            retry = await bot.navigate(goal, rules=rules, ticks=90, timeout=2)
            self.assertEqual((retry.release_failure, retry.charged_ticks), ("input_release_unconfirmed", 0))

    async def test_cancelling_entered_direction_preserves_release_obligation(self):
        actor, _, bot, rules = self.fixture()
        entered = asyncio.Event()
        packets = []

        async def send(packet, before_send=None):
            before_send()
            packets.append(packet)
            if directional(packet):
                entered.set()
                await asyncio.Future()

        goal = FootGoal((3, 66, 0))
        with patch.object(actor, "_send_typed_input", side_effect=send):
            nav = asyncio.create_task(bot.navigate(goal, rules=rules, ticks=8, timeout=2))
            try:
                await asyncio.wait_for(entered.wait(), 1)
            finally:
                nav.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await nav
            self.assertEqual(sum(map(directional, packets)), 1)
            self.assertIsNone(bot.stationary_supported_feet())
            count = len(packets)
            refused = await bot.navigate(goal, rules=rules, ticks=8, timeout=1)
            self.assertTrue(refused.input_release_unconfirmed)
            self.assertEqual((refused.charged_ticks, refused.frames), (0, 0))
            self.assertEqual(len(packets), count)
