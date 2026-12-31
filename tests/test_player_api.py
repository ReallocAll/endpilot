"""Public player shortcuts and MCP share the same client and movement evidence."""
import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from endpilot import Bot, Client, FootGoal, NavigationEdit, NavigationEditReceipt
from endpilot.mcp_server import create_server
from endpilot.navigation import NavigationResult


class PlayerApi(IsolatedAsyncioTestCase):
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
        self.assertEqual(len(tools), 15)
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
            with patch.object(Client, "observed_entities", actors), patch.object(Client, "vehicle_links", ()):
                page = (await server.call_tool("entities", {
                    "type": "minecraft:sheep", "limit": 1,
                })).structured_content
                self.assertEqual(page["total"], 2)
                self.assertEqual([a["runtime_id"] for a in page["entities"]], [3])
            point = {"x": 1, "y": 2, "z": 3}
            with self.assertRaises(ToolError):
                await server.call_tool("navigate", dict(point, allow_digs=True))
            navigate.assert_not_called()
            with self.assertRaises(ToolError):
                await server.call_tool("navigate", dict(point, edit_heuristic_weight=.5))
            with self.assertRaises(ToolError):
                await server.call_tool("navigate", dict(point, detour_heuristic_weight=.5))
            await server.call_tool("navigate", dict(point, edit_heuristic_weight=4, detour_heuristic_weight=2))
            status = (await server.call_tool("status", {"wait_seconds": 1})).structured_content["movement"]
            motion.feet_position = (9., 9., 9.)
            self.assertEqual((await server.call_tool("status", {})).structured_content["movement"], status)
            motion.feet_position = (6., .38, 3.)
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
            await server.call_tool("navigate", dict(point, allow_dig=True))
            status = (await server.call_tool("status", {"wait_seconds": 1})).structured_content["movement"]
            self.assertEqual(status["motion_outcome"], "hold")
            self.assertTrue(status["mining_release_unconfirmed"])

            edit = NavigationEdit("dig", (0, 2, 3), (1, 2, 3), "minecraft:dirt")
            error = asyncio.CancelledError()
            error.navigation_edit_receipts = (NavigationEditReceipt(edit, 0, "unconfirmed"),)
            navigate.side_effect = [error, asyncio.CancelledError()]
            for expected in ("unconfirmed", None):
                await server.call_tool("navigate", dict(point, allow_dig=True))
                await asyncio.sleep(0)
                outcome = (await server.call_tool("status", {})).structured_content["movement"]
                self.assertEqual(outcome["state"], "cancelled")
                receipts = outcome.get("edit_receipts")
                if expected is None:
                    self.assertIsNone(receipts)
                else:
                    self.assertEqual(receipts[0]["effect"], expected)
                    self.assertEqual(tuple(receipts[0]["edit"]["position"]), edit.position)
