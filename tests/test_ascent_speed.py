"""Keep a walk-speed takeoff after a forward approach and brake."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block
from test_navigation_route_authority import observe_speed


class AscentSpeed(IsolatedAsyncioTestCase):
    async def test_repeated_rises_keep_the_verified_window_after_braking(self):
        for ground in (True, None):
            with self.subTest(ground=ground):
                await self.repeated_rises(ground)

    async def repeated_rises(self, ground):
        actor, blocks = RegionNativeModel().fixture()
        actor._reports.observed_ground = ground
        actor._navigation_air_supply = lambda: 300
        actor._navigation_hunger = lambda: 20
        bot = Client("Steps", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in range(2, 12):
            for z in range(-6, 7):
                for y in range(66, 66 + min(2, x // 2)):
                    put_block(blocks, (x, y, z, 0), stone)
        flags = bot.protocol.binding.PlayerAuthInputPacket.InputData
        plans, sent = [], []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            # A second forward tap on takeoff can briefly activate sprint
            # even though the route never asked for it.
            tap = (packet.move.y > .8 and flags.JUMPING in packet.input_data
                   and sent and sent[-1].move.y < .1 and any(p.move.y > .5 for p in sent[-6:]))
            if tap or actor._movement_speed > .12:
                asyncio.get_running_loop().call_soon(observe_speed, bot, actor, packet.client_tick, bool(tap))
            sent.append(packet)

        actor._send_typed_input = send
        rules = replace(RULES, vertical_radius=4, search_radius=6, max_expansions=28,
                        allow_swimming=True, allow_sprinting=True, prefer_feasible_ordinary=True)
        result = await bot.navigate(NearXZGoal((10, 0), 1), rules=rules, ticks=200, timeout=14,
                                    on_plan=plans.append, on_event=lambda e: None)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual([p.start for p in plans], [(0, 66, 0), (6, 68, 0)])
