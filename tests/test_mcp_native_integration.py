import asyncio
from importlib.util import find_spec
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from endpilot import Bot
from endpilot._mcp_scripts import MCPScripts, _Run
from endpilot.mcp_server import MCPPlayer, create_server


class _FakeBot:
    """Minimal in-memory Bot surface used by MCPPlayer and native scripts."""

    item_registry = None

    def __init__(self, name="EndPilot", **options):
        self.name = name
        self.options = options
        self.player_id = 17
        self.session_end = None
        self.closed = False
        self._end = asyncio.Event()
        self.on_close = None

    async def join_nethernet(self, url, **options):
        self.url = url
        self.join_options = options

    async def join_raknet(self, host, port, **options):
        self.address = (host, port)
        self.join_options = options

    async def join_address(self, address, **options):
        self.address = address
        self.join_options = options

    async def wait_for_session_end(self, timeout=15):
        await self._end.wait()
        return self.session_end

    async def close(self):
        if self.on_close is not None:
            self.on_close()
        self.closed = True
        self.session_end = object()
        self._end.set()


def _tool_payload(result):
    if result.is_error:
        raise AssertionError(result)
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


@unittest.skipUnless(find_spec("mcp") is not None, "optional MCP SDK unavailable")
class MCPNativeDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, server, name, arguments):
        return _tool_payload(await server.call_tool(name, arguments))

    async def _observe_terminal(self, server, run_id, *, timeout=5):
        chunks = []
        cursor = 0
        async with asyncio.timeout(timeout):
            while True:
                status = await self._call(
                    server,
                    "observe_script",
                    {"run_id": run_id, "cursor": cursor, "wait_seconds": 1},
                )
                chunks.extend(status["output"])
                cursor = status["cursor"]
                if status["state"] != "running":
                    status = dict(status)
                    status["output"] = chunks
                    return status

    async def test_create_server_default_native_dispatch_uses_actual_bot_and_loop(self):
        captured = {}

        def capture_player(_server, player):
            captured["player"] = player

        with patch("endpilot.mcp_server.Bot", _FakeBot), patch.object(
            _Run, "_spawn", side_effect=AssertionError("native dispatch spawned a worker"),
        ) as spawn:
            server = create_server(capture_player)
            try:
                joined = await self._call(
                    server, "connect", {"url": "http://localhost:19132"},
                )
                self.assertEqual(joined, {
                    "name": "EndPilot", "player_id": 17, "transport": "nethernet_http",
                })

                player = captured["player"]
                bot = player.connected_bot()
                loop = asyncio.get_running_loop()
                self.assertIs(player._bot_loop, loop)
                self.assertIsInstance(bot, _FakeBot)

                started = await self._call(server, "run_script", {
                    "code": (
                        "import asyncio\n"
                        "async def main(bot, expected_bot, expected_loop):\n"
                        "    task = asyncio.current_task()\n"
                        "    return {\n"
                        "        'bot_is_expected': bot is expected_bot,\n"
                        "        'loop_is_expected': asyncio.get_running_loop() is expected_loop,\n"
                        "        'task_name': task.get_name(),\n"
                        "    }\n"
                    ),
                    "args": [bot, loop],
                })
                status = await self._observe_terminal(server, started["run_id"])

                self.assertEqual(status["state"], "succeeded", status)
                self.assertEqual(status["result"], {
                    "bot_is_expected": True,
                    "loop_is_expected": True,
                    "task_name": f"mcp-script-{started['run_id']}",
                })
                self.assertIsNone(status["error"])
                spawn.assert_not_called()

                disconnected = await self._call(server, "disconnect", {})
                self.assertEqual(disconnected, {"disconnected": True})
                self.assertTrue(bot.closed)
            finally:
                player = captured.get("player")
                if player is not None and player.bot is not None:
                    await player.disconnect()


class NativeSubscriptionLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def _wait_for_output(self, scripts, run_id, cursor, needle, *, timeout=5):
        chunks = []
        async with asyncio.timeout(timeout):
            while True:
                status = await scripts.observe_script(run_id, cursor, 1)
                chunks.extend(status["output"])
                cursor = status["cursor"]
                text = "".join(chunk["text"] for chunk in chunks)
                if needle in text:
                    return status, cursor, text
                if status["state"] != "running":
                    self.fail(f"script ended before {needle!r}: {status}")

    async def test_subscription_callback_is_attributed_and_gated_by_the_native_run(self):
        bot = Bot()
        player = SimpleNamespace(
            connected_bot=lambda: bot, _bot_loop=asyncio.get_running_loop(),
        )
        scripts = MCPScripts(player)
        gate = asyncio.Event()
        try:
            started = await scripts.run_script(
                code=(
                    "async def main(bot, gate):\n"
                    "    def callback(error):\n"
                    "        print(f'native-error:{error}', flush=True)\n"
                    "    bot.subscribe_error(callback)\n"
                    "    print('native-subscription-ready', flush=True)\n"
                    "    await gate.wait()\n"
                ),
                args=[gate],
            )
            run_id = started["run_id"]

            _, cursor, text = await self._wait_for_output(
                scripts, run_id, 0, "native-subscription-ready",
            )
            self.assertIn("native-subscription-ready", text)
            self.assertEqual(len(bot._error_observers), 1)
            wrapped = next(iter(bot._error_observers.values()))

            wrapped("during-run")
            _, cursor, text = await self._wait_for_output(
                scripts, run_id, cursor, "native-error:during-run",
            )
            self.assertIn("native-error:during-run", text)
            self.assertNotIn("native-error:after-stop", text)

            stopped = await scripts.stop_script(run_id)
            self.assertEqual(stopped["state"], "stopped")
            observed = await scripts.observe_script(run_id, cursor)
            self.assertEqual(observed["state"], "stopped")
            self.assertEqual(bot._error_observers, {}, "run settlement removes the subscription")

            before = await scripts.observe_script(run_id, cursor)
            self.assertIsNone(wrapped("after-stop"))
            after = await scripts.observe_script(run_id, cursor)
            self.assertEqual(after["cursor"], before["cursor"])
            self.assertEqual(after["output"], [])
            self.assertEqual(after["state"], "stopped")
        finally:
            gate.set()
            await scripts.close()


class MCPPlayerHandoffLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_handoff_shields_cleanup_and_leaves_bot_with_mcp(self):
        bot = _FakeBot()
        player = MCPPlayer()
        player.bot = bot
        player._bot_loop = asyncio.get_running_loop()
        scripts = MCPScripts(player)
        player.add_connection_cleanup(scripts.close)
        cleanup_started = asyncio.Event()
        cleanup_release = asyncio.Event()
        completions = []

        try:
            run_id = (await scripts.run_script(
                code=(
                    "import asyncio\n"
                    "async def main(bot, cleanup_started, cleanup_release, completions):\n"
                    "    async def cleanup():\n"
                    "        cleanup_started.set()\n"
                    "        await cleanup_release.wait()\n"
                    "        completions.append('cleanup')\n"
                    "    defer_cleanup(cleanup)\n"
                    "    await asyncio.Future()\n"
                ),
                args=[cleanup_started, cleanup_release, completions],
            ))["run_id"]
            run = scripts._get(run_id)

            handoff = asyncio.create_task(player.handoff())
            async with asyncio.timeout(2):
                await cleanup_started.wait()
            handoff.cancel()
            await asyncio.sleep(0)
            self.assertFalse(handoff.done(), "handoff must wait for shielded cleanup")

            handoff.cancel()
            await asyncio.sleep(0)
            self.assertFalse(handoff.done(), "repeated cancellation must not interrupt cleanup")
            self.assertTrue(scripts._closing)
            with self.assertRaisesRegex(RuntimeError, "closing"):
                await scripts.run_script(code="async def main(bot):\n    return None\n")

            cleanup_release.set()
            with self.assertRaises(asyncio.CancelledError):
                await handoff

            self.assertIs(player.bot, bot, "cancelled handoff must leave the Bot with MCP")
            self.assertFalse(player._transferring)
            self.assertEqual(run.state, "stopped")
            self.assertEqual(run.stop_reason, "connection_released")
            self.assertEqual(completions, ["cleanup"])
            self.assertFalse(scripts._closing)
            self.assertFalse(scripts._native_output)
        finally:
            cleanup_release.set()
            await scripts.close()


class MixedRunCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def _wait_for_output(self, scripts, run_id, cursor, needle, *, timeout=20):
        chunks = []
        async with asyncio.timeout(timeout):
            while True:
                status = await scripts.observe_script(run_id, cursor, 1)
                chunks.extend(status["output"])
                cursor = status["cursor"]
                text = "".join(chunk["text"] for chunk in chunks)
                if needle in text:
                    return status, cursor, text
                if status["state"] != "running":
                    self.fail(f"script ended before {needle!r}: {status}")

    async def test_close_settles_native_and_worker_runs_before_bot_release(self):
        bot = _FakeBot()
        player = MCPPlayer()
        player.bot = bot
        player._bot_loop = asyncio.get_running_loop()
        scripts = MCPScripts(player)
        player.add_connection_cleanup(scripts.close)
        native_gate = asyncio.Event()
        native_id = worker_id = None
        try:
            native_id = (await scripts.run_script(
                code=(
                    "async def main(bot, gate):\n"
                    "    print('native-active', flush=True)\n"
                    "    await gate.wait()\n"
                ),
                args=[native_gate],
            ))["run_id"]
            await self._wait_for_output(scripts, native_id, 0, "native-active")

            worker_id = (await scripts.run_script(
                code=(
                    "import asyncio\n"
                    "async def main(bot):\n"
                    "    print('worker-active', flush=True)\n"
                    "    await asyncio.Event().wait()\n"
                ),
                mode="worker",
            ))["run_id"]
            await self._wait_for_output(scripts, worker_id, 0, "worker-active")

            native = scripts._get(native_id)
            worker = scripts._get(worker_id)
            self.assertEqual((native.state, worker.state), ("running", "running"))
            worker_process = worker._process
            self.assertIsNotNone(worker_process)
            self.assertTrue(worker_process.is_alive())
            closed_alive = []
            original_close = worker_process.close

            def record_process_close():
                closed_alive.append(worker_process.is_alive())
                original_close()

            worker_process.close = record_process_close
            releases = []

            def record_bot_release():
                releases.append({
                    "states": (native.state, worker.state),
                    "borrow_released": (native.bot is None, worker.bot is None),
                })

            bot.on_close = record_bot_release

            await scripts.close()

            self.assertEqual((native.state, worker.state), ("stopped", "stopped"))
            self.assertEqual((native.stop_reason, worker.stop_reason),
                             ("connection_released", "connection_released"))
            self.assertIsNone(native.bot)
            self.assertIsNone(worker.bot)
            self.assertFalse(bot.closed, "MCPScripts.close must not release the Bot itself")
            self.assertEqual(releases, [])
            self.assertEqual(closed_alive, [False], "the worker process is joined before release")
            self.assertIsNone(worker._process)

            await player.disconnect()
            self.assertTrue(bot.closed)
            self.assertEqual(releases, [{
                "states": ("stopped", "stopped"),
                "borrow_released": (True, True),
            }])
        finally:
            native_gate.set()
            await scripts.close()
            if player.bot is not None:
                await player.disconnect()


if __name__ == "__main__":
    unittest.main()
