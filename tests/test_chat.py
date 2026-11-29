import asyncio
import re
import unittest
import zlib
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from bedrock_protocol import TextPacketType
from endpilot import Bot, IncomingChat, ResourcePackIndex, TextEvent, TextTranslations
from endpilot.chat import Chat, ChatMessage
from endpilot.compression import PacketConnection
from endpilot.login import JoinSession
from endpilot.protocol import Protocol, RawPacket, read_batch, write_batch


# Stock 2225 reply to /list with sendCommandFeedback disabled.
_SILENT_LIST_OUTPUT = RawPacket(79, bytes.fromhex(
    "06706c61796572e7412d4b3ab36e540acbbc33829e0ba40000000000000000000673696c656e74010000000215636f6d6d"
    "616e64732e706c61796572732e6c6973740102013201341b636f6d6d616e64732e706c61796572732e6c6973742e6e616d"
    "657301011e436861744c6973745769746e6573732c20436861744c6973744163746f7200"
))


class ChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_typed_chat_send_and_filtered_server_observation(self):
        protocol = Protocol(2193)
        stream = SimpleNamespace(
            protocol=protocol, send=AsyncMock(), wait_for_packet=AsyncMock(),
            subscribe_raw=lambda _: lambda: None, subscribe_reader_end=lambda _: lambda: None,
        )
        chat = Chat(stream, "EndPilotTest")
        await chat.send("hello from player")
        sent = stream.send.await_args.args[0]
        encoded = protocol.encode(sent)
        decoded = protocol.decode(encoded)
        self.assertEqual(encoded.packet_id, 9)
        self.assertEqual(decoded.body.type, TextPacketType.CHAT)
        self.assertEqual(decoded.body.author, "EndPilotTest")
        self.assertEqual(decoded.body.message, "hello from player")

        text = protocol.binding.packets[9]
        def incoming(author, message, kind=TextPacketType.CHAT):
            packet = text(
                localize=False,
                body=text.AuthorAndMessage(type=kind, author=author, message=message),
                xuid="", platform_id="", filtered_message=None,
            )
            return protocol.encode(packet)

        async def wait(packet_id, *, match, timeout):
            self.assertEqual(packet_id, 9)
            self.assertEqual(timeout, 5)
            self.assertFalse(match(incoming("AnotherPlayer", "not this player")))
            self.assertTrue(match(incoming("EndPilotTest\u00a7r", "relay confirmed")))
            return incoming("EndPilotTest\u00a7r", "relay confirmed")

        stream.wait_for_packet.side_effect = wait
        observed = await chat.wait_for_message(author="EndPilotTest", timeout=5)
        self.assertEqual(observed, ChatMessage("EndPilotTest", "relay confirmed"))


class PublicChatPatternTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("PatternObserver")
        self.protocol = self.bot.protocol
        self.addAsyncCleanup(self.bot.close)
        await self.join()

    async def join(self, *, locale="en_US", resource_pack_index=None, player_unique_id=1, spawned=False):
        self.incoming = asyncio.Queue()
        self.transport = SimpleNamespace(recv=self.incoming.get, send=AsyncMock(), close=AsyncMock())
        settings = self.protocol.binding.NetworkSettingsPacket(
            compression_algorithm=self.protocol.binding.PacketCompressionAlgorithm.ZLIB,
            compression_threshold=1,
        )
        packets = PacketConnection(self.transport, self.protocol, settings)
        session = JoinSession(packets, self.bot.identity, "http://127.0.0.1:19132")
        session.player_id, session.player_unique_id = 1, player_unique_id
        session.resource_pack_index = resource_pack_index
        session.spawned = spawned
        with patch.object(JoinSession, "connect_nethernet", return_value=session):
            await self.bot.join_nethernet(session.address, locale=locale)

    async def configure_incoming(self, option, **kwargs):
        await self.bot.close()
        self.bot = Bot("PatternObserver", builtin_handlers={"chat": option}, **kwargs)
        self.protocol = self.bot.protocol
        self.addAsyncCleanup(self.bot.close)

    def player_chat(self, message, author="Player\u00a7r"):
        text = self.protocol.binding.packets[9]
        return text.AuthorAndMessage(type=TextPacketType.CHAT, author=author, message=message)

    async def deliver(self, *bodies):
        text = self.protocol.binding.packets[9]
        raw = [self.protocol.encode(text(
            localize=False, body=body, xuid="", platform_id="", filtered_message=None,
        )) for body in bodies]
        self.incoming.put_nowait(b"\xff" + write_batch(raw))
        await asyncio.sleep(0)

    async def arm(self, awaitable):
        task = asyncio.create_task(awaitable)

        async def cleanup():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        await asyncio.sleep(0)
        return task

    def command_request(self, batch):
        payload = zlib.decompress(batch[1:], wbits=-15) if batch[0] == 0 else batch[1:]
        raw, = read_batch(payload)
        request = self.protocol.decode(raw)
        self.assertIsInstance(request, self.protocol.binding.CommandRequestPacket)
        return request

    def silent_output(self, origin_uuid):
        b = self.protocol.binding
        recorded = self.protocol.decode(_SILENT_LIST_OUTPUT)
        self.assertEqual(recorded.output.type, b.CommandOutputType.SILENT)
        return self.protocol.encode(b.CommandOutputPacket(
            origin_data=b.CommandOriginData(type=recorded.origin_data.type, uuid=origin_uuid,
                                            request_id=recorded.origin_data.request_id,
                                            player_id=recorded.origin_data.player_id),
            output=recorded.output,
        ))

    async def test_named_incoming_shares_lazy_projections_between_waits_subscriptions_and_patterns(self):
        calls = []

        class Incoming(IncomingChat):
            def project_text(self, raw):
                event = super().project_text(raw)
                calls.append(event.message)
                if event.message == "drop":
                    return None
                return replace(event, author="Projected§r", message=f"{event.message} #{len(calls)}")

        await self.configure_incoming(Incoming)
        await self.join()
        await self.deliver(self.player_chat("idle"))
        self.assertEqual(calls, [])

        direct = await self.arm(self.bot.wait_for_text(message="direct #1", timeout=1))
        chat = await self.arm(self.bot.wait_for_chat(author="Projected", timeout=1))
        await self.deliver(self.player_chat("direct"))
        self.assertEqual((await direct).message, (await chat).message)
        self.assertEqual(calls, ["direct"])

        texts, other_texts, messages, other_messages = [], [], [], []
        self.bot.subscribe_text(texts.append)
        self.bot.subscribe_text(other_texts.append, author="Projected")
        self.bot.subscribe_chat(messages.append)
        self.bot.subscribe_chat(other_messages.append, author="Projected")
        pattern = self.bot.add_chat_pattern("repeat", (r"same #3", r"same #4"))
        display = self.bot.add_display_pattern("repeat", (r"<Projected> same #3", r"<Projected> same #4"))
        wants_raw = await self.arm(self.bot.wait_for_text(message="same #3", timeout=1))
        wants_chat = await self.arm(self.bot.wait_for_chat(timeout=1))
        wants_content = await self.arm(self.bot.wait_for_message("<Projected> same #3", timeout=1))
        wants_pattern = await self.arm(self.bot.wait_for_chat_match(pattern, timeout=1))
        wants_display = await self.arm(self.bot.wait_for_display_match(display, timeout=1))
        wire = []
        self.bot.packets.subscribe_raw(wire.append)
        repeated = self.player_chat("same")
        await self.deliver(self.player_chat("drop"), repeated, repeated)

        self.assertEqual(calls, ["direct", "drop", "same", "same"])
        self.assertEqual([event.message for event in texts], ["same #3", "same #4"])
        self.assertEqual(await wants_content, "<Projected> same #3")
        self.assertEqual(wire[1], wire[2])
        self.assertEqual([self.protocol.decode(raw).body.message for raw in wire], ["drop", "same", "same"])
        for first, second, match_event in zip(texts, other_texts, (await wants_display).events, strict=True):
            self.assertIs(first, second)
            self.assertIs(first, match_event)
        for first, second, match_message in zip(messages, other_messages, (await wants_pattern).messages, strict=True):
            self.assertIs(first, second)
            self.assertIs(first, match_message)
        self.assertIs(await wants_raw, texts[0])
        self.assertIs(await wants_chat, messages[0])

    async def test_disabling_named_chat_keeps_outbound_packets_and_structured_commands(self):
        for option in (False, None):
            with self.subTest(option=option):
                await self.configure_incoming(option)
                with self.assertRaisesRegex(RuntimeError, "^player has not joined$"):
                    self.bot.subscribe_chat(self.fail)
                await self.join()
                with self.assertRaisesRegex(RuntimeError, "^incoming chat is disabled$"):
                    self.bot.subscribe_chat(self.fail)
                with self.assertRaisesRegex(RuntimeError, "^incoming chat is disabled$"):
                    await self.bot.wait_for_text(timeout=0)
                with self.assertRaisesRegex(RuntimeError, "^incoming chat is disabled$"):
                    self.bot.add_display_pattern("ignored", "line")

                wire, sent = [], []
                self.bot.packets.subscribe_raw(wire.append)
                await self.deliver(self.player_chat("unchanged"))
                self.assertEqual(self.protocol.decode(wire[0]).body.message, "unchanged")

                async def respond(batch):
                    data = zlib.decompress(batch[1:], wbits=-15) if batch[0] == 0 else batch[1:]
                    raw, = read_batch(data)
                    packet = self.protocol.decode(raw)
                    sent.append(packet)
                    if getattr(packet, "command", None) == "/list":
                        self.incoming.put_nowait(b"\xff" + write_batch((self.silent_output(packet.origin.uuid),)))

                self.transport.send.side_effect = respond
                await self.bot.send_chat("untouched")
                await self.bot.send_whisper("Two Words", "private")
                reply = await self.bot.execute_command_output("/list", timeout=1)
                self.assertEqual((sent[0].body.author, sent[0].body.message), ("PatternObserver", "untouched"))
                self.assertEqual((sent[1].command, sent[2].command), ('/tell "Two Words" private', "/list"))
                self.assertEqual(self.protocol.encode(reply), wire[1])
                self.assertEqual(len(reply.output.messages), 2)
                await self.bot.close()
                with self.assertRaisesRegex(RuntimeError, "^player has not joined$"):
                    await self.bot.wait_for_chat(timeout=0)

    async def test_named_disconnect_stops_subscriptions_but_keeps_direct_tail_waits(self):
        handlers = []

        class Incoming(IncomingChat):
            def project_text(self, raw):
                event = super().project_text(raw)
                return replace(event, message=event.message.upper())

        def factory(*args, **kwargs):
            handler = Incoming(*args, **kwargs)
            handlers.append(handler)
            return handler

        await self.configure_incoming(factory)
        await self.join()
        old = []
        stop = self.bot.subscribe_chat(old.append)
        pattern = self.bot.add_chat_pattern("tail", "TAIL")
        display = self.bot.add_display_pattern("tail", "TAIL")
        chat = await self.arm(self.bot.wait_for_chat(timeout=1))
        text = await self.arm(self.bot.wait_for_text(message="TAIL", timeout=1))
        chat_match = await self.arm(self.bot.wait_for_chat_match(pattern, timeout=1))
        content = await self.arm(self.bot.wait_for_message(re.compile("TAIL"), timeout=1))
        display_match = await self.arm(self.bot.wait_for_display_match(display, timeout=1))
        b = self.protocol.binding
        self.incoming.put_nowait(b"\xff" + write_batch(self.protocol.encode(packet) for packet in (
            b.DisconnectPacket(), b.TextPacket(body=self.player_chat("tail")),
        )))
        self.assertEqual((await chat).message, "TAIL")
        self.assertEqual((await text).message, "TAIL")
        self.assertIs((await chat_match).messages[0], await chat)
        for task in (content, display_match):
            with self.assertRaises(ConnectionError):
                await task
        self.assertEqual(old, [])
        await self.bot.close()
        await self.join()
        self.assertIsNot(handlers[1].packets, handlers[0].packets)
        self.assertTrue(handlers[0]._subscriptions_closed)
        stop()
        new = []
        self.bot.subscribe_chat(new.append)
        await self.deliver(self.player_chat("fresh"))
        self.assertEqual((old, [event.message for event in new]), ([], ["FRESH"]))

    async def test_incoming_factory_failure_or_cancel_does_not_publish_spawn(self):
        for failure in ("raised", "cancelled", "closed"):
            with self.subTest(failure=failure):
                failure_error = OSError("incoming assembly failed")
                handlers, closed, closing, spawns = [], [], [], []

                class Incoming(IncomingChat):
                    def close(self):
                        closed.append(self)
                        super().close()

                def factory(packets, *, resource_pack_index, translations):
                    handler = Incoming(packets, resource_pack_index=resource_pack_index, translations=translations)
                    handlers.append(handler)
                    if len(handlers) == 1:
                        if failure == "raised":
                            raise failure_error
                        if failure == "cancelled":
                            asyncio.current_task().cancel("incoming factory cancelled")
                        else:
                            closing.append(asyncio.create_task(self.bot.close()))
                    return handler

                await self.configure_incoming(factory)
                self.bot.subscribe_spawns(spawns.append)
                loop = asyncio.get_running_loop()
                previous = loop.get_task_factory()
                if failure == "closed":
                    loop.set_task_factory(asyncio.eager_task_factory)
                try:
                    if failure == "raised":
                        with self.assertRaises(OSError) as caught:
                            await self.join(spawned=True)
                        self.assertIs(caught.exception, failure_error)
                    elif failure == "cancelled":
                        with self.assertRaisesRegex(asyncio.CancelledError, "incoming factory cancelled"):
                            await asyncio.create_task(self.join(spawned=True))
                    else:
                        with self.assertRaisesRegex(ConnectionError, "^player closed while joining$"):
                            await self.join(spawned=True)
                finally:
                    loop.set_task_factory(previous)
                    await asyncio.gather(*closing)
                self.assertEqual(closed, [] if failure == "raised" else handlers)
                self.assertIsNone(handlers[0]._unsubscribe)
                self.assertEqual(spawns, [])
                self.transport.close.assert_awaited_once()
                await self.join(spawned=True)
                self.assertEqual(spawns, ["initial"])
                self.assertIsNot(handlers[0].packets, handlers[1].packets)
                await self.bot.close()
                self.assertIs(closed[-1], handlers[1])

    async def test_incoming_factory_receives_each_sessions_pack_and_translations(self):
        calls = []

        def factory(packets, *, resource_pack_index, translations):
            calls.append((packets, resource_pack_index, translations))
            return IncomingChat(packets, resource_pack_index=resource_pack_index, translations=translations)

        await self.configure_incoming(factory, chat_languages={"fr_FR": b"death.attack.lava=Base %s\n"})
        for value in (b"Pack %s", b"Nouveau %s"):
            pack = ResourcePackIndex((), {"texts/fr_FR.lang": b"death.attack.lava=" + value + b"\n"})
            await self.join(locale="fr_FR", resource_pack_index=pack)
            packets, supplied_pack, translations = calls[-1]
            self.assertIs(packets, self.bot.packets)
            self.assertIs(supplied_pack, pack)
            self.assertIsInstance(translations, TextTranslations)
            events = []
            self.bot.subscribe_chat(events.append)
            text = self.protocol.binding.TextPacket
            wire = self.protocol.encode(text(
                localize=True, body=text.MessageAndParams(type=TextPacketType.TRANSLATE, message="death.attack.lava",
                                                         params=["Player"]),
            ))
            self.incoming.put_nowait(b"\xff" + write_batch((wire,)))
            await asyncio.sleep(0)
            self.assertEqual([event.message for event in events], [value.decode().replace("%s", "Player")])
            await self.bot.close()
        self.assertIsNot(calls[0][2], calls[1][2])

    async def test_group_advances_in_wire_order_and_ordinary_chat_can_observe_same_packet(self):
        group = self.bot.add_chat_pattern("order", (r"^start (?P<number>\d+)", r"finish (red|blue)$"))
        one_shot = self.bot.add_chat_pattern("start", re.compile(r"^start (?P<number>\d+)"), repeat=False)
        first = await self.arm(self.bot.wait_for_chat_match(group, timeout=1))
        single = await self.arm(self.bot.wait_for_chat_match("start", timeout=1))
        ordinary = await self.arm(self.bot.wait_for_chat(author="Player", timeout=1))

        system = self.protocol.binding.packets[9].MessageOnly(type=TextPacketType.SYSTEM_MESSAGE, message="start 0")
        await self.deliver(system, self.player_chat("finish blue", author="OtherPlayer"))
        for waiting in (first, single, ordinary):
            self.assertFalse(waiting.done())

        start = "start 42 finish blue"
        await self.deliver(self.player_chat(start))
        self.assertEqual(await ordinary, ChatMessage("Player", start))
        observed = await single
        self.assertEqual((observed.pattern_id, observed.name), (one_shot, "start"))
        self.assertEqual(observed.matches[0].groupdict(), {"number": "42"})
        self.assertEqual(self.bot.remove_chat_pattern(one_shot), 0)
        self.assertFalse(first.done())

        await self.deliver(self.player_chat("noise"), self.player_chat("finish red"), self.player_chat("after"))
        observed = await first
        self.assertEqual([match.groups() for match in observed.matches], [("42",), ("red",)])
        self.assertEqual(observed.messages, (ChatMessage("Player", start), ChatMessage("Player", "finish red")))

        await self.deliver(self.player_chat("start 73"))
        second = await self.arm(self.bot.wait_for_chat_match("order", timeout=1))
        await self.deliver(self.player_chat("finish blue"))
        self.assertEqual([match.groups() for match in (await second).matches], [("73",), ("blue",)])
        self.assertEqual(observed.matches[0].group("number"), "42")

    async def test_registration_removal_by_id_and_name(self):
        first = self.bot.add_chat_pattern("duplicate", "same")
        second = self.bot.add_chat_pattern("duplicate", "same")
        third = self.bot.add_chat_pattern("duplicate", "same")
        self.assertEqual(len({first, second, third}), 3)
        self.assertEqual(self.bot.remove_chat_pattern(second), 1)
        with self.assertRaises(KeyError):
            await self.bot.wait_for_chat_match(second, timeout=1)

        waiting = await self.arm(self.bot.wait_for_chat_match("duplicate", timeout=1))
        await self.deliver(self.player_chat("same"))
        self.assertEqual((await waiting).pattern_id, first)
        self.assertEqual(self.bot.remove_chat_pattern("duplicate"), 2)
        with self.assertRaises(KeyError):
            await self.bot.wait_for_chat_match("duplicate", timeout=1)

    async def test_timeout_and_cancel_leave_progress_and_stream_usable(self):
        group = self.bot.add_chat_pattern("pair", ("first", "second"))
        await self.deliver(self.player_chat("first"))
        with self.assertRaises(TimeoutError):
            await self.bot.wait_for_chat_match(group, timeout=0)

        canceled = await self.arm(self.bot.wait_for_chat_match(group, timeout=1))
        other = await self.arm(self.bot.wait_for_chat_match(group, timeout=1))
        canceled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await canceled
        await self.deliver(self.player_chat("second"))
        self.assertEqual([msg.message for msg in (await other).messages], ["first", "second"])

        waiting = await self.arm(self.bot.wait_for_chat_match(group, timeout=1))
        self.incoming.put_nowait(b"")
        with self.assertRaisesRegex(ConnectionError, "packet stream lost"):
            await waiting
        with self.assertRaisesRegex(ConnectionError, "empty compressed batch"):
            await self.bot.close()

    async def test_text_wait_preserves_packet_types_and_variant_fields(self):
        text = self.protocol.binding.TextPacket
        raw_object = '{"rawtext":[{"translate":"example.key","with":["raw argument"]}]}\n'
        authored = (TextPacketType.CHAT, TextPacketType.WHISPER, TextPacketType.ANNOUNCEMENT)
        parameterized = (TextPacketType.TRANSLATE, TextPacketType.POPUP, TextPacketType.JUKEBOX_POPUP)
        objects = (TextPacketType.TEXT_OBJECT, TextPacketType.TEXT_OBJECT_WHISPER,
                   TextPacketType.TEXT_OBJECT_ANNOUNCEMENT)
        messages = (TextPacketType.RAW, TextPacketType.SYSTEM_MESSAGE, TextPacketType.TIP)
        packets = []
        expected = []
        for kind in authored:
            body = text.AuthorAndMessage(type=kind, author="Peer\u00a7r", message="\u00a7aOriginal  text")
            metadata = {"localize": False, "xuid": "123", "platform_id": "platform", "filtered_message": "filtered"}
            packets.append(text(body=body, **metadata))
            expected.append(TextEvent(kind, "\u00a7aOriginal  text", author="Peer\u00a7r", **metadata))
        for kind in parameterized:
            body = text.MessageAndParams(type=kind, message="%example.key", params=["A", "B"])
            packets.append(text(body=body, localize=True))
            expected.append(TextEvent(kind, "%example.key", localize=True, params=("A", "B")))
        for kind in objects + messages:
            message = raw_object if kind in objects else "literal"
            packets.append(text(body=text.MessageOnly(type=kind, message=message), localize=False))
            expected.append(TextEvent(kind, message, localize=False))

        waits = [await self.arm(self.bot.wait_for_text(kind=event.kind, timeout=1)) for event in expected]
        whisper = await self.arm(self.bot.wait_for_text(kind=TextPacketType.WHISPER, author="Peer", timeout=1))
        self.incoming.put_nowait(b"\xff" + write_batch(self.protocol.encode(packet) for packet in packets))
        events = await asyncio.gather(*waits)
        self.assertEqual(events, expected)
        self.assertEqual(await whisper, expected[1])
        for event in events:
            expected_object = {"rawtext": [{"translate": "example.key", "with": ["raw argument"]}]}
            self.assertEqual(event.text_object, expected_object if event.kind in objects else None)

    async def test_text_wait_is_independent_of_player_chat_and_pattern_waiters(self):
        pattern_id = self.bot.add_chat_pattern("signal", r"^(signal)$")
        pattern = await self.arm(self.bot.wait_for_chat_match(pattern_id, timeout=1))
        chat = await self.arm(self.bot.wait_for_chat(author="Player", timeout=1))
        direct = await self.arm(self.bot.wait_for_text(kind=TextPacketType.WHISPER, author="Player", timeout=1))
        authored = self.protocol.binding.TextPacket.AuthorAndMessage
        await self.deliver(authored(type=TextPacketType.WHISPER, author="Player\u00a7r", message="signal"))
        self.assertEqual((await direct).message, "signal")
        self.assertFalse(chat.done())
        self.assertFalse(pattern.done())

        general = await self.arm(self.bot.wait_for_text(timeout=1))
        await self.deliver(self.player_chat("signal"))
        self.assertEqual((await general).kind, TextPacketType.CHAT)
        self.assertEqual(await chat, ChatMessage("Player", "signal"))
        self.assertEqual((await pattern).matches[0].groups(), ("signal",))

    async def test_text_wait_times_out_and_close_ends_pending_wait(self):
        with self.assertRaises(TimeoutError):
            await self.bot.wait_for_text(timeout=0)

        waiting = await self.arm(self.bot.wait_for_text(timeout=15))
        await self.bot.close()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(waiting, timeout=1)
        with self.assertRaisesRegex(RuntimeError, "player has not joined"):
            await self.bot.wait_for_text()

    async def test_text_wait_matches_exact_wire_body_and_retains_kind_and_author_filters(self):
        kind = TextPacketType.WHISPER
        author = "Player\u00a7r"
        body = " \u00a7aSignal  1 "
        text = self.protocol.binding.TextPacket
        sent_before = self.transport.send.await_count
        waiting = await self.arm(self.bot.wait_for_text(kind=kind, author="Player", message=body, timeout=1))

        await self.deliver(
            text.AuthorAndMessage(type=kind, author=author, message=body.lower()),
            text.AuthorAndMessage(type=kind, author=author, message=body + "suffix"),
            text.AuthorAndMessage(type=kind, author=author, message=body.strip()),
            text.AuthorAndMessage(type=kind, author="Other", message=body),
            self.player_chat(body),
        )
        self.assertFalse(waiting.done())
        await self.deliver(text.AuthorAndMessage(type=kind, author=author, message=body))
        self.assertEqual(await waiting, TextEvent(kind, body, localize=False, author=author))
        self.assertEqual(self.transport.send.await_count, sent_before)

    async def test_text_wait_searches_the_wire_body_even_when_localized(self):
        text = self.protocol.binding.TextPacket
        kind = TextPacketType.TRANSLATE
        message = "%example.signal_42"
        waiting = await self.arm(self.bot.wait_for_text(message=re.compile(r"signal_\d+"), timeout=1))
        packet = text(
            body=text.MessageAndParams(type=kind, message=message, params=["argument"]), localize=True,
        )
        self.incoming.put_nowait(b"\xff" + write_batch([self.protocol.encode(packet)]))
        self.assertEqual(await waiting, TextEvent(kind, message, localize=True, params=("argument",)))

    async def test_text_wait_rejects_invalid_message_matchers(self):
        for message in (1, b"body", re.compile(b"body"), ["body"]):
            with self.subTest(message=message), self.assertRaisesRegex(TypeError, "compiled string regex"):
                await self.bot.wait_for_text(message=message, timeout=0)

    async def test_text_wait_with_message_releases_waiter_on_timeout_or_cancellation(self):
        subscribers = self.bot._chat.packets._subscribers
        before = tuple(subscribers)
        with self.assertRaises(TimeoutError):
            await self.bot.wait_for_text(message="unseen", timeout=0)
        self.assertEqual(tuple(subscribers), before)

        canceled = await self.arm(self.bot.wait_for_text(message="unseen"))
        canceled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await canceled
        self.assertEqual(tuple(subscribers), before)

        empty = await self.arm(self.bot.wait_for_text(message="", timeout=1))
        text = self.protocol.binding.TextPacket
        await self.deliver(
            text.MessageOnly(type=TextPacketType.RAW, message="other"),
            text.MessageOnly(type=TextPacketType.RAW, message=""),
        )
        self.assertEqual(await empty, TextEvent(TextPacketType.RAW, "", localize=False))

    async def test_message_wait_takes_the_first_matching_packet_in_a_batch(self):
        text = self.protocol.binding.TextPacket
        server = text.MessageOnly(type=TextPacketType.RAW, message="server pearl")
        player = self.player_chat("player pearl")
        player_match = re.compile(r"> player pearl$")

        first = await self.arm(self.bot.wait_for_message(player_match, ["server pearl"], timeout=1))
        await self.deliver(server, player)
        self.assertEqual(await first, "server pearl")

        first = await self.arm(self.bot.wait_for_message("server pearl", (player_match,), timeout=1))
        await self.deliver(player, server)
        self.assertEqual(await first, "<Player> player pearl")
        self.assertFalse(self.bot._chat._text_observers)
        self.assertFalse(self.bot._chat._content_waits)

    async def test_message_wait_skips_nonmatches_and_unrendered_text_variants(self):
        text = self.protocol.binding.TextPacket
        raw_object = '{"rawtext":[{"text":"literal"}]}'
        structured = []
        self.bot.subscribe_text(structured.append)
        waiting = await self.arm(self.bot.wait_for_message(
            "literal", "<Player> literal", raw_object, "%key", timeout=1,
        ))
        packets = (
            text(body=text.MessageOnly(type=TextPacketType.RAW, message="prefix literal"), localize=False),
            text(body=text.MessageOnly(type=TextPacketType.RAW, message="Literal"), localize=False),
            text(body=text.MessageOnly(type=TextPacketType.RAW, message="literal"), localize=True),
            text(body=self.player_chat("literal"), localize=True),
            text(body=text.MessageOnly(type=TextPacketType.TEXT_OBJECT, message=raw_object), localize=False),
            text(body=text.MessageAndParams(type=TextPacketType.TRANSLATE, message="%key", params=["v"]),
                 localize=False),
            text(body=text.AuthorAndMessage(type=TextPacketType.WHISPER, author="Player", message="literal"),
                 localize=False),
            text(body=text.AuthorAndMessage(type=TextPacketType.ANNOUNCEMENT, author="Player", message="literal"),
                 localize=False),
        )
        self.incoming.put_nowait(b"\xff" + write_batch(self.protocol.encode(packet) for packet in packets))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        self.assertEqual(len(structured), len(packets))
        self.assertTrue(structured[2].localize)
        self.assertEqual(structured[3].author, "Player\u00a7r")
        self.assertEqual(structured[4].text_object, {"rawtext": [{"text": "literal"}]})
        self.assertEqual((structured[5].message, structured[5].params), ("%key", ("v",)))
        await self.deliver(text.MessageOnly(type=TextPacketType.SYSTEM_MESSAGE, message="literal"))
        self.assertEqual(await waiting, "literal")
        self.assertEqual(len(self.bot._chat._text_observers), 1)

        waiting = await self.arm(self.bot.wait_for_message("", timeout=1))
        await self.deliver(text.MessageOnly(type=TextPacketType.TIP, message=""))
        self.assertEqual(await waiting, "")

    async def test_message_wait_rejects_invalid_matchers_before_subscribing(self):
        for matchers in ((), ([],), ((), [])):
            with self.subTest(matchers=matchers), self.assertRaisesRegex(ValueError, "at least one"):
                await self.bot.wait_for_message(*matchers)
        for matchers in ((None,), (1,), (b"",), (bytearray(b"no"),), (re.compile(b"no"),),
                         ("valid", [object()]), (["valid", ["nested"]],)):
            with self.subTest(matchers=matchers), self.assertRaisesRegex(TypeError, "compiled string regexes"):
                await self.bot.wait_for_message(*matchers)
        self.assertFalse(self.bot._chat._text_observers)
        self.assertFalse(self.bot._chat._content_waits)

    async def test_message_wait_cleans_up_on_timeout_cancel_and_close(self):
        chat = self.bot._chat
        with self.assertRaises(TimeoutError):
            await self.bot.wait_for_message("timeout", timeout=0)
        self.assertFalse(chat._text_observers)
        self.assertFalse(chat._content_waits)

        canceled = await self.arm(self.bot.wait_for_message("unseen", timeout=1))
        other = await self.arm(self.bot.wait_for_message(re.compile("remains"), timeout=1))
        canceled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await canceled
        self.assertEqual((len(chat._text_observers), len(chat._content_waits)), (1, 1))
        await self.deliver(self.player_chat("still remains here"))
        self.assertEqual(await other, "<Player> still remains here")

        closing = await self.arm(self.bot.wait_for_message("unseen"))
        await self.bot.close()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(closing, timeout=1)
        self.assertFalse(chat._text_observers)
        self.assertFalse(chat._content_waits)
        with self.assertRaisesRegex(RuntimeError, "player has not joined"):
            await self.bot.wait_for_message("unseen")

    async def test_message_wait_disconnects_before_matching_a_trailing_packet(self):
        chat = self.bot._chat
        waiting = await self.arm(self.bot.wait_for_message("<Player> late", timeout=15))
        binding = self.protocol.binding
        packet = binding.TextPacket(body=self.player_chat("late"), localize=False)
        self.incoming.put_nowait(b"\xff" + write_batch(
            self.protocol.encode(value) for value in (binding.DisconnectPacket(), packet)
        ))
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(waiting, timeout=1)
        self.assertFalse(chat.packets._reader_task.done())
        self.assertFalse(chat._text_observers)
        self.assertFalse(chat._content_waits)
        with self.assertRaises(ConnectionError):
            await self.bot.wait_for_message("<Player> late")

        await self.bot.close()
        await self.join()
        waiting = await self.arm(self.bot.wait_for_message("<Player> fresh", timeout=1))
        await self.deliver(self.player_chat("fresh"))
        self.assertEqual(await waiting, "<Player> fresh")

    async def test_continuous_callbacks_preserve_delivery_and_pattern_order_within_one_batch(self):
        pattern = self.bot.add_chat_pattern("pair", (r"^start (\d+)$", r"^end (red|blue)$"))
        events = []
        whispers = []
        completions = []
        self.bot.subscribe_text(lambda event: events.append(("text", event.message)))
        self.bot.subscribe_text(whispers.append, kind=TextPacketType.WHISPER, author="Player")
        self.bot.subscribe_chat(lambda event: events.append(("chat", event.message)), author="Player")
        self.bot.subscribe_chat_match("pair", completions.append)
        self.bot.subscribe_chat_match(pattern, lambda event: events.append(("match", event.matches[0].group(1))))
        waiting = await self.arm(self.bot.wait_for_chat_match(pattern, timeout=1))
        ordinary = await self.arm(self.bot.wait_for_chat(author="Player", timeout=1))
        private = self.protocol.binding.TextPacket.AuthorAndMessage(
            type=TextPacketType.WHISPER, author="Player\u00a7r", message="start 0",
        )
        await self.deliver(
            self.player_chat("start 1"), private, self.player_chat("end red"),
            self.player_chat("start 2"), self.player_chat("end blue"),
        )
        self.assertEqual(events, [
            ("text", "start 1"), ("chat", "start 1"), ("text", "start 0"), ("chat", "start 0"),
            ("text", "end red"), ("chat", "end red"), ("match", "1"),
            ("text", "start 2"), ("chat", "start 2"),
            ("text", "end blue"), ("chat", "end blue"), ("match", "2"),
        ])
        self.assertEqual([(event.author, event.message) for event in whispers], [("Player\u00a7r", "start 0")])
        self.assertEqual(await ordinary, ChatMessage("Player", "start 1"))
        self.assertEqual(await waiting, completions[0])
        self.assertEqual([[match.group(1) for match in event.matches] for event in completions],
                         [["1", "red"], ["2", "blue"]])
        with self.assertRaises(FrozenInstanceError):
            completions[0].messages = ()

    async def test_history_keeps_wire_order_and_repeats_without_synthesizing_hud_or_death(self):
        b = self.protocol.binding
        text = b.TextPacket
        history, authored, wire = [], [], []
        self.bot.subscribe_chat(history.append)
        self.bot.subscribe_chat(authored.append, author="Player")
        self.bot.subscribe_text(wire.append)

        def packet(kind, message, *, author=None, params=None, localize=False):
            if author is not None:
                body = text.AuthorAndMessage(type=kind, author=author, message=message)
            elif params is not None:
                body = text.MessageAndParams(type=kind, message=message, params=params)
            else:
                body = text.MessageOnly(type=kind, message=message)
            return text(body=body, localize=localize)

        public = text(body=self.player_chat("same"))
        whisper = packet(TextPacketType.WHISPER, "same", author="Player")
        server = packet(TextPacketType.ANNOUNCEMENT, "[Server] notice", author="Server")
        joined = packet(TextPacketType.TRANSLATE, "§e%multiplayer.player.joined", params=["Jo"], localize=True)
        death = packet(TextPacketType.TRANSLATE, "death.attack.lava", params=["Jo"], localize=True)
        rawtext = packet(TextPacketType.TEXT_OBJECT, '{"rawtext":[{"text":"server object"}]}')
        excluded = [packet(TextPacketType.TIP, "tip"), packet(TextPacketType.POPUP, "pop", params=[]),
                    packet(TextPacketType.JUKEBOX_POPUP, "song", params=[])]
        titles = [b.SetTitlePacket(type=kind, title_text="display only")
                  for kind in (b.SetTitlePacket.TitleType.TITLE, b.SetTitlePacket.TitleType.SUBTITLE,
                               b.SetTitlePacket.TitleType.ACTIONBAR)]
        death_info = b.DeathInfoPacket(death_cause_message=b.DeathInfoPacket.DeathCauseMessage(
            attack_name="death.attack.lava", message_list=["Jo"],
        ))
        packets = [public, *excluded, whisper, joined, death_info, rawtext, server, *titles, death, public]
        self.incoming.put_nowait(b"\xff" + write_batch(self.protocol.encode(value) for value in packets))
        await asyncio.sleep(0)

        self.assertEqual(history, [ChatMessage("Player", "same"), ChatMessage("Player", "same", "whisper"),
                                   ChatMessage(None, None, "join", "§e%multiplayer.player.joined", ("Jo",)),
                                   ChatMessage(None, "server object", "server"),
                                   ChatMessage("Server", "[Server] notice", "server"),
                                   ChatMessage(None, None, "death", "death.attack.lava", ("Jo",)),
                                   ChatMessage("Player", "same")])
        self.assertEqual(authored, [history[0], history[1], history[-1]])
        self.assertEqual([event.kind for event in wire], [value.body.type for value in packets if isinstance(value, text)])
        with self.assertRaises(FrozenInstanceError):
            history[2].params = ()

    async def test_history_uses_actual_join_locale_and_current_resource_pack(self):
        await self.bot.close()
        self.bot = Bot("PatternObserver", chat_languages={
            "en_US": b"death.attack.lava=English %s\n",
            "fr_FR": "death.attack.lava=Le joueur %s\nmultiplayer.player.left=%s a quitté la partie\n".encode(),
        })
        self.addAsyncCleanup(self.bot.close)
        self.protocol = self.bot.protocol

        async def show(overlay):
            pack = ResourcePackIndex((), {"texts/fr_FR.lang": overlay})
            await self.join(locale="fr_FR", resource_pack_index=pack)
            entries = []
            self.bot.subscribe_chat(entries.append)
            text = self.protocol.binding.TextPacket
            messages = [
                text(body=text.MessageAndParams(type=TextPacketType.TRANSLATE, message="death.attack.lava",
                                                params=["Player"]), localize=True),
                text(body=text.MessageAndParams(type=TextPacketType.TRANSLATE, message="death.attack.lava",
                                                params=[]), localize=True),
                text(body=text.MessageOnly(type=TextPacketType.TEXT_OBJECT,
                                           message='{"rawtext":[{"translate":"§e%multiplayer.player.left",'
                                                   '"with":{"rawtext":[{"text":"Player"}]}}]}')),
            ]
            self.incoming.put_nowait(b"\xff" + write_batch(self.protocol.encode(value) for value in messages))
            await asyncio.sleep(0)
            await self.bot.close()
            return entries

        old = await show(b"death.attack.lava=Overlay A %s\n")
        new = await show(b"death.attack.lava=Overlay B %s\n")
        common = [ChatMessage(None, None, "death", "death.attack.lava", ()),
                  ChatMessage(None, "§ePlayer a quitté la partie", "leave", "§e%multiplayer.player.left", ("Player",))]
        self.assertEqual(old, [ChatMessage(None, "Overlay A Player", "death", "death.attack.lava", ("Player",)), *common])
        self.assertEqual(new, [ChatMessage(None, "Overlay B Player", "death", "death.attack.lava", ("Player",)), *common])

    async def test_list_history_keeps_both_translations_and_repeated_rows(self):
        await self.bot.close()
        self.bot = Bot("PatternObserver", chat_languages={"zh_CN": (
            "commands.players.list=目前有 %1$d/%2$d 个玩家在线：\ncommands.players.list.names=%s\n"
        ).encode()})
        self.addAsyncCleanup(self.bot.close)
        self.protocol = self.bot.protocol
        await self.join(locale="zh_CN")
        history, text = [], []
        self.bot.subscribe_chat(history.append)
        self.bot.subscribe_text(text.append)
        binding = self.protocol.binding
        keys = ("commands.players.list", "commands.players.list.names")
        bodies = [binding.TextPacket.MessageOnly(type=TextPacketType.TEXT_OBJECT, message=message) for message in (
            '{"rawtext":[{"translate":"commands.players.list","with":{"rawtext":[{"text":"1"},{"text":"4"}]}}]}',
            '{"rawtext":[{"translate":"commands.players.list.names","with":{"rawtext":[{"text":"Player"}]}}]}',
        )]
        await self.bot.send_command("list")
        self.assertEqual(history, [])
        await self.deliver(*bodies)

        async def respond(_message):
            await self.deliver(*bodies)

        self.transport.send.side_effect = respond
        native = await self.bot.execute_command("/list", timeout=2)
        self.assertEqual(native.body.message, bodies[0].message)
        self.assertEqual([event.message for event in text], [body.message for body in bodies] * 2)
        self.assertEqual(history, [ChatMessage(None, "目前有 1/4 个玩家在线：", "command", keys[0], ("1", "4")),
                                   ChatMessage(None, "Player", "command", keys[1], ("Player",))] * 2)

    async def test_compound_chat_rawtext_keeps_position_and_source_without_a_translation(self):
        b = self.protocol.binding
        # Stock 2225 /tellraw to EPTextEN. The client received one rawtext whisper.
        stock = RawPacket(9, bytes.fromhex(
            "00000995017b2272617774657874223a5b7b2274657874223a22455054582d6275696c742d696e7c227d2c7b2274"
            "72616e736c617465223a22636861742e747970652e616e6e6f756e63656d656e74222c2277697468223a7b227261"
            "7774657874223a5b7b2274657874223a22416c696365227d2c7b2274657874223a22736e6f77227d5d7d7d2c7b"
            "2274657874223a227c656e64227d5d7d0a000000"
        ))
        raw_message = self.protocol.decode(stock).body.message
        multiple = '{"rawtext":[{"translate":"one","with":["A"]},{"translate":"two","with":["B"]}]}'
        compound = b.TextPacket(body=b.TextPacket.MessageOnly(type=TextPacketType.TEXT_OBJECT, message=multiple))
        after = b.TextPacket(body=self.player_chat("after"))
        packets = (stock, self.protocol.encode(compound), self.protocol.encode(after))

        async def observe():
            values = []
            self.bot.subscribe_chat(values.append)
            self.incoming.put_nowait(b"\xff" + write_batch(packets))
            await asyncio.sleep(0)
            return values

        original = await observe()
        self.assertEqual(original, [ChatMessage(None, None, "whisper", raw_message=raw_message),
                                    ChatMessage(None, None, "server", raw_message=multiple), ChatMessage("Player", "after")])
        await self.bot.close()
        self.bot = Bot("PatternObserver", chat_languages={
            "en_US": b"chat.type.announcement=[%s] %s\none=first %s\ntwo= second %s\n",
        })
        self.addAsyncCleanup(self.bot.close)
        await self.join()
        translated = await observe()
        self.assertEqual(translated, [ChatMessage(None, "EPTX-built-in|[Alice] snow|end", "whisper", raw_message=raw_message),
                                      ChatMessage(None, "first A second B", "server", raw_message=multiple),
                                      ChatMessage("Player", "after")])

    async def test_command_history_projects_all_records_from_the_matched_player_output(self):
        b = self.protocol.binding
        history, texts = [], []
        self.bot.subscribe_chat(history.append)
        self.bot.subscribe_text(texts.append)
        keys = ("commands.players.list", "commands.players.list.names")
        messages = [b.CommandOutputMessage(message_id=key, successful=True, params=params)
                    for key, params in zip(keys, (["2", "4"], ["Other, Player"]))]
        unrelated = UUID(int=9)

        def response(origin_uuid, origin_type, output_type, rows):
            return b.CommandOutputPacket(
                origin_data=b.CommandOriginData(type=origin_type, uuid=origin_uuid, request_id="", player_id=0),
                output=b.CommandOutput(type=output_type, success_count=bool(rows), messages=rows),
            )

        false_type = b.CommandOriginType.DEDICATED_SERVER
        all_output = b.CommandOutputType.ALL_OUTPUT
        player = b.CommandOriginType.PLAYER
        responses = iter(((all_output, messages), (all_output, messages), (b.CommandOutputType.SILENT, messages),
                          (all_output, [])))

        async def respond(batch):
            request = self.command_request(batch)
            self.assertEqual(request.command, "/list")
            origin = request.origin.uuid
            self.assertEqual((origin.version, UUID(hex=request.origin.request_id).version), (8, 4))
            mode, rows = next(responses)
            replies = [response(unrelated, player, all_output, messages), response(origin, false_type, all_output, messages),
                       response(origin, player, mode, rows), response(origin, player, mode, rows)]
            self.incoming.put_nowait(b"\xff" + write_batch(self.protocol.encode(reply) for reply in replies))

        self.transport.send.side_effect = respond
        for _ in range(4):
            await self.bot.execute_command_output("/list", timeout=2)

        self.assertEqual(history, [ChatMessage(None, None, "command", keys[0], ("2", "4"), successful=True),
                                   ChatMessage(None, None, "command", keys[1], ("Other, Player",),
                                               successful=True)] * 6)
        self.assertEqual(texts, [])

    async def test_submitted_output_survives_cancel_and_timeout_in_chat_history(self):
        b = self.protocol.binding
        recorded = self.protocol.decode(_SILENT_LIST_OUTPUT)
        self.assertEqual(recorded.output.type, b.CommandOutputType.SILENT)
        for timeout in (None, 0.2):
            with self.subTest(timeout=timeout):
                history = []
                stop = self.bot.subscribe_chat(history.append)
                sent = asyncio.Event()
                def observe_send(packet_id):
                    if packet_id == b.CommandRequestPacket.ID:
                        sent.set()

                stop_sent = self.bot.packets.subscribe_sent(observe_send)
                waiting = await self.arm(self.bot.execute_command_output("list", timeout=timeout or 2))
                await asyncio.wait_for(sent.wait(), 1)
                stop_sent()
                origin = self.command_request(self.transport.send.await_args.args[0]).origin.uuid
                reply = self.silent_output(origin)
                if timeout is None:
                    waiting.cancel()
                with self.assertRaises(asyncio.CancelledError if timeout is None else TimeoutError):
                    await waiting
                barrier = self.protocol.encode(b.TextPacket(body=self.player_chat("late barrier")))
                self.incoming.put_nowait(b"\xff" + write_batch((reply, barrier)))
                await asyncio.sleep(0)
                self.assertEqual(history, [ChatMessage(None, None, "command", row.message_id, tuple(row.params),
                                                       successful=True) for row in recorded.output.messages]
                                 + [ChatMessage("Player", "late barrier")])
                stop()

    async def test_unsubmitted_and_previous_session_output_stays_out_of_chat(self):
        b = self.protocol.binding
        origin = self.bot._commands._command_origin_uuid(1)
        reply = self.silent_output(origin)
        old_history = []
        self.bot.subscribe_chat(old_history.append)
        sent = asyncio.Event()

        def observe_send(packet_id):
            if packet_id == b.CommandRequestPacket.ID:
                sent.set()

        self.bot.packets.subscribe_sent(observe_send)
        async with self.bot._commands._lock:
            unsubmitted = await self.arm(self.bot.execute_command_output("/list", timeout=2))
            unsubmitted.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await unsubmitted
        self.assertFalse(sent.is_set())
        self.incoming.put_nowait(b"\xff" + write_batch((reply,)))
        await asyncio.sleep(0)
        self.assertEqual(old_history, [])

        submitted = await self.arm(self.bot.execute_command_output("/list", timeout=2))
        await asyncio.wait_for(sent.wait(), 1)
        self.assertEqual(self.command_request(self.transport.send.await_args.args[0]).origin.uuid, origin)
        submitted.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await submitted
        await self.bot.close()
        await self.join()
        current_history = []
        self.bot.subscribe_chat(current_history.append)
        self.assertNotEqual(self.bot._commands._command_origin_uuid(1), origin)
        barrier = self.protocol.encode(self.protocol.binding.TextPacket(body=self.player_chat("new session")))
        self.incoming.put_nowait(b"\xff" + write_batch((reply, barrier)))
        await asyncio.sleep(0)
        self.assertEqual((old_history, current_history), ([], [ChatMessage("Player", "new session")]))

    async def test_command_delivered_to_transport_before_cancellation_keeps_late_reply(self):
        b = self.protocol.binding
        recorded = self.protocol.decode(_SILENT_LIST_OUTPUT)
        history = []
        self.bot.subscribe_chat(history.append)
        at_peer = asyncio.Event()
        delivered = []

        async def deliver_request_then_wait(batch):
            delivered.append(self.command_request(batch).origin.uuid)
            at_peer.set()
            await asyncio.Future()  # The peer has the request before this send returns.

        self.transport.send.side_effect = deliver_request_then_wait
        waiting = await self.arm(self.bot.execute_command_output("list", timeout=2))
        await asyncio.wait_for(at_peer.wait(), 1)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        origin, = delivered
        reply = self.silent_output(origin)
        barrier = self.protocol.encode(b.TextPacket(body=self.player_chat("late after transport entry")))
        self.incoming.put_nowait(b"\xff" + write_batch((reply, barrier)))
        await asyncio.sleep(0)
        self.assertEqual(history, [ChatMessage(None, None, "command", row.message_id, tuple(row.params), successful=True)
                                   for row in recorded.output.messages]
                         + [ChatMessage("Player", "late after transport entry")])

    async def test_typed_waiter_rejects_an_exact_uuid_before_the_write_boundary(self):
        history = []
        self.bot.subscribe_chat(history.append)
        packets = self.bot.packets
        entry, proceed, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_send = packets.send

        async def gate(packet, *, _before_send):
            entry.set()
            await proceed.wait()
            await original_send(packet, _before_send=_before_send)
            sent.set()

        reply = self.silent_output(self.bot._commands._command_origin_uuid(1))
        with patch.object(packets, "send", side_effect=gate):
            waiting = await self.arm(self.bot.execute_command_output("/list", timeout=2))
            await asyncio.wait_for(entry.wait(), 1)
            self.incoming.put_nowait(b"\xff" + write_batch((reply,)))
            await asyncio.sleep(0)
            self.assertFalse(waiting.done())
            self.assertEqual(history, [])
            proceed.set()
            await asyncio.wait_for(sent.wait(), 1)
            self.incoming.put_nowait(b"\xff" + write_batch((reply,)))
            self.assertEqual(self.protocol.encode(await waiting), reply)
        self.assertEqual(len(history), 2)

    async def test_identity_command_history_preserves_formatted_literal_and_failed_records(self):
        await self.bot.close()
        self.bot = Bot("PatternObserver", chat_languages={"en_US": (
            b"commands.help.header=Page %1$d/%2$d\ncommands.help.footer=Finish\n"
            b"commands.generic.disabled=Commands disabled\n"
        )})
        self.addAsyncCleanup(self.bot.close)
        await self.join()
        b = self.protocol.binding
        history = []
        self.bot.subscribe_chat(history.append)
        header, footer = "§2%commands.help.header", "§2%commands.help.footer"
        literal = "/help <page: int>\n/list"
        rows = [(header, True, ["1", "2"]), (literal, True, []), (footer, True, []),
                ("§2%commands.unavailable", False, []), ("commands.generic.disabled", False, [])]
        messages = [b.CommandOutputMessage(message_id=key, successful=success, params=params)
                    for key, success, params in rows]
        own = self.bot.identity.uuid

        def output(player_uuid, origin_type):
            return b.CommandOutputPacket(
                origin_data=b.CommandOriginData(type=origin_type, uuid=player_uuid),
                output=b.CommandOutput(type=b.CommandOutputType.SILENT, success_count=0, messages=messages),
            )

        await self.bot.send_command("help 1")
        packets = [output(UUID(int=9), b.CommandOriginType.PLAYER),
                   output(own, b.CommandOriginType.DEDICATED_SERVER), output(own, b.CommandOriginType.PLAYER)]
        self.incoming.put_nowait(b"\xff" + write_batch(self.protocol.encode(packet) for packet in packets))
        await asyncio.sleep(0)
        self.assertEqual(history, [ChatMessage(None, "§2Page 1/2", "command", header, ("1", "2"), successful=True),
                                   ChatMessage(None, literal, "command", params=(), raw_message=literal, successful=True),
                                   ChatMessage(None, "§2Finish", "command", footer, (), successful=True),
                                   ChatMessage(None, None, "command", "§2%commands.unavailable", (), successful=False),
                                   ChatMessage(None, "§cCommands disabled", "command", "commands.generic.disabled", (),
                                               successful=False)])

    async def test_callback_exceptions_do_not_interrupt_other_callbacks_or_waiters(self):
        pattern = self.bot.add_chat_pattern("signal", "^signal")
        recovered = []
        reported = []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: reported.append(context["exception"]))

        def bad_text(_event):
            raise RuntimeError("text callback")

        def bad_message(_event):
            raise asyncio.CancelledError("chat callback")

        def bad_match(_event):
            raise ValueError("pattern callback")

        try:
            self.bot.subscribe_text(bad_text)
            self.bot.subscribe_text(lambda event: recovered.append(("text", event.message)))
            self.bot.subscribe_chat(bad_message)
            self.bot.subscribe_chat(lambda event: recovered.append(("chat", event.message)))
            self.bot.subscribe_chat_match(pattern, bad_match)
            self.bot.subscribe_chat_match(pattern, lambda event: recovered.append(("match", event.messages[0].message)))
            waiting = await self.arm(self.bot.wait_for_chat_match(pattern, timeout=1))
            await self.deliver(self.player_chat("signal 1"), self.player_chat("signal 2"))
            self.assertEqual((await waiting).messages[0].message, "signal 1")
        finally:
            loop.set_exception_handler(previous)
        self.assertEqual(recovered, [(kind, f"signal {i}") for i in (1, 2) for kind in ("text", "chat", "match")])
        self.assertEqual([type(error) for error in reported], [RuntimeError, asyncio.CancelledError, ValueError] * 2)

    async def test_unsubscribe_is_idempotent_for_duplicate_callbacks_and_pattern_filters(self):
        values = []
        callback = values.append
        first = self.bot.subscribe_chat(callback)
        second = self.bot.subscribe_chat(callback)
        patterns = []
        with self.assertRaises(KeyError):
            self.bot.subscribe_chat_match("missing", patterns.append)
        matcher = self.bot.add_chat_pattern("one", "report", repeat=False)
        unsubscribe_match = self.bot.subscribe_chat_match(matcher, patterns.append)
        first()
        first()
        await self.deliver(self.player_chat("report"))
        self.assertEqual(values, [ChatMessage("Player", "report")])
        self.assertEqual(len(patterns), 1)
        second()
        unsubscribe_match()
        await self.deliver(self.player_chat("report"))
        self.assertEqual(len(values), 1)
        self.assertEqual(len(patterns), 1)

    async def test_disconnect_ends_subscriptions_before_trailing_text_and_rejoin_is_independent(self):
        old_text, old_chat, old_matches = [], [], []
        pattern = self.bot.add_chat_pattern("before", "trailing")
        old_unsubscribe = self.bot.subscribe_text(old_text.append)
        self.bot.subscribe_chat(old_chat.append)
        self.bot.subscribe_chat_match(pattern, old_matches.append)
        binding = self.protocol.binding
        packet = binding.TextPacket(body=self.player_chat("trailing"))
        self.incoming.put_nowait(b"\xff" + write_batch(
            self.protocol.encode(value) for value in (binding.DisconnectPacket(), packet)
        ))
        await asyncio.sleep(0)
        self.assertEqual((old_text, old_chat, old_matches), ([], [], []))
        with self.assertRaises(ConnectionError):
            self.bot.subscribe_chat(old_chat.append)
        await self.bot.close()

        await self.join()
        new = []
        self.bot.subscribe_chat(new.append)
        old_unsubscribe()
        await self.deliver(self.player_chat("new"))
        self.assertEqual(new, [ChatMessage("Player", "new")])
        self.assertEqual(old_chat, [])

    async def test_first_subscription_after_disconnect_rejects_before_reader_exits(self):
        chat_events, text_events, match_events = [], [], []
        errors = []
        reader_was_running = []
        trailing_text = asyncio.Event()
        binding = self.protocol.binding
        packets = self.bot.packets

        def inspect(raw):
            if raw.packet_id == binding.DisconnectPacket.ID:
                reader_was_running.append(not packets._reader_task.done())
                for subscribe in (
                    lambda: self.bot.subscribe_chat(chat_events.append),
                    lambda: self.bot.subscribe_text(text_events.append),
                    lambda: self.bot.subscribe_chat_match("unregistered", match_events.append),
                ):
                    try:
                        subscribe()
                    except ConnectionError as error:
                        errors.append(error)
            elif raw.packet_id == binding.TextPacket.ID:
                trailing_text.set()

        unsubscribe = packets.subscribe_raw(inspect)
        self.addCleanup(unsubscribe)
        late = binding.TextPacket(body=self.player_chat("late after disconnect"))
        self.incoming.put_nowait(b"\xff" + write_batch(
            self.protocol.encode(packet) for packet in (binding.DisconnectPacket(), late)
        ))
        await asyncio.wait_for(trailing_text.wait(), timeout=1)
        self.assertEqual(reader_was_running, [True])
        self.assertEqual((chat_events, text_events, match_events), ([], [], []))
        self.assertEqual(len(errors), 3)

    async def test_reader_failure_ends_each_subscription(self):
        seen = []
        self.bot.subscribe_chat(seen.append)
        ended = asyncio.Event()
        self.bot.packets.subscribe_reader_end(lambda _cause: ended.set())
        self.incoming.put_nowait(b"")
        await asyncio.wait_for(ended.wait(), timeout=1)
        with self.assertRaises(ConnectionError):
            self.bot.subscribe_text(seen.append)
        self.assertEqual(seen, [])
        with self.assertRaisesRegex(ConnectionError, "empty compressed batch"):
            await self.bot.close()

    async def test_whisper_serializes_one_tell_with_a_literal_recipient_and_exact_text(self):
        self.transport.send.reset_mock()
        message = ' Cafe\u0301 \U0001f469\u200d\U0001f680 user@example.com @ @a1  \\@a "@a" \'@a\' \\"@a\\" '
        await self.bot.send_whisper('Player(Two)\' "Q"\\', message)

        self.transport.send.assert_awaited_once()
        batch = self.transport.send.await_args.args[0]
        self.assertIn(batch[0], (0, 255))
        body = zlib.decompress(batch[1:], wbits=-15) if batch[0] == 0 else batch[1:]
        raw, = read_batch(body)
        binding = self.protocol.binding
        packet = self.protocol.decode(raw)
        self.assertIsInstance(packet, binding.CommandRequestPacket)
        self.assertEqual(packet.command, f'/tell "Player(Two)\' \\"Q\\"\\\\" {message}')
        self.assertEqual(packet.origin.type, binding.CommandOriginType.PLAYER)
        self.assertEqual(packet.origin.uuid, self.bot.identity.uuid)
        self.assertEqual(packet.origin.player_id, 1)
        self.assertEqual(packet.version, binding.CurrentCmdVersion.LATEST)
        self.assertFalse(packet.internal_source)

    async def test_whisper_rejects_active_selectors_and_command_breaks(self):
        self.transport.send.reset_mock()
        attempts = (
            ("@a", "literal"), ("@a[name=Peer]", "literal"), ("Peer\nOther", "literal"), ("", "literal"),
            ("Peer", ""), ("Peer", "   "), ("Peer", "literal @a"), ("Peer", "literal (@a)"),
            ("Peer", "operator@a.io"), ("Peer", "literal @a[name=Peer]"),
            ("Peer", "word @a_ suffix"), ("Peer", "word @n suffix"), ("Peer", "couldn't @a today' done"),
            ("Peer", "literal 'word @a"), ("Peer", "quote 'foo @a after' done"),
            ("Peer", 'quote "@a" @a then'),
            ("Peer", "line\nbreak"), ("Peer", "line\rbreak"), ("Peer", "nul\0byte"),
        )
        for recipient, message in attempts:
            with self.subTest(recipient=recipient, message=message), self.assertRaises(ValueError):
                await self.bot.send_whisper(recipient, message)
        self.transport.send.assert_not_awaited()
