"""Check negotiated features with native packets, including missing fields."""

from uuid import UUID
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase

from bedrock_protocol import nbt

from endpilot import Client
from endpilot._item_request_wire import item_request_packet
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks
from endpilot.commands import Commands
from endpilot.item_use import ItemUse
from endpilot.item_registry import ItemRegistrySnapshot, _family_items, vanilla_item_stack_limits
from endpilot.movement import Movement
from endpilot.player_state import PlayerState
from endpilot.protocol import _registry_protocol
from endpilot.range_transfer import _plan_step, _registered_stack_limit
from endpilot.world_feedback import WorldFeedback
from native_ground import put_block
from test_feedback_protocols import RELEASES, wire
from test_ordinary_protocol_actions import ORDINARY_PROTOCOLS


class Observations(TestCase):
    def test_local_startup_size_and_boost_tick(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                p = packets.protocol
                b = p.binding
                tick = 5
                player = PlayerState(packets, 1, glide_boost_tick=lambda: tick)
                size = b.SetActorDataPacket(id=1)
                size.packed_items.data = [b.DataItemEntry(id=i, payload=b.DataItemFloatPayload(value=v))
                                          for i, v in ((53, .6), (54, 1.8))]
                player._replay_collision_size([p.encode(size)])
                self.assertAlmostEqual(player._collision_size[0], .6)
                size.id = 2
                player._replay_collision_size([p.encode(b.ChangeDimensionPacket()), p.encode(size)])
                self.assertEqual(player._collision_size, (None, None))
                actor = Movement(packets, 1, _gap_jump_allowed=lambda: True, movement_speed=.1)
                actor._on_packet(p.encode(b.SetTimePacket(time=2)))
                actor._on_packet(p.encode(b.MovePlayerPacket(player_id=1, pos=b.Vec3(y=68))))
                self.assertEqual(actor.position, (0, 68, 0))
                if b.packet_id("CorrectPlayerMovePredictionPacket") is not None:
                    actor._on_packet(p.encode(b.CorrectPlayerMovePredictionPacket()))
                if b.packet_id("MovementEffectPacket") is not None:
                    for who, expected in ((2, None), (1, 17)):
                        player._on_packet(p.encode(b.MovementEffectPacket(
                            runtime_id=who, effect_type=b.MovementEffectType.GLIDE_BOOST, effect_duration=20, tick=1)))
                        tick += 3
                        self.assertEqual(player.estimated_glide_boost_ticks_remaining, expected)

    def test_fixed_source_and_block_subscriptions(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                p = packets.protocol
                b = p.binding
                feedback = WorldFeedback(packets, Blocks(packets, None, None), SimpleNamespace(result=None))
                events = []
                feedback.subscribe_block_events(events.append)
                feedback.subscribe_block_events(events.append, kind="block_particle")
                sound = b.PlaySoundPacket(name="note.harp")
                sound.pos.x, sound.pos.y, sound.pos.z = 24, 524, -56
                self.assertEqual(feedback._sound(p.decode(p.encode(sound)), 0).position, (3, 65.5, -7))
                piston = b.BlockActorDataPacket(data=nbt.CompoundTag({
                    "id": nbt.StringTag("PistonArm"), "State": nbt.ByteTag(2)}))
                for packet in [piston, *(b.LevelEventPacket(event_id=k, data=42) for k in (3600, 3602, 3601, 2001))]:
                    raw = p.encode(packet)
                    for callback in packets.callbacks:
                        callback(raw)
                self.assertEqual([e.kind for e in events], [
                    "piston_extended", "crack_start", "crack_progress", "crack_end", "block_particle"])

    def test_verified_palette_light_across_column_boundary(self):
        for number in ORDINARY_PROTOCOLS:
            with self.subTest(number=number):
                blocks = Blocks(wire(number), None, None, hashed_runtime_ids=True,
                                _verified_vanilla_palette_protocol=number)
                air = _hashes_for_name("minecraft:air", protocol=number)[0]
                glow = _hashes_for_name("minecraft:glowstone", protocol=number)[0]
                target = (15, 67, 0)
                put_block(blocks, (*target, 0), air)
                self.assertIsNone(blocks.block_light(target))
                put_block(blocks, (*target, 1), air)
                put_block(blocks, (16, 67, 0, 0), glow)
                put_block(blocks, (16, 67, 0, 1), air)
                self.assertEqual(blocks.block_light(target), 14)
                for layer in (0, 1):
                    put_block(blocks, (0, 319, 0, layer), air)
                self.assertEqual(blocks.sky_light((0, 319, 0)), 15)
                blocks._custom_blocks = True
                self.assertIsNone(blocks.block_light(target))
                self.assertIsNone(blocks.sky_light((0, 319, 0)))

    def test_completion_requires_the_announced_postfix(self):
        for number in (630, 712, *ORDINARY_PROTOCOLS):
            packets = wire(number)
            p = packets.protocol
            cls = p.binding.AvailableCommandsPacket
            params = [cls.ParamData(name="amount", parse_symbol=0x01000000),
                      cls.ParamData(name="player", parse_symbol=0x00100008, optional=True)]
            xp = cls.CommandData(name="xp", alias_enum=-1, overloads=[cls.OverloadData(params=params)])
            for suffix, expected in (("l", ("EpTrial",)), ("unknown", ())):
                with self.subTest(number=number, suffix=suffix):
                    raw = p.encode(cls(commands=[xp], postfixes=[suffix]))
                    commands = Commands(packets, UUID(int=1), 1, initial_catalog_packets=[raw])
                    result = commands.complete_command_with_span("/xp 1l E", ("EpTrial",))
                    self.assertEqual(result.tokens, expected)

    def test_stack_capacity_and_result_indexes(self):
        for number in ORDINARY_PROTOCOLS:
            with self.subTest(number=number):
                p = wire(number).protocol
                b = p.binding
                items = _family_items(_registry_protocol(number))
                names = ({row[0]: name for name, row in items.items()} if items else
                         dict(enumerate(vanilla_item_stack_limits(number), 1)))
                bot = SimpleNamespace(protocol=p, item_registry=ItemRegistrySnapshot(names))
                item = bot.item_registry.id_for_name("minecraft:cobblestone")
                def plan():
                    source = SimpleNamespace(id=item, stack_size=4, aux_value=0, block_runtime_id=0,
                                             user_data_buffer=b"")
                    target = SimpleNamespace(**{**vars(source), "stack_size": 60})
                    return _plan_step({0: source}, {0: target}, item, 4, _registered_stack_limit(bot, item),
                                      range(1), range(1))

                self.assertEqual(plan(), (0, 0, 4))
                if number != 2225:
                    bot.item_registry = ItemRegistrySnapshot({**names, 99999: "custom:item"})
                    self.assertEqual(plan(), "unobserved")
                cereal = b.ItemStackRequestCereal
                request = b.ItemStackRequestPacketData.RequestData(actions=[cereal.CreateActionData(results_index=i)
                                                              for i in (0, 1)])
                decoded = p.decode(p.encode(item_request_packet(b, request)))
                self.assertEqual([a.results_index for a in decoded.requests[0].actions], [0, 1])


class OptionalPackets(IsolatedAsyncioTestCase):
    async def test_settings_and_unavailable_waits(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                p = packets.protocol
                bot = Client("Player", protocol=number)
                session = SimpleNamespace(packets=packets, _end_state=SimpleNamespace(result=None),
                                               submitted_client_settings=SimpleNamespace(locale="en_US",
                                                   graphics_mode=None, filter_profanity=None))
                bot._attempt = SimpleNamespace(session=session)
                sent = []

                async def send(packet):
                    sent.append(p.decode(p.encode(packet)))

                packets.send = send
                player = PlayerState(packets, 1)
                use = ItemUse(packets, None, None, 1)
                if number < 486:
                    with self.assertRaises(NotImplementedError):
                        await Blocks(packets, None, None).request_sub_chunk((0, 64, 0))
                for name, wait in [("DeathInfoPacket", player.wait_for_death),
                                   ("PlayerStartItemCooldownPacket", use.wait_for_cooldown),
                                   ("UpdateAbilitiesPacket", player.wait_for_abilities),
                                   ("MovementEffectPacket", player.wait_for_glide_boost)]:
                    if p.binding.packet_id(name) is None:
                        with self.assertRaisesRegex(NotImplementedError, name):
                            await wait(timeout=0)
                if number < 975:
                    with self.assertRaises(NotImplementedError):
                        await bot.update_client_options(graphics_mode="SIMPLE", filter_profanity=True)
                    self.assertFalse(sent)
                if number >= 786:
                    await bot.update_client_options(graphics_mode="SIMPLE")
                    self.assertEqual(sent[-1].graphics_mode.name, "SIMPLE")
                if number >= 975:
                    await bot.update_client_options(filter_profanity=False)
                    self.assertIs(sent[-1].filter_profanity, False)
