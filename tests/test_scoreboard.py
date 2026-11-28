import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from weakref import ref

from endpilot import Bot
from endpilot.protocol import read_batch, write_batch
from endpilot.scoreboard import (
    SCOREBOARD_PACKET_IDS, Scoreboard, ScoreboardDisplayChange, ScoreboardIdentityChange, ScoreboardObjectiveChange,
    ScoreboardScoreChange,
)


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


class ScoreboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot("ScoreboardObserver", protocol=2225)
        self.binding = self.bot.protocol.binding
        self.addAsyncCleanup(self.bot.close)

    def batch(self, *packets):
        return write_batch(map(self.bot.protocol.encode, packets))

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
        self.bot = Bot("ScoreboardObserver", protocol=2225, scoreboard_factory=factory)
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
