"""Actual pre-handoff refusal versus entered, uncertain and completed writes."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from endpilot import Client,FootGoal
from endpilot.block_data import _hashes_for_name
from endpilot._movement_intent import FrameIntent
from native_ground import RegionNativeModel,RULES,put_block
from test_public_wire_receipts import block_changes


def directional(packet):
    return max(abs(packet.move.x),abs(packet.move.y))>.001


class NavigationInputReceipts(IsolatedAsyncioTestCase):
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
