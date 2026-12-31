"""A settled ordinary drop may lead into a proved two-level descent."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal
from endpilot._route_action import NavigationRun
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, forget_block, put_block


class ConsecutiveDropHandoff(IsolatedAsyncioTestCase):
    async def test_next_drop_stays_bound_to_the_lower_supported_pose_and_runout(self):
        for ground in (None, True):
            for change in ("cancel", "runout", "airborne", "unknown_layer"):
                with self.subTest(ground=ground, change=change):
                    await self.observe_departure(ground, change)

    async def test_mixed_dry_floor_rechecks_runout_before_launch(self):
        await self.observe_departure(True, "ice", mixed=True)

    async def observe_departure(self, ground, change, *, mixed=False):
        actor, blocks = RegionNativeModel().fixture(2225)
        bot = Client("EndPilot", protocol=2225)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2225)
        air, = _hashes_for_name("minecraft:air", protocol=2225)
        for x in range(-8, 12):
            for z in range(-8, 9):
                top = 65
                if -1 <= z <= 1:
                    if 1 <= x <= 3:
                        top -= x
                    elif 4 <= x <= 6:
                        top = 60
                for y in range(60, 66):
                    put_block(blocks, (x, y, z, 0), stone if y <= top else air)
                    put_block(blocks, (x, y, z, 1), air)
        if mixed:
            dirt, = _hashes_for_name("minecraft:dirt", protocol=2225)
            ice, = _hashes_for_name("minecraft:ice", protocol=2225)
            for x, y in ((3, 62), (4, 60), (6, 60)):
                for z in (-1, 0, 1):
                    put_block(blocks, (x, y, z, 0), dirt)
        actor._reports.observed_ground = ground
        original_pose = actor.position_observation
        rules = replace(RULES, vertical_radius=5, prefer_feasible_ordinary=True)
        departures = []
        handoffs = []
        dropping = False
        send_input = NavigationRun.send_input

        async def intercept(run, intent, **kwargs):
            nonlocal dropping
            target = intent.jump.landing_target
            if target is not None and target[0] == 61:
                dropping = True
                departures.append(actor.input_position)
                if change == "cancel":
                    actor._request_motion_stop(actor._active_done)
            try:
                return await send_input(run, intent, **kwargs)
            finally:
                dropping = False

        async def send(packet, before_send=None):
            if dropping:
                if change == "ice":
                    put_block(blocks, (6, 60, 0, 0), ice)
                elif change == "runout":
                    put_block(blocks, (6, 60, 0, 0), air)
                elif change == "airborne":
                    actor._reports.observed_ground = False
                elif change == "unknown_layer":
                    forget_block(blocks, (3, 62, 0, 1))
            if before_send:
                before_send()
            if dropping:
                handoffs.append(packet)

        with patch.object(actor, "_send_typed_input", side_effect=send), \
             patch.object(NavigationRun, "send_input", intercept):
            result = await bot.navigate(FootGoal((5, 61, 0)), rules=rules, ticks=120, timeout=5)
        self.assertEqual(len(departures), 1)
        self.assertAlmostEqual(departures[0][1] - 1.62, 63., delta=.001)
        self.assertIs(actor.position_observation, original_pose)
        self.assertEqual(handoffs, [])
        self.assertEqual(result.frames, 15)
        self.assertFalse(result.arrived)
        self.assertFalse(result.input_release_unconfirmed)
        if change in ("cancel", "runout"):
            self.assertAlmostEqual(bot.stationary_supported_feet()[1], 63., delta=.001)
