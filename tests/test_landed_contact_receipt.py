"""Recorded 2259 fall correction; real zero-motion mining/input handoffs.

This is a conditional native support model, not proof of a BDS fall or break.
"""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from native_ground import RegionNativeModel, put_block
from endpilot import Client,FootGoal,NavigationRules
from endpilot._navigation_attempt import NavigationBudget
from endpilot.movement import Movement
from endpilot.blocks import Blocks
from endpilot.block_data import _hashes_for_name
from endpilot.protocol import Protocol
from endpilot._movement_intent import ControlIntent, FrameIntent
from types import SimpleNamespace


class LandedContactReceipt(IsolatedAsyncioTestCase):
    def test_stopped_input_uses_all_overlapping_columns(self):
        for version in (2225, 2259):
            movement, blocks = RegionNativeModel().fixture(version)
            bot = Client("Footprint", protocol=version)
            bot._live.movement, bot._live.blocks = movement, blocks
            bot._live.player_state = SimpleNamespace(health=20.0)
            p = movement.packets.protocol
            b = p.binding
            for x in (.68, 1.0):
                movement._on_packet(p.encode(b.MovePlayerPacket(
                    player_id=1, pos=b.Vec3(x=x, y=67.62, z=.5),
                    rot=b.Vec2(x=0, y=0), on_ground=True, reset_position=0)))
                stance = bot.stance_snapshot()
                self.assertEqual(stance.supported_feet, movement.state.feet_position)
                self.assertIs(stance.movement.position_observation, bot.position_observation)
                self.assertEqual(stance.health, 20.0)
            air, = _hashes_for_name("minecraft:air", protocol=version)
            put_block(blocks, (0, 65, 0, 0), air)
            self.assertIsNone(bot.stance_snapshot().supported_feet)
            self.assertIsNotNone(stance.supported_feet)

    async def test_passive_stance_stream_keeps_one_connection_and_stops_at_deadline(self):
        movement, blocks = RegionNativeModel().fixture(2259)

        class ModelClient(Client):
            packets = object()

        bot = ModelClient("PassiveStance", protocol=2259)
        bot._live.movement, bot._live.blocks = movement, blocks
        bot._live.player_state = SimpleNamespace(health=20.)
        initial_connection = bot.packets
        first = [sample async for sample in bot.observe_stances(timeout=0, interval=.01)]
        self.assertEqual(len(first), 1)
        self.assertIs(first[0].movement.position_observation, bot.position_observation)

        def rejoin():
            bot.packets = object()

        with patch.object(movement, "_send_typed_input") as send:
            async for sample in bot.observe_stances(timeout=.1, interval=.01):
                self.assertIs(bot.packets, initial_connection)
                rejoin()
            # A caller hook can itself end or replace the active session.
            stream = bot.observe_stances(timeout=1, before_sample=rejoin)
            self.assertEqual([item async for item in stream], [])
            send.assert_not_called()

    async def test_passive_support_wait_requires_two_live_samples_from_one_life(self):
        class ModelClient(Client):
            packets = object()

        bot = ModelClient("Support", protocol=2259)
        actor, blocks = RegionNativeModel().fixture(2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        bot._live.player_state = SimpleNamespace(health=20.)
        p = actor.packets.protocol
        b = p.binding
        def report(x):
            actor._on_packet(p.encode(b.MovePlayerPacket(
                player_id=1, pos=b.Vec3(x=x, y=67.62, z=.5),
                rot=b.Vec2(x=0, y=0), on_ground=True, reset_position=0)))

        report(.5)
        sequence = bot.position_observation.sequence
        samples = []
        def shift():
            samples.append(bot.feet_position)
            if len(samples) in (2, 3):
                report(.5 + len(samples) * .05)

        with patch.object(actor, "_send_typed_input") as send:
            wait = bot.wait_for_stationary_support
            self.assertIsNone(await wait(timeout=0))
            stance = await wait(timeout=1, interval=.01, after_sequence=sequence, before_sample=shift)
            self.assertEqual(len(samples), 4)
            self.assertIs(stance.movement.position_observation, bot.position_observation)
            self.assertEqual(stance.supported_feet, bot.feet_position)
            def change_life():
                if samples:
                    samples.clear()
                else:
                    blocks.life_epoch += 1
            self.assertIsNone(await wait(timeout=1, interval=.01, before_sample=change_life))
            send.assert_not_called()

    async def test_old_airborne_report_does_not_lose_valid_contact_on_neutral_mining(self):
        p=Protocol(2259);b=p.binding
        wire=SimpleNamespace(protocol=p,subscribe_raw=lambda _:lambda:None,
            subscribe_reader_end=lambda _:lambda:None,_reader_end_result=lambda:(False,None))
        m=Movement(wire,1,movement_speed=.1,_gap_jump_allowed=lambda:True)
        blocks=Blocks(wire,m,None,hashed_runtime_ids=True,player_game_type="SURVIVAL",
                      _verified_vanilla_palette_protocol=2259)
        m._predicted_jump_blocks=blocks;m._actor_flag_words={0:0,92:0};m._swimming=False;m._tick=7
        air,=_hashes_for_name("minecraft:air",protocol=2259)
        stone,=_hashes_for_name("minecraft:stone",protocol=2259)
        for x in range(-4,9):
            for z in range(-4,5):
                for y in range(-62,-56):
                    put_block(blocks, (x,y,z,0), stone if y<=-61 else air)
                    put_block(blocks, (x,y,z,1), air)
        m._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(tick=6,
            pos=b.Vec3(x=.5,y=-57.52509307861328,z=.5),
            pos_delta=b.Vec3(x=0.,y=-.4474978744983673,z=0.),on_ground=False)))
        bot=Client("ContactModel",protocol=2259);bot._live.movement=m;bot._live.blocks=blocks
        bot._live.player_state = SimpleNamespace(health=20.0)
        packets=[]
        async def send(q,before_send=None):
            if before_send:before_send()
            packets.append(p.decode(p.encode(q)))
        with patch.object(m,"_send_typed_input",side_effect=send):
            for _ in range(12):
                await m._send_input(FrameIntent(manual=ControlIntent(manual_input=True,idle_fall=True)))
            stance = bot.stance_snapshot()
            self.assertIs(stance.movement.on_ground, False)
            self.assertEqual(stance.supported_feet, m.state.feet_position)
            self.assertIs(stance.movement.position_observation, bot.position_observation)
            rules=NavigationRules(max_digs=0,max_placements=0,allow_swimming=False,
                                  allow_sprinting=False,allow_parkour=False)
            route=await m.navigate(blocks,FootGoal((3,-60,0)),rules,NavigationBudget.start(80, 5))
            self.assertEqual(route.status,"reached")
            self.assertFalse(route.input_release_unconfirmed)
            before=bot.stationary_supported_feet();report=bot.position_observation
            self.assertIsNotNone(before)
            for action in ("START_DESTROY_BLOCK","STOP_DESTROY_BLOCK"):
                async with m._action_lock:
                    await m._send_block_actions_owned([(action,(4,-60,0),1)])
                q=packets[-1]
                self.assertEqual((q.pos_delta.x,q.pos_delta.y,q.pos_delta.z),(0.,0.,0.))
                self.assertFalse(q.move.x or q.move.y)
                self.assertIs(m.state.on_ground,False)
                self.assertEqual(bot.stationary_supported_feet(),before)
                self.assertIs(bot.position_observation,report)
            await m._send_input(FrameIntent(manual=ControlIntent(manual_input=True,idle_fall=True)))
            self.assertEqual(bot.stationary_supported_feet(),before)
            self.assertIs(m.state.on_ground,False)
            # A subsequent authoritative correction supersedes, not inherits,
            # the old local support receipt.
            m._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket(
                tick=m._tick-1,pos=b.Vec3(x=4.5,y=-57.0,z=.5),on_ground=False)))
            self.assertIsNone(bot.stance_snapshot().supported_feet)
