import asyncio
from dataclasses import FrozenInstanceError
import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bedrock_protocol import ServerBlockProperty, nbt

from endpilot import BlockEvent, BlockExplosionParticles, Bot, ParticleEvent, VibrationPath, vanilla_note_instruments
from endpilot.block_data import vanilla_block_state
from endpilot.protocol import RawPacket, write_batch
from endpilot.world_feedback import WorldFeedbackHandler


# Stock 2225, received by the survival member after breaking the creaking heart.
CREAKING_CRUMBLE = RawPacket(25, bytes.fromhex("bc81020000c4419a595d430000ac4100"))


def vibration_payload(**overrides):
    def vec3(x, y, z):
        return nbt.CompoundTag({"type": nbt.StringTag("vec3"), "x": nbt.FloatTag(x),
                                "y": nbt.FloatTag(y), "z": nbt.FloatTag(z)})

    return nbt.CompoundTag({
        "origin": vec3(6.5, 220.5, 8.5), "target": vec3(10.5, 220.5, 8.5),
        "speed": nbt.FloatTag(20), "timeToLive": nbt.FloatTag(0.25), **overrides,
    })


def block_explosion_payload(positions=(), **overrides):
    fields = {f"origin{axis}": nbt.FloatTag(value) for axis, value in zip("XYZ", (1.25, 219.5, -6.75))}
    fields.update(radius=nbt.FloatTag(4.5), size=nbt.IntTag(len(positions)))
    # The numeric indexes establish the order independently of NBT key order.
    for index in reversed(range(len(positions))):
        fields.update((f"pos{index}{axis}", nbt.FloatTag(value)) for axis, value in zip("xyz", positions[index]))
    fields.update(overrides)
    return nbt.CompoundTag(fields)


class NoteInstrumentCatalogTests(unittest.TestCase):
    def test_catalog_is_read_only_and_requires_a_supported_protocol(self):
        catalog = vanilla_note_instruments(protocol=2225)
        self.assertIs(catalog, vanilla_note_instruments())
        self.assertEqual(set(catalog), set(range(26)))
        self.assertEqual((catalog[0], catalog[4], catalog[19], catalog[24]),
                         ("note.harp", "note.bassattack", "note.trumpet_oxidized", "note.witherskeleton"))
        self.assertIsNone(catalog.get(26))
        with self.assertRaises(TypeError):
            catalog[4] = "note.bass"
        for protocol in (2193, 2226, 2225.0, "2225", True):
            with (self.subTest(protocol=protocol),
                  self.assertRaisesRegex(ValueError, "unsupported vanilla note instrument protocol")):
                vanilla_note_instruments(protocol)

    def test_note_without_packed_data_has_no_sound_identifier(self):
        for packet in (object(), SimpleNamespace(data=None)):
            event = BlockEvent("note", 0, (1, 2, 3), packet)
            self.assertIsNone(event.instrument_sound)
            self.assertIsNone(event.instrument_id)
            self.assertIsNone(event.note_pitch)


class WorldFeedbackTests(unittest.IsolatedAsyncioTestCase):
    def push(self, *packets):
        self.incoming.put_nowait(write_batch(self.bot.protocol.encode(packet) for packet in packets))

    async def asyncSetUp(self):
        self.bot = Bot("FeedbackObserver", protocol=2225)
        self.b = self.bot.protocol.binding
        self.addAsyncCleanup(self.bot.close)
        await self.join()

    async def join(self, *before_spawn, hashed=True, block_properties=()):
        b = self.b
        self.incoming = asyncio.Queue()
        self.transport = SimpleNamespace(recv=self.incoming.get, send=AsyncMock(), close=AsyncMock())
        self.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        self.push(b.StartGamePacket(runtime_id=7, entity_id=4, block_network_ids_are_hashes=hashed,
                                   block_properties=list(block_properties)),
                  *before_spawn, b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        with patch("endpilot.transport.nethernet.connect", return_value=self.transport):
            await self.bot.join_nethernet("http://127.0.0.1:19132")

    async def test_disabled_world_feedback_is_distinct_from_an_offline_session(self):
        async def require_unavailable(message):
            for wait in (self.bot.wait_for_sound, self.bot.wait_for_particle, self.bot.wait_for_block_event):
                with self.assertRaisesRegex(RuntimeError, f"^{message}$"):
                    await wait()
            for subscribe in (self.bot.subscribe_sound, self.bot.subscribe_particle, self.bot.subscribe_block_events):
                with self.assertRaisesRegex(RuntimeError, f"^{message}$"):
                    subscribe(self.fail)

        await self.bot.close()
        for option in (False, None):
            with self.subTest(option=option):
                self.bot = Bot("FeedbackObserver", builtin_handlers={"world_feedback": option})
                self.addAsyncCleanup(self.bot.close)
                await require_unavailable("player has not joined")
                await self.join()
                await require_unavailable("world feedback is disabled")
                waiting = asyncio.create_task(self.bot.packets.wait_for_packet(self.b.StopSoundPacket.ID, timeout=1))
                await asyncio.sleep(0)
                packet = self.b.StopSoundPacket(name="still on wire")
                self.push(packet)
                self.assertEqual(self.bot.protocol.decode(await waiting), packet)
                self.assertFalse(self.bot.scoreboard.objectives)
                await self.bot.close()
                await require_unavailable("player has not joined")

    async def test_returning_borrowed_feedback_closes_it_once_after_disconnect(self):
        calls = []

        def factory(packets, default):
            self.assertIs(default.packets, packets)
            default.close = Mock(wraps=default.close)
            calls.append(default)
            return default

        await self.bot.close()
        self.bot = Bot(builtin_handlers={"world_feedback": factory})
        self.addAsyncCleanup(self.bot.close)
        await self.join()
        self.bot.subscribe_sound(self.fail)
        disconnect = asyncio.create_task(self.bot.wait_for_server_disconnect(timeout=1))
        await asyncio.sleep(0)
        self.push(self.b.DisconnectPacket(), self.b.StopSoundPacket(name="trailing"))
        await disconnect
        await self.bot.close()
        (default,) = calls
        default.close.assert_called_once_with()
        self.transport.close.assert_awaited_once()

    async def test_replacement_routes_all_feedback_and_keeps_sessions_separate(self):
        instances, closed = [], []

        def factory(packets, default):
            self.assertIs(default.packets, packets)
            self.assertEqual(self.bot.identity.name, "CustomFeedback")
            handler = Mock(spec=WorldFeedbackHandler, wraps=default)
            own_callback = Mock()
            own_stop = default.subscribe_sound(own_callback)
            close_default = default.close

            def close_handler():
                closed.append((handler, "replacement"))
                own_stop()

            def close_borrowed():
                closed.append((handler, "default"))
                close_default()

            handler.close = close_handler
            default.close = close_borrowed
            instances.append((handler, default, own_callback))
            return handler

        await self.bot.close()
        self.bot = Bot("CustomFeedback", builtin_handlers={"world_feedback": factory, "titles": False})
        self.addAsyncCleanup(self.bot.close)
        await self.join()
        b = self.b
        handler, default, own_callback = instances[0]
        self.assertIs(self.bot.packets, default.packets)
        with self.assertRaisesRegex(RuntimeError, "^titles are disabled$"):
            self.bot.subscribe_titles(self.fail)

        sounds, particles, blocks = [], [], []
        stop_sound = self.bot.subscribe_sound(sounds.append, kind="stop")
        self.bot.subscribe_particle(particles.append, name="spark", include_unnamed=True)
        self.bot.subscribe_block_events(blocks.append, position=(1, 2, 3), kind="block")
        handler.subscribe_sound.assert_called_once_with(sounds.append, name=None, kind="stop")
        handler.subscribe_particle.assert_called_once_with(particles.append, name="spark", include_unnamed=True)
        handler.subscribe_block_events.assert_called_once_with(blocks.append, position=(1, 2, 3), kind="block")

        sound = b.StopSoundPacket(name="chime")
        particle = b.SpawnParticleEffectPacket(effect_name="spark")
        block = b.BlockEventPacket(pos=self.pos((1, 2, 3)))
        async with asyncio.TaskGroup() as pending:
            wait_sound = pending.create_task(self.bot.wait_for_sound("chime", kind="stop", timeout=1))
            wait_particle = pending.create_task(self.bot.wait_for_particle("spark", include_unnamed=True, timeout=1))
            wait_block = pending.create_task(self.bot.wait_for_block_event((1, 2, 3), kind="block", timeout=1))
            await asyncio.sleep(0)
            self.push(sound, particle, block)
        handler.wait_for_sound.assert_awaited_once_with("chime", "stop", 1)
        handler.wait_for_particle.assert_awaited_once_with("spark", 1, include_unnamed=True)
        handler.wait_for_block_event.assert_awaited_once_with((1, 2, 3), "block", 1)
        for events, wait, packet in ((sounds, wait_sound, sound), (particles, wait_particle, particle),
                                     (blocks, wait_block, block)):
            self.assertEqual(events, [wait.result()])
            self.assertEqual(events[0].packet, packet)
        own_callback.assert_called_once_with(sounds[0])

        tail = asyncio.create_task(self.bot.wait_for_sound("tail", timeout=1))
        old_wait = asyncio.create_task(self.bot.wait_for_sound("new", timeout=3))
        await asyncio.sleep(0)
        tail_packet = b.StopSoundPacket(name="tail")
        self.push(b.DisconnectPacket(), particle, block, tail_packet)
        self.assertEqual((await tail).packet, tail_packet)
        with self.assertRaises(ConnectionError):
            self.bot.subscribe_sound(self.fail)
        self.assertEqual([len(sounds), len(particles), len(blocks), own_callback.call_count], [1, 1, 1, 1])
        await self.bot.close()
        self.transport.close.assert_awaited_once()
        self.assertEqual(closed, [(handler, "replacement"), (handler, "default")])
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(old_wait, 1)

        await self.join()
        new_handler, new_default, new_own_callback = instances[1]
        self.assertIsNot(new_handler, handler)
        self.assertIsNot(new_default.packets, default.packets)
        new = []
        self.bot.subscribe_sound(new.append)
        stop_sound()
        self.push(b.StopSoundPacket(name="new"))
        self.assertEqual(await self.bot.wait_for_sound("new", timeout=1), new[0])
        new_own_callback.assert_called_once_with(new[0])
        self.assertEqual(len(sounds), 1)
        await self.bot.close()
        self.assertEqual(closed[-2:], [(new_handler, "replacement"), (new_handler, "default")])

    async def test_sound_variants_keep_wire_fields_and_verified_position(self):
        b = self.b
        play = b.PlaySoundPacket(name="random.pop", pos=b.BlockPos(x=-35, y=1764, z=34),
                                 volume=0.75, pitch=1.25, loop_count=3, bypass_listener_range_check=True,
                                 server_sound_handle=39, playback_position_seconds=1.5)
        level = b.LevelSoundEventPacket(sound_event="button.click_on", pos=b.Vec3(x=-1.5, y=220.5, z=4.5),
                                        data=-123, actor_identifier="minecraft:player", actor=77,
                                        is_global=True, is_baby=True, fire_at_position=b.Vec3(x=3, y=4, z=5))
        stop = b.StopSoundPacket(name="", stop_all=True, stop_music_legacy=True)
        volume = b.ClientboundUpdateSoundDataPacket(server_sound_handle=39, event=b.SetVolume(volume=0.25))
        async with asyncio.TaskGroup() as group:
            started = group.create_task(self.bot.wait_for_sound("random.pop", kind="play", timeout=1))
            button = group.create_task(self.bot.wait_for_sound("button.click_on", timeout=1))
            stopped = group.create_task(self.bot.wait_for_sound(kind="stop", timeout=1))
            changed = group.create_task(self.bot.wait_for_sound(kind="update", timeout=1))
            await asyncio.sleep(0)
            self.push(level, play, stop, volume)

        event = started.result()
        self.assertEqual((event.dimension_id, event.position, event.volume, event.pitch),
                         (0, (-4.375, 220.5, 4.25), 0.75, 1.25))
        self.assertEqual(event.packet, play)
        self.assertEqual(button.result().packet, level)
        self.assertIsNone(button.result().volume)
        self.assertIsNone(button.result().pitch)
        self.assertEqual(stopped.result().packet, stop)
        self.assertIsNone(stopped.result().position)
        self.assertEqual(changed.result().packet, volume)
        self.assertEqual(changed.result().volume, 0.25)

    async def test_record_started_is_opt_in_and_keeps_sound_packets_separate(self):
        b = self.b
        cell = (8, 220, 8)
        # From the stock 2225 witness during the jukebox insert and eject.
        play = RawPacket(86, bytes.fromhex("097265636f72642e31338801c81b88010000803f0000803f000101010000000000000000"))
        started = RawPacket(352, bytes.fromhex("10b803100100000000000000"))
        stop = RawPacket(348, bytes.fromhex("01000000000000000000"))
        ordinary = b.BlockEventPacket(pos=self.pos(cell), b0=2, b1=1)
        records, defaults, wrong_position, removed, sounds = [], [], [], [], []
        self.bot.subscribe_block_events(records.append, position=cell, kind="record_started")
        self.bot.subscribe_block_events(defaults.append)
        self.bot.subscribe_block_events(wrong_position.append, position=(9, 220, 8), kind="record_started")
        unsubscribe = self.bot.subscribe_block_events(removed.append, kind="record_started")
        unsubscribe()
        self.bot.subscribe_sound(sounds.append)

        async with asyncio.TaskGroup() as group:
            record = group.create_task(self.bot.wait_for_block_event(cell, kind="record_started", timeout=2))
            cancelled = group.create_task(self.bot.wait_for_block_event(cell, kind="record_started"))
            default = group.create_task(self.bot.wait_for_block_event(timeout=2))
            playback = group.create_task(self.bot.wait_for_sound("record.13", kind="play", timeout=2))
            update = group.create_task(self.bot.wait_for_sound(kind="update", timeout=2))
            marker = group.create_task(self.bot.packets.wait_for_packet(b.SetTimePacket.ID, timeout=2))
            await asyncio.sleep(0)
            cancelled.cancel()
            self.push(b.ChangeDimensionPacket(dimension_id=1))
            self.incoming.put_nowait(write_batch((play, stop, self.bot.protocol.encode(b.SetTimePacket(time=10)))))
            await marker
            self.assertFalse(record.done())
            self.assertFalse(default.done())
            self.incoming.put_nowait(write_batch((started,)))
            self.push(b.ChangeDimensionPacket(dimension_id=2), ordinary)

        self.assertTrue(cancelled.cancelled())
        self.assertEqual(records, [record.result()])
        self.assertEqual((records[0].kind, records[0].position, records[0].dimension_id, records[0].server_sound_handle),
                         ("record_started", cell, 1, 1))
        self.assertEqual(records[0].packet, self.bot.protocol.decode(started))
        self.assertEqual(wrong_position + removed, [])
        self.assertEqual(defaults, [default.result()])
        self.assertEqual((defaults[0].kind, defaults[0].server_sound_handle), ("block", None))
        self.assertEqual(sounds, [playback.result(), update.result()])
        self.assertEqual((sounds[0].position, sounds[0].packet.server_sound_handle), ((8.5, 220.5, 8.5), 1))
        self.assertEqual((type(sounds[1].packet.event).__name__, sounds[1].packet.server_sound_handle), ("Stop", 1))

    async def test_level_event_feedback_filters_and_keeps_separate_packet_waves(self):
        b = self.b
        position = (-1.5, 220.25, 4.5)
        pos = b.Vec3(x=position[0], y=position[1], z=position[2])
        ignite = b.LevelEventPacket(event_id=1005, pos=pos, data=-2147483648)
        explosion = b.LevelEventPacket(event_id=2025, pos=pos, data=4)
        explode_sound = b.LevelSoundEventPacket(sound_event="explode", pos=pos, data=-1)
        same_name = b.LevelSoundEventPacket(sound_event="sound_ignite", pos=pos)
        generic = b.LevelEventGenericPacket(event_id=1005)
        other = [b.LevelEventPacket(event_id=value, pos=pos) for value in (1006, 3001, 3500, 3602, 3615, 3616, 90000)]
        ordered, filtered = [], []
        self.bot.subscribe_sound(ordered.append)
        self.bot.subscribe_particle(ordered.append)
        self.bot.subscribe_sound(filtered.append, kind="level_event", name="sound_ignite")
        self.bot.subscribe_particle(filtered.append, name="particle_explosion")

        async with asyncio.TaskGroup() as group:
            sound = group.create_task(self.bot.wait_for_sound("sound_ignite", kind="level_event", timeout=1))
            level = group.create_task(self.bot.wait_for_sound("sound_ignite", kind="level", timeout=1))
            particle = group.create_task(self.bot.wait_for_particle("particle_explosion", timeout=1))
            await asyncio.sleep(0)
            self.push(generic, *other, same_name, ignite, explosion, explode_sound,
                      b.ChangeDimensionPacket(dimension_id=1, pos=pos), ignite, explosion, explode_sound)

        self.assertEqual([event.packet for event in ordered],
                         [same_name, ignite, explosion, explode_sound, ignite, explosion, explode_sound])
        self.assertEqual([event.dimension_id for event in ordered], [0, 0, 0, 0, 1, 1, 1])
        self.assertEqual([event.position for event in ordered], [position] * 7)
        self.assertEqual(filtered, [ordered[index] for index in (1, 2, 4, 5)])
        self.assertEqual((sound.result(), level.result(), particle.result()), (ordered[1], ordered[0], ordered[2]))
        event = sound.result()
        self.assertEqual((event.kind, event.event_id, event.data, event.volume, event.pitch),
                         ("level_event", 1005, -2147483648, None, None))
        event = particle.result()
        self.assertEqual((event.name, event.event_id, event.data), ("particle_explosion", 2025, 4))
        self.assertEqual((ordered[3].kind, ordered[3].event_id, ordered[3].data), ("level", None, -1))

    async def test_masked_particles_keep_names_wire_fields_and_dimension(self):
        b = self.b
        position = (-1.5, 220.25, 4.5)
        pos = b.Vec3(x=position[0], y=position[1], z=position[2])
        seen, bubbles, non_particles, sent = [], [], [], []
        self.bot.subscribe_particle(seen.append)
        self.bot.subscribe_particle(bubbles.append, name="bubble")
        self.bot.subscribe_sound(non_particles.append)
        self.bot.subscribe_block_events(non_particles.append)
        self.addCleanup(self.bot.packets.subscribe_sent(sent.append))

        async with asyncio.TaskGroup() as group:
            bubble = group.create_task(self.bot.wait_for_particle("bubble", timeout=1))
            smoke = group.create_task(self.bot.wait_for_particle("smoke", timeout=1))
            marker = group.create_task(self.bot.packets.wait_for_packet(b.SetTimePacket.ID, timeout=1))
            await asyncio.sleep(0)
            ignored = (3001, 3002, 3500, 0x3FFF, 0x4000, 0x4018, 0x405A, 0x406A, 0xC005, -16379)
            self.push(*(b.LevelEventPacket(event_id=event_id, pos=pos) for event_id in ignored),
                      b.LevelEventGenericPacket(event_id=0x4005),
                      b.LevelEventPacket(event_id=2015, pos=pos, data=6), b.SetTimePacket(time=22))
            await marker
            self.assertFalse(bubble.done() or smoke.done())
            self.assertEqual([event.name for event in seen], ["particle_bubble"])
            self.assertEqual(bubbles, [])

            native = (
                b.LevelEventPacket(event_id=0x4001, pos=pos, data=-17),
                b.LevelEventPacket(event_id=0x4005, pos=pos, data=-2147483648),
                b.LevelEventPacket(event_id=0x4069, pos=pos, data=21),
                b.LevelEventPacket(event_id=0x4001, pos=pos, data=7),
            )
            self.push(native[0], b.ChangeDimensionPacket(dimension_id=1, pos=pos), *native[1:])

        self.assertEqual([event.packet for event in seen[1:]], list(native))
        self.assertEqual([(event.name, event.event_id, event.data, event.dimension_id) for event in seen],
                         [("particle_bubble", 2015, 6, 0), ("bubble", 16385, -17, 0),
                          ("smoke", 16389, -2147483648, 1), ("iceballbreak", 16489, 21, 1),
                          ("bubble", 16385, 7, 1)])
        self.assertEqual([event.position for event in seen], [position] * 5)
        self.assertEqual(bubbles, [seen[1], seen[4]])
        self.assertEqual((bubble.result(), smoke.result()), (seen[1], seen[2]))
        self.assertEqual(non_particles + sent, [])

    async def test_unnamed_particles_are_opt_in_without_loosening_name_filters(self):
        b = self.b
        position = (-1.25, 220.5, 3.75)
        pos = b.Vec3(x=position[0], y=position[1], z=position[2])
        named_position = (24.5, 221.35000610351562, 21.5)
        default, inclusive, named, sent = [], [], [], []
        self.addCleanup(self.bot.subscribe_particle(default.append))
        self.addCleanup(self.bot.subscribe_particle(inclusive.append, include_unnamed=True))
        self.addCleanup(self.bot.subscribe_particle(named.append, name="creakingcrumble", include_unnamed=True))
        self.addCleanup(self.bot.packets.subscribe_sent(sent.append))

        async with asyncio.TaskGroup() as group:
            default_wait = group.create_task(self.bot.wait_for_particle(timeout=1))
            inclusive_wait = group.create_task(self.bot.wait_for_particle(include_unnamed=True, timeout=1))
            named_wait = group.create_task(self.bot.wait_for_particle("creakingcrumble", include_unnamed=True, timeout=1))
            barrier = group.create_task(self.bot.packets.wait_for_packet(b.SetTimePacket.ID, timeout=1))
            await asyncio.sleep(0)
            ignored = (3001, 3002, 3600, 3601, 3602, 3617, 0x4000, 0x4018, 0x406A, 0xC05A)
            self.push(*(b.LevelEventPacket(event_id=event_id, pos=pos) for event_id in ignored),
                      *(b.LevelEventGenericPacket(event_id=event_id) for event_id in (3615, 3616, 16474)),
                      b.SetTimePacket(time=50))
            await barrier
            self.assertFalse(default_wait.done() or inclusive_wait.done() or named_wait.done())
            self.assertEqual(default + inclusive + named, [])

            self.push(b.LevelEventPacket(event_id=16474, pos=pos, data=-2147483648))
            self.assertEqual(await inclusive_wait, inclusive[0])
            self.assertFalse(default_wait.done() or named_wait.done())
            self.assertEqual(default + named, [])

            codec = self.bot.protocol
            self.incoming.put_nowait(write_batch((
                codec.encode(b.ChangeDimensionPacket(dimension_id=1)),
                codec.encode(b.LevelEventPacket(event_id=3615, pos=pos, data=-37)),
                CREAKING_CRUMBLE,
                codec.encode(b.LevelEventPacket(event_id=3616, pos=pos, data=2147483647)),
                codec.encode(b.ChangeDimensionPacket(dimension_id=2)),
                codec.encode(b.LevelEventPacket(event_id=2015, pos=pos, data=5)),
            )))

        self.assertEqual([(event.name, event.event_id, event.data, event.position, event.dimension_id)
                          for event in inclusive],
                         [(None, 16474, -2147483648, position, 0), (None, 3615, -37, position, 1),
                          ("creakingcrumble", 16478, 0, named_position, 1),
                          (None, 3616, 2147483647, position, 1), ("particle_bubble", 2015, 5, position, 2)])
        self.assertEqual(default, [inclusive[2], inclusive[4]])
        self.assertEqual(named, [inclusive[2]])
        self.assertEqual(default_wait.result(), named_wait.result())
        self.assertEqual(codec.encode(named_wait.result().packet), CREAKING_CRUMBLE)
        self.assertEqual(sent, [])

    async def test_amethyst_resonance_is_a_level_event_sound_in_the_receiving_dimension(self):
        b = self.b
        name = "sound_amethyst_resonate"
        # Stock 2225 resonance at the amethyst block next to a sculk sensor.
        raw = RawPacket(25, bytes.fromhex("d6100000304100005c4300000041a21a"))
        named = b.LevelSoundEventPacket(sound_event="power.on.sculk_sensor", pos=b.Vec3(x=10, y=220, z=8))
        sounds, resonances, particles = [], [], []
        self.bot.subscribe_sound(sounds.append)
        self.bot.subscribe_sound(resonances.append, name=name, kind="level_event")
        self.bot.subscribe_particle(particles.append)

        async with asyncio.TaskGroup() as group:
            resonance = group.create_task(self.bot.wait_for_sound(name, kind="level_event", timeout=2))
            marker = group.create_task(self.bot.packets.wait_for_packet(b.SetTimePacket.ID, timeout=2))
            await asyncio.sleep(0)
            self.push(b.ChangeDimensionPacket(dimension_id=2), b.LevelEventGenericPacket(event_id=2027),
                      b.LevelEventGenericPacket(event_id=1067), named, b.SetTimePacket(time=10))
            await marker
            self.assertFalse(resonance.done())
            self.incoming.put_nowait(write_batch((raw, self.bot.protocol.encode(named))))

        event = resonance.result()
        self.assertEqual([result.packet for result in sounds], [named, self.bot.protocol.decode(raw), named])
        self.assertEqual(resonances, [event])
        self.assertEqual(particles, [])
        self.assertEqual((event.kind, event.name, event.event_id, event.position, event.dimension_id, event.data,
                          event.volume, event.pitch), ("level_event", name, 1067, (11, 220, 8), 2, 1681, None, None))

    async def test_vibration_path_keeps_only_valid_packets_and_typed_fields(self):
        b = self.b
        name = "particle_vibration_signal"
        seen, selected, sent = [], [], []
        self.bot.subscribe_particle(seen.append)
        self.bot.subscribe_particle(selected.append, name=name)
        self.addCleanup(self.bot.packets.subscribe_sent(sent.append))
        valid = b.LevelEventGenericPacket(event_id=2027, data=vibration_payload())
        target_actor = nbt.CompoundTag({"type": nbt.StringTag("entity"), "entityId": nbt.Int64Tag(27)})
        other_target = b.LevelEventGenericPacket(event_id=2027, data=vibration_payload(
            target=target_actor, speed=nbt.FloatTag(-1.5), timeToLive=nbt.FloatTag(0.125),
        ))
        ordinary = b.LevelEventPacket(event_id=2027, pos=b.Vec3(x=1.5, y=2.5, z=3.5), data=-19)
        invalid = (
            nbt.CompoundTag(), vibration_payload(origin=target_actor), vibration_payload(origin=nbt.StringTag("vec3")),
            vibration_payload(target=nbt.CompoundTag({"type": nbt.StringTag("vec3")})),
            vibration_payload(target=nbt.CompoundTag({"type": nbt.StringTag("")})),
            vibration_payload(origin=nbt.CompoundTag({
                "type": nbt.StringTag("vec3"), "x": nbt.FloatTag(float("nan")),
                "y": nbt.FloatTag(4), "z": nbt.FloatTag(7),
            })),
            vibration_payload(target=nbt.CompoundTag({
                "type": nbt.StringTag("vec3"), "x": nbt.IntTag(1),
                "y": nbt.FloatTag(4), "z": nbt.FloatTag(7),
            })),
            vibration_payload(speed=nbt.FloatTag(float("inf"))),
            vibration_payload(timeToLive=nbt.FloatTag(float("-inf"))),
            vibration_payload(speed=nbt.IntTag(20)),
            vibration_payload(timeToLive=nbt.DoubleTag(0.25)),
        )
        async with asyncio.TaskGroup() as group:
            waiting = group.create_task(self.bot.wait_for_particle(name, timeout=1))
            marker = group.create_task(self.bot.packets.wait_for_packet(b.SetTimePacket.ID, timeout=1))
            await asyncio.sleep(0)
            self.push(*(b.LevelEventGenericPacket(event_id=2027, data=payload) for payload in invalid),
                      b.LevelEventGenericPacket(event_id=2025, data=vibration_payload()),
                      b.LevelEventPacket(event_id=1067), b.SetTimePacket(time=17))
            await marker
            self.assertEqual(seen, [])
            self.assertFalse(waiting.done())
            malformed = RawPacket(b.LevelEventGenericPacket.ID, bytes.fromhex("d61f0a"))
            packets = (valid, b.ChangeDimensionPacket(dimension_id=1), ordinary, other_target)
            encoded = (self.bot.protocol.encode(packet) for packet in packets)
            self.incoming.put_nowait(write_batch((malformed, *encoded)))

        self.assertEqual(seen, selected)
        self.assertEqual([(event.name, event.event_id, event.dimension_id, event.data) for event in seen],
                         [(name, 2027, 0, None), (name, 2027, 1, -19), (name, 2027, 1, None)])
        first, legacy, last = seen
        self.assertEqual(waiting.result(), first)
        self.assertEqual([event.position for event in seen], [(6.5, 220.5, 8.5), (1.5, 2.5, 3.5), (6.5, 220.5, 8.5)])
        self.assertEqual(first.vibration, VibrationPath("vec3", (10.5, 220.5, 8.5), 20, 0.25))
        self.assertEqual(last.vibration, VibrationPath("entity", None, -1.5, 0.125))
        self.assertIsNone(legacy.vibration)
        self.assertEqual(first.packet.data["speed"].value, 20)
        self.assertEqual(self.bot.protocol.encode(first.packet), self.bot.protocol.encode(valid))
        with self.assertRaises(FrozenInstanceError):
            first.vibration.speed = 0.0
        self.assertIsNone(ParticleEvent(0, name, (0, 0, 0), ordinary).vibration)
        self.assertEqual(sent, [])

    async def test_classified_level_events_are_only_added_for_protocol_2225(self):
        await self.bot.close()
        self.bot = Bot("OlderFeedbackObserver", protocol=2193)
        self.b = self.bot.protocol.binding
        self.addAsyncCleanup(self.bot.close)
        await self.join()
        sounds, particles = [], []
        self.bot.subscribe_sound(sounds.append)
        self.bot.subscribe_particle(particles.append, include_unnamed=True)
        spawn = self.b.SpawnParticleEffectPacket(effect_name="fixture.done")
        pending = asyncio.create_task(self.bot.wait_for_particle(include_unnamed=True, timeout=1))
        await asyncio.sleep(0)
        event_ids = (1005, 1067, 2025, 2026, 2027, 3615, 3616, 0x4001, 0x4005, 16474)
        self.push(*(self.b.LevelEventPacket(event_id=event_id) for event_id in event_ids),
                  self.b.LevelEventGenericPacket(event_id=2026, data=block_explosion_payload()),
                  self.b.LevelEventGenericPacket(event_id=2027, data=vibration_payload()), spawn)
        self.assertEqual((await pending).packet, spawn)
        self.assertEqual([event.packet for event in particles], [spawn])
        self.assertEqual(sounds, [])

    async def test_generic_block_explosion_requires_complete_finite_typed_positions(self):
        b = self.b
        name = "particle_block_explosion"
        seen, selected, sounds, sent = [], [], [], []
        self.addCleanup(self.bot.subscribe_particle(seen.append))
        self.addCleanup(self.bot.subscribe_particle(selected.append, name=name))
        self.addCleanup(self.bot.subscribe_sound(sounds.append))
        self.addCleanup(self.bot.packets.subscribe_sent(sent.append))
        points = ((-1.5, 222.25, 0.5), (5.125, 218, -3), (-1.5, 222.25, 0.5))
        fields = block_explosion_payload(points)
        del fields["pos0z"]
        fields["spare"] = nbt.FloatTag(2)
        invalid = (
            nbt.CompoundTag(), fields,
            block_explosion_payload(size=nbt.IntTag(-1)),
            block_explosion_payload(size=nbt.IntTag(2**31 - 1)),
            block_explosion_payload(size=nbt.FloatTag(0)),
            block_explosion_payload(originY=nbt.DoubleTag(3)),
            block_explosion_payload(originZ=nbt.FloatTag(float("nan"))),
            block_explosion_payload(radius=nbt.FloatTag(float("inf"))),
            block_explosion_payload(points, pos0x=nbt.IntTag(1)),
            block_explosion_payload(points, pos2y=nbt.FloatTag(float("-inf"))),
        )
        valid = b.LevelEventGenericPacket(event_id=2026, data=block_explosion_payload(points))
        empty = b.LevelEventGenericPacket(event_id=2026, data=block_explosion_payload())
        ordinary = b.LevelEventPacket(event_id=2026, pos=b.Vec3(x=2, y=3, z=4), data=-19)
        async with asyncio.TaskGroup() as group:
            waiting = group.create_task(self.bot.wait_for_particle(name, timeout=2))
            await asyncio.sleep(0)
            packets = (
                *(b.LevelEventGenericPacket(event_id=2026, data=body) for body in invalid),
                b.LevelEventGenericPacket(event_id=2025, data=block_explosion_payload(points)),
                b.LevelEventGenericPacket(event_id=1005, data=block_explosion_payload(points)),
                b.LevelEventGenericPacket(event_id=0x4005, data=block_explosion_payload(points)),
                valid, b.ChangeDimensionPacket(dimension_id=2), ordinary, empty,
                b.LevelEventPacket(event_id=2025), b.LevelEventPacket(event_id=1005),
                b.LevelEventGenericPacket(event_id=2027, data=vibration_payload()),
                b.LevelEventPacket(event_id=0x4005),
            )
            malformed = RawPacket(b.LevelEventGenericPacket.ID, bytes.fromhex("d41f05"))
            encoded = map(self.bot.protocol.encode, packets)
            self.incoming.put_nowait(write_batch((malformed, *encoded)))

        self.assertEqual(seen[:3], selected)
        full, legacy, no_positions = selected
        self.assertEqual(waiting.result(), full)
        self.assertEqual((full.dimension_id, full.name, full.position, full.event_id, full.data),
                         (0, name, (1.25, 219.5, -6.75), 2026, None))
        self.assertEqual(full.block_explosion, BlockExplosionParticles(4.5, points))
        self.assertEqual(full.packet.data["size"].value, 3)
        self.assertEqual(self.bot.protocol.encode(full.packet), self.bot.protocol.encode(valid))
        with self.assertRaises(FrozenInstanceError):
            full.block_explosion.radius = 0
        with self.assertRaises(TypeError):
            full.block_explosion.positions[0][0] = 0
        self.assertEqual((legacy.dimension_id, legacy.position, legacy.data, legacy.block_explosion),
                         (2, (2, 3, 4), -19, None))
        self.assertEqual((no_positions.dimension_id, no_positions.data, no_positions.block_explosion),
                         (2, None, BlockExplosionParticles(4.5, ())))
        self.assertEqual([(event.event_id, event.block_explosion) for event in seen[3:]],
                         [(2025, None), (2027, None), (0x4005, None)])
        self.assertIsNotNone(seen[4].vibration)
        self.assertEqual([event.event_id for event in sounds], [1005])
        self.assertIsNone(ParticleEvent(0, name, (0, 0, 0), ordinary).block_explosion)
        self.assertEqual(sent, [])

    async def test_protocol_2193_keeps_record_started_on_the_raw_stream_only(self):
        await self.bot.close()
        self.bot = Bot("OlderFeedbackObserver", protocol=2193)
        self.b = self.bot.protocol.binding
        self.addAsyncCleanup(self.bot.close)
        await self.join()
        events = []
        self.bot.subscribe_block_events(events.append, kind="record_started")
        pending = asyncio.create_task(self.bot.wait_for_block_event(kind="record_started"))
        raw_wait = asyncio.create_task(self.bot.packets.wait_for_packet(self.b.RecordStartedPacket.ID, timeout=1))
        await asyncio.sleep(0)
        raw = RawPacket(352, bytes.fromhex("10b803100100000000000000"))
        self.incoming.put_nowait(write_batch((raw,)))
        self.assertEqual(await raw_wait, raw)
        self.assertEqual(self.bot.protocol.decode(raw).server_sound_handle, 1)
        self.assertEqual(events, [])
        self.assertFalse(pending.done())
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending

    async def test_particle_keeps_wire_dimension_attachment_and_dispatch_dimension(self):
        b = self.b
        pos = b.Vec3(x=-1.375, y=221.25, z=3.75)
        particle = b.SpawnParticleEffectPacket(
            vanilla_dimension_id=2, actor_id=91, pos=pos, effect_name="minecraft:basic_flame_particle",
            molang_variables='{"variable.a":1.5}',
        )
        wait = asyncio.create_task(self.bot.wait_for_particle("minecraft:basic_flame_particle", timeout=1))
        await asyncio.sleep(0)
        self.push(b.ChangeDimensionPacket(dimension_id=1, pos=pos), particle,
                  b.ChangeDimensionPacket(dimension_id=2, pos=pos))
        event = await wait
        self.assertEqual((event.dimension_id, event.position), (1, (-1.375, 221.25, 3.75)))
        self.assertEqual(event.packet, particle)
        self.assertIsNone(event.event_id)
        self.assertIsNone(event.data)

    async def test_block_particles_are_opt_in_and_keep_wire_fields(self):
        b = self.b
        position = (-1.5, 220.5, 3.75)
        pos = b.Vec3(x=position[0], y=position[1], z=position[2])
        native = [b.LevelEventPacket(event_id=event_id, pos=pos, data=-2108756090)
                  for event_id in (3603, 3604, 3605, 3606, 3607, 3608, 2001)]
        other_position = b.LevelEventPacket(event_id=3604, pos=b.Vec3(x=-2, y=220.5, z=3.75), data=-1)
        unrelated = b.LevelEventPacket(event_id=3609, pos=pos, data=65)
        crack = b.LevelEventPacket(event_id=3602, pos=pos, data=4369)
        stop = b.LevelEventPacket(event_id=3601, pos=b.Vec3(x=0, y=0, z=0))
        flame = b.SpawnParticleEffectPacket(pos=pos, effect_name="minecraft:basic_flame_particle")
        hit = b.LevelSoundEventPacket(pos=pos, sound_event="hit", data=-2108756090)
        opted_in, ordinary, particles, sounds = [], [], [], []
        self.bot.subscribe_block_events(opted_in.append, position=position, kind="block_particle")
        self.bot.subscribe_block_events(ordinary.append)
        self.bot.subscribe_particle(particles.append)
        self.bot.subscribe_sound(sounds.append)
        async with asyncio.TaskGroup() as group:
            first = group.create_task(self.bot.wait_for_block_event(position, kind="block_particle", timeout=1))
            legacy = group.create_task(self.bot.wait_for_block_event(timeout=1))
            named = group.create_task(self.bot.wait_for_particle(flame.effect_name, timeout=1))
            await asyncio.sleep(0)
            self.push(other_position, unrelated, flame, b.ChangeDimensionPacket(dimension_id=1, pos=pos),
                      *native, crack, hit, stop, b.ChangeDimensionPacket(dimension_id=2, pos=pos))

        self.assertEqual([event.packet for event in opted_in], native)
        self.assertEqual([(event.kind, event.dimension_id, event.position) for event in opted_in],
                         [("block_particle", 1, position)] * len(native))
        self.assertEqual(first.result(), opted_in[0])
        self.assertEqual([(event.kind, event.position, event.packet) for event in ordinary],
                         [("crack_progress", position, crack), ("crack_end", None, stop)])
        self.assertEqual(legacy.result(), ordinary[0])
        self.assertEqual([event.packet for event in particles], [other_position, unrelated, flame, *native])
        self.assertEqual(named.result(), particles[2])
        self.assertEqual([event.packet for event in sounds], [hit])

    async def test_block_particle_wait_only_decodes_level_event_packets(self):
        b = self.b
        event = b.LevelEventPacket(event_id=2001, pos=b.Vec3(x=0, y=0, z=0), data=-5)
        pending = asyncio.create_task(self.bot.wait_for_block_event(kind="block_particle", timeout=1))
        await asyncio.sleep(0)
        self.incoming.put_nowait(write_batch((RawPacket(b.BlockEventPacket.ID, b""), self.bot.protocol.encode(event))))
        observed = await pending
        self.assertEqual((observed.position, observed.packet), ((0, 0, 0), event))

    async def test_note_tuning_is_opt_in_and_requires_a_current_note_block(self):
        b = self.b
        cell = (-3, 220, 17)
        pos = b.BlockPos(x=cell[0], y=cell[1], z=cell[2])
        note = b.LevelSoundEventPacket(pos=b.Vec3(x=cell[0], y=cell[1], z=cell[2]), sound_event="note", data=5385)

        def event(tuning, instrument=21):
            return b.BlockEventPacket(pos=pos, b0=instrument, b1=tuning)

        initial, later = event(1), event(2)
        minimum, maximum = event(0, 0), event(24, 26)
        packets = [initial, later, event(-1), event(25), minimum, maximum, initial, later]
        generic, sounds, tuning, explicit_blocks = [], [], [], []
        self.bot.subscribe_block_events(generic.append)
        self.bot.subscribe_block_events(sounds.append, kind="note")
        self.bot.subscribe_block_events(tuning.append, position=cell, kind="note_tuning")
        self.bot.subscribe_block_events(explicit_blocks.append, kind="block")
        async with asyncio.TaskGroup() as group:
            tuned = group.create_task(self.bot.wait_for_block_event(cell, kind="note_tuning", timeout=1))
            legacy = group.create_task(self.bot.wait_for_block_event(cell, timeout=1))
            drained = group.create_task(self.bot.packets.wait_for_packet(b.SetTimePacket.ID, timeout=1))
            await asyncio.sleep(0)
            self.push(initial, note, b.UpdateBlockPacket(pos=pos, runtime_id=0x80310E21, layer=0), later,
                      b.UpdateBlockPacket(pos=pos, runtime_id=166024317, layer=0), packets[2], packets[3],
                      minimum, maximum, initial, note, b.UpdateBlockPacket(pos=pos, runtime_id=0x80310E21, layer=0),
                      later, b.SetTimePacket(time=42))

        self.assertEqual([event.packet for event in generic], [initial, note, *packets[1:-1], note, later])
        self.assertEqual([event.packet for event in explicit_blocks], packets)
        self.assertEqual(legacy.result().kind, "block")
        self.assertIsNone(legacy.result().note_tuning)
        self.assertEqual([(event.note_tuning, event.instrument_id) for event in tuning], [(0, 0), (24, 26), (1, 21)])
        self.assertEqual([event.packet for event in tuning], [minimum, maximum, initial])
        self.assertEqual(tuned.result(), tuning[0])
        self.assertIsNone(tuning[1].instrument_sound)
        self.assertEqual(tuning[2].instrument_sound, "note.skeleton")
        self.assertTrue(all(event.note_pitch is None for event in tuning))
        self.assertEqual([(event.note_pitch, event.note_tuning) for event in sounds], [(9, None), (9, None)])
        with self.assertRaises(FrozenInstanceError):
            tuning[0].note_tuning = 5

    async def test_subscriptions_deliver_every_matching_packet_in_dispatch_order(self):
        b = self.b
        cell = (3, 220, 7)
        pos = b.Vec3(x=3, y=220, z=7)
        history = b.StopSoundPacket(name="history")
        first_sound = b.PlaySoundPacket(name="random.pop", pos=b.BlockPos(x=24, y=1760, z=56))
        other_sound = b.PlaySoundPacket(name="random.orb")
        stop = b.StopSoundPacket(name="random.pop")
        note = b.LevelSoundEventPacket(pos=pos, sound_event="note", data=257)
        particle = b.SpawnParticleEffectPacket(
            vanilla_dimension_id=2, actor_id=91, pos=pos, effect_name="minecraft:basic_flame_particle",
            molang_variables='{"variable.a":1.5}',
        )
        other_particle = b.SpawnParticleEffectPacket(effect_name="minecraft:basic_smoke_particle")
        lid = b.BlockEventPacket(pos=self.pos(cell), b0=1, b1=1)
        other_lid = b.BlockEventPacket(pos=self.pos((4, 220, 7)), b0=1, b1=1)
        self.push(history)
        self.assertEqual((await self.bot.wait_for_sound(timeout=1)).packet, history)

        seen, sounds, particles, blocks = [], [], [], []
        self.bot.subscribe_sound(lambda event: seen.append(("sound", event)))
        self.bot.subscribe_particle(lambda event: seen.append(("particle", event)))
        self.bot.subscribe_block_events(lambda event: seen.append(("block", event)))
        self.bot.subscribe_sound(sounds.append, name="random.pop", kind="play")
        self.bot.subscribe_particle(particles.append, name=particle.effect_name)
        self.bot.subscribe_block_events(blocks.append, position=cell, kind="chest_open")
        async with asyncio.TaskGroup() as group:
            sound_wait = group.create_task(self.bot.wait_for_sound("random.pop", kind="play", timeout=1))
            particle_wait = group.create_task(self.bot.wait_for_particle(particle.effect_name, timeout=1))
            block_wait = group.create_task(self.bot.wait_for_block_event(cell, kind="chest_open", timeout=1))
            cancelled = group.create_task(self.bot.wait_for_sound("random.pop", kind="play"))
            await asyncio.sleep(0)
            cancelled.cancel()
            self.push(first_sound, other_sound, stop, particle, other_particle,
                      b.ChangeDimensionPacket(dimension_id=1, pos=pos),
                      b.UpdateBlockPacket(pos=lid.pos, runtime_id=0x2C383C60),
                      b.UpdateBlockPacket(pos=other_lid.pos, runtime_id=0x2C383C60),
                      note, other_lid, lid, particle, first_sound,
                      b.ChangeDimensionPacket(dimension_id=2, pos=pos))

        self.assertTrue(cancelled.cancelled())
        self.assertEqual([(source, event.dimension_id, event.packet) for source, event in seen], [
            ("sound", 0, first_sound), ("sound", 0, other_sound), ("sound", 0, stop),
            ("particle", 0, particle), ("particle", 0, other_particle),
            ("sound", 1, note), ("block", 1, note), ("block", 1, other_lid), ("block", 1, lid),
            ("particle", 1, particle), ("sound", 1, first_sound),
        ])
        self.assertEqual([(event.dimension_id, event.position) for event in sounds], [(0, cell), (1, cell)])
        self.assertEqual([(event.dimension_id, event.position) for event in particles], [(0, cell), (1, cell)])
        self.assertEqual([(event.kind, event.position) for event in blocks], [("chest_open", cell)])
        self.assertEqual((sound_wait.result(), particle_wait.result(), block_wait.result()),
                         (sounds[0], particles[0], blocks[0]))

    async def test_unsubscribe_is_immediate_and_callback_error_is_isolated(self):
        first = self.b.StopSoundPacket(name="first")
        second = self.b.StopSoundPacket(name="second")
        removed, kept = [], []
        failure = ValueError("sound observer failed")
        cancellation = asyncio.CancelledError("observer cancelled itself")

        def remove_and_fail(_event):
            unsubscribe()
            unsubscribe()
            raise failure

        def fail_with_cancellation(_event):
            raise cancellation

        stop_failure = self.bot.subscribe_sound(remove_and_fail, name="first")
        unsubscribe = self.bot.subscribe_sound(removed.append)
        self.bot.subscribe_sound(fail_with_cancellation, name="first")
        self.bot.subscribe_sound(kept.append)
        waiting = asyncio.create_task(self.bot.wait_for_sound("second", timeout=1))
        await asyncio.sleep(0)
        with patch.object(asyncio.get_running_loop(), "call_exception_handler") as report:
            self.push(first, second)
            self.assertEqual((await waiting).packet, second)

        stop_failure()
        self.assertEqual(removed, [])
        self.assertEqual([event.packet for event in kept], [first, second])
        self.assertEqual([(call.args[0]["message"], call.args[0]["exception"]) for call in report.call_args_list],
                         [("packet observer failed", failure), ("packet observer failed", cancellation)])

    async def test_first_subscription_rejects_after_game_disconnect(self):
        waiting = asyncio.create_task(self.bot.wait_for_server_disconnect(timeout=1))
        await asyncio.sleep(0)
        self.push(self.b.DisconnectPacket())
        await waiting
        self.assertFalse(self.bot.packets._reader_end_result()[0])
        with self.assertRaises(ConnectionError):
            self.bot.subscribe_particle(lambda _: None)

    async def test_disconnect_stops_delivery_before_trailing_packets_and_rejoin(self):
        b = self.b
        old_feedback = self.bot._feedback
        seen, errors = [], []
        unsubscribe = self.bot.subscribe_sound(seen.append)
        self.bot.subscribe_particle(seen.append)
        self.bot.subscribe_block_events(seen.append)

        def inspect(raw):
            if raw.packet_id == b.DisconnectPacket.ID:
                try:
                    self.bot.subscribe_sound(seen.append)
                except ConnectionError as error:
                    errors.append(error)

        self.addCleanup(self.bot.packets.subscribe_raw(inspect))
        last = b.StopSoundPacket(name="late")
        waiting = asyncio.create_task(self.bot.wait_for_sound("late", timeout=1))
        await asyncio.sleep(0)
        self.push(b.DisconnectPacket(), b.SpawnParticleEffectPacket(effect_name="late"), b.BlockEventPacket(),
                  b.LevelEventPacket(event_id=1005), b.LevelEventPacket(event_id=2025), last)
        self.assertEqual((await waiting).packet, last)
        self.assertEqual(len(errors), 1)
        self.assertEqual(seen, [])
        with self.assertRaises(ConnectionError):
            old_feedback.subscribe_block_events(seen.append)
        await self.bot.close()

        await self.join()
        new = []
        self.bot.subscribe_sound(new.append)
        unsubscribe()
        self.push(last)
        self.assertEqual((await self.bot.wait_for_sound(timeout=1)).packet, last)
        self.assertEqual([event.packet for event in new], [last])
        self.assertEqual(seen, [])

    async def test_reader_failure_releases_callbacks_and_rejects_new_subscriptions(self):
        def listener(_event):
            self.fail("unexpected particle callback")

        callback = weakref.ref(listener)
        unsubscribe = self.bot.subscribe_particle(listener)
        del listener
        ended = asyncio.Event()
        self.bot.packets.subscribe_reader_end(lambda _cause: ended.set())
        self.incoming.put_nowait(b"\x02\x00")
        await asyncio.wait_for(ended.wait(), timeout=1)
        self.assertIsNone(callback())
        unsubscribe()
        with self.assertRaises(ConnectionError):
            self.bot.subscribe_particle(lambda _: None)
        with self.assertRaisesRegex(ValueError, "truncated packet in batch"):
            await self.bot.close()

    async def test_sound_after_spawn_uses_the_dimension_changed_during_login(self):
        b = self.b
        stopped = b.StopSoundPacket(name="random.pop")

        async def sound():
            waiting = asyncio.create_task(self.bot.wait_for_sound("random.pop", kind="stop", timeout=1))
            await asyncio.sleep(0)
            self.push(stopped)
            return await waiting

        self.assertEqual((await sound()).dimension_id, 0)
        await self.bot.close()
        await self.join(b.SetHealthPacket(health=17), b.ChangeDimensionPacket(dimension_id=1))
        event = await sound()
        self.assertEqual(event.dimension_id, 1)
        self.assertEqual(event.packet, stopped)
        self.assertEqual(self.bot.health, 17)

    async def test_only_observed_block_feedback_gets_derived_kinds(self):
        b = self.b
        chest_pos = b.BlockPos(x=0, y=220, z=4)
        note_pos = b.Vec3(x=-1, y=220, z=4)
        piston_pos = b.BlockPos(x=1, y=220, z=5)
        generic = b.BlockEventPacket(pos=b.BlockPos(x=-1, y=220, z=4), b0=1, b1=1)
        lid = b.BlockEventPacket(pos=chest_pos, b0=1, b1=1)
        arm = b.BlockActorDataPacket(pos=piston_pos, data=nbt.CompoundTag({
            "id": nbt.StringTag("PistonArm"), "State": nbt.ByteTag(3), "Progress": nbt.FloatTag(1.0),
        }))
        note = b.LevelSoundEventPacket(pos=note_pos, sound_event="note", data=257)
        ended = b.LevelEventPacket(event_id=3601, pos=b.Vec3(x=0, y=0, z=0), data=0)
        async with asyncio.TaskGroup() as group:
            ambiguous = group.create_task(self.bot.wait_for_block_event(kind="block", timeout=1))
            opened = group.create_task(self.bot.wait_for_block_event((0, 220, 4), kind="chest_open", timeout=1))
            piston = group.create_task(self.bot.wait_for_block_event((1, 220, 5), kind="piston_retracting", timeout=1))
            played_note = group.create_task(self.bot.wait_for_block_event(kind="note", timeout=1))
            crack = group.create_task(self.bot.wait_for_block_event(kind="crack_end", timeout=1))
            await asyncio.sleep(0)
            self.push(b.LevelEventPacket(event_id=3001, pos=note_pos, data=0), generic,
                      b.UpdateBlockPacket(pos=chest_pos, runtime_id=0x2C383C60), lid, arm, note, ended)

        self.assertEqual(ambiguous.result().packet, generic)
        self.assertEqual(opened.result().packet, lid)
        self.assertEqual(piston.result().packet.data["Progress"].value, 1.0)
        self.assertIsNone(piston.result().instrument_id)
        self.assertEqual(played_note.result().packet.data, 257)
        self.assertEqual((played_note.result().note_pitch, played_note.result().instrument_id), (1, 1))
        self.assertEqual(played_note.result().instrument_sound, "note.bd")
        for event in (ambiguous, opened, piston, crack):
            self.assertIsNone(event.result().instrument_sound)
        self.assertIsNone(crack.result().position)
        self.assertEqual(crack.result().packet, ended)
        for event in (ambiguous, opened, piston, played_note, crack):
            self.assertIsNone(event.result().piston_attached_blocks)

    async def test_negative_and_unknown_note_data_keep_the_native_packet(self):
        for data, instrument_id, pitch in ((-1, None, None), (6665, 26, 9)):
            with self.subTest(data=data):
                packet = self.b.LevelSoundEventPacket(sound_event="note", data=data)
                event = await self.block_event(packet, kind="note")
                self.assertEqual(event.packet, packet)
                self.assertEqual((event.instrument_id, event.note_pitch), (instrument_id, pitch))
                self.assertIsNone(event.instrument_sound)

    async def test_pending_observation_ends_on_close(self):
        feedback = self.bot._feedback
        packets = self.bot.packets
        player_state = self.bot._player_state
        drain_player_state = player_state.aclose
        sounds = []
        self.bot.subscribe_sound(sounds.append)
        late = self.b.StopSoundPacket(name="late")

        async def drain_with_packet():
            self.push(late)
            raw = await packets.wait_for_packet(late.ID, timeout=1)
            self.assertEqual(self.bot.protocol.decode(raw), late)
            await drain_player_state()

        waiting = asyncio.create_task(self.bot.wait_for_sound("sound_ignite", kind="level_event"))
        particle = asyncio.create_task(self.bot.wait_for_particle("particle_explosion"))
        await asyncio.sleep(0)
        with patch.object(player_state, "aclose", side_effect=drain_with_packet):
            await self.bot.close()
        self.assertEqual(sounds, [])
        for task in (waiting, particle):
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(task, 1)
        with self.assertRaises(ConnectionError):
            feedback.subscribe_sound(lambda _: None)
        with self.assertRaises(RuntimeError):
            self.bot.subscribe_sound(lambda _: None)

    def pos(self, cell):
        return self.b.BlockPos(x=cell[0], y=cell[1], z=cell[2])

    def chest_root(self, cell, partner, lead, **override):
        fields = dict(id=nbt.StringTag("Chest"), x=nbt.IntTag(cell[0]), y=nbt.IntTag(cell[1]), z=nbt.IntTag(cell[2]),
                      pairx=nbt.IntTag(partner[0]), pairz=nbt.IntTag(partner[2]), pairlead=nbt.ByteTag(lead))
        fields.update(override)
        return self.b.BlockActorDataPacket(pos=self.pos(cell), data=nbt.CompoundTag(fields))

    async def block_event(self, *packets, position=None, kind=None):
        pending = asyncio.create_task(self.bot.wait_for_block_event(position=position, kind=kind, timeout=1))
        await asyncio.sleep(0)
        self.push(*packets)
        return await pending

    async def test_single_trapped_chest_lid_needs_a_known_main_layer(self):
        b = self.b
        position = (5, 220, 10)
        # Lid packet bodies and the main-layer runtime ID captured on vanilla 2225.
        opened = RawPacket(b.BlockEventPacket.ID, bytes.fromhex("0ab803140202"))
        closed = RawPacket(b.BlockEventPacket.ID, bytes.fromhex("0ab803140200"))
        extra, main = (
            self.bot.protocol.encode(b.UpdateBlockPacket(pos=self.pos(position), runtime_id=0x316625E3, layer=layer))
            for layer in (1, 0)
        )
        async with asyncio.TaskGroup() as group:
            generic = group.create_task(self.bot.wait_for_block_event(position, kind="block", timeout=1))
            lid_open = group.create_task(self.bot.wait_for_block_event(position, kind="chest_open", timeout=1))
            lid_close = group.create_task(self.bot.wait_for_block_event(position, kind="chest_close", timeout=1))
            await asyncio.sleep(0)
            self.incoming.put_nowait(write_batch((extra, opened, main, opened, closed)))

        for waiter, kind, raw in ((generic, "block", opened), (lid_open, "chest_open", opened),
                                  (lid_close, "chest_close", closed)):
            event = waiter.result()
            self.assertEqual((event.kind, event.position, event.chest_partner), (kind, position, None))
            self.assertEqual(self.bot.protocol.encode(event.packet), raw)

    async def test_ender_and_shulker_lids_keep_the_packet_position_and_never_pair(self):
        b = self.b
        for index, state_id in enumerate((1239582919, 2647010207, 670752730)):
            # Main-layer runtime IDs captured for the ender, undyed and red containers.
            target, neighbor = (0, 220, index), (1, 220, index)
            opened = b.BlockEventPacket(pos=self.pos(target), b0=1, b1=1)
            closed = b.BlockEventPacket(pos=self.pos(target), b0=1, b1=0)
            next_door = b.BlockEventPacket(pos=self.pos(neighbor), b0=1, b1=1)
            events = []
            unsubscribe = self.bot.subscribe_block_events(events.append, position=target)
            try:
                event = await self.block_event(
                    b.UpdateBlockPacket(pos=self.pos(target), runtime_id=state_id),
                    b.UpdateBlockPacket(pos=self.pos(neighbor), runtime_id=state_id),
                    self.chest_root(target, neighbor, 1), self.chest_root(neighbor, target, 0),
                    next_door, opened, opened, closed, position=target, kind="chest_close",
                )
            finally:
                unsubscribe()
            self.assertEqual(event, events[-1])
            self.assertEqual([(row.kind, row.position, row.chest_partner, row.packet) for row in events], [
                ("chest_open", target, None, opened), ("chest_open", target, None, opened),
                ("chest_close", target, None, closed),
            ])

    async def test_lid_feedback_uses_observed_main_layer_and_vanilla_names(self):
        b = self.b
        target = (0, 220, 5)
        await self.bot.close()
        await self.join(block_properties=(ServerBlockProperty(name="fixture:red_shulker_box"),
                                          ServerBlockProperty(name="fixture:waxed_copper_chest")))
        event = b.BlockEventPacket(pos=self.pos(target), b0=1, b1=1)
        stone, custom_id, red = 2150698529, 0xD15C0000, 670752730
        for state_id in (None, stone, custom_id):
            with self.subTest(state_id=state_id):
                update = [] if state_id is None else [b.UpdateBlockPacket(pos=self.pos(target), runtime_id=state_id)]
                feedback = await self.block_event(
                    b.UpdateBlockPacket(pos=self.pos(target), runtime_id=red, layer=1), *update, event,
                    position=target,
                )
                self.assertEqual((feedback.kind, feedback.chest_partner, feedback.packet), ("block", None, event))
                self.assertEqual(self.bot.observed_block_state(target, layer=1).name, "minecraft:red_shulker_box")
                if state_id is None:
                    self.assertIsNone(self.bot.observed_block(target))
                else:
                    self.assertEqual(self.bot.observed_block(target).runtime_id, state_id)
                    if state_id == stone:
                        self.assertEqual(self.bot.observed_block_state(target).name, "minecraft:stone")
        self.assertIsNone(self.bot.observed_block_state(target))

    async def test_copper_chest_lids_cover_the_eight_vanilla_block_names(self):
        b = self.b
        variants = (
            ("copper_chest", 3967469775), ("exposed_copper_chest", 987437688),
            ("weathered_copper_chest", 3584681075), ("oxidized_copper_chest", 2756911751),
            ("waxed_copper_chest", 2420240159), ("waxed_exposed_copper_chest", 3794255368),
            ("waxed_weathered_copper_chest", 998383803), ("waxed_oxidized_copper_chest", 1084588487),
        )
        for index, (name, runtime_id) in enumerate(variants):
            with self.subTest(name=name):
                target = (0, 220, index)
                position = self.pos(target)
                opened = await self.block_event(
                    b.UpdateBlockPacket(pos=position, runtime_id=runtime_id),
                    b.BlockEventPacket(pos=position, b0=1, b1=1), position=target,
                )
                closed = await self.block_event(b.BlockEventPacket(pos=position, b0=1, b1=0), position=target)
                self.assertEqual(self.bot.observed_block_state(target).name, f"minecraft:{name}")
                self.assertEqual((opened.kind, closed.kind), ("chest_open", "chest_close"))
                self.assertIsNone(opened.chest_partner)
                self.assertIsNone(closed.chest_partner)

    async def test_chest_partner_needs_two_current_reciprocal_roots_and_filters_original_position(self):
        b = self.b
        lead, partner = (3, 220, 7), (3, 220, 8)
        opened = b.BlockEventPacket(pos=self.pos(lead), b0=1, b1=1)
        closed = b.BlockEventPacket(pos=self.pos(partner), b0=1, b1=0)
        for variant, lead_id, partner_id in (("ordinary", 0x2C383C60, 0x553014DD),
                                             ("trapped", 0x316625E3, 0x499CF151),
                                             ("copper", 1415168726, 1415168726)):
            with self.subTest(variant=variant):
                partner_wait = asyncio.create_task(self.bot.wait_for_block_event(position=partner, timeout=1))
                self.addCleanup(partner_wait.cancel)
                event = await self.block_event(
                    b.UpdateBlockPacket(pos=self.pos(lead), runtime_id=lead_id),
                    b.UpdateBlockPacket(pos=self.pos(partner), runtime_id=partner_id),
                    self.chest_root(lead, partner, 1), self.chest_root(partner, lead, 0), opened,
                    position=lead, kind="chest_open",
                )
                self.assertEqual((event.position, event.chest_partner, event.packet, event.piston_face),
                                 (lead, partner, opened, None))
                self.assertFalse(partner_wait.done())
                self.push(closed)
                confirmed = await partner_wait
                self.assertEqual((confirmed.position, confirmed.chest_partner, confirmed.kind, confirmed.packet),
                                 (partner, lead, "chest_close", closed))

    async def test_chest_partner_stays_unknown_without_current_matching_typed_chest_roots(self):
        b = self.b
        for index, reason in enumerate(("missing", "one_way", "same_lead", "wrong_type", "wrong_root_cell",
                                        "mixed_trapped_peer", "mixed_ordinary_peer", "mixed_copper_variant",
                                        "disconnected", "non_lid")):
            with self.subTest(reason=reason):
                pos = (5, 220, index)
                peer = (7 if reason == "disconnected" else 6, 220, index)
                sample = []
                if reason != "missing":
                    override = {}
                    if reason == "wrong_type":
                        override["pairlead"] = nbt.IntTag(0)
                    if reason == "wrong_root_cell":
                        override["y"] = nbt.IntTag(221)
                    sample.append(self.chest_root(
                        peer, (4, 220, index) if reason == "one_way" else pos,
                        1 if reason == "same_lead" else 0, **override,
                    ))
                lead_id, peer_id = {
                    "mixed_ordinary_peer": (0x316625E3, 0x2C383C60),
                    "mixed_trapped_peer": (0x2C383C60, 0x499CF151),
                    "mixed_copper_variant": (1415168726, 1084588487),
                }.get(reason, (0x2C383C60, 0x2C383C60))
                event = await self.block_event(
                    b.UpdateBlockPacket(pos=self.pos(pos), runtime_id=lead_id),
                    b.UpdateBlockPacket(pos=self.pos(peer), runtime_id=peer_id),
                    self.chest_root(pos, peer, 1), *sample,
                    b.BlockEventPacket(pos=self.pos(pos), b0=1, b1=2 if reason == "non_lid" else 1),
                )
                self.assertIsNone(event.chest_partner)
                self.assertEqual(event.kind, "block" if reason == "non_lid" else "chest_open")

        pos, peer = (7, 220, 7), (8, 220, 7)
        event = await self.block_event(
            b.UpdateBlockPacket(pos=self.pos(pos), runtime_id=0x2C383C60),
            b.UpdateBlockPacket(pos=self.pos(peer), runtime_id=0x2C383C60),
            self.chest_root(pos, peer, 1), self.chest_root(peer, pos, 0),
            b.ChangeDimensionPacket(dimension_id=1, pos=b.Vec3(x=8, y=65, z=7)),
            b.UpdateBlockPacket(pos=self.pos(pos), runtime_id=0x2C383C60),
            b.UpdateBlockPacket(pos=self.pos(peer), runtime_id=0x2C383C60),
            b.BlockEventPacket(pos=self.pos(pos), b0=1, b1=0),
        )
        self.assertEqual((event.dimension_id, event.kind, event.chest_partner), (1, "chest_close", None))

    def piston_arm(self, position, stage, **fields):
        return self.b.BlockActorDataPacket(pos=self.pos(position), data=nbt.CompoundTag({
            "id": nbt.StringTag("PistonArm"), "State": nbt.ByteTag(stage), **fields,
        }))

    async def test_piston_attached_blocks_preserve_signed_coordinates_and_packet_order(self):
        b = self.b
        position = (7, 220, -3)
        sources = ((8, -32, -6), (-4, 220, 9), (20, 221, -11))
        attached = nbt.ListTag([nbt.IntTag(axis) for cell in sources for axis in cell])
        other_actor = b.BlockActorDataPacket(pos=self.pos(position), data=nbt.CompoundTag({
            "id": nbt.StringTag("Chest"), "State": nbt.ByteTag(1), "AttachedBlocks": attached,
        }))
        for stage, kind in ((1, "piston_extending"), (9, "piston")):
            with self.subTest(stage=stage):
                arm = self.piston_arm(position, stage, AttachedBlocks=attached)
                event = await self.block_event(other_actor, arm, position=position)
                self.assertEqual((event.kind, event.position, event.piston_face, event.packet),
                                 (kind, position, None, arm))
                self.assertEqual(event.piston_attached_blocks, sources)
                event.packet.data = nbt.CompoundTag({"AttachedBlocks": nbt.ListTag([])})
                self.assertEqual(event.piston_attached_blocks, sources)

    async def test_piston_attached_blocks_distinguish_empty_reports_from_unknown(self):
        position = (1, 220, 5)
        ints = [nbt.IntTag(value) for value in (-4, 220, 8, 9)]
        for stage, kind, fields, expected in (
            (1, "piston_extending", {"AttachedBlocks": nbt.ListTag(ints[:3])}, ((-4, 220, 8),)),
            (2, "piston_extended", {"AttachedBlocks": nbt.ListTag([])}, ()),
            (0, "piston_retracted", {"AttachedBlocks": nbt.ListTag([], int(nbt.Type.INT))}, ()),
            (3, "piston_retracting", {}, None),
            (3, "piston_retracting", {"AttachedBlocks": nbt.IntArrayTag([-4, 220, 8])}, None),
            (3, "piston_retracting", {"AttachedBlocks": nbt.ListTag(ints)}, None),
            (3, "piston_retracting", {"AttachedBlocks": nbt.ListTag([nbt.ShortTag(1)] * 3)}, None),
        ):
            with self.subTest(stage=stage, fields=fields):
                arm = self.piston_arm(position, stage, **fields)
                event = await self.block_event(arm, position=position, kind=kind)
                self.assertEqual(event.packet, arm)
                self.assertEqual(event.piston_attached_blocks, expected)

    async def test_piston_face_matches_base_states_and_preserves_each_raw_phase(self):
        b = self.b
        samples = (
            (1899755433, 0), (1961230256, 1), (1776805787, 3), (1838280610, 2), (1653856141, 5), (1715330964, 4),
            (2363112454, 0), (2301637631, 1), (2486062100, 3), (2424587277, 2), (2609011746, 5), (2547536923, 4),
        )
        phases = "piston_retracted", "piston_extending", "piston_extended", "piston_retracting"
        for index, (runtime, face) in enumerate(samples):
            with self.subTest(runtime=runtime):
                cell = (0, 220, index)
                arm = self.piston_arm(cell, index % 4)
                event = await self.block_event(b.UpdateBlockPacket(pos=self.pos(cell), runtime_id=runtime), arm)
                self.assertEqual((event.position, event.piston_face, event.kind, event.packet, event.chest_partner),
                                 (cell, face, phases[index % 4], arm, None))

        # A piston head (even in the same direction) and an unobserved cell cannot resolve a face.
        for runtime in (4162255293, None):
            cell = (0, 221 if runtime is not None else 222, 0)
            observed = () if runtime is None else (b.UpdateBlockPacket(pos=self.pos(cell), runtime_id=runtime),)
            event = await self.block_event(*observed, self.piston_arm(cell, 1))
            self.assertEqual((event.kind, event.piston_face), ("piston_extending", None))
        invalid_phase = await self.block_event(self.piston_arm((0, 220, 0), 9))
        self.assertEqual((invalid_phase.kind, invalid_phase.piston_face), ("piston", None))

    async def test_sequential_piston_state_requires_a_verified_vanilla_palette(self):
        await self.bot.close()
        await self.join(hashed=False)
        position = (0, 220, 0)
        for sequence, face in ((4127, 0), (10497, 5)):
            self.assertEqual(vanilla_block_state(sequence, hashed=False).piston_face, face)
            event = await self.block_event(self.b.UpdateBlockPacket(pos=self.pos(position), runtime_id=sequence),
                                           self.piston_arm(position, 0))
            self.assertEqual((event.kind, event.piston_face), ("piston_retracted", None))
