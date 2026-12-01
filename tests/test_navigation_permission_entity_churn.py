"""Keep placement evidence scoped to the navigation search that uses it."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from endpilot import FootGoal, ItemRegistrySnapshot, NavigationRules
import endpilot.navigation as navigation
from endpilot.movement import Movement
from endpilot.navigation import _StandingGraph
import test_navigation_edit_execution as fixtures
from test_placement import DIRT, _PlacementHarness
from test_scheduled_input import ManualClock


DIRT_ITEM = 104


class NavigationPermissionEntityChurnTests(_PlacementHarness):
    corridor = fixtures.NavigationEditExecutionTests.corridor
    observe_entities = fixtures.NavigationEditExecutionTests.observe_entities
    placement_actor_metadata = fixtures.NavigationEditExecutionTests.placement_actor_metadata
    placement_villager = fixtures.NavigationEditExecutionTests.placement_villager
    move_placement_villager = fixtures.NavigationEditExecutionTests.move_placement_villager
    placement_clicks = fixtures.NavigationEditExecutionTests.placement_clicks

    async def asyncSetUp(self):
        await super().asyncSetUp()
        movement = self.movement = Movement(self.packets, 7)
        movement._unsubscribe = self.packets.subscribe_raw(movement._on_packet)
        self.bot._movement = self.blocks.movement = self.containers.movement = movement
        self.bot._inventory = self.inventory
        self.bot._creative._game_mode_generation = object()
        self.bot._creative.close = lambda: None
        self.bot._session = SimpleNamespace(
            item_registry=ItemRegistrySnapshot({DIRT_ITEM: "minecraft:dirt"}), close=AsyncMock(),
        )
        self.addAsyncCleanup(self.bot.close)

    async def test_distant_actor_movement_between_search_slices_does_not_starve_navigation(self):
        rules = NavigationRules(vertical_radius=0, max_expansions=64)
        for support, gap in ((0, None), (1, None), (1, fixtures.GAP)):
            with self.subTest(support=support, gap=gap):
                if support:
                    await self.bot.close()
                    await self.asyncSetUp()
                goal = FootGoal((1 if gap else 4, 100, 0))
                await self.corridor(tool=False, gap=gap)
                if support:
                    await self.deliver(self.slot(support, slot=1, item_id=DIRT_ITEM, block_runtime_id=DIRT))
                await self.placement_villager(50.5)
                self.assertIsNotNone(self.bot.observed_entity_geometry(42).bounding_box)
                self.wire.sent.clear()

                loop = asyncio.get_running_loop()
                steps = _StandingGraph._plan_steps
                send = self.packets.send
                churn = []

                def receive_move():
                    position = 50.25 if len(churn) % 2 else 51.25
                    packet = self.move_placement_villager(position)
                    self.bot._entities._on_packet(self.packets.protocol.encode(packet))
                    churn.append(position)

                def sliced(graph, *args, should_pause=None, **kwargs):
                    def pause():
                        loop.call_soon(receive_move)
                        return True

                    return steps(graph, *args, should_pause=pause if should_pause is not None else None, **kwargs)

                async def acknowledge(packet, **kwargs):
                    await send(packet, **kwargs)
                    if isinstance(packet, self.b.InventoryTransactionPacket):
                        self.assertIsNotNone(gap)
                        await self.deliver(self.block(gap, DIRT), self.slot(0, slot=1))

                events = []
                with (patch.object(_StandingGraph, "_plan_steps", sliced), patch.object(self.packets, "send", acknowledge),
                      ManualClock().patch_movement()):
                    result = await self.bot.navigate(goal, rules=rules, on_event=events.append, timeout=1.5)
                self.assertGreater(len(churn), 1)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                plans = [event.plan for event in events if event.adopted]
                self.assertTrue(plans)
                self.assertEqual({edit.position for plan in plans for edit in plan.edits}, {gap} if gap else set())
                self.assertEqual(len(self.placement_clicks()), int(gap is not None))

    async def use_changed_placement_occupancy(self, *, entering):
        b = self.b
        gap = fixtures.GAP
        goal = FootGoal((1, 100, 0))
        rules = NavigationRules(vertical_radius=0, max_expansions=60)
        await self.corridor(gap=gap, tool=False)
        await self.deliver(self.slot(1, slot=1, item_id=DIRT_ITEM, block_runtime_id=DIRT))
        await self.placement_villager(2.5 if entering else 1.5)
        initial = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(bool(initial.edits), entering)
        self.wire.sent.clear()
        loop = asyncio.get_running_loop()
        tested = changed = False
        block_placement = navigation._placement_blocked
        steps = _StandingGraph._plan_steps
        send = self.packets.send

        def move_actor():
            nonlocal changed
            packet = self.move_placement_villager(1.5 if entering else 2.5)
            self.bot._entities._on_packet(self.packets.protocol.encode(packet))
            changed = True

        def probe_placement(position, boxes):
            nonlocal tested
            result = block_placement(position, boxes)
            if position == gap and not tested:
                tested = True
                loop.call_soon(move_actor)
            return result

        def sliced(graph, *args, should_pause=None, **kwargs):
            plan = yield from steps(graph, *args, should_pause=should_pause, **kwargs)
            if should_pause is not None and tested and not changed:
                # Give the arriving packet a checkpoint after the leaf occupancy query.
                yield plan.expanded
            return plan

        async def acknowledge(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, b.InventoryTransactionPacket):
                await self.deliver(self.block(gap, DIRT), self.slot(0, slot=1))

        with (patch.object(navigation, "_placement_blocked", probe_placement),
              patch.object(_StandingGraph, "_plan_steps", sliced),
              patch.object(self.packets, "send", acknowledge), ManualClock().patch_movement()):
            result = await self.bot.navigate(goal, rules=rules, timeout=2)
        self.assertTrue(tested and changed)
        return result

    async def test_actor_entering_a_considered_placement_cell_blocks_the_edit(self):
        result = await self.use_changed_placement_occupancy(entering=True)
        self.assertIn(result.status, ("unknown", "unreachable"))
        self.assertEqual(self.placement_clicks(), [])
        self.assertEqual(self.bot.observed_block_state(fixtures.GAP).name, "minecraft:air")

    async def test_actor_leaving_a_considered_placement_cell_allows_the_edit(self):
        result = await self.use_changed_placement_occupancy(entering=False)
        self.assertEqual((result.status, result.stand_position), ("reached", (1, 100, 0)))
        self.assertEqual(len(self.placement_clicks()), 1)
        self.assertEqual(self.bot.observed_block_state(fixtures.GAP).name, "minecraft:dirt")

    async def test_actor_entering_the_cell_before_placement_transport_prevents_the_click(self):
        b = self.b
        gap = fixtures.GAP
        goal = FootGoal((1, 100, 0))
        rules = NavigationRules(vertical_radius=0, max_expansions=60)
        await self.corridor(gap=gap, tool=False)
        await self.deliver(self.slot(1, slot=1, item_id=DIRT_ITEM, block_runtime_id=DIRT))
        await self.placement_villager(2.5)
        self.assertEqual([edit.position for edit in self.bot.plan_navigation(goal, rules=rules).edits], [gap])
        send = self.packets.send
        attempted = False

        async def enter_before_send(packet, **kwargs):
            nonlocal attempted
            if isinstance(packet, b.InventoryTransactionPacket) and not attempted:
                attempted = True
                await self.deliver(self.move_placement_villager(1.5))
            await send(packet, **kwargs)

        with patch.object(self.packets, "send", enter_before_send), ManualClock().patch_movement():
            result = await self.bot.navigate(goal, rules=rules, timeout=2)
        self.assertTrue(attempted)
        self.assertIn(result.status, ("unknown", "unreachable"))
        self.assertEqual(self.placement_clicks(), [])
        self.assertEqual(self.bot.observed_block_state(gap).name, "minecraft:air")
