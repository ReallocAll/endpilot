import asyncio
from dataclasses import replace
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID
from weakref import ref

from endpilot import BossBar, BossBarEvent, Bot, TitleEvent
from endpilot.boss_bars import BossBars
from endpilot.protocol import RawPacket, read_batch, write_batch
from endpilot.scoreboard import (
    SCOREBOARD_PACKET_IDS, Scoreboard, ScoreboardDisplayChange, ScoreboardIdentityChange, ScoreboardObjectiveChange,
    ScoreboardScoreChange,
)
from endpilot.world_feedback import WorldFeedbackHandler

from test_skin import _jwt_claims


class _RecordingScoreboard:
    def __init__(self, packets, startup, *, close_error=None):
        self.packets = packets
        self.startup = startup
        self.live = []
        self._handler = Scoreboard(packets, startup)
        self._unsubscribe = packets.subscribe_raw(self._on_raw)
        self.snapshot_count = 0
        self.subscribe_count = 0
        self.close_count = 0
        self._close_error = close_error

    def snapshot(self):
        self.snapshot_count += 1
        return self._handler.snapshot()

    def subscribe(self, callback):
        self.subscribe_count += 1
        return self._handler.subscribe(callback)

    def close(self):
        self.close_count += 1
        self._unsubscribe()
        self._handler.close()
        if self._close_error is not None:
            raise self._close_error

    def _on_raw(self, raw):
        if raw.packet_id in SCOREBOARD_PACKET_IDS:
            self.live.append(raw)


class _RecordingBossBars:
    def __init__(self, packets, startup, *, close_error=None):
        self.packets = packets
        self.startup = startup
        self.live = []
        self.waits = []
        self.close_count = 0
        self._close_error = close_error
        self._handler = BossBars(packets, map(packets.protocol.decode, startup))
        self._unsubscribe = packets.subscribe_raw(self._on_raw)

    def snapshot(self):
        return tuple(replace(bar, title=f"Custom {bar.title}") for bar in self._handler.snapshot())

    async def wait_for_event(self, *, kind, boss_id, timeout):
        self.waits.append((kind, boss_id, timeout))
        event = await self._handler.wait_for_event(kind=kind, boss_id=boss_id, timeout=timeout)
        return replace(event, bar=replace(event.bar, title=f"Custom {event.bar.title}"))

    def close(self):
        self.close_count += 1
        self._unsubscribe()
        self._handler.close()
        if self._close_error is not None:
            raise self._close_error

    def _on_raw(self, raw):
        if raw.packet_id == self.packets.protocol.binding.BossEventPacket.ID:
            self.live.append(raw)


class ScoreboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot("ScoreboardObserver", protocol=2225)
        self.binding = self.bot.protocol.binding
        self.addAsyncCleanup(self.bot.close)

    def batch(self, *packets):
        return write_batch(packet if isinstance(packet, RawPacket) else self.bot.protocol.encode(packet) for packet in packets)

    async def join(self, *before_spawn, after_spawn=(), backend="nethernet", before_connect=None):
        b = self.binding
        self.incoming = asyncio.Queue()
        self.transport = SimpleNamespace(recv=self.incoming.get, send=AsyncMock(), close=AsyncMock())
        self.incoming.put_nowait(self.batch(b.NetworkSettingsPacket(compression_algorithm=65535)))
        self.incoming.put_nowait(self.batch(
            b.StartGamePacket(runtime_id=7, entity_id=17),
            *before_spawn,
            b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
            *after_spawn,
        ))
        transport = "nethernet" if backend == "address" else backend

        async def connect(*args, **kwargs):
            if before_connect is not None:
                await before_connect()
            return self.transport

        with patch(f"endpilot.transport.{transport}.connect", side_effect=connect):
            if backend == "raknet":
                await self.bot.join_raknet("127.0.0.1", timeout=1)
            elif backend == "address":
                await self.bot.join_address("http://127.0.0.1:19132", timeout=1)
            else:
                await self.bot.join_nethernet("http://127.0.0.1:19132", timeout=1)

    def configure(self, factory):
        self.configure_bot(scoreboard_factory=factory)

    def configure_bot(self, **options):
        self.bot = Bot("ScoreboardObserver", protocol=2225, **options)
        self.addAsyncCleanup(self.bot.close)

    def check_unavailable(self, message):
        with self.assertRaisesRegex(RuntimeError, f"^{message}$"):
            _ = self.bot.scoreboard
        with self.assertRaisesRegex(RuntimeError, f"^{message}$"):
            self.bot.subscribe_scoreboard(lambda _: None)

    def sent_ids(self):
        return [raw.packet_id for call in self.transport.send.await_args_list for raw in read_batch(call.args[0])]

    async def deliver(self, *packets):
        marker = self.binding.SetTimePacket()
        wait = asyncio.create_task(self.bot.packets.wait_for_packet(marker.ID, timeout=1))
        await asyncio.sleep(0)
        self.incoming.put_nowait(self.batch(*packets, marker))
        await wait

    def fake_score(self, name, id, value):
        return self.binding.ChangeFakePlayerScore(
            objective_name=name, scoreboard_id=id, score_value=value, fake_player_name=f"Fake{id}",
        )

    def display(self, slot, objective, order=0):
        return self.binding.SetDisplayObjectivePacket(
            display_slot_name=slot, objective_name=objective, objective_display_name=f"{objective} points",
            criteria_name="dummy", sort_order=order,
        )

    def test_named_display_options_reject_unknown_values_and_legacy_overlap(self):
        with self.assertRaisesRegex(TypeError, "must be a mapping"):
            Bot(display_handlers=[("scoreboard", True)])
        with self.assertRaisesRegex(ValueError, "unknown display handler"):
            Bot(display_handlers={"boss_barrs": True})
        for name in ("scoreboard", "boss_bars", "titles"):
            for invalid in (0, 1, "default", object()):
                with self.subTest(name=name, invalid=invalid), self.assertRaises(TypeError):
                    Bot(display_handlers={name: invalid})
        for legacy, named in ((None, True), (_RecordingScoreboard, None)):
            with self.subTest(legacy=legacy, named=named), self.assertRaisesRegex(ValueError, "overlap"):
                Bot(scoreboard_factory=legacy, display_handlers={"scoreboard": named})

    async def test_named_display_options_preserve_each_offline_login_identity(self):
        displays = {"scoreboard": True, "boss_bars": _RecordingBossBars}
        player_ids = set()
        for options, explicit in ((displays, "HudReader"), (dict(reversed(displays.items())), "HudMuted")):
            for args, expected in (((), "EndPilot"), ((explicit,), explicit)):
                with self.subTest(name=expected, keys=tuple(options)):
                    self.bot = Bot(*args, display_handlers=options)
                    try:
                        await self.join(backend="raknet")
                        packet, = (self.bot.protocol.decode(raw) for call in self.transport.send.await_args_list
                                   for raw in read_batch(call.args[0]) if raw.packet_id == self.binding.LoginPacket.ID)
                        request = packet.connection_request
                        size = int.from_bytes(request[:4], "little")
                        auth = json.loads(request[4:4 + size])
                        claims = _jwt_claims(auth["Token"].encode())
                        client = _jwt_claims(request[8 + size:])
                        player_ids.add(claims["leguuid"])
                        self.assertEqual((auth["AuthenticationType"], claims["xname"], client["ThirdPartyName"]),
                                         (2, expected, expected))
                        self.assertEqual((self.bot.identity.name, str(self.bot.identity.uuid)),
                                         (expected, claims["leguuid"]))
                    finally:
                        await self.bot.close()
        self.assertEqual(len(player_ids), 4)

    async def test_named_display_options_keep_explicit_offline_identity(self):
        player_uuid = UUID("77777777-7777-4777-8777-777777777777")
        self_signed_id = UUID("88888888-8888-4888-8888-888888888888")
        self.bot = Bot(
            "ExplicitIdentity", protocol=2225, display_handlers={"scoreboard": True},
            offline_uuid=str(player_uuid), offline_self_signed_id=str(self_signed_id),
        )
        try:
            await self.join(backend="raknet")
            packet, = (self.bot.protocol.decode(raw) for call in self.transport.send.await_args_list
                       for raw in read_batch(call.args[0]) if raw.packet_id == self.binding.LoginPacket.ID)
            request = packet.connection_request
            size = int.from_bytes(request[:4], "little")
            auth = json.loads(request[4:4 + size])
            claims = _jwt_claims(auth["Token"].encode())
            client = _jwt_claims(request[8 + size:])
            self.assertEqual(UUID(claims["leguuid"]), player_uuid)
            self.assertEqual((client["ThirdPartyName"], client["DeviceId"], client["SelfSignedId"]),
                             ("ExplicitIdentity", self_signed_id.hex, str(self_signed_id)))
        finally:
            await self.bot.close()

    async def test_named_factories_receive_ordered_startup_and_only_future_live_packets(self):
        scoreboards, bosses = [], []

        def scoreboard(packets, startup):
            handler = _RecordingScoreboard(packets, startup)
            scoreboards.append(handler)
            return handler

        def boss_bars(packets, startup):
            handler = _RecordingBossBars(packets, startup)
            bosses.append(handler)
            return handler

        options = {"scoreboard": scoreboard, "boss_bars": boss_bars}
        self.configure_bot(display_handlers=options)
        options.update(scoreboard=None, boss_bars=False)
        b = self.binding
        add = b.BossEventPacket(boss_id=8, event_type=b.BossEventUpdateType.ADD, name="Initial", health_percent=0.75,
                                color=3, overlay=4)
        rename = b.BossEventPacket(boss_id=8, event_type=b.BossEventUpdateType.UPDATE_NAME, name="Before spawn")
        progress = b.BossEventPacket(boss_id=8, event_type=b.BossEventUpdateType.UPDATE_PERCENT, health_percent=0.25)
        display = self.display("sidebar", "board")
        score = b.SetScorePacket(score_info=[self.fake_score("board", 18, 2)])
        live_score = b.SetScorePacket(score_info=[self.fake_score("board", 18, 9)])
        add_raw, score_raw = map(self.bot.protocol.encode, (add, score))
        add_raw = replace(add_raw, header=add_raw.header | (1 << 10))
        score_raw = replace(score_raw, header=score_raw.header | (1 << 12))
        early, score_changes, public_raw = [], [], []

        def observe_spawn(kind):
            early.append((kind, self.bot.scoreboard, self.bot.boss_bars))
            self.bot.subscribe_scoreboard(score_changes.append)
            self.bot.packets.subscribe_raw(public_raw.append)

        unsubscribe = self.bot.subscribe_spawns(observe_spawn)
        await self.join(add_raw, display, score_raw, add_raw, score_raw, rename,
                        after_spawn=(progress, live_score), backend="address")
        (first_scoreboard,), (first_boss,) = scoreboards, bosses
        self.assertIs(first_scoreboard.packets, self.bot.packets)
        self.assertIs(first_boss.packets, self.bot.packets)
        self.assertEqual(first_scoreboard.startup, (self.bot.protocol.encode(display), score_raw, score_raw))
        self.assertEqual(first_boss.startup, (add_raw, add_raw, self.bot.protocol.encode(rename)))
        (kind, old_board, old_bars), = early
        self.assertEqual(kind, "initial")
        self.assertEqual(old_board.scores_in_slot("sidebar")[0].value, 2)
        self.assertEqual(old_bars, (BossBar(8, "Custom Before spawn", 0.75, 3, 4),))

        event = await self.bot.wait_for_boss_bar(kind="updated", boss_id=8, timeout=1)
        self.assertEqual(event, BossBarEvent("updated", BossBar(8, "Custom Before spawn", 0.25, 3, 4)))
        self.assertEqual(first_boss.waits, [("updated", 8, 1)])
        await self.deliver()
        self.assertEqual(first_scoreboard.live, [self.bot.protocol.encode(live_score)])
        self.assertEqual(first_boss.live, [self.bot.protocol.encode(progress)])
        self.assertEqual(public_raw[:2], list(map(self.bot.protocol.encode, (progress, live_score))))
        self.assertEqual(len(score_changes), 1)
        self.assertEqual(self.bot.scoreboard.scores_in_slot("sidebar")[0].value, 9)

        wait = asyncio.create_task(self.bot.wait_for_boss_bar())
        await asyncio.sleep(0)
        await self.bot.close()
        with self.assertRaises(ConnectionError):
            await wait
        unsubscribe()
        await self.join()
        self.assertEqual(self.bot.boss_bars, ())
        self.assertFalse(self.bot.scoreboard.objectives)
        self.assertIsNot(bosses[1].packets, first_boss.packets)
        self.assertIsNot(scoreboards[1].packets, first_scoreboard.packets)
        self.assertEqual(old_board.scores_in_slot("sidebar")[0].value, 2)
        self.assertEqual(old_bars[0].progress, 0.75)
        await self.bot.close()
        self.assertEqual([handler.close_count for handler in (*scoreboards, *bosses)], [1, 1, 1, 1])

    async def test_mixed_legacy_named_and_builtin_handlers(self):
        for options, scoreboard_enabled, boss_enabled in (
            ({"display_handlers": {"scoreboard": None, "boss_bars": True}}, False, True),
            ({"scoreboard_factory": _RecordingScoreboard, "display_handlers": {"boss_bars": False}}, True, False),
            ({"scoreboard_factory": None, "display_handlers": {"boss_bars": _RecordingBossBars}}, False, True),
            ({"display_handlers": {"scoreboard": True, "boss_bars": None}}, True, False),
        ):
            with self.subTest(options=options):
                self.configure_bot(**options)
                with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                    _ = self.bot.boss_bars
                b = self.binding
                boss = b.BossEventPacket(boss_id=8, event_type=b.BossEventUpdateType.ADD, name="Default", health_percent=1)
                display = self.display("sidebar", "board")
                await self.join(boss, display, backend="raknet")
                if scoreboard_enabled:
                    self.assertEqual(self.bot.scoreboard.display_slots["sidebar"].objective_name, "board")
                else:
                    self.check_unavailable("scoreboard is disabled")
                if boss_enabled:
                    self.assertEqual(self.bot.boss_bars[0].boss_id, 8)
                else:
                    with self.assertRaisesRegex(RuntimeError, "boss bars are disabled"):
                        _ = self.bot.boss_bars
                    with self.assertRaisesRegex(RuntimeError, "boss bars are disabled"):
                        await self.bot.wait_for_boss_bar()
                    raw = asyncio.create_task(self.bot.packets.wait_for_packet(b.BossEventPacket.ID, timeout=1))
                    await asyncio.sleep(0)
                    await self.deliver(boss)
                    self.assertEqual(await raw, self.bot.protocol.encode(boss))
                await self.bot.swing()
                self.assertEqual(self.sent_ids()[-1], b.AnimatePacket.ID)
                await self.bot.close()
                with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                    await self.bot.wait_for_boss_bar()
                self.check_unavailable("player has not joined")

    async def test_custom_boss_factory_can_read_undecoded_startup_packets(self):
        buffered = []

        def factory(packets, startup):
            buffered.extend(startup)
            return _RecordingBossBars(packets, ())

        self.configure_bot(display_handlers={"boss_bars": factory})
        raw = RawPacket(self.binding.BossEventPacket.ID, b"")
        await self.join(raw)
        self.assertEqual(buffered, [raw])
        self.assertEqual(self.bot.boss_bars, ())

    async def test_later_named_factory_failure_closes_the_first_and_preserves_error(self):
        first_handlers = []
        error = ValueError("scoreboard factory failed")

        def boss_bars(packets, startup):
            cleanup_error = OSError("boss bars cleanup failed") if not first_handlers else None
            handler = _RecordingBossBars(packets, startup, close_error=cleanup_error)
            first_handlers.append(handler)
            return handler

        def scoreboard(packets, startup):
            if len(first_handlers) == 1:
                raise error
            return _RecordingScoreboard(packets, startup)

        self.configure_bot(display_handlers={"scoreboard": scoreboard, "boss_bars": boss_bars})
        spawned = []
        self.bot.subscribe_spawns(spawned.append)
        with self.assertRaises(ValueError) as failure:
            await self.join()
        self.assertIs(failure.exception, error)
        self.assertIn("boss bars cleanup failed", " ".join(error.__notes__))
        self.transport.close.assert_awaited_once()
        self.assertEqual(first_handlers[0].close_count, 1)
        self.assertEqual(spawned, [])
        await self.join()
        self.assertEqual(spawned, ["initial"])
        await self.bot.close()
        self.assertEqual([handler.close_count for handler in first_handlers], [1, 1])

    async def test_swapped_handler_results_are_rejected_before_spawn_and_can_retry(self):
        for wrong_name, required in (("boss_bars", "wait_for_event"), ("scoreboard", "subscribe")):
            with self.subTest(name=wrong_name):
                invalid, installed, spawns = [], [], []
                close_error = OSError("rejected handler cleanup failed")

                def boss_bars(packets, startup):
                    if wrong_name == "boss_bars" and not invalid:
                        handler = _RecordingScoreboard(packets, startup, close_error=close_error)
                        invalid.append(handler)
                    else:
                        handler = _RecordingBossBars(packets, startup)
                        installed.append(handler)
                    return handler

                def scoreboard(packets, startup):
                    if wrong_name == "scoreboard" and not invalid:
                        handler = _RecordingBossBars(packets, startup, close_error=close_error)
                        invalid.append(handler)
                    else:
                        handler = _RecordingScoreboard(packets, startup)
                        installed.append(handler)
                    return handler

                self.configure_bot(display_handlers={"scoreboard": scoreboard, "boss_bars": boss_bars})
                self.bot.subscribe_spawns(spawns.append)
                with self.assertRaisesRegex(TypeError, f"{wrong_name}.*{required}") as error:
                    await self.join(backend="address")
                self.assertIn("rejected handler cleanup failed", " ".join(error.exception.__notes__))
                (rejected,) = invalid
                self.assertEqual(rejected.close_count, 1)
                self.assertEqual(len(installed), int(wrong_name == "scoreboard"))
                self.assertTrue(all(handler.close_count == 1 for handler in installed))
                self.assertEqual(spawns, [])
                self.assertIsNone(self.bot.session_end)
                self.check_unavailable("player has not joined")
                with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                    _ = self.bot.boss_bars
                self.transport.close.assert_awaited_once()
                await self.join()
                self.assertEqual(spawns, ["initial"])
                self.assertFalse(self.bot.scoreboard.objectives)
                self.assertEqual(self.bot.boss_bars, ())
                await self.bot.close()
                self.assertTrue(all(handler.close_count == 1 for handler in (*installed, rejected)))

    async def test_bad_factory_results_do_not_call_handler_methods_or_publish_spawn(self):
        async def coroutine_factory():
            self.fail("the coroutine factory result must not be run")

        unfinished = coroutine_factory()
        self.addCleanup(unfinished.close)
        invalid = SimpleNamespace(snapshot=Mock(), subscribe=0, close=Mock())
        async_close = SimpleNamespace(snapshot=Mock(), subscribe=Mock(), close=AsyncMock())
        for result in (None, unfinished, invalid, async_close):
            with self.subTest(result=result):
                self.configure(lambda *_: result)
                spawns = []
                self.bot.subscribe_spawns(spawns.append)
                with self.assertRaisesRegex(TypeError, "scoreboard_factory must synchronously return"):
                    await self.join()
                self.assertEqual(spawns, [])
                self.transport.close.assert_awaited_once()
                self.check_unavailable("player has not joined")
        self.assertIsNone(unfinished.cr_frame)
        invalid.snapshot.assert_not_called()
        invalid.close.assert_called_once_with()
        async_close.snapshot.assert_not_called()
        async_close.subscribe.assert_not_called()
        async_close.close.assert_not_called()

    async def test_two_names_cannot_adopt_the_same_handler_twice(self):
        for pair in (("scoreboard", "boss_bars"), ("scoreboard", "titles"), ("boss_bars", "titles")):
            with self.subTest(pair=pair):
                shared = SimpleNamespace(snapshot=Mock(), subscribe=Mock(), wait_for_event=AsyncMock(), close=Mock())
                self.configure_bot(display_handlers={name: lambda *_: shared for name in pair})
                spawned = []
                self.bot.subscribe_spawns(spawned.append)
                with self.assertRaisesRegex(TypeError, "independent handlers"):
                    await self.join()
                self.assertEqual(spawned, [])
                shared.snapshot.assert_not_called()
                shared.subscribe.assert_not_called()
                shared.wait_for_event.assert_not_called()
                shared.close.assert_called_once_with()
                self.transport.close.assert_awaited_once()

    def test_builtin_options_reject_unknown_values_and_each_duplicate_entry(self):
        with self.assertRaisesRegex(TypeError, "^builtin_handlers must be a mapping or None$"):
            Bot(builtin_handlers=[("world_feedback", True)])
        with self.assertRaisesRegex(ValueError, "^unknown built-in handler 'notices'$"):
            Bot(builtin_handlers={"notices": True})
        with self.assertRaisesRegex(ValueError, "^unknown display handler 'world_feedback'$"):
            Bot(display_handlers={"world_feedback": True})
        for name in ("scoreboard", "boss_bars", "titles", "world_feedback"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(TypeError, "must be True, False, None, or callable"):
                    Bot(builtin_handlers={name: 1})
                if name != "world_feedback":
                    with self.assertRaisesRegex(ValueError, "display_handlers.*builtin_handlers.*overlap"):
                        Bot(display_handlers={name: None}, builtin_handlers={name: True})
        for legacy in (None, _RecordingScoreboard):
            with (self.subTest(legacy=legacy),
                  self.assertRaisesRegex(ValueError, "scoreboard_factory.*builtin_handlers.*overlap")):
                Bot(scoreboard_factory=legacy, builtin_handlers={"scoreboard": False})

    async def test_feedback_and_display_names_cannot_share_owned_handlers(self):
        for alias in ("earlier_display", "replacement", "borrowed_default"):
            with self.subTest(alias=alias):
                shared = Mock()
                defaults = []

                def factory(_packets, default):
                    default.close = Mock(wraps=default.close)
                    defaults.append(default)
                    return shared

                if alias == "earlier_display":
                    display = {"titles": lambda _packets: shared}
                else:
                    display = {"scoreboard": lambda *_: defaults[0] if alias == "borrowed_default" else shared}
                self.configure_bot(display_handlers=display, builtin_handlers={"world_feedback": factory})
                spawns = []
                self.bot.subscribe_spawns(spawns.append)
                with self.assertRaisesRegex(TypeError, "independent handlers"):
                    await self.join()
                self.assertEqual(spawns, [])
                (default,) = defaults
                default.close.assert_called_once_with()
                shared.close.assert_called_once_with()
                self.transport.close.assert_awaited_once()

    async def test_feedback_factory_failure_closes_its_default_and_keeps_primary_error(self):
        for failure in ("raised", "missing", "async_subscription"):
            with self.subTest(failure=failure):
                closed = []
                primary = OSError("feedback factory failed")
                replacement = Mock(spec=WorldFeedbackHandler)
                replacement.close.side_effect = lambda: closed.append("replacement")
                if failure == "missing":
                    replacement.wait_for_particle = None
                elif failure == "async_subscription":
                    replacement.subscribe_sound = AsyncMock()

                def factory(_packets, default):
                    close = default.close

                    def close_default():
                        closed.append("default")
                        close()

                    default.close = close_default
                    default.subscribe_sound(self.fail)
                    if failure == "raised":
                        raise primary
                    return replacement

                self.configure_bot(builtin_handlers={"world_feedback": factory})
                spawns = []
                self.bot.subscribe_spawns(spawns.append)
                if failure == "raised":
                    with self.assertRaises(OSError) as caught:
                        await self.join()
                    self.assertIs(caught.exception, primary)
                    self.assertEqual(closed, ["default"])
                    replacement.close.assert_not_called()
                else:
                    with self.assertRaisesRegex(TypeError, "world_feedback_factory must synchronously return"):
                        await self.join()
                    self.assertEqual(closed, ["replacement", "default"])
                    replacement.close.assert_called_once_with()
                self.assertEqual(spawns, [])
                self.transport.close.assert_awaited_once()

    async def test_feedback_factory_cancel_or_reentrant_close_aborts_before_spawn(self):
        for failure in ("cancel", "queued_close", "eager_close", "eager_default"):
            with self.subTest(failure=failure):
                closing, owned, closed, spawns = [], [], [], []

                def factory(_packets, default):
                    close = default.close

                    def close_default():
                        closed.append("default")
                        close()

                    default.close = close_default
                    replacement = Mock(spec=WorldFeedbackHandler)
                    replacement.close.side_effect = lambda: closed.append("replacement")
                    owned.append(default)
                    if len(owned) == 1:
                        if failure == "cancel":
                            asyncio.current_task().cancel("feedback factory cancelled")
                        else:
                            closing.append(asyncio.create_task(self.bot.close()))
                    return default if failure == "eager_default" else replacement

                self.configure_bot(builtin_handlers={"world_feedback": factory})
                self.bot.subscribe_spawns(spawns.append)
                loop = asyncio.get_running_loop()
                previous = loop.get_task_factory()
                if failure.startswith("eager_"):
                    loop.set_task_factory(asyncio.eager_task_factory)
                try:
                    if failure == "cancel":
                        with self.assertRaisesRegex(asyncio.CancelledError, "feedback factory cancelled"):
                            await asyncio.create_task(self.join())
                    else:
                        with self.assertRaisesRegex(ConnectionError, "^player closed while joining$"):
                            await self.join()
                finally:
                    loop.set_task_factory(previous)
                    await asyncio.gather(*closing)
                expected = ["default"] if failure == "eager_default" else ["replacement", "default"]
                self.assertEqual(closed, expected)
                self.assertEqual(spawns, [])
                self.transport.close.assert_awaited_once()
                await self.join()
                self.assertEqual(spawns, ["initial"])
                self.assertIsNot(owned[0], owned[1])
                await self.bot.close()
                self.assertEqual(closed, expected * 2)

    async def check_titles_unavailable(self, message):
        with self.assertRaisesRegex(RuntimeError, f"^{message}$"):
            await self.bot.wait_for_title(timeout=0)
        with self.assertRaisesRegex(RuntimeError, f"^{message}$"):
            self.bot.subscribe_titles(lambda _: None)

    async def test_disabled_titles_leave_raw_packets_and_other_displays_available(self):
        for disabled in (False, None):
            with self.subTest(disabled=disabled):
                self.configure_bot(display_handlers={"titles": disabled})
                await self.check_titles_unavailable("player has not joined")
                await self.join(self.display("sidebar", "board"))
                await self.check_titles_unavailable("titles are disabled")
                self.assertEqual(self.bot.scoreboard.display_slots["sidebar"].objective_name, "board")
                self.assertEqual(self.bot.boss_bars, ())
                raw = self.bot.protocol.encode(self.binding.SetTitlePacket(title_text="Raw title"))
                received = []
                self.bot.packets.subscribe_raw(received.append)
                await self.deliver(raw)
                self.assertIn(raw, received)
                await self.bot.close()
                await self.check_titles_unavailable("player has not joined")

    async def test_title_factory_delegates_to_a_fresh_handler_on_rejoin(self):
        handlers = []
        event = TitleEvent("actionbar", text="custom")

        def factory(packets):
            handler = SimpleNamespace(packets=packets, close=Mock(), wait_for_event=AsyncMock(return_value=event),
                                      subscribe=Mock(return_value=Mock()))
            handlers.append(handler)
            return handler

        self.configure_bot(display_handlers={"titles": factory})
        for attempt in range(2):
            await self.join()
            handler = handlers[attempt]
            self.assertIs(handler.packets, self.bot.packets)
            self.assertIs(await self.bot.wait_for_title(kind="actionbar", timeout=7), event)
            handler.wait_for_event.assert_awaited_once_with(kind="actionbar", timeout=7)
            callback = Mock()
            self.assertIs(self.bot.subscribe_titles(callback, kind="title"), handler.subscribe.return_value)
            handler.subscribe.assert_called_once_with(callback, kind="title")
            await self.bot.close()
            await self.bot.close()
            handler.close.assert_called_once_with()
            self.transport.close.assert_awaited_once()
            await self.check_titles_unavailable("player has not joined")
        self.assertEqual(len(handlers), 2)
        self.assertIsNot(handlers[0].packets, handlers[1].packets)

    async def test_invalid_title_handlers_close_synchronously_and_can_rejoin(self):
        for invalid in (None, SimpleNamespace(close=Mock(), subscribe=Mock()),
                        SimpleNamespace(close=Mock(), subscribe=AsyncMock(), wait_for_event=AsyncMock()),
                        SimpleNamespace(close=AsyncMock(), subscribe=Mock(), wait_for_event=AsyncMock())):
            with self.subTest(invalid=invalid):
                valid = SimpleNamespace(close=Mock(), subscribe=Mock(), wait_for_event=AsyncMock())
                self.configure_bot(display_handlers={"titles": Mock(side_effect=(invalid, valid))})
                spawned = []
                self.bot.subscribe_spawns(spawned.append)
                with self.assertRaisesRegex(TypeError, "titles_factory must synchronously return"):
                    await self.join()
                self.assertEqual(spawned, [])
                self.transport.close.assert_awaited_once()
                await self.check_titles_unavailable("player has not joined")
                await self.join()
                self.assertEqual(spawned, ["initial"])
                await self.bot.close()
                valid.close.assert_called_once_with()
                if invalid is not None:
                    invalid.subscribe.assert_not_called()
                    if isinstance(invalid.close, AsyncMock):
                        invalid.close.assert_not_called()
                    else:
                        invalid.close.assert_called_once_with()

    async def test_title_factory_cancellation_and_close_discard_before_spawn(self):
        loop = asyncio.get_running_loop()
        for abort in ("cancel", "close", "eager_close", "eager_alias"):
            with self.subTest(abort=abort):
                closed = []
                boss = SimpleNamespace(snapshot=Mock(), wait_for_event=AsyncMock(), close=Mock(), subscribe=Mock())
                titles = SimpleNamespace(wait_for_event=AsyncMock(), subscribe=Mock(), close=Mock())

                def factory(packets):
                    if abort == "cancel":
                        asyncio.current_task().cancel("cancelled by title factory")
                    else:
                        closed.append(asyncio.create_task(self.bot.close()))
                    return boss if abort == "eager_alias" else titles

                options = {"titles": factory}
                if abort == "eager_alias":
                    options["boss_bars"] = lambda *_: boss
                self.configure_bot(display_handlers=options)
                spawns = []
                self.bot.subscribe_spawns(spawns.append)
                previous = loop.get_task_factory()
                if abort.startswith("eager_"):
                    loop.set_task_factory(asyncio.eager_task_factory)
                try:
                    if abort == "cancel":
                        with self.assertRaisesRegex(asyncio.CancelledError, "cancelled by title factory"):
                            await asyncio.create_task(self.join())
                    elif abort == "eager_alias":
                        with self.assertRaisesRegex(TypeError, "independent handlers"):
                            await self.join()
                    else:
                        with self.assertRaisesRegex(ConnectionError, "player closed while joining"):
                            await self.join()
                finally:
                    loop.set_task_factory(previous)
                    await asyncio.gather(*closed)
                self.assertEqual(spawns, [])
                self.transport.close.assert_awaited_once()
                if abort == "eager_alias":
                    boss.close.assert_called_once_with()
                else:
                    titles.close.assert_called_once_with()
                await self.check_titles_unavailable("player has not joined")

    async def test_cancellation_at_later_factory_closes_both_handlers_before_spawn(self):
        for backend in ("nethernet", "address"):
            with self.subTest(backend=backend):
                bosses, boards, spawns = [], [], []

                def boss_factory(packets, startup):
                    handler = _RecordingBossBars(packets, startup)
                    bosses.append(handler)
                    return handler

                def score_factory(packets, startup):
                    handler = _RecordingScoreboard(packets, startup)
                    if not boards:
                        asyncio.current_task().cancel("cancelled after assembling both displays")
                    boards.append(handler)
                    return handler

                self.configure_bot(display_handlers={"scoreboard": score_factory, "boss_bars": boss_factory})
                self.bot.subscribe_spawns(spawns.append)
                with self.assertRaisesRegex(asyncio.CancelledError, "assembling both displays"):
                    await asyncio.create_task(self.join(backend=backend))
                self.transport.close.assert_awaited_once()
                self.assertEqual([bosses[0].close_count, boards[0].close_count], [1, 1])
                self.assertEqual(spawns, [])
                self.check_unavailable("player has not joined")
                await self.join(backend=backend)
                self.assertEqual(spawns, ["initial"])
                await self.bot.close()
                self.assertEqual([handler.close_count for handler in (*bosses, *boards)], [1, 1, 1, 1])

    async def test_preserves_pre_spawn_state_in_wire_order_and_resets_on_reconnect(self):
        b = self.binding
        await self.join(
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, 3)]),
            self.display("sidebar", "initial"),
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, 3)]),
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, -9)]),
        )
        seen = self.bot.scoreboard
        self.assertEqual(seen.objectives["initial"].display_name, "initial points")
        self.assertEqual(seen.objectives["initial"].criteria_name, "dummy")
        self.assertEqual([(entry.value, entry.fake_player_name) for entry in seen.scores_in_slot("sidebar")], [(-9, "Fake18")])
        changes = []
        self.bot.subscribe_scoreboard(changes.append)
        await self.deliver(
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, -9)]),
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, 6)]),
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, 6)]),
        )
        ((change,),) = changes
        self.assertEqual((change.before.value, change.after.value), (-9, 6))

        await self.bot.close()
        with self.assertRaises(RuntimeError):
            _ = self.bot.scoreboard
        await self.join()
        self.assertFalse(self.bot.scoreboard.objectives)
        self.assertFalse(self.bot.scoreboard.display_slots)
        self.assertFalse(self.bot.scoreboard.player_identities)
        self.assertEqual(seen.scores_in_slot("sidebar")[0].value, -9)

    async def test_factory_receives_startup_raw_packets_and_reconnects_with_fresh_handler(self):
        b = self.binding
        handlers = []
        spawned = []

        def factory(packets, startup):
            self.assertEqual(len(handlers), len(spawned))
            handler = _RecordingScoreboard(packets, startup)
            handlers.append(handler)
            return handler

        self.configure(factory)
        self.bot.subscribe_spawns(spawned.append)
        opening = (
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, 3)]),
            self.display("sidebar", "initial"),
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, 3)]),
            b.SetScorePacket(score_info=[self.fake_score("initial", 18, -9)]),
        )
        live = opening[-1]
        await self.join(*opening[:2], b.SetTimePacket(time=32), *opening[2:], after_spawn=(live,))
        (first,) = handlers
        self.assertIs(first.packets, self.bot.packets)
        self.assertIsInstance(first.startup, tuple)
        self.assertEqual(first.startup, tuple(self.bot.protocol.encode(packet) for packet in opening))
        self.assertEqual(spawned, ["initial"])
        sent = self.sent_ids()
        seen = self.bot.scoreboard
        changes = []
        unsubscribe = self.bot.subscribe_scoreboard(changes.append)
        self.assertEqual((first.snapshot_count, first.subscribe_count), (1, 1))
        self.assertEqual(seen.scores_in_slot("sidebar")[0].value, -9)
        self.assertEqual(self.sent_ids(), sent)

        changed = b.SetScorePacket(score_info=[self.fake_score("initial", 18, 6)])
        await self.deliver(changed, changed)
        self.assertEqual(first.live, [self.bot.protocol.encode(packet) for packet in (live, changed, changed)])
        ((change,),) = changes
        self.assertEqual((change.before.value, change.after.value), (-9, 6))
        self.assertEqual(self.sent_ids(), sent)

        self.incoming.put_nowait(self.batch(b.DisconnectPacket(reason=b.DisconnectFailReason.KICKED)))
        self.assertEqual((await self.bot.wait_for_session_end(timeout=1)).kind, "server_disconnect")
        self.assertEqual(self.bot.scoreboard.scores_in_slot("sidebar")[0].value, 6)
        self.assertEqual(first.close_count, 0)
        first_transport = self.transport
        await self.bot.close()
        self.check_unavailable("player has not joined")
        self.assertEqual(first.close_count, 1)
        first_transport.close.assert_awaited_once()

        await self.join(backend="raknet")
        _, second = handlers
        self.assertIsNot(second.packets, first.packets)
        self.assertIs(second.packets, self.bot.packets)
        self.assertEqual(second.startup, ())
        self.assertEqual(spawned, ["initial", "initial"])
        self.assertFalse(self.bot.scoreboard.objectives)
        other_changes = []
        self.bot.subscribe_scoreboard(other_changes.append)
        unsubscribe()
        await self.deliver(changed)
        self.assertEqual(len(changes), 1)
        self.assertEqual(len(other_changes), 1)
        await self.bot.close()
        self.assertEqual(second.close_count, 1)
        self.transport.close.assert_awaited_once()

    async def test_disabling_scoreboard_keeps_command_completion_and_ordinary_inputs(self):
        self.configure(None)
        self.check_unavailable("player has not joined")
        b = self.binding
        catalog = b.AvailableCommandsPacket(commands=[b.AvailableCommandsPacket.CommandData(name="say", alias_enum=-1)])
        await self.join(b.SetScorePacket(score_info=[self.fake_score("initial", 18, 3)]), catalog)
        self.check_unavailable("scoreboard is disabled")
        sent = self.sent_ids()
        self.assertEqual(self.bot.complete_command("/sa"), ("say",))
        self.assertEqual(self.sent_ids(), sent)
        await self.bot.swing()
        self.assertEqual(self.sent_ids()[len(sent):], [b.AnimatePacket.ID])
        await self.bot.close()
        self.check_unavailable("player has not joined")

    async def test_factory_failure_keeps_error_and_allows_rejoin(self):
        failure = ValueError("factory failed")
        tries = 0

        def factory(packets, startup):
            nonlocal tries
            tries += 1
            if tries == 1:
                self.transport.close.side_effect = OSError("transport close failed")
                raise failure
            return Scoreboard(packets, startup)

        self.configure(factory)
        spawned = []
        self.bot.subscribe_spawns(spawned.append)
        with self.assertRaises(ValueError) as error:
            await self.join()
        self.assertIs(error.exception, failure)
        self.assertIn("transport close failed", " ".join(failure.__notes__))
        self.transport.close.assert_awaited_once()
        self.check_unavailable("player has not joined")
        self.assertEqual(spawned, [])
        self.assertIsNone(self.bot.session_end)
        await self.join()
        self.assertEqual(tries, 2)
        self.assertEqual(spawned, ["initial"])

    async def test_handler_close_failure_drains_transport_and_allows_rejoin(self):
        failure = ValueError("handler close failed")
        handlers = []

        def factory(packets, startup):
            handler = _RecordingScoreboard(packets, startup, close_error=None if handlers else failure)
            handlers.append(handler)
            return handler

        self.configure(factory)
        await self.join()
        self.transport.close.side_effect = OSError("transport close failed")
        with self.assertRaises(ValueError) as error:
            await self.bot.close()
        self.assertIs(error.exception, failure)
        self.assertIn("transport close failed", " ".join(failure.__notes__))
        self.transport.close.assert_awaited_once()
        self.check_unavailable("player has not joined")
        await self.join()
        self.assertEqual(len(handlers), 2)
        await self.bot.close()
        self.assertEqual([handler.close_count for handler in handlers], [1, 1])

    async def test_later_assembly_failure_closes_returned_handler_and_keeps_primary_error(self):
        assembly_error = ValueError("later assembly failed")
        handlers = []

        def factory(packets, startup):
            handler = _RecordingScoreboard(
                packets, startup, close_error=OSError("handler cleanup failed") if not handlers else None,
            )
            handlers.append(handler)
            return handler

        self.configure(factory)
        spawned = []
        self.bot.subscribe_spawns(spawned.append)
        with patch("endpilot.bot.Trading", side_effect=assembly_error):
            with self.assertRaises(ValueError) as error:
                await self.join()
        self.assertIs(error.exception, assembly_error)
        self.assertIn("handler cleanup failed", " ".join(assembly_error.__notes__))
        (retired,) = handlers
        self.assertEqual(retired.close_count, 1)
        self.transport.close.assert_awaited_once()
        self.assertEqual(spawned, [])
        self.check_unavailable("player has not joined")
        await self.join()
        self.assertEqual(len(handlers), 2)
        self.assertEqual(spawned, ["initial"])

    async def test_factory_self_cancellation_keeps_payload_and_cleans_up_before_spawn(self):
        for backend, rearmed in (("address", False), ("address", True), ("nethernet", False), ("nethernet", True)):
            with self.subTest(backend=backend, rearmed=rearmed):
                handlers = []
                message = "new" if rearmed else "during factory"

                def factory(packets, startup):
                    handler = _RecordingScoreboard(
                        packets, startup, close_error=OSError("handler cleanup failed") if not handlers else None,
                    )
                    if not handlers:
                        task = asyncio.current_task()
                        if rearmed:
                            self.assertEqual(task.cancelling(), 1)
                            self.assertEqual(task.uncancel(), 0)
                        task.cancel(message)
                    handlers.append(handler)
                    return handler

                self.configure(factory)
                spawned = []
                self.bot.subscribe_spawns(spawned.append)
                before_connect = self.handle_cancellation_before_assembly if rearmed else None
                with self.assertRaises(asyncio.CancelledError) as error:
                    await asyncio.create_task(self.join(backend=backend, before_connect=before_connect))

                self.assertEqual(error.exception.args, (message,))
                self.assertIn("handler cleanup failed", " ".join(getattr(error.exception, "__notes__", ())))
                (cancelled,) = handlers
                self.assertEqual(cancelled.close_count, 1)
                self.transport.close.assert_awaited_once()
                self.assertEqual(spawned, [])
                self.check_unavailable("player has not joined")

                await self.join(backend=backend)
                self.assertEqual(spawned, ["initial"])
                self.assertIs(handlers[-1].packets, self.bot.packets)
                await self.bot.close()
                self.assertEqual([handler.close_count for handler in handlers], [1, 1])

    async def test_ordinary_close_queued_in_factory_runs_before_initial(self):
        for backend, abort in (("address", asyncio.CancelledError), ("nethernet", ConnectionError)):
            with self.subTest(backend=backend):
                handlers = []
                closing = []

                def factory(packets, startup):
                    handler = _RecordingScoreboard(packets, startup)
                    if not handlers:
                        closing.append(asyncio.create_task(self.bot.close()))
                    handlers.append(handler)
                    return handler

                self.configure(factory)
                spawned = []
                self.bot.subscribe_spawns(spawned.append)
                try:
                    with self.assertRaises(abort):
                        await self.join(backend=backend)
                finally:
                    await asyncio.gather(*closing)

                (closed,) = handlers
                self.assertEqual(closed.close_count, 1)
                self.transport.close.assert_awaited_once()
                self.assertEqual(spawned, [])
                self.check_unavailable("player has not joined")

                await self.join(backend=backend)
                self.assertEqual(spawned, ["initial"])
                self.assertIs(handlers[-1].packets, self.bot.packets)
                await self.bot.close()
                self.assertEqual([handler.close_count for handler in handlers], [1, 1])

    async def test_eager_close_in_factory_discards_the_returned_handler(self):
        loop = asyncio.get_running_loop()
        previous_task_factory = loop.get_task_factory()
        self.addCleanup(loop.set_task_factory, previous_task_factory)
        loop.set_task_factory(asyncio.eager_task_factory)
        for backend in ("address", "nethernet"):
            with self.subTest(backend=backend):
                handlers = []
                closing = []

                def factory(packets, startup):
                    handler = _RecordingScoreboard(
                        packets, startup, close_error=OSError("discarded handler cleanup failed") if not handlers else None,
                    )
                    if not handlers:
                        closing.append(asyncio.create_task(self.bot.close()))
                    handlers.append(handler)
                    return handler

                self.configure(factory)
                spawned = []
                self.bot.subscribe_spawns(spawned.append)
                try:
                    with self.assertRaisesRegex(ConnectionError, "^player closed while joining$") as error:
                        await self.join(backend=backend)
                    self.assertIn("discarded handler cleanup failed", " ".join(error.exception.__notes__))
                finally:
                    await asyncio.gather(*closing)

                (discarded,) = handlers
                self.assertEqual(discarded.close_count, 1)
                self.transport.close.assert_awaited_once()
                self.assertEqual(spawned, [])
                self.check_unavailable("player has not joined")

                await self.join(backend=backend)
                self.assertEqual(spawned, ["initial"])
                self.assertIs(handlers[-1].packets, self.bot.packets)
                await self.bot.close()
                self.assertEqual([handler.close_count for handler in handlers], [1, 1])

    async def test_handled_cancellation_does_not_invalidate_factory_join(self):
        for backend in ("address", "nethernet"):
            with self.subTest(backend=backend):
                self.configure(_RecordingScoreboard)

                await asyncio.create_task(self.join(backend=backend, before_connect=self.handle_cancellation_before_assembly))
                self.assertFalse(self.bot.scoreboard.objectives)
                await self.bot.close()

    async def handle_cancellation_before_assembly(self):
        task = asyncio.current_task()
        task.cancel("already handled")
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError as error:
            self.assertEqual(error.args, ("already handled",))
        self.assertEqual(task.cancelling(), 1)

    async def test_mixed_scores_identity_updates_and_display_sort_and_removal(self):
        b = self.binding
        await self.join()
        await self.deliver(b.SetScorePacket(score_info=[
            self.fake_score("ranking", 1, 13),
            self.fake_score("other", 1, 4),
            b.ChangePlayerScore(
                objective_name="ranking", scoreboard_id=2, score_value=10,
                player_id=b.PlayerScoreboardId(actor_unique_id=-500),
            ),
            b.RemoveScore(scoreboard_id=1, objective_name="missing"),
            b.ChangeEntityScore(objective_name="ranking", scoreboard_id=3, score_value=-5, entity_id=181),
        ]))
        initial = self.bot.scoreboard
        self.assertIsNone(initial.objectives["ranking"].display_name)
        self.assertIsNone(initial.objectives["ranking"].criteria_name)
        scores = {entry.scoreboard_id: entry for entry in initial.objectives["ranking"].scores}
        self.assertEqual((scores[1].kind, scores[1].fake_player_name), ("fake_player", "Fake1"))
        self.assertEqual((scores[2].kind, scores[2].player_unique_id), ("player", -500))
        self.assertEqual((scores[3].kind, scores[3].entity_unique_id), ("entity", 181))
        self.assertEqual([entry.value for entry in initial.objectives["other"].scores], [4])

        await self.deliver(
            self.display("list", "ranking", b.ObjectiveSortOrder.ASCENDING),
            self.display("sidebar", "ranking", b.ObjectiveSortOrder.DESCENDING),
            self.display("belowname", "other"),
            b.SetScoreboardIdentityPacket(type=b.ScoreboardIdentityPacketType.UPDATE, identity_info=[
                b.ScoreboardIdentityPacketInfo(scoreboard_id=2, player_id=-501),
            ]),
        )
        displayed = self.bot.scoreboard
        self.assertEqual([entry.value for entry in displayed.scores_in_slot("list")], [-5, 10, 13])
        self.assertEqual([entry.value for entry in displayed.scores_in_slot("sidebar")], [13, 10, -5])
        self.assertEqual(displayed.player_identities, {2: -501})

        await self.deliver(b.SetScorePacket(score_info=[
            b.RemoveScore(scoreboard_id=1, objective_name="ranking"),
            self.fake_score("ranking", 4, 2),
            self.fake_score("other", 2, 1),
            b.RemoveScore(scoreboard_id=2),
        ]))
        self.assertEqual([entry.value for entry in self.bot.scoreboard.scores_in_slot("sidebar")], [2, -5])
        self.assertEqual([entry.value for entry in self.bot.scoreboard.scores_in_slot("belowname")], [4])
        self.assertEqual([entry.value for entry in displayed.scores_in_slot("sidebar")], [13, 10, -5])

        await self.deliver(
            self.display("list", ""),
            b.SetScoreboardIdentityPacket(type=b.ScoreboardIdentityPacketType.REMOVE, identity_info=[
                b.ScoreboardIdentityPacketInfo(scoreboard_id=2),
            ]),
        )
        self.assertEqual(self.bot.scoreboard.scores_in_slot("list"), ())
        self.assertIn("ranking", self.bot.scoreboard.objectives)
        self.assertEqual(self.bot.scoreboard.player_identities, {})

        await self.deliver(
            self.display("list", "ranking"),
            b.RemoveObjectivePacket(objective_name="ranking"),
        )
        self.assertEqual(set(self.bot.scoreboard.objectives), {"other"})
        self.assertEqual(set(self.bot.scoreboard.display_slots), {"belowname"})

    async def test_observes_ordered_stable_changes_for_every_entry_in_a_packet(self):
        b = self.binding
        await self.join(b.SetScorePacket(score_info=[self.fake_score("ranking", 1, 10)]))
        received = []

        def observe(changes):
            received.append((changes, self.bot.scoreboard))

        self.bot.subscribe_scoreboard(observe)
        self.assertEqual(received, [])

        await self.deliver(b.SetScorePacket(score_info=[
            self.fake_score("ranking", 1, 20),
            b.RemoveScore(scoreboard_id=1, objective_name="ranking"),
            self.fake_score("ranking", 2, -4),
            self.fake_score("ranking", 2, -4),
        ]))
        (changes, committed), = received
        self.assertEqual([type(change) for change in changes], [ScoreboardScoreChange] * 3)
        self.assertEqual([change.objective_name for change in changes], ["ranking"] * 3)
        self.assertEqual((changes[0].before.value, changes[0].after.value), (10, 20))
        self.assertEqual(changes[1].before, changes[0].after)
        self.assertIsNone(changes[1].after)
        self.assertIsNone(changes[2].before)
        self.assertEqual(changes[2].after.value, -4)
        self.assertEqual(committed.objectives["ranking"].scores, (changes[2].after,))

        display = self.display("sidebar", "ranking")
        await self.deliver(
            display,
            b.SetScoreboardIdentityPacket(type=b.ScoreboardIdentityPacketType.UPDATE, identity_info=[
                b.ScoreboardIdentityPacketInfo(scoreboard_id=2, player_id=9),
                b.ScoreboardIdentityPacketInfo(scoreboard_id=2, player_id=11),
            ]),
            display,
            b.RemoveObjectivePacket(objective_name="ranking"),
        )
        displayed, identity, removed = (batch for batch, _ in received[1:])
        objective_change, slot_change = displayed
        self.assertIsInstance(objective_change, ScoreboardObjectiveChange)
        self.assertIsNone(objective_change.before.display_name)
        self.assertEqual(objective_change.after.display_name, "ranking points")
        self.assertIsInstance(slot_change, ScoreboardDisplayChange)
        self.assertEqual(slot_change.slot, "sidebar")
        self.assertIsNone(slot_change.before)
        self.assertEqual(identity, (
            ScoreboardIdentityChange(2, None, 9), ScoreboardIdentityChange(2, 9, 11),
        ))
        self.assertEqual(removed, (
            ScoreboardObjectiveChange("ranking", objective_change.after, None),
            ScoreboardDisplayChange("sidebar", slot_change.after, None),
        ))
        self.assertEqual(changes[0].after.value, 20)
        self.assertEqual(changes[1].before.fake_player_name, "Fake1")

    async def test_observer_unsubscribes_independently_and_ends_on_close(self):
        b = self.binding
        await self.join()
        observed = []

        def broken(_changes):
            raise ValueError("observer failure")

        self.bot.subscribe_scoreboard(broken)

        def collect(changes):
            observed.append(changes)

        collect_ref = ref(collect)
        first = self.bot.subscribe_scoreboard(collect)
        remaining = self.bot.subscribe_scoreboard(collect)
        del collect
        first()
        first()

        with patch.object(asyncio.get_running_loop(), "call_exception_handler") as report:
            await self.deliver(b.SetScorePacket(score_info=[self.fake_score("ranking", 3, 6)]))
            self.assertEqual(report.call_count, 1)
            report.reset_mock()  # The exception traceback otherwise retains the dispatch frame.
        self.assertEqual(len(observed), 1)
        self.assertEqual([type(change) for change in observed[0]], [ScoreboardObjectiveChange, ScoreboardScoreChange])
        await self.bot.close()
        self.assertIsNone(collect_ref())

        await self.join()
        fresh = []
        self.bot.subscribe_scoreboard(fresh.append)
        remaining()
        await self.deliver(b.SetScorePacket(score_info=[self.fake_score("ranking", 3, 8)]))
        self.assertEqual(len(observed), 1)
        self.assertEqual(len(fresh), 1)
        self.assertEqual(fresh[0][-1].after.value, 8)

    async def test_cancelled_callback_leaves_packet_reader_and_batch_recipients_active(self):
        b = self.binding
        await self.join()
        loop = asyncio.get_running_loop()
        cancelled = loop.create_future()
        cancelled.cancel()
        observed = []
        added_during_delivery = []

        def cancel_observer(_changes):
            stop_original()
            self.bot.subscribe_scoreboard(added_during_delivery.append)
            cancelled.result()

        stop_cancelled = self.bot.subscribe_scoreboard(cancel_observer)
        stop_original = self.bot.subscribe_scoreboard(observed.append)
        with patch.object(loop, "call_exception_handler") as report:
            # deliver also waits for the unrelated SetTime packet after the score.
            await self.deliver(b.SetScorePacket(score_info=[self.fake_score("ranking", 3, 6)]))
            report.assert_called_once()
            self.assertIsInstance(report.call_args.args[0]["exception"], asyncio.CancelledError)
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0][-1].after.value, 6)
        self.assertEqual(added_during_delivery, [])

        stop_cancelled()
        await self.deliver(b.SetScorePacket(score_info=[self.fake_score("ranking", 3, 8)]))
        self.assertEqual(len(observed), 1)
        (later_changes,) = added_during_delivery
        self.assertEqual(later_changes[0].before.value, 6)
        self.assertEqual(later_changes[0].after.value, 8)
