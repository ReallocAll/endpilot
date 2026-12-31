"""Stock 2259's corrected shelf contact permits one grounded exit retry."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal
from endpilot._route_water import WadingCrossing
from endpilot.block_data import _SOURCE_WATER_HASH, _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


SOURCE = (0, 66, 0)
LANDING = (13, 66, 0)


class CorrectedWadingShelf(IsolatedAsyncioTestCase):
    async def test_approach_jump_retries_only_from_current_safe_shelf(self):
        for response in ("grounded_shelf", "stale_initial", "stale_air", "outside_lane", "changed_support"):
            with self.subTest(response=response):
                await self.cross(response)

    async def cross(self, response):
        actor, blocks = RegionNativeModel().fixture(protocol=2259)
        protocol = actor.packets.protocol
        binding = protocol.binding
        actor._navigation_air_supply = lambda: 300
        actor._tick = 177
        bot = Client("ContractBot", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        depths = (0, 1, 2, 3, 3, 3, 3, 3, 3, 3, 3, 2, 1, 0, 0)
        for x, depth in enumerate(depths):
            for y in range(62, 70):
                runtime = stone if y < SOURCE[1] - depth else _SOURCE_WATER_HASH if y < SOURCE[1] else air
                put_block(blocks, (x, y, 0, 0), runtime)
                put_block(blocks, (x, y, 0, 1), air)

        def correct(tick, position, delta):
            actor._on_packet(protocol.encode(binding.CorrectPlayerMovePredictionPacket(
                tick=tick, on_ground=True,
                pos=binding.Vec3(x=position[0], y=position[1], z=position[2]),
                pos_delta=binding.Vec3(x=delta[0], y=delta[1], z=delta[2]),
            )))

        drive = WadingCrossing.drive
        initial_contact = None

        async def at_swim_exit(crossing):
            nonlocal initial_contact
            # Start at the observed end of the upstream swim. From here the
            # production driver owns every frame, correction and route result.
            crossing.phase = "rise"
            crossing.swim_tick = 157
            crossing.swim_confirmed = 158
            actor._swim_metadata_tick = 170
            actor._tick += 2
            correct(actor._tick - (2 if response == "stale_initial" else 1), (12.232124, 66.620010, .507004), (.191516, -.005, 0.))
            initial_contact = bot.position_observation
            return await drive(crossing)

        packets = []
        jumps = []
        correction_tick = None
        flag = binding.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW

        async def wire(packet, before_send=None):
            nonlocal correction_tick
            if before_send:
                before_send()
            packet = protocol.decode(protocol.encode(packet))
            packets.append(packet)
            tick = int(packet.client_tick)
            if flag in packet.input_data:
                jumps.append(tick)
            if jumps and tick == jumps[0] + 5:
                correction_tick = jumps[0] - 1 if response == "stale_air" else tick
                position = (12.699997, 66.620010, .8 if response == "outside_lane" else .507004)
                def contradict():
                    correct(correction_tick, position, (0., -.005, 0.))
                    if response == "changed_support":
                        put_block(blocks, (12, 64, 0, 0), air)

                asyncio.get_running_loop().call_soon(contradict)

        rules = replace(RULES, search_radius=15, vertical_radius=0, allow_swimming=True)
        with patch.object(WadingCrossing, "drive", at_swim_exit), patch.object(actor, "_send_typed_input", wire):
            result = await bot.navigate(FootGoal(LANDING), rules=rules, ticks=220, timeout=20)

        if response == "stale_initial":
            self.assertEqual(jumps, [])
            self.assertFalse(result.arrived)
            return
        self.assertIsNotNone(correction_tick, (result, len(packets), jumps, bot.movement_state))
        self.assertIsNotNone(initial_contact)
        if response == "grounded_shelf":
            self.assertEqual(len(jumps), 2)
            self.assertGreater(jumps[1], correction_tick)
            settling = [q for q in packets if correction_tick < int(q.client_tick) < jumps[1]]
            self.assertGreaterEqual(len(settling), 6)
            self.assertTrue(all(not q.move.x and not q.move.y for q in settling))
            self.assertTrue(result.arrived)
            self.assertEqual(result.stand_position, LANDING)
            self.assertFalse(result.input_release_unconfirmed)
            self.assertGreaterEqual(bot.movement_state.feet_position[0], LANDING[0] + .3)
            self.assertAlmostEqual(bot.movement_state.feet_position[1], LANDING[1], places=3)
        else:
            self.assertEqual(len(jumps), 1)
            if response != "stale_air":
                self.assertFalse(result.arrived)
                self.assertIsNone(result.stand_position)
            else:
                self.assertIs(bot.position_observation, initial_contact)
