"""Non-default packets through the SDK on every registered Bedrock release."""

import asyncio
import uuid
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase

import bedrock_protocol as native
from bedrock_protocol import ProtocolVersion, nbt, v282, v544

from endpilot import Client, vanilla_note_instruments
from endpilot.block_data import _hashes_for_name
from endpilot.blocks import Blocks
from endpilot.commands import Commands
from endpilot.containers import Containers, ContainerWindow
from endpilot.dimension_transition import _DimensionTransitions
from endpilot.movement import Movement
from endpilot.player_state import PlayerState
from endpilot.protocol import Protocol
from endpilot.world_feedback import WorldFeedback
from native_ground import put_block


RELEASES = tuple(v.protocol for v in ProtocolVersion.SUPPORTED_VERSIONS)


def wire(number):
    callbacks = []

    def subscribe(callback):
        callbacks.append(callback)
        return lambda: callbacks.remove(callback)

    return SimpleNamespace(protocol=Protocol(number), callbacks=callbacks, subscribe_raw=subscribe,
                           subscribe_reader_end=lambda _: None, _reader_end_result=lambda: (False, None))


class FeedbackPackets(TestCase):
    def test_notes_lids_and_records(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                p = packets.protocol
                b = p.binding
                blocks = Blocks(packets, None, None, hashed_runtime_ids=True,
                                _verified_vanilla_palette_protocol=number)
                feedback = WorldFeedback(packets, blocks, SimpleNamespace(result=None))
                events = []
                for kind in (None, "note_tuning", "record_started"):
                    feedback.subscribe_block_events(events.append, kind=kind)

                def emit(packet):
                    events.clear()
                    raw = p.encode(packet)
                    for callback in packets.callbacks:
                        callback(raw)
                    return [event.kind for event in events]

                note = (b.LevelSoundEventPacket if number >= 332 else b.LevelSoundEventPacketV1)()
                self.assertEqual(emit(note), [])
                if hasattr(note, "event_id"):
                    note.event_id = type(note.event_id).NOTE
                else:
                    note.sound_event = "note"
                note.data = 7 * 256 + 12
                self.assertEqual(emit(note), ["note"])
                self.assertEqual((events[0].instrument_id, events[0].note_pitch), (7, 12))
                self.assertEqual(events[0].instrument_sound, "note.guitar")
                if number >= 589:
                    note.data = ((17 if number < 944 else 21) << 8) + 9
                    self.assertEqual(emit(note), ["note"])
                    self.assertEqual(events[0].instrument_sound, "note.skeleton")
                else:
                    self.assertNotIn(17, vanilla_note_instruments(number))
                packet = b.BlockEventPacket(b0=1, b1=1)
                packet.pos.y = 67
                pos = (0, 67, 0)
                self.assertEqual(emit(packet), ["block"])
                root = nbt.CompoundTag()
                for axis, value in zip("xyz", pos):
                    root[axis] = nbt.IntTag(value)
                root["id"] = nbt.StringTag("Chest")
                root["y"] = nbt.IntTag(66)
                blocks._set_block_entity(pos, root)
                self.assertEqual(emit(packet), ["block"])
                root["y"] = nbt.IntTag(67)
                for name, actor in (("chest", "Chest"), ("noteblock", "Music")):
                    if p.supports_feature("ordinary_survival_actions"):
                        put_block(blocks, (*pos, 0), _hashes_for_name("minecraft:" + name, protocol=number)[0])
                    else:
                        root["id"] = nbt.StringTag(actor)
                        blocks._set_block_entity(pos, root)
                    if name == "chest":
                        self.assertEqual(emit(packet), ["chest_open"])
                        packet.b1 = 0
                        self.assertEqual(emit(packet), ["chest_close"])
                    else:
                        self.assertEqual(emit(packet), ["block", "note_tuning"])
                        self.assertEqual(events[-1].note_tuning, 0)
                        packet.b1 = 25
                        self.assertEqual(emit(packet), ["block"])
                if number in (2193, 2225, 2259):
                    record = b.RecordStartedPacket(server_sound_handle=123)
                    self.assertEqual(emit(record), ["record_started"])
                    self.assertEqual(events[0].server_sound_handle, 123)

    def test_legacy_hash_is_not_a_sequential_or_custom_id(self):
        for hashed, custom in ((True, False), (False, False), (True, True)):
            packets = wire(630)
            blocks = Blocks(packets, None, None, hashed_runtime_ids=hashed, custom_blocks=custom)
            put_block(blocks, (0, 67, 0, 0), 166024317)
            feedback = WorldFeedback(packets, blocks, SimpleNamespace(result=None))
            packet = packets.protocol.binding.BlockEventPacket(b0=1, b1=0)
            packet.pos.y = 67
            self.assertEqual(feedback._note_tuning(packet, 0) is not None, hashed and not custom)

    def test_dimension_without_loading_screen_field_keeps_the_entry_position(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                p = packets.protocol
                b = p.binding
                actor = Movement(packets, 1, _gap_jump_allowed=lambda: True, movement_speed=.1)
                change = b.ChangeDimensionPacket(dimension_id=2, pos=b.Vec3(x=100, y=55, z=0))
                actor._observe_dimension(p.decode(p.encode(change)))
                self.assertEqual(actor.position, (100, 55, 0) if number < 712 else None)
                change.respawn = True
                change.pos.y = 32767
                actor._observe_dimension(p.decode(p.encode(change)))
                self.assertIsNone(actor.position)

    def test_experience_requires_integral_local_level(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                bot = Client("Player", protocol=number)
                bot._live.player_state = PlayerState(packets, 1)
                model = v282 if number < 544 else v544 if number < 729 else native

                def report(level, player=1):
                    packet = packets.protocol.binding.UpdateAttributesPacket(runtime_id=player, attribute_data=[
                        model.AttributeData(name="minecraft:player.level", current_value=level),
                        model.AttributeData(name="minecraft:player.experience", current_value=0.5),
                    ])
                    packets.callbacks[0](packets.protocol.encode(packet))

                report(15, 2)
                self.assertIsNone(bot.experience_balance)
                for level, cost in ((15, 37), (16, 42), (30, 112), (31, 121)):
                    report(level)
                    self.assertEqual(bot.experience_balance.full_level_cost, cost)
                    self.assertEqual(bot.experience_balance.current_level_points, (cost + 1) // 2)
                report(2.5)
                self.assertIsNone(bot.experience_balance)


class FeedbackExchanges(IsolatedAsyncioTestCase):
    async def test_container_close_uses_only_negotiated_fields(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                p = packets.protocol
                containers = Containers(packets, None, None)
                window = ContainerWindow(5, "CONTAINER", (0, 67, 0), -1)
                containers._set_window(window)

                async def send(packet, *, _before_send):
                    _before_send()
                    self.assertEqual(packet.container_id, window.container_id)
                    other = p.binding.ContainerClosePacket(container_id=6)
                    containers._on_packet(p.encode(other))
                    self.assertIs(containers.window, window)
                    containers._on_packet(p.encode(packet))

                packets.send = send
                self.assertIs(await containers.close_window(timeout=1), window)
                self.assertIsNone(containers.window)

    async def test_command_uuid_and_zero_result(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                p = packets.protocol
                bot = Client("Player", protocol=number)
                bot._live.commands = Commands(packets, uuid.uuid4(), 1)
                reply = asyncio.get_running_loop().create_future()

                def expect(ids, *, match, timeout):
                    packets.match = match
                    return reply

                async def send(request, *, _before_send):
                    _before_send()
                    out = p.binding.CommandOutputPacket()
                    out.origin_data = p.decode(p.encode(request)).origin
                    out.origin_data.uuid = uuid.uuid4()
                    self.assertFalse(packets.match(p.encode(out)))
                    out.origin_data = p.decode(p.encode(request)).origin
                    raw = p.encode(out)
                    self.assertTrue(packets.match(raw))
                    reply.set_result(raw)

                packets.expect_packet = expect
                packets.send = send
                result = await bot.execute_command_output("testfor nobody", timeout=2)
                self.assertEqual(result.output.success_count, 0)

    async def test_credits_only_once_for_local_player_in_end(self):
        for number in RELEASES:
            with self.subTest(number=number):
                packets = wire(number)
                p = packets.protocol
                b = p.binding
                sent = []

                async def send(packet):
                    sent.append(p.decode(p.encode(packet)))

                packets.send = send
                packets._notify = lambda *_: None
                changes = _DimensionTransitions(packets)

                async def receive(packet, dimension=2):
                    await changes.receive(p.encode(packet), 1, dimension_id=dimension, online=True)

                credits = b.ShowCreditsPacket(player_id=1, credits_state=b.ShowCreditsPacket.CreditsState.START)
                await receive(credits, 0)
                await receive(b.ShowCreditsPacket(player_id=2, credits_state=credits.credits_state))
                self.assertFalse(sent)
                for _ in range(2):
                    await receive(b.ChangeDimensionPacket(dimension_id=2), 0)
                    ack = b.PlayerActionPacket(runtime_id=1, action=b.PlayerActionType.CHANGE_DIMENSION_ACK)
                    await receive(ack)
                    self.assertEqual(sent.pop().action, ack.action)
                    await receive(credits)
                    await receive(credits)
                    self.assertEqual([packet.credits_state for packet in sent],
                                     [b.ShowCreditsPacket.CreditsState.FINISHED])
                    sent.clear()
