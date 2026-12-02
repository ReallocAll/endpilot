"""Focused tests for the per-run native subscription scope."""

import asyncio
import unittest

from endpilot._run_scope import RunSubscriptionScope, current_run_scope
from endpilot.bot import Bot


class RunScopeTests(unittest.TestCase):
    def test_callback_runs_with_scope_active(self):
        run = object()
        scope = RunSubscriptionScope(run)
        seen = []

        def callback(value):
            seen.append((current_run_scope(), value))
            return value + 1

        wrapped = scope.wrap(callback)
        self.assertIsNone(current_run_scope(), "no scope is active before the callback")
        self.assertEqual(wrapped(41), 42)
        self.assertEqual(seen, [(scope, 41)])
        self.assertIs(scope.run, run)
        self.assertIsNone(current_run_scope(), "scope is reset after the callback")

    def test_scope_resets_after_callback_raises(self):
        scope = RunSubscriptionScope(object())
        active = []

        def callback():
            active.append(current_run_scope())
            raise RuntimeError("callback failed")

        wrapped = scope.wrap(callback)
        with self.assertRaises(RuntimeError):
            wrapped()
        self.assertEqual(active, [scope])
        self.assertIsNone(current_run_scope())

    def test_coroutine_callback_rejected(self):
        scope = RunSubscriptionScope(object())

        async def callback():
            return None

        with self.assertRaises(TypeError):
            scope.wrap(callback)

    def test_explicit_unsubscribe_is_idempotent_and_releases_ownership(self):
        scope = RunSubscriptionScope(object())
        calls = []

        unsubscribe = scope.own(lambda: calls.append("unsubscribed"))
        unsubscribe()
        unsubscribe()
        self.assertEqual(calls, ["unsubscribed"])

        scope.close()
        scope.close()
        self.assertEqual(calls, ["unsubscribed"], "close must not repeat an explicit unsubscribe")

    def test_close_calls_all_unsubscribers_then_suppresses_callbacks(self):
        scope = RunSubscriptionScope(object())
        calls = []

        def failing():
            calls.append("failing")
            raise RuntimeError("unsubscribe failed")

        scope.own(failing)
        scope.own(lambda: calls.append("second"))
        late = scope.wrap(lambda: calls.append("callback"))

        with self.assertRaises(RuntimeError):
            scope.close()
        self.assertEqual(calls, ["failing", "second"], "every unsubscribe is attempted")

        late()
        self.assertEqual(calls, ["failing", "second"], "callbacks are suppressed after close")

        scope.close()
        self.assertEqual(calls, ["failing", "second"], "close is idempotent")

    def test_own_after_close_unsubscribes_immediately(self):
        scope = RunSubscriptionScope(object())
        scope.close()
        calls = []

        scope.own(lambda: calls.append("unsubscribed"))
        self.assertEqual(calls, ["unsubscribed"], "a closed scope does not retain ownership")


class RunScopeAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_callback_created_task_inherits_scope_context(self):
        scope = RunSubscriptionScope(object())
        seen = []
        created = {}

        async def worker():
            seen.append(current_run_scope())

        def callback():
            created["task"] = asyncio.create_task(worker())

        wrapped = scope.wrap(callback)
        wrapped()
        self.assertIsNone(current_run_scope(), "the callback scope does not leak to the caller")

        await created["task"]
        self.assertEqual(seen, [scope], "the task copies the active scope context")


class _FakeBlocks:
    def __init__(self):
        self.callback = None
        self.on_dimension_leave = None
        self.unsubscribed = False

    def subscribe_block_changes(self, callback, *, dimension_id=None, position=None, layer=None, on_dimension_leave=None):
        self.callback = callback
        self.on_dimension_leave = on_dimension_leave

        def unsubscribe():
            self.unsubscribed = True

        return unsubscribe


class BotRunScopeHookTests(unittest.TestCase):
    def setUp(self):
        self.bot = Bot()

    def test_outside_scope_subscription_is_transparent(self):
        received = []

        def callback(result):
            received.append(result)

        unsubscribe = self.bot.subscribe_session_end(callback)
        self.assertTrue(callable(unsubscribe))
        observers = list(self.bot._session_end_observers.values())
        self.assertEqual(len(observers), 1)
        self.assertIs(observers[0], callback, "the raw callback is registered unchanged")

        marker = object()
        self.bot._publish_session_end(marker)
        self.assertEqual(received, [marker])

        unsubscribe()
        self.assertEqual(self.bot._session_end_observers, {})
        self.bot._publish_session_end(marker)
        self.assertEqual(received, [marker], "unsubscribe removes the registration")

    def test_inside_scope_subscription_is_owned_and_gated(self):
        received = []

        def callback(result):
            received.append((current_run_scope(), result))

        scope = RunSubscriptionScope(object())
        with scope.active():
            unsubscribe = self.bot.subscribe_session_end(callback)
        self.assertIsNone(current_run_scope())

        wrapped = list(self.bot._session_end_observers.values())
        self.assertEqual(len(wrapped), 1)
        self.assertIsNot(wrapped[0], callback, "the callback is wrapped inside a scope")
        wrapped = wrapped[0]

        first = object()
        self.bot._publish_session_end(first)
        self.assertEqual(received, [(scope, first)], "the callback runs with the scope active")
        self.assertIsNone(current_run_scope())

        scope.close()
        self.assertEqual(self.bot._session_end_observers, {}, "scope close releases the subscription")
        self.bot._publish_session_end(object())
        self.assertEqual(received, [(scope, first)], "late delivery is suppressed")

        wrapped(object())
        self.assertEqual(received, [(scope, first)], "the gated wrapper also drops post-close calls")

        unsubscribe()
        unsubscribe()

    def test_block_changes_wraps_dimension_leave_callback(self):
        fake_blocks = _FakeBlocks()
        self.bot._blocks = fake_blocks
        scope = RunSubscriptionScope(object())
        leaves = []

        def on_dimension_leave(old_id, new_id):
            leaves.append((current_run_scope(), old_id, new_id))

        with scope.active():
            bot_callback = lambda change: None
            unsubscribe = self.bot.subscribe_block_changes(
                bot_callback, position=(0, 0, 0), on_dimension_leave=on_dimension_leave,
            )

        self.assertIsNot(fake_blocks.callback, bot_callback)
        self.assertIsNot(fake_blocks.on_dimension_leave, on_dimension_leave)

        fake_blocks.on_dimension_leave(1, 2)
        self.assertEqual(leaves, [(scope, 1, 2)])
        self.assertIsNone(current_run_scope())

        scope.close()
        self.assertTrue(fake_blocks.unsubscribed)
        fake_blocks.on_dimension_leave(2, 3)
        self.assertEqual(leaves, [(scope, 1, 2)], "leave callback is suppressed after close")

        unsubscribe()
        unsubscribe()


if __name__ == "__main__":
    unittest.main()
