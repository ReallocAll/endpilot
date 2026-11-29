import asyncio
from dataclasses import FrozenInstanceError
import unittest
from unittest.mock import patch

import test_container_slot_events as container_events
from endpilot import ContainerSlotChange, HeldItemStack
from endpilot.protocol import RawPacket, write_batch


class CraftingSlotInterleaveTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = container_events.ContainerSlotEventsTests.asyncSetUp
    deliver = container_events.ContainerSlotEventsTests.deliver
    item = container_events.ContainerSlotEventsTests.item
    open_packet = container_events.ContainerSlotEventsTests.open_packet
    content = container_events.ContainerSlotEventsTests.content
    response = container_events.ContainerSlotEventsTests.response
    slot = container_events.ContainerSlotEventsTests.slot
    submit = container_events.ContainerSlotEventsTests.submit
    transaction = container_events.ContainerSlotEventsTests.transaction

    async def test_crafting_observations_are_scoped_to_the_active_input_layout(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        subscribe = self.bot.subscribe_crafting_slot_changes
        self.assertIsNone(self.bot.crafting_slots)
        with self.assertRaisesRegex(RuntimeError, "no crafting window is open"):
            subscribe(self.fail)

        foreign = self.open_packet("INVENTORY")
        foreign.entity_unique_id = 12345
        await self.deliver(foreign, self.slot(28, self.item(1, 9), inventory_id=ui))
        self.assertIsNone(self.bot.crafting_slots)
        with self.assertRaisesRegex(RuntimeError, "no crafting window is open"):
            subscribe(self.fail)

        await self.deliver(self.open_packet("WORKBENCH"))
        first = self.bot.open_window
        self.assertIsNone(self.bot.crafting_slots)
        for invalid in (28, 41, 50, True):
            with self.assertRaisesRegex(ValueError, "32 through 40"):
                subscribe(self.fail, slot=invalid)
        seen, snapshots = [], []

        def observe(change):
            seen.append(change)
            snapshots.append(self.bot.crafting_slots)

        old = subscribe(observe)
        contents = [self.item()] * 51
        contents[32], contents[40], contents[50] = self.item(2, 53), self.item(1, 58), self.item(1, -5)
        before_send = tuple(self.wire.sent)
        await self.deliver(self.content(*contents, inventory_id=ui))
        self.assertEqual([event.slot for event in seen], list(range(32, 41)))
        self.assertTrue(all(event.window is first and event.before is None for event in seen))
        snapshot = self.bot.crafting_slots
        self.assertEqual(snapshots, [snapshot] * 9)
        self.assertEqual((snapshot[32].count, snapshot[33].count, snapshot[40].net_id), (2, 0, 58))
        self.assertIsInstance(snapshot[32], HeldItemStack)
        with self.assertRaises(FrozenInstanceError):
            snapshot[32].count = 8
        snapshot.pop(33)
        self.assertIn(33, self.bot.crafting_slots)
        await self.deliver(self.content(*contents[:40], inventory_id=ui))
        self.assertEqual(seen[-1], ContainerSlotChange(first, 40, snapshot[40], None))
        self.assertNotIn(40, self.bot.crafting_slots)
        self.assertEqual(tuple(self.wire.sent), before_send)

        await self.deliver(self.open_packet("WORKBENCH"))
        self.assertEqual(self.bot.open_window, first)
        self.assertIsNot(self.bot.open_window, first)
        self.assertIsNone(self.bot.crafting_slots)
        replacement = []
        subscribe(replacement.append, slot=40)
        old()
        old()
        await self.deliver(self.slot(40, self.item(3, 81), inventory_id=ui))
        self.assertEqual(len(seen), 10)
        self.assertEqual((replacement[0].before, replacement[0].after.count), (None, 3))

    async def test_crafting_observers_deduplicate_and_can_unsubscribe_in_callbacks(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        await self.deliver(self.open_packet("INVENTORY"), self.slot(28, self.item(2, 42), inventory_id=ui))
        subscribe = self.bot.subscribe_crafting_slot_changes
        calls, errors = [], []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        self.addCleanup(loop.set_exception_handler, previous)
        loop.set_exception_handler(lambda _loop, context: errors.append(context))

        def cancel(change):
            calls.append(change)
            cancel_own()
            cancel_other()

        def fail(_change):
            raise ValueError("callback error")

        cancel_own = subscribe(cancel, slot=28)
        cancel_other = subscribe(self.fail, slot=28)
        subscribe(fail, slot=28)
        final = []
        subscribe(final.append)
        # A request-local stack ID and slot 50 are not authoritative crafting inputs.
        await self.deliver(self.slot(28, self.item(4, -5), inventory_id=ui), self.slot(50, self.item(2, 55), inventory_id=ui),
                           self.slot(28, self.item(2, 42), inventory_id=ui))
        self.assertEqual((calls, final, errors), ([], [], []))
        await self.deliver(self.transaction((ui, 28, 2, 1, 42), (ui, 28, 1, 3, 42)))
        self.assertEqual([(event.slot, event.before.count, event.after.count) for event in final], [(28, 2, 3)])
        self.assertEqual(calls, final)
        self.assertEqual([str(context["exception"]) for context in errors], ["callback error"])

        close = b.ContainerClosePacket(container_id=self.bot.open_window.container_id,
                                       container_type=b.ContainerType.INVENTORY, server_initiated_close=True)
        await self.deliver(close, self.slot(28, self.item(2, 42), inventory_id=ui))
        self.assertIsNone(self.bot.crafting_slots)
        await self.deliver(self.open_packet("INVENTORY"), self.slot(28, self.item(1, 61), inventory_id=ui))
        self.assertEqual((len(final), len(errors)), (1, 1))

    async def test_crafting_receipts_publish_after_all_corrections_and_skip_old_windows(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        material = self.item(2, 24)
        await self.deliver(self.open_packet("INVENTORY"), self.slot(28, self.item(), inventory_id=ui),
                           self.slot(9, material, inventory_id=b.ContainerID.INVENTORY))
        changes = []
        self.bot.subscribe_crafting_slot_changes(lambda event: changes.append((event, self.bot.inventory_slots[9].stack_size)))
        stage, request = await self.submit(self.bot.stage_crafting_ingredient(9, 28))
        self.assertEqual(changes, [])
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
            request, ("CRAFTING_INPUT_CONTAINER", 28, 1, 81), ("INVENTORY_CONTAINER", 9, 1, 24),
        )]))
        self.assertEqual((await stage).result.name, "SUCCESS")
        (event, remaining), = changes
        self.assertEqual((event.before.count, event.after.count, event.after.net_id, remaining), (0, 1, 81, 1))
        await self.deliver(self.slot(28, self.item(1, 81), inventory_id=ui))
        self.assertEqual(len(changes), 1)

        returning, request = await self.submit(self.bot.return_crafting_ingredient(28, 9))
        await self.deliver(self.open_packet("INVENTORY"))
        self.assertIsNone(self.bot.crafting_slots)
        replacement = []
        self.bot.subscribe_crafting_slot_changes(replacement.append)
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(request, ("CRAFTING_INPUT_CONTAINER", 28, 0, None))]))
        self.assertEqual((await returning).result.name, "SUCCESS")
        self.assertEqual((len(changes), replacement), (1, []))
        self.assertIsNone(self.bot.crafting_slots)

    async def test_stage_split_requires_a_complete_static_grid_receipt(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        for label, requested, dynamic_id, count, net_id in (
            ("missing stack ID", 28, None, 1, None),
            ("wrong requested slot", 29, None, 1, 81),
            ("dynamic container", 28, 2, 1, 81),
            ("source ID reused", 28, None, 1, 24),
            ("wrong amount", 28, None, 2, 81),
            ("confirmed split", 28, None, 1, 81),
        ):
            with self.subTest(receipt=label):
                await self.deliver(self.open_packet("INVENTORY"), self.slot(28, self.item(), inventory_id=ui),
                                   self.slot(30, self.item(2, 70), inventory_id=ui),
                                   self.slot(9, self.item(2, 24), inventory_id=b.ContainerID.INVENTORY))
                before = self.bot.crafting_slots
                changes = []
                self.bot.subscribe_crafting_slot_changes(changes.append, slot=28)
                stage, request = await self.submit(self.bot.stage_crafting_ingredient(9, 28))
                reply = self.response(request, ("INVENTORY_CONTAINER", 9, 1, 24))
                reply.containers = [*reply.containers, b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName.CRAFTING_INPUT_CONTAINER,
                                                            dynamic_id=dynamic_id),
                    slots=[b.ItemStackResponseSlotInfo(
                        requested_slot=requested, slot=28, amount=count,
                        item_stack_net_id=None if net_id is None else b.ItemStackNetId(raw_id=net_id),
                    )],
                )]
                await self.deliver(b.ItemStackResponsePacket(responses=[reply]))
                self.assertEqual((await stage).result.name, "SUCCESS")
                self.assertEqual(self.carried_stacks(9), ((17, 1, 24),))
                self.assertEqual(self.bot.crafting_slots[30], before[30])
                if label != "confirmed split":
                    self.assertEqual(changes, [])
                    self.assertEqual(self.bot.crafting_slots, before)
                    sent = tuple(self.wire.sent)
                    with self.assertRaisesRegex(ValueError, "no observed item"):
                        await self.bot.return_crafting_ingredient(28, 10, timeout=0.1)
                    with self.assertRaisesRegex(RuntimeError, "unconfirmed crafting inputs"):
                        await self.bot.stage_crafting_ingredient(9, 28, timeout=0.1)
                    self.assertEqual(tuple(self.wire.sent), sent)
                complete = [self.item()] * 32
                complete[28], complete[30] = self.item(1, 81), self.item(2, 70)
                await self.deliver(self.content(*complete, inventory_id=ui))
                event, = changes
                self.assertEqual((event.before, event.after), (before[28], self.bot.crafting_slots[28]))
                self.assertEqual((event.after.count, event.after.net_id), (1, 81))

    async def test_return_split_does_not_publish_a_grid_remainder_without_its_stack_id(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        await self.deliver(self.open_packet("WORKBENCH"), self.slot(32, self.item(2, 51), inventory_id=ui),
                           self.slot(9, self.item(), inventory_id=b.ContainerID.INVENTORY))
        changes = []
        self.bot.subscribe_crafting_slot_changes(changes.append)
        returning, request = await self.submit(self.bot.return_crafting_ingredient(32, 9))
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
            request, ("CRAFTING_INPUT_CONTAINER", 32, 1, None), ("INVENTORY_CONTAINER", 9, 1, 81),
        )]))
        self.assertEqual((await returning).result.name, "SUCCESS")
        self.assertEqual(self.carried_stacks(9), ((17, 1, 81),))
        self.assertEqual((changes, self.bot.crafting_slots[32].count), ([], 2))
        await self.deliver(self.slot(32, self.item(1, 51), inventory_id=ui))
        event, = changes
        self.assertEqual((event.before.count, event.after.count, event.after.net_id), (2, 1, 51))

    def carried_stacks(self, *indices):
        slots = self.bot.inventory_slots
        stacks = (slots[index] for index in indices)
        return tuple((stack.id, stack.stack_size, stack.net_id_variant) for stack in stacks)

    async def observe_cursor_craft(self, kind="INVENTORY", *, grid_count=1, cursor=None, missing_ui=False):
        b = self.b
        slot = 28 if kind == "INVENTORY" else 32
        ui = [self.item()] * (31 if missing_ui else 41)
        ui[0] = self.item() if cursor is None else cursor
        ui[slot] = self.item(grid_count, 53 if grid_count else None, item_id=1 if grid_count else 0)
        await self.deliver(
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL),
            b.ItemRegistryPacket(items=[b.ItemData(id=1, name="minecraft:oak_log"),
                                        b.ItemData(id=2, name="minecraft:oak_planks")]),
            b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
                recipe_id="minecraft:oak_planks", net_id=19, tag="crafting_table",
                ingredients=[b.SerializedRecipeIngredient(descriptor={"name": "minecraft:oak_log"}, stack_size=1)],
                results=[b.SerializedNetworkItemInstanceDescriptor(id=2, stack_size=4)],
            )]),
            self.open_packet(kind),
            self.content(self.item(3, 62), *([self.item()] * 35), inventory_id=b.ContainerID.INVENTORY),
            self.content(*ui, inventory_id=b.ContainerID.PLAYER_ONLY_UI),
        )
        return slot

    async def test_craft_to_cursor_in_both_windows_uses_only_the_grid_and_cursor(self):
        for kind, count in (("INVENTORY", 1), ("WORKBENCH", 2)):
            with self.subTest(window=kind):
                slot = await self.observe_cursor_craft(kind, grid_count=count)
                inventory = self.bot._inventory
                main = self.carried_stacks(*range(36))
                pending, request = await self.submit(self.bot.craft_recipe_grid_to_cursor(19))
                craft, results, consume, place = request.actions
                self.assertEqual((craft.recipe_net_id, craft.num_crafts, results.craft_results[0].stack_size), (19, 1, 4))
                self.assertEqual((consume.source.full_container_name.name.name, consume.source.slot,
                                  consume.source.net_id_variant, consume.amount), ("CRAFTING_INPUT_CONTAINER", slot, 53, 1))
                self.assertEqual((place.source.full_container_name.name.name, place.source.slot,
                                  place.source.net_id_variant), ("CREATED_OUTPUT_CONTAINER", 50, request.client_request_id.raw_id))
                self.assertEqual((place.destination.full_container_name.name.name, place.destination.slot,
                                  place.destination.net_id_variant, place.amount), ("CURSOR_CONTAINER", 0, 0, 4))
                await self.deliver(self.b.ItemStackResponsePacket(responses=[self.response(
                    request, ("CRAFTING_INPUT_CONTAINER", slot, count - 1, 53 if count == 2 else None),
                    ("CURSOR_CONTAINER", 0, 4, 54),
                )]))
                self.assertEqual((await pending).result.name, "SUCCESS")
                self.assertEqual(self.carried_stacks(*range(36)), main)
                self.assertEqual(self.bot.crafting_slots[slot].count, count - 1)
                self.assertEqual((inventory._cursor_item.id, inventory._cursor_item.stack_size,
                                  inventory._cursor_item.net_id_variant), (2, 4, 54))

    async def test_craft_to_cursor_rejects_unconfirmed_or_ineligible_staging_without_sending(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        operation = self.bot.craft_recipe_grid_to_cursor
        for setup, changes, error in (
            ({"cursor": self.item(1, 59)}, (), "incompatible with the crafting result"),
            ({}, (self.open_packet("INVENTORY"),), "cursor stack must be confirmed"),
            ({"grid_count": 0}, (), "no observed crafting ingredients"),
            ({"missing_ui": True}, (), "all crafting grid slots must be confirmed"),
            ({}, (self.slot(28, self.item(1, 59, item_id=2), inventory_id=ui),), "do not match"),
            ({}, (self.slot(29, self.item(1, 59, item_id=1), inventory_id=ui),), "do not match"),
        ):
            with self.subTest(error=error):
                await self.observe_cursor_craft(**setup)
                if changes:
                    await self.deliver(*changes)
                sent = list(self.wire.sent)
                with self.assertRaisesRegex(ValueError, error):
                    await operation(19)
                self.assertEqual(self.wire.sent, sent)
        await self.stage_two_result_recipe()
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(ValueError, "single-result recipe"):
            await operation(3415)
        self.assertEqual(self.wire.sent, sent)

    async def test_craft_to_cursor_rechecks_window_and_cursor_when_sending(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        occupied = self.item(4, 54, item_id=2)
        for cursor, change, message in (
            (occupied, self.open_packet("WORKBENCH"), "window or game mode changed"),
            (None, b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE), "window or game mode changed"),
            (None, self.slot(0, self.item(1, 59), inventory_id=ui), "observed cursor stack changed"),
            (occupied, self.slot(0, self.item(4, 53, item_id=2), inventory_id=ui), "observed cursor stack changed"),
            (None, self.slot(33, self.item(1, 59, item_id=1), inventory_id=ui), "inputs changed"),
        ):
            with self.subTest(change=type(change).__name__):
                await self.observe_cursor_craft("WORKBENCH", cursor=cursor)
                sent = list(self.wire.sent)
                waiting, release = asyncio.Event(), asyncio.Event()
                send = self.bot.packets.send

                async def stall_request(packet, **kwargs):
                    waiting.set()
                    await release.wait()
                    await send(packet, **kwargs)

                with patch.object(self.bot.packets, "send", new=stall_request):
                    task = asyncio.create_task(self.bot.craft_recipe_grid_to_cursor(19))
                    try:
                        await asyncio.wait_for(waiting.wait(), 1)
                        await self.deliver(change)
                    finally:
                        release.set()
                    with self.assertRaisesRegex(RuntimeError, message):
                        await task
                self.assertEqual(self.wire.sent, sent)

    async def test_craft_to_cursor_merges_the_whole_result_with_the_confirmed_stack_id(self):
        b = self.b
        for kind, count in (("INVENTORY", 4), ("WORKBENCH", 60)):
            with self.subTest(kind=kind, count=count):
                cursor = self.item(count, 54, item_id=2)
                slot = await self.observe_cursor_craft(kind, grid_count=2, cursor=cursor)
                main = self.carried_stacks(*range(36))
                pending, request = await self.submit(self.bot.craft_recipe_grid_to_cursor(19))
                place = request.actions[-1]
                self.assertEqual((place.destination.full_container_name.name.name, place.destination.slot,
                                  place.destination.net_id_variant, place.amount), ("CURSOR_CONTAINER", 0, 54, 4))
                await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
                    request, ("CRAFTING_INPUT_CONTAINER", slot, 1, 53), ("CURSOR_CONTAINER", 0, count + 4, 54),
                )]))
                self.assertEqual((await pending).result.name, "SUCCESS")
                self.assertEqual(self.carried_stacks(*range(36)), main)
                self.assertEqual(self.bot.crafting_slots[slot].count, 1)
                actual = self.bot._inventory._cursor_item
                self.assertEqual((actual.id, actual.stack_size, actual.net_id_variant), (2, count + 4, 54))

    async def test_craft_to_cursor_requires_distinct_stack_ids_for_distinct_slots(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        first = await self.observe_cursor_craft(grid_count=2)
        second = first + 1
        recipe_id = 20
        await self.deliver(b.CraftingDataPacket(shaped_recipes=[b.ShapedRecipePayload(
            recipe_id="test:two_cells", net_id=recipe_id, tag="crafting_table", width=2, height=1,
            ingredients=[b.SerializedRecipeIngredient(descriptor={"name": "minecraft:oak_log"}, stack_size=count)
                         for count in (2, 1)],
            results=[b.SerializedNetworkItemInstanceDescriptor(id=2, stack_size=4)],
        )]))

        for cursor_id, second_id in ((53, 55), (54, 53)):
            with self.subTest(cursor_id=cursor_id, second_id=second_id):
                await self.deliver(self.slot(0, self.item(4, cursor_id, item_id=2), inventory_id=ui),
                                   self.slot(second, self.item(1, second_id, item_id=1), inventory_id=ui))
                sent = list(self.wire.sent)
                with self.assertRaisesRegex(ValueError, "distinct stack network IDs"):
                    await self.bot.craft_recipe_grid_to_cursor(recipe_id, timeout=0.3)
                self.assertEqual(self.wire.sent, sent)
                self.assertEqual((self.bot.crafting_slots[first].count, self.bot.crafting_slots[second].count), (2, 1))
                self.assertEqual(self.bot._inventory._cursor_item.stack_size, 4)

        await self.deliver(self.slot(second, self.item(1, 55, item_id=1), inventory_id=ui))
        pending, request = await self.submit(self.bot.craft_recipe_grid_to_cursor(recipe_id))
        _, _, consume_first, consume_second, place = request.actions
        self.assertEqual([(row.source.slot, row.amount, row.source.net_id_variant) for row in (consume_first, consume_second)],
                         [(first, 2, 53), (second, 1, 55)])
        self.assertEqual((place.destination.net_id_variant, place.amount), (54, 4))
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
            request, ("CRAFTING_INPUT_CONTAINER", first, 0, None), ("CRAFTING_INPUT_CONTAINER", second, 0, None),
            ("CURSOR_CONTAINER", 0, 8, 54),
        )]))
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual((self.bot.crafting_slots[first].count, self.bot.crafting_slots[second].count), (0, 0))
        self.assertEqual((self.bot._inventory._cursor_item.stack_size, self.bot._inventory._cursor_item.net_id_variant), (8, 54))

    async def test_craft_to_cursor_requires_the_same_item_description_and_room_for_every_output(self):
        for cursor, message in (
            (self.item(62, 54, item_id=2), "entire crafting result"),
            (self.item(64, 54, item_id=2), "entire crafting result"),
            (self.item(4, 54, item_id=2, user_data=b"different"), "incompatible with the crafting result"),
            (self.item(4, None, item_id=2), "cursor stack must be confirmed"),
        ):
            with self.subTest(count=cursor.stack_size, message=message):
                slot = await self.observe_cursor_craft(grid_count=2, cursor=cursor)
                sent = list(self.wire.sent)
                with self.assertRaisesRegex(ValueError, message):
                    await self.bot.craft_recipe_grid_to_cursor(19)
                self.assertEqual(self.wire.sent, sent)
                self.assertEqual(self.bot.crafting_slots[slot].count, 2)

        await self.observe_cursor_craft(cursor=self.item(4, 54, item_id=2))
        sent = list(self.wire.sent)
        with patch.dict("endpilot.recipes.STACK_LIMITS", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "known stack capacity"):
                await self.bot.craft_recipe_grid_to_cursor(19)
        self.assertEqual(self.wire.sent, sent)

    async def test_craft_to_cursor_merge_receipt_requires_the_final_count_and_original_stack_id(self):
        b = self.b
        for incorrect in ((4, 54), (8, 55)):
            with self.subTest(amount_and_id=incorrect):
                slot = await self.observe_cursor_craft(cursor=self.item(4, 54, item_id=2))
                pending, request = await self.submit(self.bot.craft_recipe_grid_to_cursor(19))
                await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
                    request, ("CRAFTING_INPUT_CONTAINER", slot, 0, None), ("CURSOR_CONTAINER", 0, *incorrect),
                )]))
                self.assertEqual((await pending).result.name, "SUCCESS")
                self.assertEqual(self.bot.crafting_slots[slot].count, 0)
                self.assertIsNone(self.bot._inventory._cursor_item)

    async def test_craft_to_cursor_keeps_pending_endpoints_and_does_not_guess_a_partial_result(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        slot = await self.observe_cursor_craft()
        pending, request = await self.submit(self.bot.craft_recipe_grid_to_cursor(19))
        await self.deliver(self.slot(0, self.item(), inventory_id=ui),
                           self.slot(slot, self.item(1, 53, item_id=1), inventory_id=ui))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed|pending"):
            await self.bot.craft_recipe_grid_to_cursor(19)
        self.assertEqual(self.wire.sent, sent)

        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(request, ("CURSOR_CONTAINER", 0, 4, 54))]))
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual(self.bot._inventory._cursor_item.stack_size, 4)
        self.assertIsNone(self.bot._recipes._known_grid_slot(self.bot.open_window, slot))

    async def test_craft_to_cursor_rejects_a_pending_click_even_after_an_empty_cursor_report(self):
        b = self.b
        await self.observe_cursor_craft()
        pending, request = await self.submit(self.bot.click_window_slot(0))
        await self.deliver(self.slot(0, self.item(), inventory_id=b.ContainerID.PLAYER_ONLY_UI))
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed|pending"):
            await self.bot.craft_recipe_grid_to_cursor(19)
        self.assertEqual(self.wire.sent, sent)
        rejection = self.response(request)
        rejection.result = b.ItemStackNetResult.ERROR
        await self.deliver(b.ItemStackResponsePacket(responses=[rejection]))
        self.assertEqual((await pending).result.name, "ERROR")

    async def test_craft_to_cursor_requires_an_exact_output_receipt_and_preserves_rejections(self):
        b = self.b
        for status in (b.ItemStackNetResult.SUCCESS, b.ItemStackNetResult.ERROR):
            with self.subTest(status=status.name):
                slot = await self.observe_cursor_craft()
                pending, request = await self.submit(self.bot.craft_recipe_grid_to_cursor(19))
                response = self.response(request, ("CRAFTING_INPUT_CONTAINER", slot, 0, None),
                                         ("CURSOR_CONTAINER", 0, 3, 54))
                response.result = status
                await self.deliver(b.ItemStackResponsePacket(responses=[response]))
                self.assertEqual((await pending).result, status)
                self.assertIsNone(self.bot._inventory._cursor_item)
                item = self.bot._recipes._known_grid_slot(self.bot.open_window, slot)
                if status == b.ItemStackNetResult.SUCCESS:
                    self.assertEqual(item.stack_size, 0)
                else:
                    self.assertIsNone(item)

    async def test_craft_to_cursor_late_result_keeps_new_window_and_new_slot_reports(self):
        b = self.b
        ui = b.ContainerID.PLAYER_ONLY_UI
        for reopen in (False, True):
            with self.subTest(reopen=reopen):
                slot = await self.observe_cursor_craft()
                pending, request = await self.submit(self.bot.craft_recipe_grid_to_cursor(19))
                if reopen:
                    await self.deliver(self.open_packet("INVENTORY"))
                await self.deliver(self.slot(0, self.item(5, 64, item_id=17), inventory_id=ui),
                                   self.slot(slot, self.item(3, 63, item_id=1), inventory_id=ui),
                                   b.ItemStackResponsePacket(responses=[self.response(
                                       request, ("CRAFTING_INPUT_CONTAINER", slot, 0, None),
                                       ("CURSOR_CONTAINER", 0, 4, 54),
                                   )]))
                self.assertEqual((await pending).result.name, "SUCCESS")
                self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 64)
                self.assertEqual(self.bot.crafting_slots[slot].net_id, 63)

    async def test_workbench_craft_preserves_an_unrelated_inventory_slot_update(self):
        b = self.b
        player = b.ContainerID.INVENTORY
        grid, destination, unrelated = 32, 8, 9
        log, planks, iron = 1, 2, 3
        recipe_id = 19
        await self.deliver(
            b.ItemRegistryPacket(items=[
                b.ItemData(id=log, name="minecraft:oak_log"),
                b.ItemData(id=planks, name="minecraft:oak_planks"),
                b.ItemData(id=iron, name="minecraft:iron_ingot"),
            ]),
            b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
                recipe_id="minecraft:oak_planks", net_id=recipe_id, tag="crafting_table",
                ingredients=[b.SerializedRecipeIngredient(descriptor={"name": "minecraft:oak_log"}, stack_size=1)],
                results=[b.SerializedNetworkItemInstanceDescriptor(id=planks, stack_size=4)],
            )]),
            self.open_packet("WORKBENCH"),
            b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL),
            self.slot(0, self.item(1, 54, item_id=log), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
            self.slot(40, self.item(), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
            self.slot(grid, self.item(1, 53, item_id=log), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
            self.slot(destination, self.item(), inventory_id=player),
            self.slot(unrelated, self.item(2, 70, item_id=iron), inventory_id=player),
        )
        self.assertEqual(self.bot.open_window.container_type, "WORKBENCH")
        self.assertEqual(self.carried_stacks(destination, unrelated), ((0, 0, None), (iron, 2, 70)))

        pending, request = await self.submit(self.bot.craft_recipe_grid(recipe_id, destination, timeout=2))
        craft, _, consume, place = request.actions
        self.assertEqual(craft.recipe_net_id, recipe_id)
        self.assertEqual((consume.source.full_container_name.name.name, consume.source.slot,
                          consume.source.net_id_variant, consume.amount), ("CRAFTING_INPUT_CONTAINER", grid, 53, 1))
        self.assertEqual((place.destination.full_container_name.name.name, place.destination.slot, place.amount),
                         (container_events.PLAYER, destination, 4))
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.click_window_slot(40, area="crafting")

        await self.deliver(self.slot(unrelated, self.item(5, 71, item_id=iron), inventory_id=player))
        self.assertEqual(self.carried_stacks(destination, unrelated), ((0, 0, None), (iron, 5, 71)))
        self.assertFalse(pending.done())

        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
            request, ("CRAFTING_INPUT_CONTAINER", grid, 0, None), (container_events.PLAYER, destination, 4, 59),
        )]))
        reply = await pending
        self.assertEqual(reply.client_request_id.raw_id, request.client_request_id.raw_id)
        self.assertEqual(reply.result.name, "SUCCESS")
        self.assertEqual(self.carried_stacks(destination, unrelated), ((planks, 4, 59), (iron, 5, 71)))
        with self.assertRaisesRegex(ValueError, "no observed crafting ingredients"):
            await self.bot.craft_recipe_grid(recipe_id, destination, timeout=2)

    def two_result_catalog(self, *, reverse=False):
        b = self.b
        results = [
            b.SerializedNetworkItemInstanceDescriptor(id=420, stack_size=1, aux_value=2,
                                                      block_runtime_id=123, user_data_buffer=b"cake"),
            b.SerializedNetworkItemInstanceDescriptor(id=363, stack_size=3, user_data_buffer=b"bucket"),
        ]
        return b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
            recipe_id="minecraft:cake", net_id=3415, tag="crafting_table",
            ingredients=[b.SerializedRecipeIngredient(descriptor={"name": "minecraft:milk_bucket"}, stack_size=1)],
            results=results[::-1] if reverse else results,
        )])

    async def stage_two_result_recipe(self):
        b = self.b
        await self.deliver(
            b.ItemRegistryPacket(items=[
                b.ItemData(id=364, name="minecraft:milk_bucket"),
                b.ItemData(id=420, name="minecraft:cake"),
                b.ItemData(id=363, name="minecraft:bucket"),
            ]),
            self.two_result_catalog(),
            self.open_packet("WORKBENCH"),
            self.slot(32, self.item(1, 50, item_id=364), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
            self.slot(9, self.item(), inventory_id=b.ContainerID.INVENTORY),
            self.slot(10, self.item(), inventory_id=b.ContainerID.INVENTORY),
        )

    async def test_multiple_results_use_recipe_order_and_apply_each_receipt(self):
        await self.stage_two_result_recipe()
        operation = self.bot.craft_recipe_grid(3415, 10, additional_destination_slots=(9,))
        pending, request = await self.submit(operation)
        craft, results, consume, first, primary, second, extra = request.actions
        self.assertEqual((craft.recipe_net_id, craft.num_crafts), (3415, 1))
        self.assertEqual([
            (out.item_descriptor.full_name, out.item_descriptor.aux_value, out.stack_size,
             out.block_runtime_id, bytes(out.user_data_buffer)) for out in results.craft_results
        ], [("minecraft:cake", 2, 1, 123, b"cake"), ("minecraft:bucket", 0, 3, 0, b"bucket")])
        self.assertEqual((consume.amount, consume.source.slot, consume.source.net_id_variant), (1, 32, 50))
        self.assertEqual((first.results_index, second.results_index), (0, 1))
        for action, slot, count in ((primary, 10, 1), (extra, 9, 3)):
            self.assertEqual((action.amount, action.source.full_container_name.name.name, action.source.slot,
                              action.source.net_id_variant),
                             (count, "CREATED_OUTPUT_CONTAINER", 50, request.client_request_id.raw_id))
            self.assertEqual((action.destination.full_container_name.name.name, action.destination.slot,
                              action.destination.net_id_variant), ("INVENTORY_CONTAINER", slot, 0))
        self.assertEqual(self.carried_stacks(9, 10), ((0, 0, None), (0, 0, None)))

        await self.deliver(self.b.ItemStackResponsePacket(responses=[self.response(
            request, ("CRAFTING_INPUT_CONTAINER", 32, 0, None),
            ("INVENTORY_CONTAINER", 9, 3, 61), ("INVENTORY_CONTAINER", 10, 1, 60),
        )]))
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual(self.carried_stacks(9, 10), ((363, 3, 61), (420, 1, 60)))
        primary = self.bot.inventory_slots[10]
        self.assertEqual((primary.aux_value, primary.block_runtime_id, bytes(primary.user_data_buffer)),
                         (2, 123, b"cake"))
        self.assertEqual(self.bot._recipes._grid_slots[32].id, 0)

    def personal_grid_content(self, count=4):
        return self.b.InventoryContentPacket(inventory_id=self.b.ContainerID.PLAYER_ONLY_UI,
                                            slots=[self.item()] * (28 + count))

    async def stage_honey_recipe(self, *, automatic=False, bottles=1, grid_count=4, grid_before_open=False):
        b = self.b
        source = (self.slot(0, self.item(bottles, 3, item_id=728), inventory_id=b.ContainerID.INVENTORY)
                  if automatic else self.slot(28, self.item(1, 3, item_id=728), inventory_id=b.ContainerID.PLAYER_ONLY_UI))
        grid = (self.personal_grid_content(grid_count),) if automatic else ()
        await self.deliver(
            b.ItemRegistryPacket(items=[
                b.ItemData(id=728, name="minecraft:honey_bottle"),
                b.ItemData(id=419, name="minecraft:sugar"),
                b.ItemData(id=431, name="minecraft:glass_bottle"),
            ]),
            b.CraftingDataPacket(shaped_recipes=[b.ShapedRecipePayload(
                recipe_id="minecraft:honey_bottle_to_sugar", net_id=4241, tag="crafting_table",
                width=1, height=1,
                ingredients=[b.SerializedRecipeIngredient(descriptor={"name": "minecraft:honey_bottle"}, stack_size=1)],
                results=[b.SerializedNetworkItemInstanceDescriptor(id=419, stack_size=3),
                         b.SerializedNetworkItemInstanceDescriptor(id=431, stack_size=1)],
            )]),
            *(grid if grid_before_open else ()),
            self.open_packet("INVENTORY"),
            *(grid if not grid_before_open else ()),
            source,
            self.slot(9, self.item(), inventory_id=b.ContainerID.INVENTORY),
            self.slot(10, self.item(), inventory_id=b.ContainerID.INVENTORY),
        )

    async def test_auto_multiple_uses_one_request_and_protects_materials_and_destinations(self):
        await self.stage_honey_recipe(automatic=True, bottles=2)
        b = self.b
        operation = self.bot.craft_recipe_auto(4241, 9, additional_destination_slots=(10,))
        pending, request = await self.submit(operation)
        auto, results, consume, create_sugar, sugar, create_bottle, bottle = request.actions
        self.assertEqual(type(auto).__name__, "CraftRecipeAutoActionData")
        self.assertEqual((auto.recipe_net_id, auto.num_crafts), (4241, 1))
        self.assertEqual([(item.item_descriptor.full_name, item.stack_size) for item in results.craft_results],
                         [("minecraft:sugar", 3), ("minecraft:glass_bottle", 1)])
        self.assertEqual((consume.source.full_container_name.name.name, consume.source.slot,
                          consume.source.net_id_variant, consume.amount), (container_events.PLAYER, 0, 3, 1))
        for i, (create, place, slot, count) in enumerate(((create_sugar, sugar, 9, 3), (create_bottle, bottle, 10, 1))):
            self.assertEqual(create.results_index, i)
            self.assertEqual((place.source.slot, place.source.net_id_variant), (50, request.client_request_id.raw_id))
            self.assertEqual((place.destination.full_container_name.name.name, place.destination.slot, place.amount),
                             ("INVENTORY_CONTAINER", slot, count))
        sent = list(self.wire.sent)
        with self.assertRaises(RuntimeError):
            await self.bot.stage_crafting_ingredient(0, 28)
        self.assertEqual(self.wire.sent, sent)
        self.assertEqual(self.carried_stacks(0, 9, 10), ((728, 2, 3), (0, 0, None), (0, 0, None)))

        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
            request, (container_events.PLAYER, 0, 1, 3),
            ("INVENTORY_CONTAINER", 9, 3, 4), ("INVENTORY_CONTAINER", 10, 1, 5),
        )]))
        reply = await pending
        self.assertEqual((reply.result.name, reply.client_request_id.raw_id), ("SUCCESS", request.client_request_id.raw_id))
        self.assertEqual(self.carried_stacks(0, 9, 10), ((728, 1, 3), (419, 3, 4), (431, 1, 5)))

    async def test_auto_multiple_requires_each_grid_slot_to_be_observed_empty(self):
        await self.stage_honey_recipe(automatic=True, grid_count=3)
        craft = self.bot.craft_recipe_auto
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "observed empty personal crafting grid"):
            await craft(4241, 9, additional_destination_slots=(10,), timeout=0.1)
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(self.slot(31, self.item(), inventory_id=self.b.ContainerID.PLAYER_ONLY_UI))
        pending, request = await self.submit(craft(4241, 9, additional_destination_slots=(10,)))
        await self.deliver(self.b.ItemStackResponsePacket(responses=[self.response(request)]))
        self.assertEqual((await pending).result.name, "SUCCESS")

    async def test_auto_multiple_uses_initial_grid_evidence_once_and_reobserves_after_boundaries(self):
        await self.stage_honey_recipe(automatic=True, grid_before_open=True)
        b = self.b
        craft = self.bot.craft_recipe_auto

        async def accept_rejection():
            pending, request = await self.submit(craft(4241, 9, additional_destination_slots=(10,)))
            await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                client_request_id=request.client_request_id, result=b.ItemStackNetResult.ERROR,
            )]))
            self.assertEqual((await pending).result.name, "ERROR")

        await accept_rejection()
        window = self.bot.open_window
        await self.deliver(b.ContainerClosePacket(container_id=window.container_id, container_type=b.ContainerType.INVENTORY),
                           self.open_packet("INVENTORY"))
        self.assertIsNot(self.bot.open_window, window)
        with self.assertRaisesRegex(RuntimeError, "observed empty personal crafting grid"):
            await craft(4241, 9, additional_destination_slots=(10,), timeout=0.1)
        await self.deliver(self.personal_grid_content())
        await accept_rejection()

        loading, release = asyncio.Event(), asyncio.Event()
        send = self.bot.packets.send

        async def hold_loading_screen(packet, **kwargs):
            if isinstance(packet, b.ServerboundLoadingScreenPacket):
                loading.set()
                await release.wait()
            await send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", new=hold_loading_screen):
            changing = asyncio.create_task(self.deliver(
                b.ChangeDimensionPacket(dimension_id=1, loading_screen_id=6), b.PlayerActionPacket(
                    runtime_id=self.bot.player_id, action=b.PlayerActionType.CHANGE_DIMENSION_ACK,
                ), self.open_packet("INVENTORY"),
            ))
            try:
                await asyncio.wait_for(loading.wait(), 1)
                with self.assertRaisesRegex(RuntimeError, "crafting window changed"):
                    await craft(4241, 9, additional_destination_slots=(10,), timeout=0.1)
            finally:
                release.set()
                await changing
        with self.assertRaisesRegex(RuntimeError, "observed empty personal crafting grid"):
            await craft(4241, 9, additional_destination_slots=(10,), timeout=0.1)
        await self.deliver(self.personal_grid_content())
        await accept_rejection()

    async def test_auto_multiple_returns_duplicate_verdict_error_and_preserves_newer_slots(self):
        await self.stage_honey_recipe(automatic=True)
        b = self.b
        pending, request = await self.submit(self.bot.craft_recipe_auto(4241, 9, additional_destination_slots=(10,),
                                                                       timeout=0.2))
        await self.deliver(self.slot(9, self.item(1, 72), inventory_id=b.ContainerID.INVENTORY),
                           self.slot(10, self.item(), inventory_id=b.ContainerID.INVENTORY))
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(request), self.response(request)]))
        with self.assertRaisesRegex(ValueError, "duplicate verdict"):
            await pending
        self.assertNotIn(0, self.bot.inventory_slots)
        self.assertEqual(self.carried_stacks(9, 10), ((17, 1, 72), (0, 0, None)))

    async def test_auto_multiple_preserves_decode_failure_and_invalidates_unobserved_slots(self):
        await self.stage_honey_recipe(automatic=True)
        b = self.b
        pending, _ = await self.submit(self.bot.craft_recipe_auto(4241, 9, additional_destination_slots=(10,), timeout=0.2))
        malformed = RawPacket(b.ItemStackResponsePacket.ID, b"\x01")
        self.wire.incoming.put_nowait(write_batch([malformed]))
        with self.assertRaisesRegex(ValueError, "could not decode item-stack response") as failed:
            await pending
        self.assertIsNotNone(failed.exception.__cause__)
        self.assertTrue({0, 9, 10}.isdisjoint(self.bot.inventory_slots))
        await self.deliver(self.slot(0, self.item(1, 42, item_id=728), inventory_id=b.ContainerID.INVENTORY),
                           self.slot(9, self.item(), inventory_id=b.ContainerID.INVENTORY),
                           self.slot(10, self.item(), inventory_id=b.ContainerID.INVENTORY))
        sent = list(self.wire.sent)
        craft = self.bot.craft_recipe_auto
        with self.assertRaisesRegex(RuntimeError, "observed empty personal crafting grid"):
            await craft(4241, 9, additional_destination_slots=(10,))
        self.assertEqual(self.wire.sent, sent)
        await self.deliver(self.personal_grid_content())
        pending, request = await self.submit(craft(4241, 9, additional_destination_slots=(10,)))
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(request)]))
        self.assertEqual((await pending).result.name, "SUCCESS")

    async def test_auto_multiple_preserves_disconnect_error_and_newer_slots(self):
        await self.stage_honey_recipe(automatic=True)
        b = self.b
        pending, _ = await self.submit(self.bot.craft_recipe_auto(4241, 9, additional_destination_slots=(10,), timeout=0.2))
        await self.deliver(self.slot(9, self.item(1, 71), inventory_id=b.ContainerID.INVENTORY))
        self.wire.push(b.DisconnectPacket())
        with self.assertRaisesRegex(ConnectionError, "connection ended before an item-stack verdict"):
            await pending
        self.assertEqual(self.carried_stacks(9), ((17, 1, 71),))
        self.assertTrue({0, 10}.isdisjoint(self.bot.inventory_slots))

    async def test_auto_multiple_requires_fresh_empty_evidence_after_incomplete_stage_receipt(self):
        await self.stage_honey_recipe(automatic=True)
        b = self.b
        await self.deliver(self.slot(1, self.item(1, 75), inventory_id=b.ContainerID.INVENTORY))
        stage, request = await self.submit(self.bot.stage_crafting_ingredient(1, 31))
        craft = self.bot.craft_recipe_auto
        sent = list(self.wire.sent)
        with self.assertRaisesRegex(RuntimeError, "observed empty personal crafting grid"):
            await craft(4241, 9, additional_destination_slots=(10,))
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(request, (container_events.PLAYER, 1, 0, None))]))
        self.assertEqual((await stage).result.name, "SUCCESS")
        with self.assertRaisesRegex(RuntimeError, "observed empty personal crafting grid"):
            await craft(4241, 9, additional_destination_slots=(10,))
        self.assertEqual(self.wire.sent, sent)

        await self.deliver(self.slot(31, self.item(), inventory_id=b.ContainerID.PLAYER_ONLY_UI))
        pending, request = await self.submit(craft(4241, 9, additional_destination_slots=(10,)))
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(request)]))
        self.assertEqual((await pending).result.name, "SUCCESS")

    async def test_auto_multiple_requires_one_personal_craft_and_explicit_empty_slots(self):
        await self.stage_honey_recipe(automatic=True)
        b = self.b
        craft = self.bot.craft_recipe_auto
        sent = list(self.wire.sent)
        for extra, times, message in (
            ((), 1, "one destination slot per recipe result"),
            ((9,), 1, "distinct"),
            ((0,), 1, "observed empty"),
            ((12,), 1, "observed empty"),
            ((36,), 1, "main inventory slots"),
            ((10,), 2, "one craft"),
        ):
            with self.subTest(extra=extra, times=times), self.assertRaisesRegex(ValueError, message):
                await craft(4241, 9, additional_destination_slots=extra, times=times)
        with self.assertRaises(KeyError):
            await craft("missing_recipe", 9, additional_destination_slots=(10,))
        with patch.object(self.bot.protocol, "number", 2193), self.assertRaisesRegex(ValueError, "protocol 2225"):
            await craft(4241, 9, additional_destination_slots=(10,))
        await self.deliver(self.open_packet("WORKBENCH"))
        with self.assertRaisesRegex(ValueError, "open inventory screen"):
            await craft(4241, 9, additional_destination_slots=(10,))
        await self.deliver(self.open_packet("INVENTORY"), self.slot(29, self.item(1, 41),
                                                                 inventory_id=b.ContainerID.PLAYER_ONLY_UI))
        with self.assertRaisesRegex(RuntimeError, "empty personal crafting grid"):
            await craft(4241, 9, additional_destination_slots=(10,))
        self.assertEqual(self.wire.sent, sent)

    async def test_auto_multiple_rechecks_window_materials_destinations_and_announcements_at_write(self):
        b = self.b
        for change, message in (
            (self.open_packet("INVENTORY", inventory_id=6), "crafting window changed"),
            (self.slot(29, self.item(1, 72), inventory_id=b.ContainerID.PLAYER_ONLY_UI), "empty personal crafting grid"),
            (self.slot(0, self.item(1, 72, item_id=728), inventory_id=b.ContainerID.INVENTORY), "changed before submission"),
            (self.slot(10, self.item(1, 72), inventory_id=b.ContainerID.INVENTORY), "changed before submission"),
            (b.CraftingDataPacket(clear_recipes=True), "recipe changed before submission"),
        ):
            with self.subTest(message=message):
                await self.stage_honey_recipe(automatic=True)
                sent = list(self.wire.sent)
                waiting, release = asyncio.Event(), asyncio.Event()
                native_send = self.bot.packets.send

                async def stall(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        waiting.set()
                        await release.wait()
                    await native_send(packet, **kwargs)

                with patch.object(self.bot.packets, "send", new=stall):
                    task = asyncio.create_task(self.bot.craft_recipe_auto(4241, 9, additional_destination_slots=(10,)))
                    try:
                        await asyncio.wait_for(waiting.wait(), 1)
                        await self.deliver(change)
                    finally:
                        release.set()
                    with self.assertRaisesRegex(RuntimeError, message):
                        await task
                self.assertEqual(self.wire.sent, sent)

    async def test_auto_multiple_preserves_later_slots_and_retires_unknown_corrections(self):
        await self.stage_honey_recipe(automatic=True)
        b = self.b
        craft = self.bot.craft_recipe_auto
        task, request = await self.submit(craft(4241, 9, additional_destination_slots=(10,)))
        await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.ERROR,
        )]))
        self.assertEqual((await task).result.name, "ERROR")
        self.assertEqual(self.carried_stacks(0, 9, 10), ((728, 1, 3), (0, 0, None), (0, 0, None)))

        task, request = await self.submit(craft(4241, 9, additional_destination_slots=(10,)))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        original = self.bot.open_window
        await self.deliver(b.ContainerClosePacket(container_id=original.container_id, container_type=b.ContainerType.INVENTORY),
                           self.open_packet("INVENTORY"), self.slot(28, self.item(1, 77), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
                           self.slot(0, self.item(1, 78, item_id=728), inventory_id=b.ContainerID.INVENTORY))
        self.assertIsNot(self.bot.open_window, original)
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
            request, (container_events.PLAYER, 0, 0, None), ("INVENTORY_CONTAINER", 9, 3, 4),
        )]))
        self.assertEqual(self.carried_stacks(0, 9), ((728, 1, 78), (419, 3, 4)))
        self.assertNotIn(10, self.bot.inventory_slots)
        self.assertEqual(self.bot._recipes._grid_slots[28].net_id_variant, 77)
        self.assertFalse(self.bot._inventory._slot_observers)
        with self.assertRaisesRegex(RuntimeError, "inventory count is not current"):
            await self.bot.wait_for_inventory_item_count(431, 1, timeout=1)

    async def test_personal_grid_craft_requires_confirmed_destinations_and_applies_both_results(self):
        await self.stage_honey_recipe()
        b = self.b
        await self.deliver(self.slot(11, self.item(1, 6), inventory_id=b.ContainerID.INVENTORY))
        sent = list(self.wire.sent)
        for destination in (11, 12):  # Occupied and unknown.
            with self.subTest(destination=destination), self.assertRaisesRegex(ValueError, "observed empty"):
                await self.bot.craft_recipe_grid(4241, 9, additional_destination_slots=(destination,))
        self.assertEqual(self.wire.sent, sent)

        pending, request = await self.submit(self.bot.craft_recipe_grid(4241, 9, additional_destination_slots=(10,)))
        _, results, consume, _, sugar, _, bottle = request.actions
        self.assertEqual([out.item_descriptor.full_name for out in results.craft_results],
                         ["minecraft:sugar", "minecraft:glass_bottle"])
        self.assertEqual((consume.source.slot, consume.source.net_id_variant, consume.amount), (28, 3, 1))
        self.assertEqual([(action.destination.slot, action.amount) for action in (sugar, bottle)], [(9, 3), (10, 1)])
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
            request, ("CRAFTING_INPUT_CONTAINER", 28, 0, None),
            ("INVENTORY_CONTAINER", 9, 3, 4), ("INVENTORY_CONTAINER", 10, 1, 5),
        )]))
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual(self.carried_stacks(9, 10), ((419, 3, 4), (431, 1, 5)))
        self.assertEqual(self.bot._recipes._grid_slots[28].id, 0)

    async def test_personal_grid_craft_receipt_leaves_reopened_grid_intact(self):
        await self.stage_honey_recipe()
        b = self.b
        original = self.bot.open_window
        pending, request = await self.submit(self.bot.craft_recipe_grid(4241, 9, additional_destination_slots=(10,)))
        await self.deliver(
            b.ContainerClosePacket(container_id=original.container_id, container_type=b.ContainerType.INVENTORY),
            self.open_packet("INVENTORY"),
            self.slot(28, self.item(1, 6, item_id=728), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
        )
        self.assertEqual(self.bot.open_window, original)
        self.assertIsNot(self.bot.open_window, original)
        await self.deliver(b.ItemStackResponsePacket(responses=[self.response(
            request, ("CRAFTING_INPUT_CONTAINER", 28, 0, None),
            ("INVENTORY_CONTAINER", 9, 3, 4), ("INVENTORY_CONTAINER", 10, 1, 5),
        )]))
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual(self.carried_stacks(9, 10), ((419, 3, 4), (431, 1, 5)))
        self.assertEqual(self.bot._recipes._grid_slots[28].net_id_variant, 6)

    async def test_invalid_multi_result_destinations_do_not_send(self):
        await self.stage_two_result_recipe()
        await self.deliver(self.slot(11, self.item(1, 60, item_id=17), inventory_id=self.b.ContainerID.INVENTORY))
        sent = list(self.wire.sent)
        for extra, times, message in (
            ((), 1, "one destination slot per recipe result"),
            ((10, 11), 1, "one destination slot per recipe result"),
            ((9,), 1, "distinct"),
            ((11,), 1, "observed empty"),
            ((12,), 1, "observed empty"),
            ((36,), 1, "main inventory slots"),
            ((10,), 2, "one craft in an open inventory screen or workbench"),
        ):
            with self.subTest(extra=extra, times=times):
                with self.assertRaisesRegex(ValueError, message):
                    await self.bot.craft_recipe_grid(3415, 9, additional_destination_slots=extra, times=times)
        self.assertEqual(self.wire.sent, sent)

    async def test_multi_result_craft_rechecks_window_grid_and_destinations_before_writing(self):
        b = self.b
        for change, error in (
            (self.open_packet("WORKBENCH", inventory_id=6), "crafting window changed"),
            (self.slot(33, self.item(1, 61), inventory_id=b.ContainerID.PLAYER_ONLY_UI), "crafting inputs changed"),
            (self.slot(10, self.item(1, 61), inventory_id=b.ContainerID.INVENTORY), "confirmed empty"),
            (b.CraftingDataPacket(clear_recipes=True), "recipe changed before submission"),
            (self.two_result_catalog(reverse=True), "recipe changed before submission"),
        ):
            with self.subTest(change=type(change).__name__, error=error):
                await self.stage_two_result_recipe()
                sent = list(self.wire.sent)
                waiting, release = asyncio.Event(), asyncio.Event()
                send = self.bot.packets.send

                async def stall_request(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        waiting.set()
                        await release.wait()
                        await send(packet, **kwargs)
                        self.fail("the changed state did not prevent the craft write")
                    await send(packet, **kwargs)

                with patch.object(self.bot.packets, "send", new=stall_request):
                    task = asyncio.create_task(self.bot.craft_recipe_grid(
                        3415, 9, additional_destination_slots=(10,), timeout=1,
                    ))
                    try:
                        await asyncio.wait_for(waiting.wait(), 1)
                        await self.deliver(change)
                    finally:
                        release.set()
                    with self.assertRaisesRegex(RuntimeError, error):
                        await task
                self.assertEqual(self.wire.sent, sent)

    async def test_multi_result_rejection_and_late_success_keep_server_observations(self):
        await self.stage_two_result_recipe()
        b = self.b
        operation = self.bot.craft_recipe_grid
        pending, request = await self.submit(operation(3415, 9, additional_destination_slots=(10,)))
        await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.ERROR,
        )]))
        self.assertEqual((await pending).result.name, "ERROR")
        self.assertEqual(self.carried_stacks(9, 10), ((0, 0, None), (0, 0, None)))
        self.assertEqual(self.bot._recipes._grid_slots[32].net_id_variant, 50)
        self.assertFalse(self.bot._inventory._slot_observers)

        pending, request = await self.submit(operation(3415, 9, additional_destination_slots=(10,)))
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(self.carried_stacks(9, 10), ((0, 0, None), (0, 0, None)))
        await self.deliver(
            self.slot(9, self.item(2, 70, item_id=17), inventory_id=b.ContainerID.INVENTORY),
            self.slot(32, self.item(1, 71, item_id=18), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
            b.ItemStackResponsePacket(responses=[self.response(
                request, ("CRAFTING_INPUT_CONTAINER", 32, 0, None),
                ("INVENTORY_CONTAINER", 9, 1, 60), ("INVENTORY_CONTAINER", 10, 3, 61),
            )]),
        )
        self.assertEqual(self.carried_stacks(9, 10), ((17, 2, 70), (363, 3, 61)))
        self.assertEqual(self.bot._recipes._grid_slots[32].net_id_variant, 71)
        self.assertFalse(self.bot._inventory._slot_observers)
        self.assertEqual(sum(isinstance(packet, b.ItemStackRequestPacket) for packet in self.wire.sent), 2)

    async def test_identical_inventory_and_ui_reports_do_not_supersede_craft_reply(self):
        await self.stage_two_result_recipe()
        b = self.b
        pending, request = await self.submit(self.bot.craft_recipe_grid(3415, 9, additional_destination_slots=(10,)))
        await self.deliver(
            b.InventoryContentPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI,
                                     slots=[self.item()] * 32 + [self.item(1, 50, item_id=364)]),
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[self.item()] * 11),
            b.ItemStackResponsePacket(responses=[self.response(
                request, ("CRAFTING_INPUT_CONTAINER", 32, 0, None),
                ("INVENTORY_CONTAINER", 9, 1, 60), ("INVENTORY_CONTAINER", 10, 3, 61),
            )]),
        )
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual(self.carried_stacks(9, 10), ((420, 1, 60), (363, 3, 61)))
        self.assertEqual(self.bot._recipes._grid_slots[32].id, 0)

    async def test_observed_change_and_restore_supersede_craft_reply(self):
        await self.stage_two_result_recipe()
        b = self.b
        pending, request = await self.submit(self.bot.craft_recipe_grid(3415, 9, additional_destination_slots=(10,)))
        await self.deliver(
            self.slot(32, self.item(1, 71), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
            self.slot(9, self.item(1, 70), inventory_id=b.ContainerID.INVENTORY),
        )
        await self.deliver(
            self.slot(32, self.item(1, 50, item_id=364), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
            self.slot(9, self.item(), inventory_id=b.ContainerID.INVENTORY),
            b.ItemStackResponsePacket(responses=[self.response(
                request, ("CRAFTING_INPUT_CONTAINER", 32, 0, None),
                ("INVENTORY_CONTAINER", 9, 1, 60), ("INVENTORY_CONTAINER", 10, 3, 61),
            )]),
        )
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual(self.carried_stacks(9, 10), ((0, 0, None), (363, 3, 61)))
        self.assertEqual(self.bot._recipes._grid_slots[32].net_id_variant, 50)

    async def test_incomplete_or_conflicting_craft_reply_invalidates_only_ambiguous_slots(self):
        b = self.b
        for conflicts in (False, True):
            with self.subTest(conflicts=conflicts):
                await self.stage_two_result_recipe()
                await self.deliver(self.slot(33, self.item(1, 51, item_id=364),
                                             inventory_id=b.ContainerID.PLAYER_ONLY_UI))
                craft = self.bot.craft_recipe_grid
                pending, request = await self.submit(craft(3415, 9, additional_destination_slots=(10,)))
                corrections = [
                    ("CRAFTING_INPUT_CONTAINER", 33, 0, None),
                    ("INVENTORY_CONTAINER", 10, 3, 61),
                ]
                if conflicts:
                    corrections.extend((
                        ("CRAFTING_INPUT_CONTAINER", 32, 0, None),
                        ("CRAFTING_INPUT_CONTAINER", 32, 1, 50),
                        ("INVENTORY_CONTAINER", 9, 1, 60), ("INVENTORY_CONTAINER", 9, 1, 62),
                        ("INVENTORY_CONTAINER", 10, 3, 61),
                    ))
                await self.deliver(b.ItemStackResponsePacket(responses=[self.response(request, *corrections)]))
                self.assertEqual((await pending).result.name, "SUCCESS")
                self.assertNotIn(32, self.bot._recipes._grid_slots)
                self.assertEqual(self.bot._recipes._grid_slots[33].id, 0)
                self.assertNotIn(9, self.bot.inventory_slots)
                self.assertEqual(self.carried_stacks(10), ((363, 3, 61),))
                with self.assertRaisesRegex(RuntimeError, "inventory count is not current"):
                    await self.bot.wait_for_inventory_item_count(420, 1, timeout=1)

                await self.deliver(
                    self.slot(33, self.item(1, 71), inventory_id=b.ContainerID.PLAYER_ONLY_UI),
                    self.slot(9, self.item(), inventory_id=b.ContainerID.INVENTORY),
                    self.slot(10, self.item(), inventory_id=b.ContainerID.INVENTORY),
                )
                sent = list(self.wire.sent)
                with self.assertRaisesRegex(RuntimeError, "unconfirmed crafting inputs"):
                    await craft(3415, 9, additional_destination_slots=(10,))
                self.assertEqual(self.wire.sent, sent)
                await self.deliver(self.slot(32, self.item(), inventory_id=b.ContainerID.PLAYER_ONLY_UI))
                pending, recovered = await self.submit(craft(3415, 9, additional_destination_slots=(10,)))
                consumes = [action.source.slot for action in recovered.actions
                            if isinstance(action, b.ItemStackRequestCereal.ConsumeActionData)]
                self.assertEqual(consumes, [33])
                await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                    client_request_id=recovered.client_request_id, result=b.ItemStackNetResult.ERROR,
                )]))
                self.assertEqual((await pending).result.name, "ERROR")
