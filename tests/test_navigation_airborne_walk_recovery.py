"""Replay the ordinary 2259 correction observed during natural survival.

The first correction is from BDS, not a predicted jump. Subsequent reports in
these tests are synthetic positive/negative controls for recovery semantics.
"""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.movement import Movement, PositionObservation, _fresh_walk_correction
from endpilot.protocol import Protocol


class AirborneWalkRecovery(IsolatedAsyncioTestCase):
    def fixture(self):
        protocol = Protocol(2259)
        owner = Movement(SimpleNamespace(protocol=protocol), 1)
        start = (0.699999988079071, 87.62001037597656, -0.7000000476837158)
        owner.position = owner._input_position = start
        owner._position_observation = PositionObservation(start, "Respawn", 1)
        owner._position_sequence = 1
        owner._ray_pose_current = True
        owner._tick = 129
        self.correction(owner, 127, (0.6861407160758972, 88.32861328125, -0.6861407160758972),
                        (-0.012611954472959042, 0.22403070330619812, 0.012611959129571915), False)
        self.assertEqual(owner._foot_cell(owner._input_position), (0, 87, -1))
        self.assertFalse(owner._at_standing_height(87))
        self.assertTrue(_fresh_walk_correction(
            owner.position_observation, owner._input_position, 1, (), (0, 87, -1),
            remaining=20, expired=False, stopped=False))
        return owner

    def correction(self, owner, tick, position, velocity, on_ground):
        protocol = owner.packets.protocol
        b = protocol.binding
        owner._on_packet(protocol.encode(b.CorrectPlayerMovePredictionPacket(
            tick=tick, pos=b.Vec3(x=position[0], y=position[1], z=position[2]),
            pos_delta=b.Vec3(x=velocity[0], y=velocity[1], z=velocity[2]),
            on_ground=on_ground)))

    async def run_case(self, mode, *, frames=4):
        owner = self.fixture()
        sent = []
        used = []
        land = (0.68,87.62001037597656,-.68)
        blocks = SimpleNamespace(_level_walk_clearance=lambda *args: mode != "unknown_terrain")

        async def send(forward, **kw):
            self.assertFalse(forward)
            self.assertEqual(kw, {"hold_position": True})
            tick = owner._tick
            sent.append(tick)
            owner._tick += 1
            if mode == "land" and len(sent) == 2 or mode == "unknown_terrain":
                self.correction(owner, tick, land, (0,0,0), True)
            elif mode == "moving":
                self.correction(owner, tick, land, (.15,0,0), True)
            elif mode == "old_ground":
                if len(sent) == 1:
                    self.correction(owner, tick-1, land, (0,0,0), True)
            return tick

        with patch.object(owner, "_send_input", side_effect=send):
            cell = await owner._settle_unexpected_walk_correction(
                blocks, frames=frames, current=lambda: mode != "stopped" or not sent,
                landing=lambda cell: cell, on_frame=lambda: used.append(1))
        self.assertEqual(len(sent), len(used))
        return cell, owner, sent

    async def test_fresh_grounded_release_allows_replan(self):
        cell, owner, sent = await self.run_case("land")
        self.assertEqual(cell, (0,86,-1))
        self.assertEqual(sent, [129,130])
        self.assertIsNone(owner._unconfirmed_ground_release_tick)

    async def test_no_release_or_clearance_no_resume(self):
        for mode in ("airborne", "moving", "old_ground", "unknown_terrain", "stopped"):
            with self.subTest(mode=mode):
                cell, owner, sent = await self.run_case(mode)
                self.assertIsNone(cell)
                self.assertLessEqual(len(sent),4)
                if mode != "unknown_terrain":
                    self.assertIsNotNone(owner._unconfirmed_ground_release_tick)
        cell, _, sent = await self.run_case("airborne", frames=0)
        self.assertIsNone(cell)
        self.assertEqual(sent, [])

    async def test_public_navigation_replays_the_two_exact_centering_frames(self):
        import asyncio
        from endpilot.block_data import _hashes_for_name
        from endpilot.blocks import Blocks
        from endpilot.navigation import NavigationRules, XZGoal

        async def execute(mode, ticks=40):
            protocol = Protocol(2259)
            b = protocol.binding
            wire = SimpleNamespace(protocol=protocol, subscribe_raw=lambda _: lambda: None,
                                   subscribe_reader_end=lambda _: lambda: None,
                                   _reader_end_result=lambda: (False, None))
            owner = Movement(wire, 1, _gap_jump_allowed=lambda: True, movement_speed=.1)
            blocks = Blocks(wire, owner, None, hashed_runtime_ids=True, player_game_type="SURVIVAL",
                            _verified_vanilla_palette_protocol=2259)
            start = (.699999988079071,87.62001037597656,-.7000000476837158)
            owner.position = owner._input_position = start
            owner._position_observation = PositionObservation(start,"Respawn",1)
            owner._position_sequence = 1
            owner._ray_pose_current = True
            owner._observed_feet_ride_epoch = 0
            owner._tick = 127
            air, = _hashes_for_name("minecraft:air", protocol=2259)
            grass = _hashes_for_name("minecraft:grass_block", protocol=2259)[0]
            for x in range(-4,5):
                for z in range(-4,5):
                    for y in range(84,91):
                        blocks._updates[x,y,z,0] = grass if y==85 else air
                        blocks._updates[x,y,z,1] = air
            events, packets = [], []
            moving = neutral = 0
            corrected = False
            loop = asyncio.get_running_loop()

            async def send(packet, before_send=None):
                nonlocal moving, neutral, corrected
                if before_send:
                    before_send()
                packet = protocol.decode(protocol.encode(packet))
                packets.append(packet)
                tick = packet.client_tick
                if packet.move.x or packet.move.y:
                    moving += 1
                    if moving == 2 and mode != "normal":
                        # Exact 2259 recorded correction to the first of these two frames.
                        loop.call_later(.001, self.correction, owner, 127,
                                        (.6861407160758972,88.32861328125,-.6861407160758972),
                                        (-.012611954472959042,.22403070330619812,.012611959129571915),False)
                        corrected = True
                    elif moving >= 3 or mode == "normal":
                        loop.call_later(.001, self.correction, owner, tick,
                                        (.5,87.62001037597656,-.5),(0,0,0),True)
                elif corrected:
                    neutral += 1
                    if mode == "land" and neutral == 2:
                        loop.call_later(.001,self.correction,owner,tick,
                                        (.68,87.62001037597656,-.68),(0,0,0),True)

            with patch.object(owner,"_send_typed_input",side_effect=send):
                result = await owner.navigate(blocks,XZGoal((0,-1)),
                                              NavigationRules(allow_sprinting=False),
                                              ticks=ticks,timeout=5,on_event=events.append)
            return result, packets, events

        baseline, _, _ = await execute("normal")
        self.assertEqual(baseline.status,"reached")
        settled, packets, events = await execute("land")
        self.assertEqual(settled.status,"reached")
        self.assertEqual(settled.frames,3)
        self.assertEqual([e.reason for e in events if e.kind=="invalidated"],["position_changed"])
        self.assertEqual(sum(e.kind=="plan" for e in events),2)
        self.assertEqual([tuple((q.pos.x,q.pos.y,q.pos.z)) for q in packets[:2]],[
            (.6292893290519714,87.62001037597656,-.6292893290519714),
            (.5705919861793518,87.62001037597656,-.5705919861793518)])
        for q in packets[2:4]:
            self.assertEqual((q.move.x,q.move.y),(0,0))
            self.assertFalse(any("JUMP" in flag.name for flag in q.input_data))
            self.assertEqual(q.pos.y,88.32861328125)
        unresolved, packets, events = await execute("airborne", ticks=6)
        self.assertEqual((unresolved.status, unresolved.reason, unresolved.frames),
                         ("budget","input_release_unconfirmed",2))
        self.assertEqual(len(packets),6)
        self.assertEqual(sum(e.kind=="plan" for e in events),1)
