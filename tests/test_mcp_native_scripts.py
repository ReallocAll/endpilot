import asyncio
import inspect
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from endpilot._mcp_scripts import MCPScripts, _Run


class _FakeBot:
    session_end = None
    item_registry = None


class _FakePlayer:
    def __init__(self, bot):
        self.bot = bot
        self._bot_loop = asyncio.get_running_loop()

    def connected_bot(self):
        return self.bot


class NativeScriptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = _FakeBot()
        self.player = _FakePlayer(self.bot)
        self.scripts = MCPScripts(self.player)
        self.addAsyncCleanup(self.scripts.close)

    async def start(self, code, **kwargs):
        return (await self.scripts.run_script(code=code, **kwargs))["run_id"]

    async def wait_terminal(self, run_id, *, timeout=5):
        chunks = []
        cursor = 0
        async with asyncio.timeout(timeout):
            while True:
                status = await self.scripts.observe_script(run_id, cursor, 1)
                chunks.extend(status["output"])
                cursor = status["cursor"]
                if status["state"] != "running":
                    status = dict(status)
                    status["output"] = chunks
                    return status

    @staticmethod
    def text(status, stream):
        return "".join(chunk["text"] for chunk in status["output"] if chunk["stream"] == stream)

    async def test_default_native_mode_uses_actual_bot_without_spawning(self):
        with patch.object(_Run, "_spawn", side_effect=AssertionError("native mode spawned a worker")):
            run_id = await self.start(
                "async def main(bot, *, expected):\n"
                "    return {'bot': bot is expected, 'name': __name__, 'file': __file__}\n",
                args={"expected": self.bot},
            )
            status = await self.wait_terminal(run_id)

        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(status["result"], {
            "bot": True,
            "name": "__endpilot_script__",
            "file": "<endpilot script>",
        })
        self.assertIsNone(status["error"])
        self.assertFalse(hasattr(self.scripts._get(run_id), "_process"))

    async def test_native_path_script_uses_the_resolved_file_name(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            script = Path(directory, "native_path_probe.py")
            script.write_text(
                "async def main(bot):\n"
                "    return [__name__, __file__]\n",
                encoding="utf-8",
            )
            relative = script.relative_to(Path.cwd()).as_posix()
            run_id = (await self.scripts.run_script(path=relative))["run_id"]
            status = await self.wait_terminal(run_id)

        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(status["result"], ["__endpilot_script__", str(script.resolve())])

    async def test_entry_failure_before_publication_is_not_retained(self):
        with patch("endpilot._mcp_scripts.RunSubscriptionScope", side_effect=RuntimeError("entry failed")):
            with self.assertRaisesRegex(RuntimeError, "entry failed"):
                await self.scripts.run_script(code="async def main(bot):\n    return None\n")
        self.assertEqual(self.scripts._runs, {})
        self.assertEqual(self.scripts._starting, set())

    async def test_cancelled_startup_is_cleaned_up_and_not_retained(self):
        entered = asyncio.Event()

        def signal_only(self):
            entered.set()

        with patch.object(_Run, "_signal_started", signal_only):
            startup = asyncio.create_task(self.scripts.run_script(
                code="async def main(bot):\n    return None\n"
            ))
            async with asyncio.timeout(2):
                await entered.wait()
            startup.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await startup
        self.assertEqual(self.scripts._runs, {})
        self.assertEqual(self.scripts._starting, set())

    async def test_concurrent_native_scripts_interleave_on_direct_arguments(self):
        first_ready = asyncio.Event()
        second_ready = asyncio.Event()
        first_run = await self.start(
            "async def main(bot, first_ready, second_ready):\n"
            "    first_ready.set()\n"
            "    await second_ready.wait()\n"
            "    return 'first'\n",
            args=[first_ready, second_ready],
        )
        second_run = await self.start(
            "async def main(bot, first_ready, second_ready):\n"
            "    await first_ready.wait()\n"
            "    second_ready.set()\n"
            "    return 'second'\n",
            args=[first_ready, second_ready],
        )

        first, second = await asyncio.gather(
            self.wait_terminal(first_run),
            self.wait_terminal(second_run),
        )
        self.assertEqual((first["state"], first["result"]), ("succeeded", "first"))
        self.assertEqual((second["state"], second["result"]), ("succeeded", "second"))

    async def test_output_is_isolated_between_concurrent_runs(self):
        ready_a, ready_b = asyncio.Event(), asyncio.Event()
        gate_a, gate_b = asyncio.Event(), asyncio.Event()
        source = (
            "import logging, sys\n"
            "async def main(bot, ready, gate, name):\n"
            "    print(f'out:{name}', flush=True)\n"
            "    print(f'err:{name}', file=sys.stderr, flush=True)\n"
            "    logger = logging.getLogger(f'native-test-{name}')\n"
            "    logger.setLevel(logging.WARNING)\n"
            "    logger.addHandler(logging.StreamHandler(sys.stderr))\n"
            "    logger.warning(f'log:{name}')\n"
            "    ready.set()\n"
            "    await gate.wait()\n"
            "    return name\n"
        )
        run_a = await self.start(source, args=[ready_a, gate_a, "A"])
        run_b = await self.start(source, args=[ready_b, gate_b, "B"])
        async with asyncio.timeout(2):
            await asyncio.gather(ready_a.wait(), ready_b.wait())
        gate_a.set()
        gate_b.set()
        status_a, status_b = await asyncio.gather(
            self.wait_terminal(run_a),
            self.wait_terminal(run_b),
        )

        stdout_a, stderr_a = self.text(status_a, "stdout"), self.text(status_a, "stderr")
        log_a = self.text(status_a, "log")
        stdout_b, stderr_b = self.text(status_b, "stdout"), self.text(status_b, "stderr")
        log_b = self.text(status_b, "log")
        self.assertIn("out:A", stdout_a)
        self.assertIn("err:A", stderr_a)
        self.assertEqual(log_a.count("log:A"), 1)
        self.assertIn("out:B", stdout_b)
        self.assertIn("err:B", stderr_b)
        self.assertEqual(log_b.count("log:B"), 1)
        self.assertNotIn("out:B", stdout_a)
        self.assertNotIn("err:B", stderr_a)
        self.assertNotIn("log:B", log_a)
        self.assertNotIn("out:A", stdout_b)
        self.assertNotIn("err:A", stderr_b)
        self.assertNotIn("log:A", log_b)

    async def test_delayed_callback_cannot_append_after_settlement(self):
        printed = asyncio.Event()
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot, printed):\n"
            "    asyncio.get_running_loop().call_later(\n"
            "        0.05, lambda: (print('late-output', flush=True), printed.set()))\n"
            "    return 'done'\n",
            args=[printed],
        )
        status = await self.wait_terminal(run_id)
        self.assertEqual(status["state"], "succeeded", status)
        cursor = status["cursor"]

        async with asyncio.timeout(2):
            await printed.wait()
        await asyncio.sleep(0)

        observed = await self.scripts.observe_script(run_id, cursor)
        self.assertEqual(observed["state"], "succeeded")
        self.assertEqual(observed["cursor"], cursor)
        self.assertEqual(observed["output"], [])
        self.assertEqual(observed["lost"], 0)

    async def test_deferred_cleanup_output_is_captured_before_terminal(self):
        run_id = await self.start(
            "async def main(bot):\n"
            "    defer_cleanup(lambda: print('cleanup-output', flush=True))\n"
            "    return 'done'\n"
        )
        status = await self.wait_terminal(run_id)

        self.assertEqual(status["state"], "succeeded", status)
        self.assertIn("cleanup-output", self.text(status, "stdout"))

    async def test_nonpropagating_stream_handler_output_is_captured(self):
        run_id = await self.start(
            "import logging, sys\n"
            "async def main(bot):\n"
            "    logger = logging.getLogger('native-nonpropagating')\n"
            "    logger.handlers.clear()\n"
            "    logger.propagate = False\n"
            "    logger.setLevel(logging.WARNING)\n"
            "    logger.addHandler(logging.StreamHandler(sys.stderr))\n"
            "    logger.warning('visible-without-propagation')\n"
            "    return None\n"
        )
        status = await self.wait_terminal(run_id)

        self.assertEqual(status["state"], "succeeded", status)
        self.assertIn("visible-without-propagation", self.text(status, "stderr"))

    async def test_exception_is_recorded_without_an_unhandled_task_exception(self):
        run_id = await self.start(
            "async def main(bot):\n"
            "    raise RuntimeError('boom')\n"
        )
        status = await self.wait_terminal(run_id)

        self.assertEqual(status["state"], "failed", status)
        self.assertEqual(status["error"], {"error_type": "RuntimeError", "message": "boom"})
        run = self.scripts._get(run_id)
        self.assertTrue(run.task.done())
        self.assertFalse(run.task.cancelled())
        self.assertIsNone(run.task.exception())

    async def test_stop_cancels_and_settles_native_run_cooperatively(self):
        entered = asyncio.Event()
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot, entered):\n"
            "    entered.set()\n"
            "    await asyncio.Future()\n",
            args=[entered],
        )
        async with asyncio.timeout(2):
            await entered.wait()
        status = await self.scripts.stop_script(run_id)

        self.assertEqual(status["state"], "stopped")
        observed = await self.scripts.observe_script(run_id)
        self.assertEqual(observed["stop_reason"], "requested")
        self.assertIsNone(observed["result"])
        self.assertIsNone(observed["error"])

    async def test_immediate_stop_after_start_wins_before_user_code(self):
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot):\n"
            "    await asyncio.Future()\n"
        )
        status = await self.scripts.stop_script(run_id)

        self.assertEqual(status["state"], "stopped")
        observed = await self.scripts.observe_script(run_id)
        self.assertEqual(observed["stop_reason"], "requested")

    async def test_suppressed_cancellation_still_settles_as_stopped(self):
        entered = asyncio.Event()
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot, entered):\n"
            "    entered.set()\n"
            "    try:\n"
            "        await asyncio.Future()\n"
            "    except asyncio.CancelledError:\n"
            "        return 'suppressed'\n",
            args=[entered],
        )
        async with asyncio.timeout(2):
            await entered.wait()
        status = await self.scripts.stop_script(run_id)

        self.assertEqual(status["state"], "stopped")
        observed = await self.scripts.observe_script(run_id)
        self.assertEqual(observed["stop_reason"], "requested")
        self.assertIsNone(observed["result"])

    async def test_tagged_child_tasks_are_cancelled_without_touching_unrelated_tasks(self):
        child_started = asyncio.Event()
        child_cancelled = asyncio.Event()
        unrelated_gate = asyncio.Event()

        async def unrelated():
            await unrelated_gate.wait()
            return "unrelated"

        unrelated_task = asyncio.create_task(unrelated(), name="unrelated-test-task")
        try:
            run_id = await self.start(
                "import asyncio\n"
                "async def main(bot, started, cancelled):\n"
                "    async def child():\n"
                "        started.set()\n"
                "        try:\n"
                "            await asyncio.Future()\n"
                "        finally:\n"
                "            cancelled.set()\n"
                "    asyncio.create_task(child(), name='run-child')\n"
                "    await started.wait()\n"
                "    return 1\n",
                args=[child_started, child_cancelled],
            )
            status = await self.wait_terminal(run_id)

            self.assertEqual(status["state"], "succeeded", status)
            self.assertTrue(child_cancelled.is_set())
            self.assertFalse(unrelated_task.done())
            unrelated_gate.set()
            self.assertEqual(await asyncio.wait_for(unrelated_task, 2), "unrelated")
        finally:
            unrelated_gate.set()
            await asyncio.gather(unrelated_task, return_exceptions=True)

    async def test_native_mode_rejects_a_foreign_bot_loop_before_creating_a_run(self):
        foreign_loop = asyncio.new_event_loop()
        self.addCleanup(foreign_loop.close)
        self.player._bot_loop = foreign_loop

        with self.assertRaisesRegex(RuntimeError, "event loop"):
            await self.scripts.run_script(code="async def main(bot):\n    return None\n")
        self.assertEqual(self.scripts._runs, {})
        self.assertEqual(self.scripts._starting, set())

    async def test_native_mode_rejects_missing_bot_loop_before_creating_a_run(self):
        del self.player._bot_loop

        with patch("endpilot._mcp_scripts._Run", side_effect=AssertionError("native run was created")):
            with self.assertRaisesRegex(RuntimeError, "event loop"):
                await self.scripts.run_script(code="async def main(bot):\n    return None\n")

        self.assertEqual(self.scripts._runs, {})
        self.assertEqual(self.scripts._starting, set())
        self.assertFalse(self.scripts._native_output)

    async def test_signature_mode_validation_and_mcp_schema_remove_source(self):
        parameters = inspect.signature(MCPScripts.run_script).parameters
        self.assertEqual(tuple(parameters), ("self", "code", "path", "mode", "args"))
        self.assertNotIn("source", parameters)
        self.assertEqual(parameters["mode"].default, "asyncio")

        with self.assertRaisesRegex(ValueError, "mode"):
            await self.scripts.run_script(
                code="async def main(bot):\n    return None\n",
                mode="native",
            )
        self.assertEqual(self.scripts._runs, {})
        self.assertEqual(self.scripts._starting, set())

        try:
            from mcp.server.mcpserver import MCPServer
        except ImportError:
            self.skipTest("mcp extra is not installed")
        server = MCPServer("native-script-schema")
        self.scripts.register(server)
        tool = next(tool for tool in await server.list_tools() if tool.name == "run_script")
        schema = tool.input_schema
        self.assertNotIn("source", schema["properties"])
        self.assertEqual(set(schema["properties"]), {"code", "path", "mode", "args"})
        self.assertEqual(schema["properties"]["mode"]["default"], "asyncio")
        self.assertEqual(schema["properties"]["mode"]["enum"], ["asyncio", "worker"])

    async def test_defer_cleanup_is_lifo_awaitable_and_subscribe_is_passthrough(self):
        calls = []
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot, calls):\n"
            "    def register(callback):\n"
            "        calls.append('register')\n"
            "        return lambda: calls.append('unsubscribe')\n"
            "    def first():\n"
            "        calls.append('first')\n"
            "    async def second():\n"
            "        calls.append('second')\n"
            "    unsubscribe = subscribe(register, lambda: None)\n"
            "    unsubscribe()\n"
            "    defer_cleanup(first)\n"
            "    defer_cleanup(second)\n"
            "    return None\n",
            args=[calls],
        )
        status = await self.wait_terminal(run_id)

        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(calls, ["register", "unsubscribe", "second", "first"])

    async def test_first_cleanup_error_is_reported_after_later_cleanups_still_run(self):
        calls = []
        run_id = await self.start(
            "async def main(bot, calls):\n"
            "    def oldest():\n"
            "        calls.append('oldest')\n"
            "        raise RuntimeError('second')\n"
            "    async def newest():\n"
            "        calls.append('newest')\n"
            "        raise ValueError('first')\n"
            "    defer_cleanup(oldest)\n"
            "    defer_cleanup(newest)\n"
            "    return 'ignored'\n",
            args=[calls],
        )
        status = await self.wait_terminal(run_id)

        self.assertEqual(status["state"], "failed", status)
        self.assertEqual(status["error"], {"error_type": "ValueError", "message": "first"})
        self.assertEqual(calls, ["newest", "oldest"])

    async def test_completed_registry_entries_are_evicted_at_the_run_cap(self):
        with patch("endpilot._mcp_scripts._MAX_RUNS", 2):
            first = await self.start("async def main(bot):\n    return 1\n")
            await self.wait_terminal(first)
            second = await self.start("async def main(bot):\n    return 2\n")
            await self.wait_terminal(second)
            third = await self.start("async def main(bot):\n    return 3\n")

            self.assertNotIn(first, self.scripts._runs)
            self.assertIn(second, self.scripts._runs)
            status = await self.wait_terminal(third)

        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(status["result"], 3)

    async def test_active_registry_at_the_run_cap_rejects_without_mutation(self):
        entered = asyncio.Event()
        with patch("endpilot._mcp_scripts._MAX_RUNS", 1):
            first = await self.start(
                "import asyncio\n"
                "async def main(bot, entered):\n"
                "    entered.set()\n"
                "    await asyncio.Future()\n",
                args=[entered],
            )
            async with asyncio.timeout(2):
                await entered.wait()
            before = dict(self.scripts._runs)

            with self.assertRaisesRegex(RuntimeError, "too many active"):
                await self.scripts.run_script(code="async def main(bot):\n    return None\n")

            self.assertEqual(self.scripts._runs, before)
            self.assertEqual(self.scripts._starting, set())
        await self.scripts.stop_script(first)

    async def test_requested_stop_reason_wins_over_later_connection_release(self):
        entered = asyncio.Event()
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot, entered):\n"
            "    entered.set()\n"
            "    await asyncio.Future()\n",
            args=[entered],
        )
        async with asyncio.timeout(2):
            await entered.wait()

        stopping = asyncio.create_task(self.scripts.stop_script(run_id))
        async with asyncio.timeout(2):
            while self.scripts._get(run_id).stop_reason is None:
                await asyncio.sleep(0)
        await self.scripts.close()
        status = await stopping

        observed = await self.scripts.observe_script(run_id)
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(observed["state"], "stopped")
        self.assertEqual(observed["stop_reason"], "requested")

    async def test_stop_after_settlement_does_not_rewrite_terminal_state(self):
        run_id = await self.start(
            "async def main(bot):\n"
            "    return 5\n"
        )
        first = await self.wait_terminal(run_id)
        self.assertEqual((first["state"], first["result"]), ("succeeded", 5))

        stopped = await self.scripts.stop_script(run_id)
        self.assertEqual(stopped["state"], "succeeded")
        observed = await self.scripts.observe_script(run_id)
        self.assertEqual((observed["state"], observed["result"]), ("succeeded", 5))

    async def test_unexpected_cancellation_without_a_stop_fails_run(self):
        entered = asyncio.Event()
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot, entered):\n"
            "    entered.set()\n"
            "    await asyncio.Future()\n",
            args=[entered],
        )
        async with asyncio.timeout(2):
            await entered.wait()
        self.scripts._get(run_id).task.cancel()
        status = await self.wait_terminal(run_id)

        self.assertEqual(status["state"], "failed", status)
        self.assertEqual(status["error"]["error_type"], "CancelledError")

    async def test_close_wins_startup_race_with_connection_release_reason(self):
        entered = asyncio.Event()

        def signal_only(self):
            entered.set()

        with patch.object(_Run, "_signal_started", signal_only):
            startup = asyncio.create_task(self.scripts.run_script(
                code="async def main(bot):\n    return None\n"
            ))
            async with asyncio.timeout(2):
                await entered.wait()
            run = next(iter(self.scripts._starting))
            await self.scripts.close()
            with self.assertRaisesRegex(RuntimeError, "stopped during startup"):
                await startup

        self.assertEqual(run.state, "stopped")
        self.assertEqual(run.stop_reason, "connection_released")
        self.assertEqual(self.scripts._runs, {})
        self.assertEqual(self.scripts._starting, set())

    async def test_close_stops_native_run_and_restores_output_streams(self):
        original_stdout = sys.stdout
        original_stderr = sys.stderr
        entered = asyncio.Event()
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot, entered):\n"
            "    entered.set()\n"
            "    await asyncio.Future()\n",
            args=[entered],
        )
        async with asyncio.timeout(2):
            await entered.wait()
        self.assertIsNot(sys.stdout, original_stdout)
        self.assertIsNot(sys.stderr, original_stderr)

        await self.scripts.close()

        observed = await self.scripts.observe_script(run_id)
        self.assertEqual(observed["state"], "stopped")
        self.assertEqual(observed["stop_reason"], "connection_released")
        self.assertIs(sys.stdout, original_stdout)
        self.assertIs(sys.stderr, original_stderr)

    async def test_cancelled_close_keeps_closing_until_runs_settle(self):
        cleanup_started = asyncio.Event()
        cleanup_release = asyncio.Event()
        run_id = await self.start(
            "import asyncio\n"
            "async def main(bot, cleanup_started, cleanup_release):\n"
            "    async def cleanup():\n"
            "        cleanup_started.set()\n"
            "        await cleanup_release.wait()\n"
            "    defer_cleanup(cleanup)\n"
            "    await asyncio.Future()\n",
            args=[cleanup_started, cleanup_release],
        )
        run = self.scripts._get(run_id)
        closing = asyncio.create_task(self.scripts.close())
        async with asyncio.timeout(2):
            await cleanup_started.wait()

        closing.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        self.assertTrue(self.scripts._closing)
        with self.assertRaisesRegex(RuntimeError, "closing"):
            await self.scripts.run_script(code="async def main(bot):\n    return None\n")

        cleanup_release.set()
        observed = await self.wait_terminal(run_id)
        self.assertEqual(observed["state"], "stopped")
        self.assertEqual(observed["stop_reason"], "connection_released")
        self.assertTrue(run.task.done())
        self.assertTrue(self.scripts._closing)
        self.assertTrue(self.scripts._native_output)

        await self.scripts.close()
        self.assertFalse(self.scripts._closing)
        self.assertFalse(self.scripts._native_output)

    async def test_stop_after_main_returns_is_accepted_before_settlement(self):
        returned = asyncio.Event()
        cleaned = asyncio.Event()
        run_id = await self.start(
            "async def main(bot, returned, cleaned):\n"
            "    def cleanup():\n"
            "        cleaned.set()\n"
            "    defer_cleanup(cleanup)\n"
            "    returned.set()\n"
            "    return 'result'\n",
            args=[returned, cleaned],
        )
        async with asyncio.timeout(2):
            await returned.wait()
        status = await self.scripts.stop_script(run_id)

        self.assertEqual(status["state"], "stopped")
        observed = await self.scripts.observe_script(run_id)
        self.assertEqual(observed["state"], "stopped")
        self.assertEqual(observed["stop_reason"], "requested")
        self.assertIsNone(observed["result"])
        self.assertTrue(cleaned.is_set())

    async def test_explicit_worker_mode_smoke(self):
        run_id = await self.scripts.run_script(
            code="async def main(bot):\n    return 'worker-ok'\n",
            mode="worker",
        )
        status = await self.wait_terminal(run_id["run_id"], timeout=20)
        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(status["result"], "worker-ok")


if __name__ == "__main__":
    unittest.main()
