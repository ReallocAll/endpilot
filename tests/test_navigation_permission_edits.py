"""Exercise permissioned edits through the public navigation entry points."""

import asyncio
from dataclasses import replace
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from endpilot import BlockRef, FootGoal, ItemRegistrySnapshot, NavigationCosts, NavigationRules, PlayerAbilities
from endpilot.blocks import HASHED_AIR_RUNTIME_ID, vanilla_block_state_from_properties
from endpilot.movement import Movement
import test_navigation_edit_execution as fixtures
from test_navigation_passages import WOOD_CLOSED, WOOD_UPPER, gate
from test_placement import DIRT, OAK_PLANKS, STONE, _PlacementHarness
from test_scheduled_input import ManualClock


PICKAXE = fixtures.PICKAXE_ID
DIRT_ITEM, COBBLE_ITEM, PLANK_ITEM = 104, 105, 106
COBBLE = vanilla_block_state_from_properties("minecraft:cobblestone", {}, hashed=True).runtime_id
GOAL = FootGoal((4, 100, 0))
DOORWAY, SECOND = (1, 100, 0), (3, 100, 0)
GAPS = ((1, 99, 0), (2, 99, 0))
DIG = NavigationRules(search_radius=5, vertical_radius=0, max_digs=None, max_placements=0)
PLACE = NavigationRules(search_radius=5, vertical_radius=0, max_digs=0, max_placements=None)


class NavigationPermissionEditTests(_PlacementHarness):
    corridor = fixtures.NavigationEditExecutionTests.corridor
    mining_actions = fixtures.NavigationEditExecutionTests.mining_actions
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
            item_registry=ItemRegistrySnapshot({
                PICKAXE: "minecraft:stone_pickaxe", fixtures.STONE_ID: "minecraft:stone",
                DIRT_ITEM: "minecraft:dirt", COBBLE_ITEM: "minecraft:cobblestone",
                PLANK_ITEM: "minecraft:oak_planks",
            }),
            close=AsyncMock(),
        )
        self.addAsyncCleanup(self.bot.close)

    async def test_mining_allowlist_and_dimensional_protection_are_independent_of_door_exclusion(self):
        await self.corridor(obstacle=DOORWAY)
        for rules, allowed in (
            (DIG, True),
            (replace(DIG, max_digs=0), False),
            (replace(DIG, dig_blocks=()), False),
            (replace(DIG, dig_blocks=("dirt",)), False),
            (replace(DIG, dig_blocks=("stone",)), True),
            (replace(DIG, protected_digs=(DOORWAY,)), False),
            (replace(DIG, protected_digs=(BlockRef("overworld", DOORWAY),)), False),
            (replace(DIG, protected_digs=(BlockRef("nether", DOORWAY),)), True),
            (replace(DIG, excluded_passages=(DOORWAY,)), True),
        ):
            with self.subTest(rules=rules):
                plan = self.bot.plan_navigation(GOAL, rules=rules)
                self.assertIn(plan.status, ("found",) if allowed else ("unreachable", "unknown"))
                self.assertEqual([edit.position for edit in plan.edits], [DOORWAY] if allowed else [])
        self.assertEqual(self.wire.sent, [])
        result = await self.bot.navigate(GOAL, rules=replace(DIG, protected_digs=(DOORWAY,)))
        self.assertIn(result.status, ("unreachable", "unknown"))
        self.assertEqual(self.mining_actions(), [])

    async def test_dig_budget_survives_replanning_after_a_confirmed_change(self):
        for limit in (0, 1, None):
            with self.subTest(limit=limit):
                await self.corridor(obstacle=DOORWAY)
                mining = []
                send = self.packets.send

                async def acknowledge(packet, **kwargs):
                    await send(packet, **kwargs)
                    if not isinstance(packet, self.b.PlayerAuthInputPacket):
                        return
                    for action in packet.player_block_actions or ():
                        if action.player_action_type.name != "START_DESTROY_BLOCK":
                            continue
                        pos = (action.pos.x, action.pos.y, action.pos.z)
                        mining.append(pos)
                        updates = [self.block(pos)]
                        if pos == DOORWAY:
                            updates.append(self.block(SECOND, STONE))
                        await self.deliver(*updates)

                with patch.object(self.packets, "send", acknowledge), ManualClock().patch_movement():
                    result = await self.bot.navigate(GOAL, rules=replace(DIG, max_digs=limit), ticks=150)
                self.assertEqual(mining, [] if limit == 0 else [DOORWAY] if limit == 1 else [DOORWAY, SECOND])
                self.assertEqual(result.status, "reached" if limit is None else "unreachable")
                if limit is None:
                    self.assertEqual(result.stand_position, GOAL.position)
                self.assertEqual(self.bot.observed_block_state(SECOND).name, "minecraft:air" if limit != 1 else "minecraft:stone")

    async def test_missing_tool_and_mine_permission_prevent_the_first_dig(self):
        await self.corridor(obstacle=DOORWAY, tool=False)
        result = await self.bot.navigate(GOAL, rules=DIG)
        self.assertEqual((result.status, self.mining_actions()), ("unreachable", []))

        await self.corridor(obstacle=DOORWAY)
        deny = 1 << int(self.b.AbilitiesIndex.MINE)
        self.bot._player_state = SimpleNamespace(abilities=PlayerAbilities(abilities_set=deny))
        try:
            result = await self.bot.navigate(GOAL, rules=DIG)
        finally:
            self.bot._player_state = None
        self.assertEqual((result.status, result.reason), ("rejected", "mine_permission"))
        self.assertEqual(self.mining_actions(), [])

    async def test_one_frame_cannot_submit_mining_without_its_release(self):
        await self.corridor(obstacle=DOORWAY)
        result = await self.bot.navigate(GOAL, rules=DIG, ticks=1)
        self.assertEqual((result.status, self.mining_actions()), ("budget", []))
        self.assertEqual(self.wire.sent, [])

    async def clear_partial(self, position, runtime_id, rule):
        hits = []
        send = self.packets.send

        async def acknowledge(packet, **kwargs):
            await send(packet, **kwargs)
            if not isinstance(packet, self.b.PlayerAuthInputPacket):
                return
            frame = self.wire.sent[-1]
            for action in frame.player_block_actions or ():
                if action.player_action_type.name != "START_DESTROY_BLOCK":
                    continue
                self.assertEqual((action.pos.x, action.pos.y, action.pos.z), position)
                self.assertEqual(self.bot.observed_block_state(position).runtime_id, runtime_id)
                hit = self.blocks._encoded_mining_ray((frame.pos.x, frame.pos.y, frame.pos.z), frame.rot)
                self.assertEqual((hit.status, hit.position, hit.face), ("hit", position, action.facing))
                hits.append(hit)
                await self.deliver(self.block(position))

        with patch.object(self.packets, "send", acknowledge), ManualClock().patch_movement():
            result = await self.bot.navigate(GOAL, rules=rule, ticks=120, timeout=2)
        self.assertEqual((result.status, result.stand_position), ("reached", GOAL.position))
        self.assertEqual(self.placement_clicks(), [])
        self.assertEqual(self.bot.observed_block_state(position).name, "minecraft:air")
        hit, = hits
        return hit

    async def test_a_closed_gate_can_be_dug_without_permission_to_open_it(self):
        rules = replace(DIG, allow_open_doors=True, excluded_passages=(DOORWAY,))
        runtime_id = gate(False, "west")
        for material in (None, ("fence_gate",)):
            with self.subTest(material=material):
                await self.corridor()
                await self.deliver(self.block(DOORWAY, runtime_id))
                permitted = replace(rules, dig_blocks=material)
                plan = self.bot.plan_navigation(GOAL, rules=permitted)
                self.assertEqual((plan.status, plan.passages), ("found", ()))
                self.assertEqual([(edit.position, edit.block_name) for edit in plan.edits],
                                 [(DOORWAY, "minecraft:fence_gate")])
                for denied in (replace(permitted, protected_digs=(DOORWAY,)), replace(permitted, dig_blocks=())):
                    result = await self.bot.navigate(GOAL, rules=denied)
                    self.assertIn(result.status, ("unreachable", "unknown"))
                    self.assertEqual(self.wire.sent, [])
                    self.assertEqual(self.bot.observed_block_state(DOORWAY).runtime_id, runtime_id)
                hit = await self.clear_partial(DOORWAY, runtime_id, permitted)
                self.assertEqual((hit.face, hit.click_pos[0]), (4, .375))

    async def test_partial_slab_uses_its_exact_face_and_mining_tool(self):
        rules = replace(DIG, allow_parkour=False, dig_blocks=("smooth_stone_slab",))
        for half, y_range in (("top", (.5, 1.)), ("bottom", (0., .5))):
            with self.subTest(half=half):
                slab = vanilla_block_state_from_properties(
                    "minecraft:smooth_stone_slab", {"minecraft:vertical_half": half}, hashed=True,
                ).runtime_id
                await self.corridor(tool=False)
                await self.deliver(self.block(DOORWAY, slab))
                result = await self.bot.navigate(GOAL, rules=rules)
                self.assertIn(result.status, ("unreachable", "unknown"))
                self.assertEqual(self.wire.sent, [])
                await self.deliver(self.slot(1, item_id=PICKAXE, block_runtime_id=0))
                plan = self.bot.plan_navigation(GOAL, rules=rules)
                self.assertEqual((plan.status, [edit.position for edit in plan.edits]), ("found", [DOORWAY]))
                hit = await self.clear_partial(DOORWAY, slab, rules)
                self.assertGreaterEqual(hit.click_pos[1], y_range[0])
                self.assertLessEqual(hit.click_pos[1], y_range[1])

    async def test_partial_obstacle_is_not_dug_without_dry_clearance(self):
        rules = replace(DIG, max_digs=1, dig_blocks=("fence_gate",))
        runtime_id = gate(False, "west")
        sand = vanilla_block_state_from_properties("minecraft:sand", {}, hashed=True).runtime_id
        upper = (1, 101, 0)
        for unknown_extra, adjacent in (
            (DOORWAY, ()),
            (None, (self.block(DOORWAY, fixtures.WATER, layer=1),)),
            (None, (self.block((1, 100, -1), fixtures.WATER),)),
            (None, (self.block(upper, sand),)),
        ):
            await self.corridor(unknown_secondary=unknown_extra)
            await self.deliver(self.block(DOORWAY, runtime_id), *adjacent)
            result = await self.bot.navigate(GOAL, rules=rules)
            self.assertIn(result.status, ("unreachable", "unknown"))
            self.assertEqual(self.wire.sent, [])
            self.assertEqual(self.bot.observed_block_state(DOORWAY).runtime_id, runtime_id)

    async def test_navigation_dig_preserves_containers(self):
        chest = vanilla_block_state_from_properties(
            "minecraft:chest", {"minecraft:cardinal_direction": "north"}, hashed=True,
        ).runtime_id
        barrel = vanilla_block_state_from_properties(
            "minecraft:barrel", {"facing_direction": 0, "open_bit": False}, hashed=True,
        ).runtime_id
        for runtime_id in (chest, barrel):
            with self.subTest(runtime_id=runtime_id):
                await self.corridor()
                await self.deliver(self.block(DOORWAY, runtime_id))
                result = await self.bot.navigate(GOAL, rules=DIG)
                self.assertIn(result.status, ("unreachable", "unknown"))
                self.assertEqual(self.wire.sent, [])
                self.assertEqual(self.bot.observed_block_state(DOORWAY).runtime_id, runtime_id)

    async def paired_door(self, *, unknown_secondary=None):
        await self.corridor(unknown_secondary=unknown_secondary)
        await self.deliver(self.block(DOORWAY, WOOD_CLOSED), self.block((1, 101, 0), WOOD_UPPER))

    async def test_paired_door_waits_for_the_upper_secondary_layer(self):
        upper = (1, 101, 0)
        rules = replace(DIG, max_digs=1, dig_blocks=("acacia_door",))
        await self.paired_door(unknown_secondary=upper)
        self.assertEqual(self.bot.observed_block_state(upper).runtime_id, WOOD_UPPER)
        self.assertIsNone(self.bot.observed_block_state(upper, layer=1))
        plan = self.bot.plan_navigation(GOAL, rules=rules)
        self.assertEqual((plan.status, plan.edits), ("unknown", ()))
        self.assertEqual((await self.bot.navigate(GOAL, rules=rules)).status, "unknown")
        self.assertEqual(self.wire.sent, [])

        await self.deliver(self.block(upper, fixtures.WATER, layer=1))
        plan = self.bot.plan_navigation(GOAL, rules=rules)
        self.assertEqual((plan.status, plan.edits), ("unreachable", ()))
        self.assertEqual((await self.bot.navigate(GOAL, rules=rules)).status, "unreachable")
        self.assertEqual(self.wire.sent, [])

        await self.deliver(self.block(upper, layer=1))
        plan = self.bot.plan_navigation(GOAL, rules=rules)
        self.assertEqual((plan.status, [edit.position for edit in plan.edits]), ("found", [DOORWAY]))
        self.assertEqual(self.wire.sent, [])

    async def test_paired_door_can_replan_after_the_missing_section_is_requested(self):
        b = self.b
        upper = (1, 101, 0)
        rules = replace(DIG, max_digs=1, dig_blocks=("acacia_door",))
        await self.deliver(b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=0), dimension_id=0,
                                              client_request_sub_chunk_limit=-1))
        await self.paired_door(unknown_secondary=upper)
        self.assertEqual(self.bot.plan_navigation(GOAL, rules=rules).status, "unknown")
        primary = [self.block(cell, state.runtime_id)
                   for cell in product(range(6), range(98, 104), range(2))
                   if (state := self.bot.observed_block_state(cell)) is not None and state.name != "minecraft:air"]
        send = self.packets.send

        async def reply(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, b.SubChunkRequestPacket):
                self.assertEqual(len(self.wire.sent), 1)
                offset, = packet.sub_chunk_pos_offsets
                self.assertEqual((packet.center_pos.x + offset.x, packet.center_pos.y + offset.y,
                                  packet.center_pos.z + offset.z), (0, 6, 0))
                await self.deliver(
                    b.SubChunkPacket(
                        dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
                        sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                            sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                            result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
                        )],
                    ), *primary,
                )
            elif isinstance(packet, b.PlayerAuthInputPacket) and any(
                action.player_action_type.name == "START_DESTROY_BLOCK" for action in packet.player_block_actions or ()
            ):
                self.assertEqual(self.bot.observed_block_state(upper, layer=1).name, "minecraft:air")
                await self.deliver(self.block(DOORWAY), self.block(upper))

        with patch.object(self.packets, "send", reply), ManualClock().patch_movement():
            await self.bot.request_sub_chunk(upper)
            await self.bot.wait_for_terrain_coverage({(0, 0): range(6, 7)}, timeout=1)
            self.assertEqual(self.bot.plan_navigation(GOAL, rules=rules).status, "found")
            result = await self.bot.navigate(GOAL, rules=rules, timeout=2)
        self.assertEqual((result.status, result.stand_position), ("reached", GOAL.position))
        self.assertEqual(sum(action.player_action_type.name == "START_DESTROY_BLOCK"
                             for action in self.mining_actions()), 1)

    async def test_digging_a_paired_door_once_waits_for_both_halves_in_either_order(self):
        rules = replace(DIG, max_digs=1, allow_open_doors=True, excluded_passages=(DOORWAY,))
        upper = (1, 101, 0)
        for first, second in ((DOORWAY, upper), (upper, DOORWAY)):
            with self.subTest(first=first):
                await self.paired_door()
                plan = self.bot.plan_navigation(GOAL, rules=rules)
                self.assertEqual((plan.status, plan.passages), ("found", ()))
                self.assertEqual([(edit.kind, edit.position, edit.block_name) for edit in plan.edits],
                                 [("dig", DOORWAY, "minecraft:acacia_door")])
                sent = []
                send = self.packets.send

                async def acknowledge(packet, **kwargs):
                    await send(packet, **kwargs)
                    if not isinstance(packet, self.b.PlayerAuthInputPacket):
                        return
                    actions = packet.player_block_actions or ()
                    if any(action.player_action_type.name == "START_DESTROY_BLOCK" for action in actions):
                        self.assertEqual(sent, [])
                        sent.append(first)
                        await self.deliver(self.block(first))
                    elif len(sent) == 1:
                        self.assertEqual((packet.move.x, packet.move.y), (0, 0))
                        self.assertEqual(packet.pos.x, .5)
                        if not actions:
                            sent.append(second)
                            await self.deliver(self.block(second))

                with patch.object(self.packets, "send", acknowledge), ManualClock().patch_movement():
                    result = await self.bot.navigate(GOAL, rules=rules, ticks=150, timeout=2)
                self.assertEqual((result.status, result.stand_position), ("reached", GOAL.position))
                self.assertEqual(sent, [first, second])
                self.assertEqual(self.placement_clicks(), [])
                start, = [action for action in self.mining_actions()
                          if action.player_action_type.name == "START_DESTROY_BLOCK"]
                self.assertEqual((start.pos.x, start.pos.y, start.pos.z), DOORWAY)

    async def test_paired_door_accepts_both_authoritative_changes_in_one_batch(self):
        await self.paired_door()
        send = self.packets.send
        b = self.b

        async def acknowledge(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, b.PlayerAuthInputPacket) and any(
                action.player_action_type.name == "START_DESTROY_BLOCK" for action in packet.player_block_actions or ()
            ):
                await self.deliver(b.UpdateSubChunkBlocksPacket(
                    sub_chunk_block_position=b.BlockPos(x=0, y=96, z=0),
                    blocks_changed=b.UpdateSubChunkBlocksChangedInfo(standards=[
                        b.UpdateSubChunkNetworkBlockInfo(
                            pos=b.BlockPos(x=1, y=y, z=0), runtime_id=HASHED_AIR_RUNTIME_ID,
                        ) for y in (101, 100)
                    ]),
                ))

        with patch.object(self.packets, "send", acknowledge), ManualClock().patch_movement():
            result = await self.bot.navigate(GOAL, rules=replace(DIG, max_digs=1), timeout=2)
        self.assertEqual((result.status, result.stand_position), ("reached", GOAL.position))
        self.assertEqual(sum(action.player_action_type.name == "START_DESTROY_BLOCK"
                             for action in self.mining_actions()), 1)

    async def test_either_protected_half_blocks_the_door_dig(self):
        rules = replace(DIG, allow_open_doors=True, excluded_passages=(DOORWAY,))
        upper = (1, 101, 0)
        await self.paired_door()
        for protected in (DOORWAY, upper):
            with self.subTest(protected=protected):
                result = await self.bot.navigate(GOAL, rules=replace(rules, protected_digs=(protected,)))
                self.assertIn(result.status, ("unreachable", "unknown"))
                self.assertEqual(self.wire.sent, [])
                self.assertEqual(self.bot.observed_block_state(DOORWAY).runtime_id, WOOD_CLOSED)
                self.assertEqual(self.bot.observed_block_state(upper).runtime_id, WOOD_UPPER)

    async def test_paired_door_is_rechecked_at_submission(self):
        await self.paired_door()
        upper = (1, 101, 0)
        original = self.movement._send_block_actions_owned
        replaced = False

        async def replace_half(actions, **kwargs):
            nonlocal replaced
            if not replaced and any(action == "START_DESTROY_BLOCK" for action, _, _ in actions):
                replaced = True
                await self.deliver(self.block(upper, STONE))
            return await original(actions, **kwargs)

        rules = replace(DIG, dig_blocks=("acacia_door",))
        with patch.object(self.movement, "_send_block_actions_owned", replace_half), ManualClock().patch_movement():
            result = await self.bot.navigate(GOAL, rules=rules, timeout=2)
        self.assertTrue(replaced)
        self.assertIn(result.status, ("unknown", "unreachable"))
        self.assertEqual(self.wire.sent, [])
        self.assertEqual(self.bot.observed_block_state(DOORWAY).runtime_id, WOOD_CLOSED)

    async def test_half_removal_returns_unknown_or_cancellation_without_resending(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                await self.paired_door()
                half_removed = asyncio.Event()
                send = self.packets.send

                async def acknowledge(packet, **kwargs):
                    await send(packet, **kwargs)
                    if isinstance(packet, self.b.PlayerAuthInputPacket) and any(
                        action.player_action_type.name == "START_DESTROY_BLOCK"
                        for action in packet.player_block_actions or ()
                    ):
                        await self.deliver(self.block(DOORWAY))
                        half_removed.set()

                with patch.object(self.packets, "send", acknowledge), ManualClock().patch_movement():
                    pending = asyncio.create_task(self.bot.navigate(GOAL, rules=DIG, ticks=150, timeout=1))
                    await asyncio.wait_for(half_removed.wait(), 1)
                    self.assertFalse(pending.done())
                    if cancelled:
                        pending.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await pending
                    else:
                        self.assertEqual((await pending).status, "unknown")
                self.assertEqual(sum(action.player_action_type.name == "START_DESTROY_BLOCK"
                                     for action in self.mining_actions()), 1)
                self.assertTrue(all(not packet.move.x and not packet.move.y for packet in self.wire.sent
                                    if isinstance(packet, self.b.PlayerAuthInputPacket)))
                self.assertIsNone(self.blocks.mining_target)

    async def bridge(self, *, end=4):
        await self.corridor(gaps=GAPS, end=end)
        # The first placement uses the top face below the gap. Observe the layer
        # under that face as well so another outline cannot obscure the ray.
        await self.deliver(*(self.block((x, 97, z), STONE if layer == 0 else HASHED_AIR_RUNTIME_ID, layer=layer)
                             for x, z, layer in product(range(-1, 5), range(-1, 2), range(2))))

    async def test_default_support_uses_two_different_inventory_stacks_across_windows(self):
        target = FootGoal((10, 100, 0))
        await self.bridge(end=10)
        await self.deliver(self.slot(1, slot=1, item_id=DIRT_ITEM, block_runtime_id=DIRT),
                           self.slot(1, slot=2, item_id=COBBLE_ITEM, net_id=33, block_runtime_id=COBBLE))
        plan = self.bot.plan_navigation(GOAL, rules=PLACE)
        self.assertEqual(plan.status, "found")
        self.assertEqual([(edit.position, edit.block_name) for edit in plan.edits],
                         list(zip(GAPS, ("minecraft:dirt", "minecraft:cobblestone"))))
        for limit in (0, 1):
            self.assertNotEqual(self.bot.plan_navigation(GOAL, rules=replace(PLACE, max_placements=limit)).status, "found")
        confirmed = []
        send = self.packets.send

        async def acknowledge(packet, **kwargs):
            await send(packet, **kwargs)
            if not isinstance(packet, self.b.InventoryTransactionPacket):
                return
            index = len(confirmed)
            clicked = packet.variant_transaction
            self.assertEqual((clicked.slot, clicked.item.block_runtime_id), (index + 1, (DIRT, COBBLE)[index]))
            confirmed.append(GAPS[index])
            await self.deliver(self.block(GAPS[index], (DIRT, COBBLE)[index]), self.slot(0, slot=index + 1))

        plans = []
        with patch.object(self.packets, "send", acknowledge), ManualClock().patch_movement():
            result = await self.bot.navigate(target, rules=PLACE, ticks=220, on_plan=plans.append)
        self.assertEqual((result.status, result.stand_position), ("reached", target.position))
        self.assertGreaterEqual(len(plans), 3)
        self.assertEqual([edit.block_name for edit in plans[0].edits], ["minecraft:dirt", "minecraft:cobblestone"])
        self.assertTrue(all(plan.goal == target for plan in plans))
        self.assertEqual(tuple(confirmed), GAPS)
        self.assertEqual([self.inventory._observed_stack(slot).count for slot in (1, 2)], [0, 0])
        self.assertEqual([self.bot.observed_block_state(gap).runtime_id for gap in GAPS], [DIRT, COBBLE])

    async def test_build_permission_rejects_inventory_backed_placement_without_a_click(self):
        await self.bridge()
        await self.deliver(self.slot(2, slot=1, item_id=DIRT_ITEM, block_runtime_id=DIRT))
        deny = 1 << int(self.b.AbilitiesIndex.BUILD)
        self.bot._player_state = SimpleNamespace(abilities=PlayerAbilities(abilities_set=deny))
        try:
            result = await self.bot.navigate(GOAL, rules=PLACE)
        finally:
            self.bot._player_state = None
        self.assertEqual((result.status, result.reason), ("rejected", "build_permission"))
        self.assertEqual(self.placement_clicks(), [])
        self.assertEqual(self.inventory._observed_stack(1).count, 2)

    async def test_auto_support_needs_enough_stock_and_can_use_a_nondefault_block(self):
        await self.bridge()
        rules = NavigationRules.all_actions(search_radius=5, vertical_radius=0, max_digs=0)
        await self.deliver(self.slot(1, slot=1, item_id=PLANK_ITEM, block_runtime_id=OAK_PLANKS))
        plan = self.bot.plan_navigation(GOAL, rules=rules)
        self.assertEqual((plan.status, plan.edits), ("unreachable", ()))
        await self.deliver(self.slot(2, slot=1, item_id=PLANK_ITEM, block_runtime_id=OAK_PLANKS))
        self.assertNotEqual(self.bot.plan_navigation(GOAL, rules=PLACE).status, "found")
        plan = self.bot.plan_navigation(GOAL, rules=rules)
        self.assertEqual((plan.status, [edit.block_name for edit in plan.edits]),
                         ("found", ["minecraft:oak_planks"] * 2))
        self.assertEqual(self.wire.sent, [])

    async def test_known_walk_wins_even_when_a_dig_has_the_lower_cost(self):
        await self.corridor(obstacle=DOORWAY)
        await self.deliver(*(self.block((x, y, 1), HASHED_AIR_RUNTIME_ID) for x in range(5) for y in (100, 101)))
        rules = replace(DIG, costs=NavigationCosts(dig=.01))
        plan = self.bot.plan_navigation(GOAL, rules=rules)
        self.assertEqual((plan.status, plan.edits), ("found", ()))
        self.assertTrue(any(cell[2] == 1 for cell in plan.nodes))
        with ManualClock().patch_movement():
            result = await self.bot.navigate(GOAL, rules=rules, ticks=150)
        self.assertEqual((result.status, self.mining_actions()), ("reached", []))
