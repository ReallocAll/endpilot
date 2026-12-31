"""A fresh correction can rejoin a later ordinary route cell."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block


class RouteRejoin(IsolatedAsyncioTestCase):
    async def corrected_walk(self, *, version=2259, off_route=False, deny=False, obstruct=False):
        actor, blocks = RegionNativeModel().fixture(version)
        bot = Client("Walker", protocol=version)
        bot._live.movement, bot._live.blocks = actor, blocks
        protocol = actor.packets.protocol
        b = protocol.binding
        plans, views, corrections = [], [], []

        def guard(view):
            views.append((view.phase, view.plan_id, view.index))
            return not (deny and corrections and view.phase == "executing" and view.index >= 3)

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            if corrections and deny:
                self.assertAlmostEqual(packet.move.x, 0.)
                self.assertAlmostEqual(packet.move.y, 0.)
            if not corrections and plans and packet.pos.x > .55:
                self.assertIsNone(actor._reports.teleport_pending)
                self.assertGreater(actor._tick, packet.client_tick)
                later = (2, 66, 2) if off_route else plans[0].nodes[2]
                correction = b.CorrectPlayerMovePredictionPacket(
                    tick=packet.client_tick,
                    pos=b.Vec3(x=later[0] + .5, y=later[1] + 1.62, z=later[2] + .5),
                    pos_delta=b.Vec3(x=0., y=0., z=0.), on_ground=True,
                )
                actor._on_packet(protocol.encode(correction))
                corrections.append(actor.position_observation)
                self.assertEqual(corrections[-1].source, "CorrectPlayerMovePrediction")
                self.assertTrue(actor._reports.observed_ground)
                self.assertEqual(actor._motion.velocity, (0., 0., 0.))

                if obstruct:
                    stone, = _hashes_for_name("minecraft:stone", protocol=version)
                    for y in (66, 67):
                        put_block(blocks, (4, y, 0, 0), stone)

        actor._send_typed_input = send
        rules = replace(RULES, preserve_ordinary_route=True, max_expansions=128)
        result = await bot.navigate(FootGoal((5, 66, 0)), rules=rules, ticks=120, timeout=12,
                                    on_plan=plans.append, route_guard=guard)
        self.assertEqual(len(corrections), 1)
        self.assertFalse(result.input_release_unconfirmed)
        return result, plans, views

    async def test_grounded_correction_ahead_reuses_original_route(self):
        for version in (2225, 2259):
            with self.subTest(version=version):
                result, plans, views = await self.corrected_walk(version=version)
                self.assertTrue(result.arrived, result)
                plan, = plans
                self.assertEqual(result.expanded, plan.expanded)
                self.assertEqual(plan.nodes[:3], ((0, 66, 0), (1, 66, 0), (2, 66, 0)))
                executing = [(identity, index) for phase, identity, index in views if phase == "executing"]
                self.assertEqual(len({identity for identity, _ in executing}), 1)
                indices = [index for _, index in executing]
                self.assertEqual(indices, sorted(indices))
                self.assertIn(3, indices)

    async def test_guard_can_stop_at_rejoined_cursor_before_more_motion(self):
        result, plans, _ = await self.corrected_walk(deny=True)
        self.assertEqual(result.status, "stopped")
        self.assertEqual(len(plans), 1)

    async def test_dirty_suffix_still_replans_after_correction(self):
        result, plans, _ = await self.corrected_walk(obstruct=True)
        self.assertTrue(result.arrived, result)
        self.assertGreaterEqual(len(plans), 2)
        self.assertEqual(plans[1].start, (2, 66, 0))
        self.assertNotIn((4, 66, 0), plans[1].nodes)

    async def test_off_route_correction_does_not_rejoin_original_cursor(self):
        result, plans, _ = await self.corrected_walk(off_route=True)
        self.assertTrue(result.arrived, result)
        self.assertGreaterEqual(len(plans), 2)
        self.assertNotIn((2, 66, 2), plans[0].nodes)
        self.assertEqual(plans[1].start, (2, 66, 2))
