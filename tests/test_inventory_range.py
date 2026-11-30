"""Player inventory range transfers through the public API and real packet dispatch."""

import asyncio
import unittest
from unittest.mock import patch

from endpilot import Bot, HeldItemStack, transfer_inventory_range
from endpilot.blocks import _catalog
import test_inventory_slot_events as slot_events
from test_scheduled_input import ManualClock, Wire


_PAPER = 389
_NAMED = b"\x01fixture-paper-tag\x00"
_NORTH_CHEST = 3162850062
_STORAGE_WINDOWS = (
    ("CONTAINER", "minecraft:chest", 27),
    ("FURNACE", "minecraft:furnace", 3),
    ("SMOKER", "minecraft:smoker", 3),
    ("BLAST_FURNACE", "minecraft:blast_furnace", 3),
    ("BREWING_STAND", "minecraft:brewing_stand", 5),
)


class InventoryRangeTests(unittest.IsolatedAsyncioTestCase):
    deliver = slot_events.InventorySlotEventsTests.deliver
    content = slot_events.InventorySlotEventsTests.content
    slot = slot_events.InventorySlotEventsTests.slot
    verdict = slot_events.InventorySlotEventsTests.verdict
    cancel = staticmethod(slot_events.InventorySlotEventsTests.cancel)

    async def asyncSetUp(self):
        self.enterContext(ManualClock().patch_scheduler())
        self.bot = Bot("InvRangeTest", protocol=2225)
        self.addAsyncCleanup(self.bot.close)
        self.b = b = self.bot.protocol.binding
        self.wire = Wire(self.bot.protocol)
        self.wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        self.wire.push(b.StartGamePacket(runtime_id=7, entity_id=17, block_network_ids_are_hashes=True))
        self.wire.push(b.ItemRegistryPacket(items=[b.ItemData(id=_PAPER, name="minecraft:paper")]))
        self.wire.push(b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        with (patch("endpilot.transport.nethernet.connect", return_value=self.wire),
              patch("endpilot.login.matches_vanilla_palette", return_value=True)):
            await self.bot.join_nethernet("http://127.0.0.1:19132")

    def paper(self, count=0, net_id=None, *, data=b""):
        return self.b.SerializedNetworkItemStackDescriptor(
            id=_PAPER if count else 0, stack_size=count, net_id_variant=net_id, user_data_buffer=data,
        )

    def window(self, kind="INVENTORY"):
        b = self.b
        return b.ContainerOpenPacket(container_id=7, type=b.ContainerType[kind], pos=b.BlockPos(x=0, y=0, z=0),
                                     entity_unique_id=-1)

    async def seed(self, *, open_window=True, **indices):
        items = [self.paper() for _ in range(36)]
        for name, descriptor in indices.items():
            items[int(name.removeprefix("slot"))] = descriptor
        packets = ([self.window()] if open_window else []) + [self.content(*items)]
        await self.deliver(*packets)

    def chest_contents(self, width=27):
        return self.b.InventoryContentPacket(inventory_id=7, slots=[self.paper(2, 89), *[self.paper()] * (width - 1)])

    async def open_attached(self, kind, name, width, *, entity=-1, mode="SURVIVAL"):
        b = self.b
        opening = self.window(kind)
        opening.entity_unique_id = entity
        palette, by_hash = _catalog()
        runtime_id = _NORTH_CHEST if name == "minecraft:chest" else next(
            key for key, index in by_hash.items() if palette[index] is not None and palette[index].name == name)
        await self.deliver(b.SetPlayerGameTypePacket(player_game_type=b.GameType[mode]),
                           b.UpdateBlockPacket(pos=opening.pos, runtime_id=runtime_id, layer=0),
                           opening, self.chest_contents(width),
                           b.InventoryContentPacket(inventory_id=124, slots=[self.paper()]))

    async def open_chest(self, *, width=27, entity=-1, mode="SURVIVAL"):
        await self.open_attached("CONTAINER", "minecraft:chest", width, entity=entity, mode=mode)

    @property
    def requests(self):
        return [packet.requests[0] for packet in self.wire.sent if isinstance(packet, self.b.ItemStackRequestPacket)]

    async def request(self, index=0):
        async with asyncio.timeout(2):
            while len(self.requests) <= index:
                await asyncio.sleep(0)
        return self.requests[index]

    def start(self, *, count=1, source=range(9, 10), destination=range(18, 19), match=None):
        task = asyncio.create_task(transfer_inventory_range(
            self.bot, item="minecraft:paper", count=count, source_slots=source, destination_slots=destination,
            match=match,
        ))
        self.addAsyncCleanup(self.cancel, task)
        return task

    async def correct(self, request, *adjustments):
        await self.deliver(self.b.ItemStackResponsePacket(responses=[self.verdict(request, *adjustments)]))

    def pause_range_send(self):
        entered, release = asyncio.Event(), asyncio.Event()
        send = self.bot.packets.send

        async def pause(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket) and kwargs.get("_before_send") is not None:
                entered.set()
                await release.wait()
            return await send(packet, **kwargs)

        self.enterContext(patch.object(self.bot.packets, "send", pause))
        return entered, release

    async def test_selects_plain_paper_fills_then_splits_and_counts_actual_66_of_70(self):
        await self.seed(slot9=self.paper(7, 20), slot10=self.paper(64, 21), slot11=self.paper(5, 22, data=_NAMED),
                        slot18=self.paper(62, 23), slot20=self.paper(6, 24, data=_NAMED), slot21=self.paper(60, 25))

        def plain(stack):
            self.assertIsInstance(stack, HeldItemStack)
            return not stack.user_data_buffer

        moving = self.start(count=70, source=range(9, 12), destination=range(18, 21), match=plain)
        for i, (origin, target, request_amount, before, after) in enumerate((
            (9, 18, 2, (9, 6, 20), (18, 63, 23)),  # SUCCESS confirms just one.
            (9, 18, 1, (9, 5, 20), (18, 64, 23)),
            (9, 19, 5, (9, 0, 0), (19, 5, 26)),
            (10, 19, 59, (10, 5, 21), (19, 64, 26)),
        )):
            request = await self.request(i)
            action, = request.actions
            self.assertEqual((action.source.slot, action.destination.slot, action.amount), (origin, target, request_amount))
            self.assertEqual(action.source.full_container_name.name.name, "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER")
            self.assertEqual(action.destination.full_container_name.name.name, "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER")
            await self.correct(request, before, after)
        result = await moving
        self.assertEqual((result.confirmed_count, result.stop_reason), (66, "destination_full"))
        self.assertEqual([step.confirmed for step in result.steps], [1, 1, 5, 59])
        self.assertEqual(len(self.requests), 4)
        slots = self.bot.inventory_slots
        self.assertEqual([(slots[i].stack_size, bytes(slots[i].user_data_buffer)) for i in (11, 20, 21)],
                         [(5, _NAMED), (6, _NAMED), (60, b"")])

    async def test_default_keeps_variants_separate_and_prefers_the_compatible_later_slot(self):
        await self.seed(slot9=self.paper(2, 20, data=_NAMED), slot19=self.paper(3, 21, data=_NAMED),
                        slot20=self.paper(8, 22))
        moving = self.start(count=2, destination=range(18, 21))
        request = await self.request()
        self.assertEqual(request.actions[0].destination.slot, 19)
        await self.correct(request, (9, 0, 0), (19, 5, 21))
        self.assertEqual((await moving).confirmed_count, 2)
        self.assertEqual(bytes(self.bot.inventory_slots[19].user_data_buffer), _NAMED)
        self.assertEqual(self.bot.inventory_slots[20].stack_size, 8)

    async def test_requires_inventory_window_and_keeps_unknown_destination_unknown(self):
        await self.seed(open_window=False, slot9=self.paper(2, 20))
        with self.assertRaisesRegex(RuntimeError, "open the player inventory"):
            await self.start()
        await self.deliver(self.window(), self.content(*(self.paper() for _ in range(9)), self.paper(2, 20)))
        result = await self.start()
        self.assertEqual(result.stop_reason, "unobserved")
        self.assertEqual(self.requests, [])

    async def test_open_storage_or_workstation_range_merges_then_splits_in_main_inventory(self):
        for layout in _STORAGE_WINDOWS:
            with self.subTest(kind=layout[0]):
                await self.check_main_range_order(layout)

    async def check_main_range_order(self, layout):
        await self.seed(open_window=False, slot20=self.paper(10, 20), slot21=self.paper(2, 21),
                        slot22=self.paper(7, 22), slot23=self.paper(61, 23))
        await self.open_attached(*layout)
        window, box, cursor = self.bot.open_window, self.bot.container_slots, self.bot.last_cursor_observation
        self.assertEqual(cursor.count, 0)
        moving = self.start(count=5, source=range(20, 22), destination=range(23, 25))
        for index, (target, amount, source_after, target_after, net_id) in enumerate(
                ((23, 3, 7, 64, 23), (24, 2, 5, 2, 24)), start=len(self.requests)):
            request = await self.request(index)
            action, = request.actions
            self.assertEqual((action.source.slot, action.destination.slot, action.amount), (20, target, amount))
            self.assertEqual((int(action.source.full_container_name.name), int(action.destination.full_container_name.name)), (12, 12))
            await self.correct(request, (20, source_after, 20), (target, target_after, net_id))
        result = await moving
        self.assertEqual((result.confirmed_count, result.stop_reason), (5, "complete"))
        self.assertEqual([step.confirmed for step in result.steps], [3, 2])
        self.assertIs(self.bot.open_window, window)
        self.assertEqual(self.bot.container_slots, box)
        self.assertEqual(self.bot.last_cursor_observation, cursor)
        self.assertEqual(self.bot.inventory_slots[22].stack_size, 7)

    async def test_main_range_requires_a_current_complete_survival_layout(self):
        await self.seed(open_window=False, slot9=self.paper(3, 20))
        for name, width, options in (("minecraft:brewing_stand", 4, {}), ("minecraft:anvil", 5, {}),
                                     ("minecraft:brewing_stand", 5, {"entity": 31}),
                                     ("minecraft:brewing_stand", 5, {"mode": "CREATIVE"})):
            with self.subTest(name=name, width=width, options=options):
                await self.open_attached("BREWING_STAND", name, width, **options)
                with self.assertRaisesRegex(RuntimeError, "open the player inventory"):
                    await self.start()
                self.assertEqual(self.requests, [])
        for layout in ({"width": 26}, {"width": 54}, {"entity": 31}, {"mode": "CREATIVE"}):
            with self.subTest(layout=layout):
                await self.open_chest(**layout)
                with self.assertRaisesRegex(RuntimeError, "open the player inventory"):
                    await self.start()
                self.assertEqual(self.requests, [])

    async def test_open_storage_or_workstation_range_preserves_confirmed_prefix_when_authority_expires(self):
        for layout in (_STORAGE_WINDOWS[0], _STORAGE_WINDOWS[-1]):
            for change in ("close", "reopen", "resize", "mode"):
                with self.subTest(kind=layout[0], change=change):
                    await self.check_main_range_authority(layout, change)

    async def check_main_range_authority(self, layout, change):
        b = self.b
        kind, _, width = layout
        await self.seed(open_window=False, slot20=self.paper(10, 20), slot23=self.paper(61, 23))
        await self.open_attached(*layout)
        before = len(self.requests)
        entered, release = asyncio.Event(), asyncio.Event()
        send = self.bot.packets.send

        async def pause_second(packet, **kwargs):
            if isinstance(packet, b.ItemStackRequestPacket) and len(self.requests) == before + 1:
                entered.set()
                await release.wait()
            return await send(packet, **kwargs)

        with patch.object(self.bot.packets, "send", pause_second):
            moving = self.start(count=5, source=range(20, 22), destination=range(23, 25))
            await self.correct(await self.request(before), (20, 7, 20), (23, 64, 23))
            await asyncio.wait_for(entered.wait(), 2)
            if change in ("close", "reopen"):
                closing = asyncio.create_task(self.bot.close_container())
                self.addAsyncCleanup(self.cancel, closing)
                async with asyncio.timeout(2):
                    while not isinstance(self.wire.sent[-1], b.ContainerClosePacket):
                        await asyncio.sleep(0)
                await self.deliver(b.ContainerClosePacket(container_id=7, container_type=b.ContainerType[kind]))
                await closing
                if change == "reopen":
                    await self.open_attached(*layout)
            elif change == "resize":
                await self.deliver(self.chest_contents(width - 1), self.chest_contents(width))
            else:
                await self.deliver(b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE),
                                   b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL))
            release.set()
            result = await moving

        self.assertEqual((result.confirmed_count, result.stop_reason, len(result.steps)), (3, "window_changed", 1))
        self.assertEqual(len(self.requests), before + 1)
        self.assertEqual(self.bot.inventory_slots[24].stack_size, 0)

    async def test_late_chest_range_receipt_keeps_new_window_and_main_observations(self):
        await self.seed(open_window=False, slot9=self.paper(4, 20))
        await self.open_chest()
        old = self.bot.open_window
        moving = self.start(count=3)
        request = await self.request()
        await self.open_chest()
        await self.seed(open_window=False, slot9=self.paper(8, 41, data=_NAMED), slot18=self.paper(2, 42, data=_NAMED))
        window, box = self.bot.open_window, self.bot.container_slots
        self.assertIsNot(window, old)
        self.assertEqual(window.container_id, old.container_id)
        await self.correct(request, (9, 1, 20), (18, 3, 21))
        result = await moving
        self.assertEqual((result.confirmed_count, result.stop_reason), (0, "window_changed"))
        step, = result.steps
        self.assertEqual((step.request_id, step.verdict, step.confirmed), (int(request.client_request_id.raw_id), "SUCCESS", None))
        self.assertIs(self.bot.open_window, window)
        self.assertEqual(self.bot.container_slots, box)
        self.assertEqual(self.bot.inventory_slots[9].net_id_variant, 41)
        self.assertEqual(self.bot.inventory_slots[18].net_id_variant, 42)
        self.assertEqual(len(self.requests), 1)

    async def test_same_batch_close_preserves_only_corrections_applied_while_the_window_was_current(self):
        b = self.b
        for layout in (None, _STORAGE_WINDOWS[0], _STORAGE_WINDOWS[-1]):
            kind = "INVENTORY" if layout is None else layout[0]
            for case in ("verdict_first", "close_first", "single_endpoint"):
                with self.subTest(kind=kind, case=case):
                    await self.seed(open_window=layout is None, slot9=self.paper(8, 20),
                                    slot18=self.paper(61, 21))
                    if layout is not None:
                        await self.open_attached(*layout)
                    before = len(self.requests)
                    moving = self.start(count=5, destination=range(18, 20))
                    request = await self.request(before)
                    self.assertEqual(request.actions[0].amount, 3)
                    corrections = [(18, 63, 21)]
                    if case != "single_endpoint":
                        corrections.append((9, 6, 20))
                    verdict = b.ItemStackResponsePacket(responses=[self.verdict(request, *corrections)])
                    close = b.ContainerClosePacket(container_id=7, container_type=b.ContainerType[kind])
                    await self.deliver(*((close, verdict) if case == "close_first" else (verdict, close)))

                    result = await moving
                    step, = result.steps
                    applied = case == "verdict_first"
                    self.assertEqual((result.stop_reason, result.confirmed_count),
                                     ("window_changed", 2 if applied else 0))
                    self.assertEqual((step.request_id, step.verdict, step.requested, step.confirmed),
                                     (request.client_request_id.raw_id, "SUCCESS", 3, 2 if applied else None))
                    slots = self.bot.inventory_slots
                    self.assertEqual((slots[9].stack_size, slots[18].stack_size), (6, 63) if applied else (8, 61))
                    self.assertEqual(len(self.requests), before + 1)

    async def test_main_range_does_not_confirm_a_replaced_stack(self):
        for replace_in_content in (True, False):
            with self.subTest(replace_in_content=replace_in_content):
                await self.seed(slot9=self.paper(4, 20), slot18=self.paper(4, 21))
                moving = self.start()
                request = await self.request(len(self.requests))
                if replace_in_content:
                    await self.deliver(self.slot(9, self.paper(3, 40, data=_NAMED)))
                await self.correct(request, (9, 3, 20 if replace_in_content else 40), (18, 5, 21))
                result = await moving
                self.assertEqual((result.stop_reason, result.confirmed_count), ("unconfirmed", 0))
                self.assertEqual(self.bot.inventory_slots[9].net_id_variant, 40 if replace_in_content else 20)

    async def test_main_range_rejects_an_id_owned_by_another_slot(self):
        b = self.b
        for layout in (None, _STORAGE_WINDOWS[0], _STORAGE_WINDOWS[-1]):
            kind = "INVENTORY" if layout is None else layout[0]
            for close_after_receipt in (False, True):
                with self.subTest(kind=kind, close_after_receipt=close_after_receipt):
                    await self.seed(open_window=layout is None, slot9=self.paper(4, 20), slot19=self.paper(7, 30))
                    if layout is not None:
                        await self.open_attached(*layout)
                    before = len(self.requests)
                    moving = self.start()
                    request = await self.request(before)
                    verdict = b.ItemStackResponsePacket(responses=[self.verdict(request, (9, 3, 20), (18, 1, 30))])
                    if close_after_receipt:
                        close = b.ContainerClosePacket(container_id=7, container_type=b.ContainerType[kind])
                        await self.deliver(verdict, close)
                    else:
                        await self.deliver(verdict)

                    result = await moving
                    self.assertEqual(result.stop_reason, "window_changed" if close_after_receipt else "unconfirmed")
                    self.assertEqual((result.confirmed_count, result.steps[0].confirmed), (0, None))
                    slots = self.bot.inventory_slots
                    self.assertEqual([(slots[index].stack_size, slots[index].net_id_variant) for index in (9, 18, 19)],
                                     [(4, 20), (0, None), (7, 30)])
                    self.assertEqual(len(self.requests), before + 1)

    async def test_main_range_whole_move_can_keep_the_emptied_source_id(self):
        for early_slot in (None, 9, 18):
            with self.subTest(early_slot=early_slot):
                await self.seed(slot9=self.paper(4, 20), slot19=self.paper(7, 30))
                moving = self.start(count=4)
                request = await self.request(len(self.requests))
                if early_slot is not None:
                    stack = self.paper() if early_slot == 9 else self.paper(4, 20)
                    await self.deliver(self.slot(early_slot, stack))
                await self.correct(request, (9, 0, 0), (18, 4, 20))
                result = await moving
                self.assertEqual((result.stop_reason, result.confirmed_count), ("complete", 4))
                slots = self.bot.inventory_slots
                self.assertEqual((slots[9].stack_size, slots[18].net_id_variant, slots[19].net_id_variant),
                                 (0, 20, 30))

    async def test_main_range_checks_ids_against_both_retained_and_corrected_endpoints(self):
        updated_source = (9, 3, 30)
        updated_destination = (18, 1, 20)
        for observations, receipt_id, expected in (
            ((updated_source,), 30, ((3, 30), (0, None))),
            ((updated_source,), 40, ((3, 30), (1, 40))),
            (((18, 2, 31),), 40, ((3, 20), (2, 31))),
            ((updated_source, updated_destination), 40, ((3, 30), (1, 20))),
            ((updated_destination, updated_source), 40, ((3, 30), (1, 20))),
        ):
            with self.subTest(observations=observations, receipt_id=receipt_id):
                await self.seed(open_window=False, slot9=self.paper(4, 20))
                await self.open_attached(*_STORAGE_WINDOWS[-1])
                before = len(self.requests)
                moving = self.start()
                request = await self.request(before)
                response = self.verdict(request, (9, 3, 20), (18, 1, receipt_id))
                await self.deliver(*(self.slot(index, self.paper(count, net_id))
                                     for index, count, net_id in observations),
                                   self.b.ItemStackResponsePacket(responses=[response]))
                result = await moving
                self.assertEqual((result.stop_reason, result.confirmed_count), ("unconfirmed", 0))
                slots = self.bot.inventory_slots
                self.assertEqual(tuple((slots[index].stack_size, slots[index].net_id_variant) for index in (9, 18)),
                                 expected)
                ids = [stack.net_id_variant for stack in slots.values() if stack.id]
                self.assertEqual(len(set(ids)), len(ids))
                self.assertEqual(len(self.requests), before + 1)

    async def test_replacement_or_dimension_change_preserves_late_receipt_without_writeback(self):
        for change_dimension in (False, True):
            with self.subTest(change_dimension=change_dimension):
                await self.seed(slot9=self.paper(1, 20))
                moving = self.start()
                request = await self.request(len(self.requests))
                if change_dimension:
                    await self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
                await self.seed(slot9=self.paper(4, 30, data=_NAMED), slot18=self.paper(2, 31, data=_NAMED))
                await self.correct(request, (9, 0, 0), (18, 1, 24))
                result = await moving
                self.assertEqual(result.stop_reason, "window_changed")
                step, = result.steps
                self.assertEqual((step.request_id, step.verdict, step.confirmed),
                                 (int(request.client_request_id.raw_id), "SUCCESS", None))
                slots = self.bot.inventory_slots
                self.assertEqual((slots[9].stack_size, slots[18].stack_size), (4, 2))

    async def test_same_window_echo_can_confirm_but_other_changes_are_preserved(self):
        for early_count in (3, 2):
            with self.subTest(early_count=early_count):
                await self.seed(slot9=self.paper(4, 20), slot18=self.paper(4, 21))
                moving = self.start()
                request = await self.request(len(self.requests))
                await self.deliver(self.slot(9, self.paper(early_count, 20)))
                await self.correct(request, (9, 3, 20), (18, 5, 21))
                result = await moving
                self.assertEqual(result.stop_reason, "complete" if early_count == 3 else "unconfirmed")
                self.assertEqual(self.bot.inventory_slots[9].stack_size, early_count)

    async def test_write_boundary_rechecks_window_and_overlapping_range_sends_zero(self):
        await self.seed(slot9=self.paper(3, 20))
        entered, release = self.pause_range_send()
        first = self.start()
        await asyncio.wait_for(entered.wait(), 2)
        self.assertEqual((await self.start()).stop_reason, "unconfirmed")
        await self.deliver(self.window())
        release.set()
        result = await first
        self.assertEqual((result.stop_reason, result.steps), ("window_changed", ()))
        self.assertEqual(self.requests, [])

    async def test_unsubmitted_range_does_not_overlap_an_ordinary_move(self):
        await self.seed(slot9=self.paper(3, 20))
        entered, release = self.pause_range_send()
        moving = self.start()
        await asyncio.wait_for(entered.wait(), 2)
        ordinary = asyncio.create_task(self.bot.move_inventory_item(9, 20))
        self.addAsyncCleanup(self.cancel, ordinary)
        request = await self.request()
        release.set()
        result = await moving
        self.assertEqual((result.stop_reason, result.steps), ("unconfirmed", ()))
        await self.correct(request, (9, 2, 20), (20, 1, 21))
        self.assertEqual((await ordinary).result.name, "SUCCESS")
        self.assertEqual(len(self.requests), 1)

    async def test_cancel_before_write_releases_the_unsent_endpoints(self):
        await self.seed(slot9=self.paper(3, 20))
        entered, release = self.pause_range_send()
        moving = self.start()
        await asyncio.wait_for(entered.wait(), 2)
        moving.cancel()
        with self.assertRaises(asyncio.CancelledError) as failure:
            await moving
        progress = failure.exception.transfer_progress
        step, = progress.steps
        self.assertEqual((progress.stop_reason, step.request_id, step.confirmed), ("cancelled", None, None))
        release.set()
        retry = self.start()
        request = await self.request()
        await self.correct(request, (9, 2, 20), (18, 1, 21))
        self.assertEqual((await retry).confirmed_count, 1)
        self.assertEqual(len(self.requests), 1)

    async def test_cancel_from_slot_observer_preserves_the_applied_partial_receipt(self):
        await self.seed(slot9=self.paper(3, 20))
        moving = self.start(count=3)
        request = await self.request()
        unsubscribe = self.bot.subscribe_inventory_changes(
            lambda change: moving.cancel("stop after slot update"), slot=18,
        )
        try:
            await self.correct(request, (9, 1, 20), (18, 2, 21))
        finally:
            unsubscribe()
        with self.assertRaisesRegex(asyncio.CancelledError, "stop after slot update") as failure:
            await moving
        progress = failure.exception.transfer_progress
        step, = progress.steps
        self.assertEqual((progress.stop_reason, progress.confirmed_count), ("cancelled", 2))
        self.assertEqual((step.request_id, step.verdict, step.requested, step.confirmed),
                         (request.client_request_id.raw_id, "SUCCESS", 3, 2))
        self.assertEqual(len(self.requests), 1)

    async def test_cancel_during_write_preserves_id_and_holds_endpoints_until_late_verdict(self):
        await self.seed(slot9=self.paper(3, 20))
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold_write():
            entered.set()
            await release.wait()

        self.wire.before_send = hold_write
        moving = self.start()
        await asyncio.wait_for(entered.wait(), 2)
        moving.cancel()
        with self.assertRaises(asyncio.CancelledError) as failure:
            await moving
        progress = failure.exception.transfer_progress
        step, = progress.steps
        self.assertEqual((step.confirmed, step.verdict, progress.stop_reason), (None, None, "cancelled"))
        self.assertEqual((await self.start()).stop_reason, "unconfirmed")
        self.assertEqual(self.requests, [])

        self.wire.before_send = None
        release.set()
        first = await self.request()
        self.assertEqual(step.request_id, first.client_request_id.raw_id)
        await self.correct(first, (9, 2, 20), (18, 1, 21))
        self.assertEqual((progress.confirmed_count, step.confirmed, step.verdict), (0, None, None))
        retry = self.start()
        second = await self.request(1)
        self.assertEqual(second.actions[0].destination.net_id_variant, 21)
        await self.correct(second, (9, 1, 20), (18, 2, 21))
        self.assertEqual((await retry).confirmed_count, 1)

    async def fail_hotbar_range_after_write(self):
        await self.seed(slot9=self.paper(4, 20), slot10=self.paper(3, 22))
        send = self.wire.send

        async def fail_after_write(batch):
            await send(batch)
            if isinstance(self.wire.sent[-1], self.b.ItemStackRequestPacket):
                raise ConnectionResetError("transport failed after accepting the request")

        with patch.object(self.wire, "send", fail_after_write):
            with self.assertRaisesRegex(ConnectionResetError, "after accepting") as failure:
                await self.start(destination=range(1))
        request, = self.requests
        progress = failure.exception.transfer_progress
        step, = progress.steps
        self.assertEqual((progress.stop_reason, step.request_id, step.verdict, step.confirmed),
                         ("unconfirmed", request.client_request_id.raw_id, None, None))
        return request, progress

    async def test_hotbar_range_transport_failure_retains_both_slots_for_late_success(self):
        request, progress = await self.fail_hotbar_range_after_write()

        for source, destination in ((range(9, 10), range(2, 3)), (range(10, 11), range(1))):
            with self.subTest(source=source, destination=destination):
                blocked = self.start(source=source, destination=destination)
                try:
                    result = await asyncio.wait_for(blocked, 0.2)
                finally:
                    self.assertEqual(self.requests, [request])
                self.assertEqual(result.steps, ())
                self.assertIn(result.stop_reason, ("unconfirmed", "unobserved"))

        await self.correct(request, (9, 3, 20), (0, 1, 21))
        slots = self.bot.inventory_slots
        self.assertEqual((slots[9].stack_size, slots[0].stack_size, slots[0].net_id_variant), (3, 1, 21))
        self.assertEqual((progress.confirmed_count, progress.steps[0].verdict), (0, None))

        retry = self.start(destination=range(1))
        next_request = await self.request(1)
        self.assertNotEqual(next_request.client_request_id.raw_id, request.client_request_id.raw_id)
        self.assertEqual(next_request.actions[0].destination.net_id_variant, 21)
        await self.correct(next_request, (9, 2, 20), (0, 2, 21))
        self.assertEqual((await retry).confirmed_count, 1)

    async def test_hotbar_range_late_rejection_releases_the_original_slots(self):
        request, _ = await self.fail_hotbar_range_after_write()
        await self.seed(open_window=False, slot9=self.paper(4, 20), slot10=self.paper(3, 22))
        response = self.b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=self.b.ItemStackNetResult.ERROR,
        )
        await self.deliver(self.b.ItemStackResponsePacket(responses=[response]))
        self.assertEqual((self.bot.inventory_slots[9].stack_size, self.bot.inventory_slots[0].stack_size), (4, 0))

        retry = self.start(destination=range(1))
        next_request = await self.request(1)
        action, = next_request.actions
        self.assertEqual((action.source.net_id_variant, action.destination.net_id_variant), (20, 0))
        await self.correct(next_request, (9, 3, 20), (0, 1, 21))
        self.assertEqual((await retry).confirmed_count, 1)

    async def test_hotbar_range_repeated_full_snapshot_keeps_late_success(self):
        request, _ = await self.fail_hotbar_range_after_write()
        await self.seed(open_window=False, slot9=self.paper(4, 20), slot10=self.paper(3, 22))
        await self.correct(request, (9, 3, 20), (0, 1, 21))

        slots = self.bot.inventory_slots
        self.assertEqual((slots[9].stack_size, slots[0].stack_size, slots[0].net_id_variant), (3, 1, 21))
        self.assertEqual(self.requests, [request])

    async def test_hotbar_range_full_snapshot_releases_failed_write_and_supersedes_late_success(self):
        request, _ = await self.fail_hotbar_range_after_write()
        slots = [self.paper() for _ in range(36)]
        slots[9], slots[10] = self.paper(8, 20), self.paper(3, 22)
        for observed in (
            self.content(*slots),
            self.slot(9, self.paper(8, 41)),
        ):
            await self.deliver(observed)
            blocked = await asyncio.wait_for(self.start(destination=range(1)), 0.2)
            self.assertEqual(blocked.steps, ())
            self.assertEqual(self.requests, [request])

        await self.seed(open_window=False, slot9=self.paper(8, 41))
        retry = self.start(destination=range(1))
        next_request = await self.request(1)
        action, = next_request.actions
        self.assertEqual((action.source.net_id_variant, action.destination.net_id_variant), (41, 0))
        await self.correct(request, (9, 3, 20), (0, 1, 21))
        self.assertEqual((self.bot.inventory_slots[9].net_id_variant, self.bot.inventory_slots[0].stack_size), (41, 0))
        await self.correct(next_request, (9, 7, 41), (0, 1, 42))
        self.assertEqual((await retry).confirmed_count, 1)

    async def test_hotbar_range_prewrite_failure_releases_both_unsent_slots(self):
        await self.seed(slot9=self.paper(4, 20))
        encode = self.bot.protocol.encode

        def fail_before_write(packet):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                raise ConnectionResetError("encoding failed before writing the request")
            return encode(packet)

        with patch.object(self.bot.protocol, "encode", fail_before_write):
            with self.assertRaisesRegex(ConnectionResetError, "before writing") as failure:
                await self.start(destination=range(1))
        self.assertIsNone(failure.exception.transfer_progress.steps[0].request_id)
        self.assertEqual(self.requests, [])

        retry = self.start(destination=range(1))
        request = await self.request()
        await self.correct(request, (9, 3, 20), (0, 1, 21))
        self.assertEqual((await retry).confirmed_count, 1)

    async def test_missing_dual_correction_leaves_inventory_unconfirmed(self):
        await self.seed(slot9=self.paper(4, 20))
        moving = self.start()
        request = await self.request()
        await self.correct(request, (18, 1, 21))
        result = await moving
        self.assertEqual((result.stop_reason, result.steps[0].confirmed), ("unconfirmed", None))
        self.assertEqual((await self.start()).stop_reason, "unobserved")
        self.assertEqual(len(self.requests), 1)
