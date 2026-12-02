import asyncio
from dataclasses import replace
from importlib.util import find_spec
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from endpilot import (
    BlockInteractionGoal, BlockRef, Bot, FootGoal, NavigationPlan, NavigationResult, NavigationRules,
)
from endpilot.mcp_server import create_server


class _NavigationProbe(Bot):
    @property
    def position(self):
        return (0.5, 101.62, -1.5)


@unittest.skipUnless(find_spec("mcp") is not None, "optional MCP SDK unavailable")
class MCPNavigationPermissionsTests(unittest.IsolatedAsyncioTestCase):
    target = {"x": 5, "y": 100, "z": -2}
    start = (0, 100, -2)

    async def asyncSetUp(self):
        self.bot = _NavigationProbe("Permissions")
        self.planned = Mock(side_effect=self.plan)
        self.navigated = AsyncMock(return_value=NavigationResult("unreachable", 0))

        def plan(goal, *, rules):
            return self.planned(goal, rules=rules)

        async def navigate(goal, *, rules, ticks=160, timeout=15):
            return await self.navigated(goal, rules=rules, ticks=ticks, timeout=timeout)

        self.bot.plan_navigation = plan
        self.bot.navigate = navigate

        def attach(_server, player):
            self.player = player
            player.bot = self.bot
            self.addAsyncCleanup(player.disconnect)

        self.server = create_server(attach)

    def plan(self, goal, *, rules):
        return NavigationPlan(goal, rules, 0, self.start, "unreachable")

    async def call(self, name, arguments):
        result = await self.server.call_tool(name, arguments)
        self.assertFalse(result.is_error, result)
        return result.structured_content if result.structured_content is not None else json.loads(result.content[0].text)

    async def test_registered_plan_and_start_apply_the_same_action_defaults_and_overrides(self):
        goal = BlockInteractionGoal((5, 100, -2), 4.5)
        bounds = {"search_radius": 7, "vertical_radius": 2, "max_expansions": 350}
        base = NavigationRules(**bounds)
        all_actions = NavigationRules.all_actions(**bounds)
        mixed = {
            "all_actions": True, "allow_swimming": False, "allow_sprinting": False, "allow_parkour": False,
            "allow_open_doors": False, "max_digs": None, "max_placements": 0,
            "dig_blocks": ["dirt"], "support_block": None,
            "open_passages": [[2, 100, -2], {"dimension": "minecraft:the_nether", "pos": [3, 100, -2]}],
            "excluded_passages": [{"dimension": "overworld", "pos": [2, 100, -2]}],
            "pressure_passages": [[[1, 100, -2], {"dimension": 0, "pos": [2, 100, -2]}]],
            "protected_digs": [[4, 100, -2], {"dimension": 1, "pos": [4, 100, -2]}],
        }
        mixed_rules = replace(
            all_actions, allow_swimming=False, allow_sprinting=False, allow_parkour=False,
            allow_open_doors=False, max_digs=None, max_placements=0, dig_blocks=("minecraft:dirt",), support_block=None,
            open_passages=((2, 100, -2), BlockRef(1, (3, 100, -2))),
            excluded_passages=(BlockRef(0, (2, 100, -2)),),
            pressure_passages=(((1, 100, -2), BlockRef(0, (2, 100, -2))),),
            protected_digs=((4, 100, -2), BlockRef(1, (4, 100, -2))),
        )
        for fields, expected in (
            ({}, base),
            ({"rules": None}, base),
            ({"rules": {"allow_swimming": False}}, replace(base, allow_swimming=False)),
            ({"rules": {"support_block": None}}, replace(base, support_block=None)),
            ({"rules": {"max_digs": None, "max_placements": None, "dig_blocks": []}},
             replace(base, max_digs=None, max_placements=None, dig_blocks=())),
            ({"rules": {"dig_blocks": None}}, replace(base, dig_blocks=None)),
            ({"rules": {"max_digs": 0, "max_placements": 0}},
             replace(base, max_digs=0, max_placements=0)),
            ({"rules": {"all_actions": True}}, all_actions),
            ({"rules": {"all_actions": True, "max_digs": 0, "max_placements": 2,
                        "support_block": "cobblestone", "open_passages": [], "pressure_passages": []}},
             replace(all_actions, max_digs=0, max_placements=2, support_block="minecraft:cobblestone")),
            ({"rules": mixed}, mixed_rules),
        ):
            with self.subTest(fields=fields):
                arguments = {**self.target, "max_distance": 4.5, **bounds, **fields}
                planned = await self.call("plan_block_interaction", arguments)
                self.assertEqual(planned["status"], "unreachable")
                self.planned.assert_called_with(goal, rules=expected)
                started = await self.call("start_block_interaction", {**arguments, "ticks": 33, "timeout": 4.5})
                self.assertEqual(started["requested_frames"], 33)
                self.assertEqual((await self.call("observe_walk", {}))["status"], "unreachable")
                self.navigated.assert_awaited_with(goal, rules=expected, ticks=33, timeout=4.5)

        self.assertEqual(base.support_blocks, ("minecraft:dirt", "minecraft:cobblestone"))
        self.assertIsNone(all_actions.support_blocks)
        retained = self.planned.call_args.kwargs["rules"]._resolve_dimensions(0)
        self.assertEqual(retained.open_passages, ((2, 100, -2),))
        self.assertEqual(retained.excluded_passages, ((2, 100, -2),))
        self.assertEqual(retained.pressure_passages, (((1, 100, -2), (2, 100, -2)),))
        self.assertEqual(retained.protected_digs, ((4, 100, -2),))

    async def test_registered_tools_reject_bad_permissions_before_starting_navigation(self):
        from mcp.server.mcpserver.exceptions import ToolError

        for rules in (
            {"max_digs": True},
            {"allow_open_doors": "true"},
            {"max_placements": -1},
            {"open_passages": [[1, 2]]},
            {"protected_digs": [[True, 2, 3]]},
            {"excluded_passages": [{"dimension": True, "pos": [1, 2, 3]}]},
            {"open_passages": [{"dimension": 0, "pos": [1, 2, 3], "z": 4}]},
            {"protected_digs": [{"dimension": "example:unknown", "pos": [1, 2, 3]}]},
            {"pressure_passages": [[{"dimension": 0, "pos": [1, 2, 3]}, {"dimension": 1, "pos": [2, 2, 3]}]]},
            {"max_placeements": 3},
        ):
            for name in ("plan_block_interaction", "start_block_interaction"):
                with self.subTest(name=name, rules=rules), self.assertRaises(ToolError):
                    await self.server.call_tool(name, {**self.target, "rules": rules})
        self.planned.assert_not_called()
        self.navigated.assert_not_awaited()

    async def test_registered_tools_reject_unknown_top_level_fields_before_connection(self):
        from mcp.server.mcpserver.exceptions import ToolError

        with patch.object(self.player, "connected_bot", side_effect=AssertionError) as connected:
            for name in ("plan_block_interaction", "start_block_interaction"):
                for extra in ({"max_digs": 0, "max_placements": 0}, {"unknown_field": None}):
                    with self.subTest(name=name, extra=extra), self.assertRaises(ToolError) as raised:
                        await self.server.call_tool(name, {**self.target, **extra})
                    self.assertIn("Extra inputs are not permitted", str(raised.exception))
                    for field in extra:
                        self.assertIn(field, str(raised.exception))
            connected.assert_not_called()
        self.planned.assert_not_called()
        self.navigated.assert_not_awaited()

    async def test_registered_run_script_round_trips_dimensioned_navigation_permissions(self):
        script = """
from endpilot import BlockRef, FootGoal, NavigationRules

async def main(bot):
    door = BlockRef("minecraft:overworld", (2, 100, -2))
    rules = NavigationRules.all_actions(
        max_digs=None, max_placements=0, dig_blocks=(),
        open_passages=(door, (7, 100, -2)), excluded_passages=(door,),
        pressure_passages=(((1, 100, -2), door),),
        protected_digs=(BlockRef(1, (4, 100, -2)),),
    )
    goal = FootGoal((5, 100, -2))
    plan = bot.plan_navigation(goal, rules=rules)
    result = await bot.navigate(goal, rules=rules)
    return [plan.rules.max_digs, plan.rules.dig_blocks, plan.rules.support_block,
            plan.rules.excluded_passages[0].dimension,
            plan.rules.excluded_passages[0].pos, result.status]
"""
        run = (await self.call("run_script", {"code": script, "mode": "worker"}))["run_id"]
        async with asyncio.timeout(10):
            while True:
                status = await self.call("observe_script", {"run_id": run, "wait_seconds": 1})
                if status["state"] != "running":
                    break
        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(status["result"], [None, [], None, 0, [2, 100, -2], "unreachable"])
        door = BlockRef(0, (2, 100, -2))
        rules = NavigationRules.all_actions(
            max_digs=None, max_placements=0, dig_blocks=(),
            open_passages=(door, (7, 100, -2)), excluded_passages=(door,),
            pressure_passages=(((1, 100, -2), door),), protected_digs=(BlockRef(1, (4, 100, -2)),),
        )
        goal = FootGoal((5, 100, -2))
        self.planned.assert_called_once_with(goal, rules=rules)
        self.navigated.assert_awaited_once_with(goal, rules=rules, ticks=160, timeout=15)


@unittest.skipUnless(find_spec("mcp") is not None, "optional MCP SDK unavailable")
class MCPNavigationPermissionsStdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_stdio_rejects_misplaced_zero_edit_limits(self):
        import endpilot
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        source = Path(endpilot.__file__).resolve().parents[1]
        params = StdioServerParameters(command=sys.executable, args=["-B", "-m", "endpilot.mcp_server"],
                                       env={"PYTHONPATH": str(source)})
        arguments = {"x": 9, "y": 221, "z": 8, "max_digs": 0, "max_placements": 0}
        async with stdio_client(params) as (incoming, outgoing), ClientSession(
            incoming, outgoing, read_timeout_seconds=15,
        ) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            for name in ("plan_block_interaction", "start_block_interaction"):
                with self.subTest(name=name):
                    schema = tools[name].input_schema
                    self.assertIs(schema["additionalProperties"], False)
                    self.assertEqual(set(schema["required"]), {"x", "y", "z"})
                    self.assertIn("rules", schema["properties"])
                    rejected = await session.call_tool(name, arguments)
                    self.assertTrue(rejected.is_error, rejected)
                    message = rejected.content[0].text
                    for field in ("max_digs", "max_placements"):
                        self.assertIn(field, message)
                    self.assertIn("Extra inputs are not permitted", message)
            status = await session.call_tool("session_status", {})
            self.assertEqual(status.structured_content["state"], "idle")
            stopped = await session.call_tool("shutdown", {})
            self.assertEqual(stopped.structured_content, {"shutdown": True})
