"""A locally supported ordinary approach can feed a two-block descent."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal
from endpilot._route_action import NavigationRun
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class DryLedgeArrival(IsolatedAsyncioTestCase):
    async def test_unreported_walk_admits_descent_only_with_a_current_dry_runway(self):
        for runway in (True, False):
            with self.subTest(runway=runway):
                actor, blocks = RegionNativeModel().fixture(2225)
                bot = Client("EndPilot", protocol=2225)
                bot._live.movement, bot._live.blocks = actor, blocks
                stone, = _hashes_for_name("minecraft:stone", protocol=2225)
                air, = _hashes_for_name("minecraft:air", protocol=2225)
                for x in range(-8, 12):
                    for z in range(-8, 9):
                        put_block(blocks, (x, 63, z, 0), stone)
                        put_block(blocks, (x, 63, z, 1), air)
                for x in range(3, 6):
                    for z in range(-1, 2):
                        for y in (64, 65):
                            put_block(blocks, (x, y, z, 0), air)
                if not runway:
                    for x in range(3, 6):
                        for z in range(-1, 2):
                            if (x, z) != (4, 0):
                                put_block(blocks, (x, 63, z, 0), air)
                actor._reports.observed_ground = None
                start_observation = actor.position_observation
                rules = replace(RULES, vertical_radius=4, prefer_feasible_ordinary=True)
                departures = []
                send_input = NavigationRun.send_input

                async def intercept(run, intent, **kwargs):
                    if intent.jump.landing_target is not None:
                        departures.append((actor.input_position, intent.jump.landing_target))
                        actor._request_motion_stop(actor._active_done)
                    return await send_input(run, intent, **kwargs)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                with patch.object(actor, "_send_typed_input", side_effect=send), \
                     patch.object(NavigationRun, "send_input", intercept):
                    result = await bot.navigate(FootGoal((4, 64, 0)), rules=rules, ticks=120, timeout=5)
                self.assertIs(actor.position_observation, start_observation)
                self.assertFalse(result.arrived)
                self.assertFalse(result.input_release_unconfirmed)
                if runway:
                    self.assertEqual(result.status, "stopped")
                    self.assertEqual(len(departures), 1)
                    origin, target = departures[0]
                    self.assertAlmostEqual(origin[0], 2.5, delta=.01)
                    self.assertEqual(target, (64, frozenset({(3, 0), (4, 0), (5, 0)})))
                else:
                    self.assertEqual(departures, [])
