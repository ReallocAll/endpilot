"""Native MCP script subscription lifecycle tests."""

import asyncio
from types import SimpleNamespace
import unittest

from endpilot._mcp_scripts import MCPScripts
from endpilot.bot import Bot


_NATIVE_SCRIPT = """
import asyncio

async def main(bot, gate, callback_ready, callback_cleaned, holder, outcome):
    async def callback_child():
        callback_ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            callback_cleaned.set()
            print('native-child-cleaned', flush=True)

    def callback(error):
        holder['calls'] += 1
        print(f'native-callback:{error}', flush=True)
        holder['children'].append(asyncio.create_task(callback_child()))

    bot.subscribe_error(callback)
    print('native-subscription-ready', flush=True)
    await gate.wait()
    if outcome == 'failure':
        raise RuntimeError('native failure path')
    return {'outcome': outcome}
"""


class _CountingObservers(dict):
    def __init__(self):
        super().__init__()
        self.pops = []

    def pop(self, token, default=None):
        self.pops.append(token)
        return super().pop(token, default)


class NativeSubscriptionLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def _wait_for_text(self, scripts, run_id, cursor, needle):
        chunks = []
        async with asyncio.timeout(10):
            while True:
                status = await scripts.observe_script(run_id, cursor, 1)
                chunks.extend(status["output"])
                cursor = status["cursor"]
                text = "".join(chunk["text"] for chunk in chunks)
                if needle in text:
                    return status, cursor, text
                if status["state"] != "running":
                    self.fail(f"script ended before {needle!r}: {status}")

    async def _wait_for_terminal(self, scripts, run_id, cursor):
        chunks = []
        async with asyncio.timeout(10):
            while True:
                status = await scripts.observe_script(run_id, cursor, 1)
                chunks.extend(status["output"])
                cursor = status["cursor"]
                if status["state"] != "running":
                    return status, cursor, "".join(chunk["text"] for chunk in chunks)

    async def _exercise_terminal_path(self, outcome):
        bot = Bot()
        observers = _CountingObservers()
        bot._error_observers = observers
        player = SimpleNamespace(connected_bot=lambda: bot, _bot_loop=asyncio.get_running_loop())
        scripts = MCPScripts(player)
        gate = asyncio.Event()
        callback_ready = asyncio.Event()
        callback_cleaned = asyncio.Event()
        holder = {"calls": 0, "children": []}
        unrelated_started = asyncio.Event()
        unrelated_cleaned = asyncio.Event()

        async def unrelated():
            unrelated_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                unrelated_cleaned.set()

        unrelated_task = asyncio.create_task(unrelated())
        await unrelated_started.wait()
        try:
            run_id = (await scripts.run_script(
                code=_NATIVE_SCRIPT,
                args=[gate, callback_ready, callback_cleaned, holder, outcome],
            ))["run_id"]
            _, cursor, _ = await self._wait_for_text(
                scripts, run_id, 0, "native-subscription-ready",
            )
            self.assertEqual(len(observers), 1)
            token = next(iter(observers))
            registered = next(iter(observers.values()))

            marker = f"during-{outcome}"
            self.assertIsNone(registered(marker))
            await asyncio.wait_for(callback_ready.wait(), 5)
            _, cursor, attributed = await self._wait_for_text(
                scripts, run_id, cursor, f"native-callback:{marker}",
            )
            self.assertIn(f"native-callback:{marker}", attributed)

            if outcome in ("success", "failure"):
                gate.set()
                await self._wait_for_terminal(scripts, run_id, cursor)
            elif outcome == "stop":
                await scripts.stop_script(run_id)
            else:
                await scripts.close()
            await scripts.close()

            final = await scripts.observe_script(run_id, 0)
            text = "".join(chunk["text"] for chunk in final["output"])
            self.assertEqual(final["state"], (
                "succeeded" if outcome == "success" else "failed" if outcome == "failure" else "stopped"
            ), final)
            if outcome == "success":
                self.assertEqual((final["result"], final["error"], final["stop_reason"]),
                                 ({"outcome": "success"}, None, None))
            elif outcome == "failure":
                self.assertEqual(final["result"], None)
                self.assertEqual(final["error"]["error_type"], "RuntimeError")
                self.assertIn("native failure path", final["error"]["message"])
            elif outcome == "stop":
                self.assertEqual((final["state"], final["stop_reason"], final["error"]),
                                 ("stopped", "requested", None))
            else:
                self.assertEqual((final["state"], final["stop_reason"], final["error"]),
                                 ("stopped", "connection_released", None))

            self.assertEqual(observers.pops, [token])
            self.assertEqual(bot._error_observers, {})
            self.assertEqual(holder["calls"], 1)
            self.assertEqual(len(holder["children"]), 1)
            child = holder["children"][0]
            self.assertIsNot(child, scripts._get(run_id).task)
            self.assertTrue(child.done())
            self.assertTrue(child.cancelled())
            self.assertTrue(callback_cleaned.is_set())
            self.assertFalse(unrelated_task.done())
            self.assertFalse(unrelated_cleaned.is_set())
            self.assertEqual(text.count(f"native-callback:{marker}"), 1)
            self.assertEqual(text.count("native-child-cleaned"), 1)
            marker_chunks = [
                chunk for chunk in final["output"]
                if f"native-callback:{marker}" in chunk["text"] or "native-child-cleaned" in chunk["text"]
            ]
            self.assertTrue(marker_chunks)
            self.assertTrue(all(chunk["stream"] == "stdout" for chunk in marker_chunks))

            before = await scripts.observe_script(run_id, final["cursor"])
            self.assertIsNone(registered("late"))
            after = await scripts.observe_script(run_id, final["cursor"])
            self.assertEqual(after, before)
            self.assertNotIn("native-callback:late", text)
            self.assertEqual(holder["calls"], 1)
            self.assertEqual(len(holder["children"]), 1)
            self.assertEqual(observers.pops, [token])
        finally:
            gate.set()
            await scripts.close()
            unrelated_task.cancel()
            await asyncio.gather(unrelated_task, return_exceptions=True)

    async def test_subscription_is_attributed_and_released_on_every_terminal_path(self):
        for outcome in ("success", "failure", "stop", "close"):
            with self.subTest(outcome=outcome):
                await self._exercise_terminal_path(outcome)


if __name__ == "__main__":
    unittest.main()
