"""Inventory-backed navigation over placed supports that have multiple states."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from endpilot import ItemRegistrySnapshot, NavigationRules
from endpilot.blocks import FACE_OFFSETS, vanilla_block_state_from_properties
from endpilot.movement import Movement
from test_placement import DIRT, _PlacementHarness
from test_scheduled_input import ManualClock
import test_navigation_permission_edits as fixtures


DIRT_NAME = "minecraft:dirt"
LOG_NAME = "minecraft:oak_log"
DIRT_ITEM, LOG_ITEM = 104, 107
LOG_STATES = {axis: vanilla_block_state_from_properties(LOG_NAME, {"pillar_axis": axis}, hashed=True)
              for axis in "xyz"}
RULES = NavigationRules.all_actions(search_radius=5, vertical_radius=0, max_digs=0,
                                   allow_swimming=False, allow_sprinting=False, allow_parkour=False)


class NavigationPermissionSupportStateTests(_PlacementHarness):
    corridor = fixtures.NavigationPermissionEditTests.corridor
    bridge = fixtures.NavigationPermissionEditTests.bridge
    placement_clicks = fixtures.NavigationPermissionEditTests.placement_clicks

    async def asyncSetUp(self):
        await super().asyncSetUp()
        movement = self.movement = Movement(self.packets, 7)
        movement._unsubscribe = self.packets.subscribe_raw(movement._on_packet)
        self.bot._movement = self.blocks.movement = self.containers.movement = movement
        self.bot._inventory = self.inventory
        self.bot._creative._game_mode_generation = object()
        self.bot._creative.close = lambda: None
        self.bot._session = SimpleNamespace(item_registry=ItemRegistrySnapshot({DIRT_ITEM: DIRT_NAME, LOG_ITEM: LOG_NAME}),
                                            close=AsyncMock())
        self.addAsyncCleanup(self.bot.close)

    async def give(self, dirt, logs):
        await self.deliver(self.slot(dirt, slot=1, item_id=DIRT_ITEM, block_runtime_id=DIRT),
                           self.slot(logs, slot=2, item_id=LOG_ITEM, net_id=33,
                                     block_runtime_id=LOG_STATES["y"].runtime_id))

    async def test_bridge_uses_carried_log_and_confirms_the_state_chosen_by_the_placement_face(self):
        for rules, carried, expected in ((RULES, (1, 1), (DIRT_NAME, LOG_NAME)),
                                          (replace(RULES, support_block=LOG_NAME), (0, 2), (LOG_NAME, LOG_NAME))):
            with self.subTest(rules=rules):
                await self.bridge()
                await self.deliver(self.block((2, 98, 0)))
                await self.give(*carried)
                plan = self.bot.plan_navigation(fixtures.GOAL, rules=rules)
                self.assertEqual((plan.status, [(edit.position, edit.block_name) for edit in plan.edits]),
                                 ("found", list(zip(fixtures.GAPS, expected, strict=True))))
                confirmed = []
                send = self.packets.send

                async def acknowledge(packet, **kwargs):
                    await send(packet, **kwargs)
                    if not isinstance(packet, self.b.InventoryTransactionPacket):
                        return
                    click = packet.variant_transaction
                    offset = FACE_OFFSETS[click.face]
                    target = tuple(coord + delta for coord, delta in zip(
                        (click.pos.x, click.pos.y, click.pos.z), offset, strict=True))
                    self.assertEqual(target, fixtures.GAPS[len(confirmed)])
                    remaining = self.inventory._observed_stack(click.slot).count - 1
                    if expected[len(confirmed)] == DIRT_NAME:
                        self.assertEqual((click.slot, click.item.id), (1, DIRT_ITEM))
                        runtime_id = DIRT
                    else:
                        self.assertEqual((click.slot, click.item.id), (2, LOG_ITEM))
                        axis = next(axis for axis, component in zip("xyz", offset, strict=True) if component)
                        runtime_id = LOG_STATES[axis].runtime_id
                    confirmed.append(runtime_id)
                    await self.deliver(self.block(target, runtime_id), self.slot(
                        remaining, slot=click.slot, item_id=click.item.id,
                        net_id=21 if click.slot == 1 else 33, block_runtime_id=click.item.block_runtime_id))

                with patch.object(self.packets, "send", acknowledge), ManualClock().patch_movement():
                    result = await self.bot.navigate(fixtures.GOAL, rules=rules, ticks=150)
                self.assertEqual((result.status, result.stand_position), ("reached", fixtures.GOAL.position))
                self.assertEqual(len(self.placement_clicks()), 2)
                self.assertEqual([self.inventory._observed_stack(slot).count for slot in (1, 2)], [0, 0])
                self.assertEqual([self.bot.observed_block_state(gap).runtime_id for gap in fixtures.GAPS], confirmed)
                self.assertIn(self.bot.observed_block_state(fixtures.GAPS[-1]).properties["pillar_axis"], ("x", "z"))

    async def test_missing_or_disallowed_support_does_not_place_the_first_block(self):
        default = replace(NavigationRules(), search_radius=5, vertical_radius=0, max_digs=0,
                          allow_swimming=False, allow_sprinting=False, allow_parkour=False)
        for rules, carried in ((RULES, (1, 0)), (replace(RULES, support_block=DIRT_NAME), (1, 1)),
                               (default, (1, 1))):
            with self.subTest(rules=rules, carried=carried):
                await self.bridge()
                await self.give(*carried)
                plan = self.bot.plan_navigation(fixtures.GOAL, rules=rules)
                self.assertEqual((plan.status, plan.edits), ("unreachable", ()))
                result = await self.bot.navigate(fixtures.GOAL, rules=rules)
                self.assertEqual((result.status, result.frames, self.placement_clicks()), ("unreachable", 0, []))
                self.assertEqual([self.inventory._observed_stack(slot).count for slot in (1, 2)], list(carried))
                self.assertTrue(all(self.bot.observed_block_state(gap).name == "minecraft:air" for gap in fixtures.GAPS))

    async def test_automatic_support_does_not_select_a_power_source(self):
        await self.bridge()
        name = "minecraft:redstone_block"
        redstone_item = 108
        redstone = vanilla_block_state_from_properties(name, {}, hashed=True).runtime_id
        tnt = vanilla_block_state_from_properties("minecraft:tnt", {"explode_bit": False}, hashed=True).runtime_id
        self.bot._session.item_registry = ItemRegistrySnapshot({redstone_item: name})
        await self.deliver(self.slot(2, slot=1, item_id=redstone_item, block_runtime_id=redstone))

        explicit = self.bot.plan_navigation(fixtures.GOAL, rules=replace(RULES, support_block=name))
        self.assertEqual((explicit.status, [edit.block_name for edit in explicit.edits]), ("found", [name, name]))

        foundation = (1, 98, 0)
        await self.deliver(self.block(foundation, tnt))
        automatic = self.bot.plan_navigation(fixtures.GOAL, rules=RULES)
        self.assertEqual((automatic.status, automatic.edits), ("unreachable", ()))
        result = await self.bot.navigate(fixtures.GOAL, rules=RULES)
        self.assertEqual((result.status, result.frames, self.wire.sent), ("unreachable", 0, []))
        self.assertEqual(self.inventory._observed_stack(1).count, 2)
        self.assertEqual(self.bot.observed_block_state(foundation).runtime_id, tnt)
        self.assertTrue(all(self.bot.observed_block_state(gap).name == "minecraft:air" for gap in fixtures.GAPS))

    async def test_one_unknown_or_partial_collision_state_disqualifies_the_material(self):
        await self.bridge()
        await self.give(1, 1)
        lookup = self.blocks._vanilla_state
        variant_id = LOG_STATES["z"].runtime_id
        for unsafe_state in (None, replace(lookup(variant_id), collision_boxes=((0, 0, 0, 1, .5, 1),))):
            with self.subTest(unsafe_state=unsafe_state):
                with patch.object(self.blocks, "_vanilla_state", side_effect=lambda runtime_id: (
                        unsafe_state if runtime_id == variant_id else lookup(runtime_id))):
                    plan = self.bot.plan_navigation(fixtures.GOAL, rules=RULES)
                    result = await self.bot.navigate(fixtures.GOAL, rules=RULES)
                self.assertEqual((plan.status, plan.edits), ("unreachable", ()))
                self.assertEqual((result.status, result.frames, self.placement_clicks()), ("unreachable", 0, []))
