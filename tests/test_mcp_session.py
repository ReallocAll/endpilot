"""Persistent cells, non-destructive event reads and release at the session boundary."""

import asyncio
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from endpilot import BlockMatch, BlockObservation, BlockSearchResult, Client, SignObservation
from endpilot.mcp_server import create_server


class Session(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = create_server(lambda _, player: setattr(self, "owner", player))
        self.owner.bot = Client("Fixture")
        self.owner._bot_loop = asyncio.get_running_loop()
        self.addAsyncCleanup(self.owner.disconnect)

    async def call(self, tool="python_repl", **kwargs):
        return (await self.server.call_tool(tool, kwargs)).structured_content

    async def test_blocks_advertises_and_accepts_integer_triples(self):
        tool = next(t for t in await self.server.list_tools() if t.name == "blocks")
        variants = tool.input_schema["properties"]["positions"]["anyOf"]
        cell = next(v for v in variants if v["type"] == "array")["items"]
        self.assertEqual(cell["items"]["type"], "integer")
        self.assertEqual((cell["minItems"], cell["maxItems"]), (3, 3))
        with (
            patch.object(Client, "observe_blocks", return_value=(None,)) as observe,
            patch.object(Client, "observed_block_name", return_value=None),
        ):
            result = await self.call("blocks", positions=[[-11, 88, 0]])
            observe.assert_awaited_once_with([(-11, 88, 0)], layer=0, timeout=0)
            self.assertEqual(list(result["blocks"][0]["position"]), [-11, 88, 0])
            for bad in ([1, 2], [1, 2, 3, 4], ["1", 2, 3], [True, 2, 3], [1.5, 2, 3]):
                with self.subTest(position=bad), self.assertRaises(ToolError):
                    await self.call("blocks", positions=[bad])

    async def test_blocks_show_sign_text_on_primary_positions_and_matches(self):
        pos = (2, 87, -8)
        name = "minecraft:birch_wall_sign"
        match = BlockMatch(pos, name, 42, 0)
        expected = {"front_text": "", "back_text": "背面", "waxed": False}
        with (
            patch.object(Client, "observe_blocks", return_value=(BlockObservation(pos, 42, 0, False),)),
            patch.object(Client, "observed_block_name", return_value=name),
            patch.object(Client, "find_blocks", return_value=BlockSearchResult(pos, 0, (match,), True)),
            patch.object(Client, "observed_sign", return_value=SignObservation(pos, 0, "", "背面", False)) as read,
        ):
            direct = await self.call("blocks", positions=[list(pos)])
            search = await self.call("blocks", name=name)
            self.assertEqual(direct["blocks"][0]["sign"], expected)
            self.assertEqual(search["matches"][0]["sign"], expected)
            read.return_value = None
            missing = await self.call("blocks", positions=[list(pos)])
            self.assertIsNone(missing["blocks"][0]["sign"])
            extra = await self.call("blocks", positions=[list(pos)], layer=1)
            self.assertNotIn("sign", extra["blocks"][0])

    async def test_cells_share_objects_but_not_results_or_output(self):
        cell = await self.call(code="values=[1]\nawait asyncio.sleep(0)\nvalues")
        self.assertEqual(cell["result"], [1])
        job = await self.call(code="print('before')\nawait asyncio.sleep(60)", wait_seconds=0)
        report = await self.call("python_status", run_id=job["run_id"], wait_seconds=1)
        self.assertEqual(report["output"][0]["text"], "before")
        result = await self.call(code="values.append(2)\nprint('after')\nvalues")
        self.assertEqual(result["result"], [1, 2])
        self.assertEqual(result["output"][0]["text"], "after")
        self.assertEqual(await self.call("python_status", run_id=cell["run_id"]), cell)
        self.assertEqual((await self.call("python_stop", run_id=job["run_id"]))["state"], "stopped")
        self.assertEqual(
            (await self.call("python_status", run_id=job["run_id"], cursor=report["cursor"]))["output"], []
        )
        await self.owner.disconnect()
        self.owner.bot = Client("Other")
        self.owner._bot_loop = asyncio.get_running_loop()
        self.assertFalse((await self.call(code="'values' in globals()"))["result"])
        with self.assertRaises(ToolError):
            await self.call("python_status", run_id=cell["run_id"])

    async def test_children_and_deferred_cleanup_settle_before_publication(self):
        started = await self.call(
            code="""trace=[]
async def child():
    try:
        await asyncio.sleep(30)
    finally:
        trace.append('child')
defer_cleanup(lambda:trace.append('deferred'))
task=asyncio.create_task(child())
await asyncio.sleep(0)
print('ready')
await asyncio.sleep(60)""",
            wait_seconds=0,
        )
        await self.call("python_status", run_id=started["run_id"], wait_seconds=1)
        await self.call("python_stop", run_id=started["run_id"])
        self.assertEqual((await self.call(code="trace"))["result"], ["child", "deferred"])
        bad = await self.call(code="a=7\n1/0")
        self.assertEqual(bad["error"]["error_type"], "ZeroDivisionError")
        self.assertIn("line 2", bad["error"]["attributes"]["traceback"])
        self.assertEqual((await self.call(code="a"))["result"], 7)
        self.assertGreater((await self.call(code="print('x'*100000)"))["lost"], 0)

    async def test_file_and_real_sdk_objects(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as d:
            path = Path(d) / "cell.py"
            path.write_text(
                "from endpilot import BoxGoal\ngoal=BoxGoal((0,0,0),(1,1,1))\nawait asyncio.sleep(0)"
            )
            self.assertEqual((await self.call(path=str(path)))["state"], "succeeded")
        self.assertTrue((await self.call(code="isinstance(goal,BoxGoal)"))["result"])
        self.assertTrue((await self.call("inspect_sdk", name="navigate"))["asynchronous"])

    async def test_event_replay_filter_and_cursor_overflow(self):
        events = self.owner.history
        for i in range(260):
            events.add("text", message=str(i))
        first = await self.call("events", cursor=0, limit=2)
        self.assertEqual((first["lost"], first["cursor"], first["more"]), (4, 6, True))
        self.assertEqual(first, await self.call("events", cursor=0, limit=2))
        read = asyncio.create_task(self.call("events", types=["chat"], cursor=260, wait_seconds=1))
        await asyncio.sleep(0)
        events.add("text", message="ignored")
        events.add("chat", message="hello", kind="CHAT")
        self.assertEqual([e["message"] for e in (await read)["events"]], ["hello"])

    async def test_online_selector_joins_with_verified_xuid(self):
        owner = self.owner
        await owner.disconnect()
        with (
            patch.object(
                owner._accounts, "account_list", return_value=[{"gamertag": "Player", "xuid": "12"}]
            ),
            patch.object(owner, "connect", return_value={"name": "Player"}) as join,
        ):
            await self.call("connect", address="localhost:19132", account="player")
            self.assertEqual(join.await_args.args[2], "12")
            with self.assertRaises(ToolError):
                await self.call("connect", address="localhost:19132", account="unknown")
            self.assertEqual(join.await_count, 1)

    async def test_rejected_second_join_does_not_change_saved_skin(self):
        accounts = self.owner._accounts
        with (
            patch.object(accounts, "account_list", return_value=[{"gamertag": "Player", "xuid": "12"}]),
            patch.object(accounts, "account_skin_set") as save,
        ):
            with self.assertRaisesRegex(ToolError, "already connected"):
                await self.call("connect", address="localhost:19132", account="Player", skin="new.png")
            save.assert_not_awaited()
            await self.owner.disconnect()
            with patch.object(self.owner, "_replace_connection", return_value={"name": "Player"}):
                await self.call("connect", address="localhost:19132", account="Player", skin="new.png")
            save.assert_awaited_once_with("new.png", xuid="12")
