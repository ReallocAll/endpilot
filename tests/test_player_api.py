"""Public player shortcuts and MCP share the same client and movement evidence."""
import asyncio
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import AnyGoal, Bot, BoxGoal, Client, EntityVisibilityGoal, FootGoal, NavigationEdit, NavigationEditReceipt
from endpilot.mcp_server import create_server
from endpilot.navigation import NavigationResult


class PlayerApi(IsolatedAsyncioTestCase):
    def test_mcp_script_box_goal_round_trips(self):
        from endpilot._mcp_script_protocol import _encode
        from endpilot._mcp_script_worker import _argument
        from endpilot._mcp_scripts import _bind

        bot = Client()
        box = BoxGoal((-3, 65, 1), (4, 67, 2))
        sight = EntityVisibilityGoal(-80, aim_offset=(0, .4, 0), max_distance=3, expected_actor_type="minecraft:sheep")
        for goal in (box, AnyGoal((FootGoal((0, 65, 0)), box)), sight):
            with self.subTest(goal=goal):
                wire = json.loads(_encode({"args": [goal]}, default=_argument))
                self.assertEqual(_bind(bot.navigate, wire["args"], {}).arguments["goal"], goal)

        for lower in ([5, 65, 1], [0, 65], [True, 65, 1]):
            with self.subTest(lower=lower):
                wire = json.loads(_encode({"args": [box]}, default=_argument))
                wire["args"][0]["fields"]["lower"] = lower
                with self.assertRaises((TypeError, ValueError)):
                    _bind(bot.navigate, wire["args"], {})

    async def test_single_owner_and_edit_permissions(self):
        receipt = NavigationResult("unknown", 2, input_release_unconfirmed=True)
        with patch.object(Client, "close", new_callable=AsyncMock) as close, \
             patch.object(Client, "navigate", return_value=receipt) as navigate:
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                async with Bot() as bot:
                    self.assertIs(bot.world.find_blocks.__self__, bot.client)
                    self.assertIs(bot.inventory.select_hotbar.__self__, bot.client)
                    self.assertIs(await bot.goto(1, 2, 3), receipt)
                    self.assertEqual(navigate.await_args.args, (FootGoal((1, 2, 3)),))
                    rules = navigate.await_args.kwargs["rules"]
                    self.assertEqual((rules.max_digs, rules.max_placements), (0, 0))
                    self.assertTrue(rules.prefer_feasible_ordinary and rules.allow_swimming)
                    await bot.goto(1, 2, 3, allow_dig=True, edit_heuristic_weight=3, detour_heuristic_weight=1)
                    self.assertEqual(navigate.await_args.kwargs["rules"].detour_heuristic_weight, 1)
                    self.assertEqual(navigate.await_args.kwargs["rules"].edit_heuristic_weight, 3)
                    self.assertIsNone(navigate.await_args.kwargs["rules"].max_digs)
                    self.assertEqual(navigate.await_args.kwargs["rules"].max_placements, 0)
                    raise RuntimeError("interrupted")
            close.assert_awaited_once()

    async def test_mcp_reports_terminal_evidence_and_rejects_misspelled_permissions(self):
        from mcp.server.mcpserver.exceptions import ToolError
        players = []
        server = create_server(lambda server, player: players.append(player))
        tools = {t.name: t for t in await server.list_tools()}
        self.assertTrue(all(t.output_schema for t in tools.values()))
        self.assertTrue({"get_script_status", "get_block", "watch_block_update",
                         "wait_for_block_update", "get_inventory", "get_entities"} <= tools.keys())
        player = players[0]
        bot = Client()
        result = NavigationResult("stopped", 1, input_release_unconfirmed=True)
        report = SimpleNamespace(position=(1., 2., 3.), sequence=7, source="Respawn")
        motion = SimpleNamespace(feet_position=(6., .38, 3.), position_observation=report)
        with patch.object(player, "connected_bot", return_value=bot), \
             patch.object(Client, "movement_state", motion), \
             patch.object(bot, "navigate", return_value=result) as navigate:
            actors = tuple(SimpleNamespace(entity_id=-n, runtime_id=n, actor_type=kind, name=None,
                                           position=(1., 2., 3.))
                           for n, kind in enumerate(("minecraft:bat", "minecraft:sheep", "minecraft:sheep"), 2))
            with patch.object(Client, "observed_entities", actors):
                page = (await server.call_tool("get_entities", {
                    "actor_type": "minecraft:sheep", "limit": 1,
                })).structured_content
                self.assertEqual(page["total"], 2)
                self.assertEqual([a["runtime_id"] for a in page["entities"]], [3])
            point = {"x": 1, "y": 2, "z": 3}
            with self.assertRaises(ToolError):
                await server.call_tool("navigate_to", dict(point, allow_digs=True))
            navigate.assert_not_called()
            with self.assertRaises(ToolError):
                await server.call_tool("navigate_to", dict(point, edit_heuristic_weight=.5))
            with self.assertRaises(ToolError):
                await server.call_tool("navigate_to", dict(point, detour_heuristic_weight=.5))
            await server.call_tool("navigate_to", dict(point, edit_heuristic_weight=4, detour_heuristic_weight=2))
            status = (await server.call_tool("get_walk_status", {"wait_seconds": 1})).structured_content
            rules = navigate.await_args.kwargs["rules"]
            self.assertEqual(rules.detour_heuristic_weight, 2)
            self.assertEqual((rules.edit_heuristic_weight, rules.max_digs, rules.max_placements), (4, 0, 0))
            self.assertEqual(tuple(status["feet_position"]), motion.feet_position)
            self.assertEqual(tuple(status["server_position"]), report.position)
            self.assertEqual(status["position_sequence"], 7)
            self.assertEqual(status["status"], "stopped")
            self.assertTrue(status["input_release_unconfirmed"])
            self.assertEqual(status["motion_outcome"], "hold")
            self.assertFalse(status["mining_release_unconfirmed"])

            navigate.return_value = NavigationResult("reached", 2, mining_release_unconfirmed=True)
            await server.call_tool("navigate_to", dict(point, allow_dig=True))
            status = (await server.call_tool("get_walk_status", {"wait_seconds": 1})).structured_content
            self.assertEqual(status["motion_outcome"], "hold")
            self.assertTrue(status["mining_release_unconfirmed"])

            edit = NavigationEdit("dig", (0, 2, 3), (1, 2, 3), "minecraft:dirt")
            error = asyncio.CancelledError()
            error.navigation_edit_receipts = (NavigationEditReceipt(edit, 0, "unconfirmed"),)
            navigate.side_effect = [error, asyncio.CancelledError()]
            for expected in ("unconfirmed", None):
                await server.call_tool("navigate_to", dict(point, allow_dig=True))
                await asyncio.sleep(0)
                outcome = (await server.call_tool("get_walk_status", {})).structured_content
                self.assertEqual(outcome["state"], "cancelled")
                receipts = outcome.get("edit_receipts")
                if expected is None:
                    self.assertIsNone(receipts)
                else:
                    self.assertEqual(receipts[0]["effect"], expected)
                    self.assertEqual(tuple(receipts[0]["edit"]["position"]), edit.position)
