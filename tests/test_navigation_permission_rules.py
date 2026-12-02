import asyncio
from dataclasses import FrozenInstanceError, asdict, replace
from importlib.util import find_spec
import json
import unittest

from endpilot import BlockRef, FootGoal, NavigationRules

import test_navigation_edit_execution as edit_cases


class NavigationPermissionRuleTests(unittest.TestCase):
    def test_defaults_offer_movement_and_edits_with_fixed_support_materials(self):
        rules = NavigationRules()
        self.assertTrue(rules.allow_swimming)
        self.assertTrue(rules.allow_sprinting)
        self.assertTrue(rules.allow_parkour)
        self.assertFalse(rules.allow_open_doors)
        self.assertIsNone(rules.max_digs)
        self.assertIsNone(rules.max_placements)
        self.assertIsNone(rules.dig_blocks)
        self.assertEqual(rules.support_blocks, ("minecraft:dirt", "minecraft:cobblestone"))
        self.assertEqual((rules.open_passages, rules.pressure_passages, rules.excluded_passages, rules.protected_digs),
                         ((), (), (), ()))
        self.assertEqual(replace(rules, search_radius=3).support_blocks, rules.support_blocks)

    def test_all_actions_and_explicit_overrides(self):
        all_actions = NavigationRules.all_actions()
        self.assertTrue(all_actions.allow_open_doors)
        self.assertEqual(all_actions, replace(NavigationRules(), allow_open_doors=True, support_block=None))
        self.assertIsNone(all_actions.support_blocks)
        rules = NavigationRules.all_actions(allow_swimming=False, allow_sprinting=True, allow_parkour=False,
                                            allow_open_doors=False, max_digs=0, max_placements=3,
                                            dig_blocks=(), support_block="cobblestone", protected_digs=((1, 2, 3),))
        self.assertEqual((rules.allow_swimming, rules.allow_sprinting, rules.allow_parkour, rules.allow_open_doors),
                         (False, True, False, False))
        self.assertEqual((rules.max_digs, rules.max_placements, rules.dig_blocks), (0, 3, ()))
        self.assertEqual(rules.support_block, "minecraft:cobblestone")
        self.assertEqual(rules.support_blocks, ("minecraft:cobblestone",))
        self.assertEqual(rules.protected_digs, ((1, 2, 3),))
        self.assertEqual(NavigationRules(dig_blocks=("dirt", "minecraft:dirt")).dig_blocks, ("minecraft:dirt",))

    def test_rejects_invalid_limits_names_switches_and_reference_coordinates(self):
        for kwargs, error, message in (
            ({"max_digs": True}, ValueError, "max_digs"),
            ({"max_placements": -1}, ValueError, "max_placements"),
            ({"max_digs": 1.0}, ValueError, "max_digs"),
            ({"allow_open_doors": 1}, TypeError, "allow_open_doors"),
            ({"dig_blocks": "dirt"}, TypeError, "sequence"),
            ({"support_block": "minecraft:Stone"}, ValueError, "block name"),
            ({"protected_digs": ((False, 2, 3),)}, ValueError, "three integer"),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(error, message):
                NavigationRules(**kwargs)
        with self.assertRaisesRegex(ValueError, "dimension"):
            BlockRef("unknown:world", (1, 2, 3))
        with self.assertRaisesRegex(TypeError, "dimension"):
            BlockRef(False, (1, 2, 3))
        with self.assertRaisesRegex(ValueError, "dimension"):
            BlockRef(-1, (1, 2, 3))

    def test_block_refs_normalize_and_preserve_dimension_scope(self):
        gate = BlockRef(dimension="minecraft:overworld", pos=[8, 70, 5])
        self.assertEqual(gate, BlockRef(0, (8, 70, 5)))
        self.assertEqual(BlockRef("nether", gate.pos), BlockRef(1, gate.pos))
        self.assertEqual(BlockRef("minecraft:the_end", gate.pos), BlockRef(2, gate.pos))
        self.assertEqual(BlockRef(7, gate.pos).dimension, 7)
        with self.assertRaises(FrozenInstanceError):
            gate.pos = (0, 0, 0)
        legacy = (1, 2, 3)
        rules = NavigationRules.all_actions(excluded_passages=(gate,), protected_digs=(legacy, gate))
        overworld = rules._resolve_dimensions(0)
        self.assertEqual(overworld.excluded_passages, (gate.pos,))
        self.assertEqual(overworld.protected_digs, (legacy, gate.pos))
        bound = rules._bind_dimensions(0)
        self.assertEqual(bound.protected_digs, (BlockRef(0, legacy), gate))
        self.assertEqual(replace(bound, search_radius=3)._resolve_dimensions(1).protected_digs, ())
        nether = rules._resolve_dimensions(1)
        self.assertEqual(nether.excluded_passages, ())
        self.assertEqual(nether.protected_digs, (legacy,))

    def test_projection_keeps_excluded_door_and_its_pressure_plate_visible(self):
        plate, door, alternate_gate = (1, 2, 3), (2, 2, 3), (3, 2, 3)
        cross_dimension_plate = BlockRef(1, plate)
        cross_dimension_door = BlockRef(1, door)
        rules = NavigationRules.all_actions(open_passages=(door, BlockRef(0, door), alternate_gate),
                                            pressure_passages=((plate, door),
                                                               (cross_dimension_plate, cross_dimension_door)),
                                            excluded_passages=(BlockRef(0, door),))
        here = rules._resolve_dimensions(0)
        self.assertTrue(here.allow_open_doors)
        self.assertEqual(here.open_passages, (door, alternate_gate))
        self.assertEqual(here.pressure_passages, ((plate, door),))
        self.assertEqual(here.excluded_passages, (door,))
        there = rules._resolve_dimensions(1)
        self.assertEqual(there.open_passages, (door, alternate_gate))
        self.assertEqual(there.pressure_passages, ((plate, door),))
        self.assertEqual(there.excluded_passages, ())

    def test_pressure_pairs_must_resolve_to_one_plate_and_one_dimension(self):
        plate, door = (1, 2, 3), (2, 2, 3)
        with self.assertRaisesRegex(ValueError, "same dimension"):
            NavigationRules(pressure_passages=((BlockRef(0, plate), BlockRef(1, door)),))
        rules = NavigationRules(pressure_passages=((plate, BlockRef(1, door)),))
        self.assertEqual(rules._resolve_dimensions(1).pressure_passages, ((plate, door),))
        with self.assertRaisesRegex(ValueError, "same dimension"):
            rules._resolve_dimensions(0)
        duplicate = NavigationRules(pressure_passages=((plate, door), (BlockRef(0, plate), BlockRef(0, door))))
        self.assertEqual(duplicate._resolve_dimensions(0).pressure_passages, ((plate, door),))
        competing = NavigationRules(pressure_passages=((plate, door), ((1, 2, 4), BlockRef(0, door))))
        with self.assertRaisesRegex(ValueError, "one pressure plate"):
            competing._resolve_dimensions(0)


class NavigationPermissionPlanTests(unittest.IsolatedAsyncioTestCase):
    legacy_block = edit_cases.OBSTACLE
    nether_block = (3, 100, 0)
    legacy_gate = (2, 100, 6)
    overworld_plate = (1, 100, 6)
    nether_gate = (3, 100, 6)

    def rules(self):
        return replace(edit_cases.DIG, allow_open_doors=True,
                       open_passages=(self.legacy_gate, BlockRef(1, self.nether_gate)),
                       excluded_passages=(BlockRef(0, self.legacy_gate), BlockRef(1, self.nether_gate)),
                       pressure_passages=((self.overworld_plate, self.legacy_gate),),
                       protected_digs=(self.legacy_block, BlockRef(1, self.nether_block)))

    async def corridor(self, dimension):
        case = edit_cases.NavigationEditExecutionTests()
        await case.asyncSetUp()
        self.addAsyncCleanup(case.packets.close)
        self.addAsyncCleanup(case.bot.close)
        case.blocks.dimension_id = dimension
        await case.corridor(obstacle=self.legacy_block)
        return case

    async def test_public_plans_and_callbacks_keep_reusable_dimensioned_permissions(self):
        overworld = await self.corridor(0)
        rules = self.rules()
        bound = rules._bind_dimensions(0)
        self.assertEqual(overworld.bot.plan_navigation(overworld.goal, rules=edit_cases.DIG).status, "found")
        denied = overworld.bot.plan_navigation(overworld.goal, rules=rules)
        self.assertEqual((denied.status, denied.rules), ("unreachable", bound))
        self.assertNotIn("_resolved_dimension", asdict(denied.rules))

        plans, events = [], []
        near = FootGoal((1, 100, 0))
        result = await overworld.bot.navigate(near, rules=rules, on_plan=plans.append, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", near.position))
        self.assertTrue(plans)
        self.assertTrue(any(event.plan is not None for event in events))
        adopted = [event.plan for event in events if event.kind == "plan" and event.adopted]
        for observed, callback in zip(adopted, plans, strict=True):
            self.assertIs(observed, callback)
        self.assertTrue(all(plan.rules == bound for plan in plans))
        self.assertTrue(all(event.plan.rules == bound for event in events if event.plan is not None))

        nether = await self.corridor(1)
        reused = nether.bot.plan_navigation(nether.goal, rules=plans[-1].rules)
        self.assertEqual((reused.status, reused.dimension_id, reused.rules), ("found", 1, bound))
        self.assertEqual([edit.position for edit in reused.edits], [self.legacy_block])
        await nether.deliver(nether.block(self.legacy_block), nether.block(self.nether_block, edit_cases.STONE))
        self.assertEqual(nether.bot.plan_navigation(nether.goal, rules=plans[-1].rules).status, "unreachable")
        self.assertEqual(nether.bot.plan_navigation(nether.goal, rules=edit_cases.DIG).status, "found")

    async def test_dimension_change_during_start_cannot_rebind_legacy_coordinates(self):
        case = await self.corridor(0)
        events = []

        def moved(event):
            events.append(event.kind)
            if event.kind == "started":
                case.blocks.dimension_id = 1

        outcome = await case.bot.navigate(FootGoal((1, 100, 0)), rules=self.rules(), on_event=moved)
        self.assertEqual((outcome.status, outcome.frames), ("unknown", 0))
        self.assertEqual(events, ["started", "finished"])
        self.assertFalse(case.wire.sent)

    @unittest.skipUnless(find_spec("mcp") is not None, "optional MCP SDK unavailable")
    async def test_real_mcp_worker_round_trips_public_rules_across_dimensions(self):
        from endpilot.mcp_server import create_server

        async def run_script(case, source):
            def attach(_server, player):
                player.bot = case.bot
                self.addAsyncCleanup(player.disconnect)

            server = create_server(attach)

            async def call(name, arguments):
                reply = await server.call_tool(name, arguments)
                self.assertFalse(reply.is_error, reply)
                return reply.structured_content if reply.structured_content is not None else json.loads(reply.content[0].text)

            run = (await call("run_script", {"code": source, "mode": "worker"}))["run_id"]
            async with asyncio.timeout(10):
                while True:
                    status = await call("observe_script", {"run_id": run, "wait_seconds": 1})
                    if status["state"] not in ("pending", "running"):
                        break
            self.assertEqual(status["state"], "succeeded", status)
            return status["result"]

        reconstruct = """
from endpilot import BlockRef, FootGoal, NavigationCosts, NavigationRules

def location(value):
    return BlockRef(**value) if isinstance(value, dict) else tuple(value)

def rules_from(data):
    for field in ('open_passages', 'excluded_passages', 'protected_digs'):
        data[field] = tuple(location(value) for value in data[field])
    data['pressure_passages'] = tuple((location(plate), location(door)) for plate, door in data['pressure_passages'])
    data['costs'] = NavigationCosts(**data['costs'])
    return NavigationRules(**data)
"""
        overworld = await self.corridor(0)
        original = asdict(self.rules())
        first = await run_script(overworld, reconstruct + f"""
async def main(bot):
    plan = bot.plan_navigation(FootGoal({edit_cases.DESTINATION!r}), rules=rules_from({original!r}))
    return [plan.status, plan.dimension_id, plan.rules]
""")
        self.assertEqual(first[:2], ["unreachable", 0])
        stored = first[2]
        self.assertNotIn("_resolved_dimension", stored)
        self.assertEqual(stored["protected_digs"], [{"dimension": 0, "pos": list(self.legacy_block)},
                                                   {"dimension": 1, "pos": list(self.nether_block)}])
        self.assertEqual(stored["pressure_passages"], [[{"dimension": 0, "pos": list(self.overworld_plate)},
                                                      {"dimension": 0, "pos": list(self.legacy_gate)}]])
        nether = await self.corridor(1)
        second = await run_script(nether, reconstruct + f"""
async def main(bot):
    plan = bot.plan_navigation(FootGoal({edit_cases.DESTINATION!r}), rules=rules_from({stored!r}))
    return [plan.status, plan.dimension_id, [edit.position for edit in plan.edits], plan.rules]
""")
        self.assertEqual(second, ["found", 1, [list(self.legacy_block)], stored])
