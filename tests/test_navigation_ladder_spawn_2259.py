"""Replay the measured ordinary 2259 Respawn eye-height against a synthetic ladder lane."""
import math
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks
from endpilot.movement import Movement
from endpilot.navigation import FootGoal, NavigationRules
from endpilot.protocol import Protocol

EYE = -58.37998962402344
START = (0, -60, 0)
GOAL = FootGoal((3, -56, 0))
RULES = NavigationRules(search_radius=8, vertical_radius=5, max_expansions=1024,
                        max_digs=0, max_placements=0, allow_swimming=False,
                        allow_sprinting=False, allow_parkour=False)


class LadderSpawn2259(IsolatedAsyncioTestCase):
    def fixture(self, eye=EYE):
        p = Protocol(2259)
        b = p.binding
        wire = SimpleNamespace(protocol=p, subscribe_raw=lambda _: lambda: None,
                               subscribe_reader_end=lambda _: lambda: None,
                               _reader_end_result=lambda: (False, None))
        owner = Movement(wire, 1, _gap_jump_allowed=lambda: True, movement_speed=.1)
        blocks = Blocks(wire, owner, None, hashed_runtime_ids=True, player_game_type="SURVIVAL",
                        _verified_vanilla_palette_protocol=2259)
        owner._on_packet(p.encode(b.RespawnPacket(
            runtime_id=1, state=b.PlayerRespawnState.READY_TO_SPAWN,
            pos=b.Vec3(x=.5, y=eye, z=.5))))
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone = _hashes_for_name("minecraft:stone", protocol=2259)[0]
        for x in range(-4, 9):
            for z in range(-4, 5):
                for y in range(-64, -49):
                    solid = (y <= -61 or x == 3 and z == 0 and -60 <= y <= -57
                             or 3 <= x <= 7 and abs(z) <= 1 and y == -57)
                    blocks._updates[x, y, z, 0] = stone if solid else air
                    blocks._updates[x, y, z, 1] = air
        # The actual fixture reported this exact facing-4 runtime ID.
        for y in range(-60, -56):
            blocks._updates[2, y, 0, 0] = 1294339852
        return owner, blocks

    async def enter(self, owner, blocks):
        sent = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            sent.append(packet)
            # This is a synthetic launch admission test, not a simulated
            # ladder landing. Stop after the first submission.
            owner._stop_requested = True

        with patch.object(owner, "_send_typed_input", side_effect=send):
            result = await owner.navigate(blocks, GOAL, RULES, ticks=200, timeout=22)
        return result, sent

    async def test_measured_eye_three_ulps_admits_one_ordinary_forward_frame(self):
        owner, blocks = self.fixture()
        b = owner.packets.protocol.binding
        rounded = float(b.Vec3(y=START[1] + 1.62).y)
        wire_step = math.ldexp(1., math.frexp(rounded)[1] - 24)
        self.assertEqual(abs(EYE - rounded), 3 * wire_step)
        self.assertIsNone(owner.state.on_ground)
        result, sent = await self.enter(owner, blocks)
        self.assertEqual((result.status, result.frames), ("stopped", 1))
        self.assertEqual(sent[0].move.y, 1.)
        self.assertGreater(sent[0].pos.x, .5)
        self.assertEqual(sent[0].pos.y, EYE)
        self.assertIsNone(owner.state.on_ground)

    async def test_unproved_origin_still_cannot_start_ladder(self):
        for fault in ("above_plane", "vertical_velocity", "unknown_support", "external_motion",
                      "uncertain_release", "ground_denied"):
            with self.subTest(fault=fault):
                owner, blocks = self.fixture(-58.37 if fault == "above_plane" else EYE)
                if fault == "vertical_velocity":
                    owner._velocity = (0., .03, 0.)
                elif fault == "unknown_support":
                    del blocks._updates[0, -61, 0, 1]
                elif fault == "external_motion":
                    owner._external_motion_position_sequence = owner._position_sequence
                elif fault == "uncertain_release":
                    owner._unconfirmed_ground_release_tick = owner._tick
                elif fault == "ground_denied":
                    p = owner.packets.protocol
                    b = p.binding
                    owner._tick = 50
                    owner._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(
                        tick=owner._tick-1, pos=b.Vec3(x=.5, y=EYE, z=.5),
                        pos_delta=b.Vec3(), on_ground=False)))
                    self.assertIs(owner.state.on_ground, False)
                result, sent = await self.enter(owner, blocks)
                self.assertNotEqual(result.status, "reached")
                self.assertFalse(any(q.move.y > 0. for q in sent), (fault, result, sent))
