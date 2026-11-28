import asyncio
import unittest
from unittest.mock import patch

import test_cursor_inventory as cursor_tests
import test_range_transfer as ranges


CURSOR = "CURSOR_CONTAINER"


def named(name, *, suffix=bytes(10)):
    raw = name.encode("utf-8")
    return bytes.fromhex("ffff010a00000a0700646973706c61790804004e616d65") + len(raw).to_bytes(2, "little") + raw + suffix


class WindowClickTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ranges.RangeTransferTests.asyncSetUp
    observe_block = ranges.RangeTransferTests.observe_block
    observe_chest_pair = ranges.RangeTransferTests.observe_chest_pair
    observe_chest_pair_root = ranges.RangeTransferTests.observe_chest_pair_root
    emit = ranges.RangeTransferTests.emit
    stack = ranges.RangeTransferTests.stack
    open_chest = ranges.RangeTransferTests.open_chest
    open_window = ranges.RangeTransferTests.open_window
    content = ranges.RangeTransferTests.content
    set_slot = ranges.RangeTransferTests.set_slot
    player_slot = ranges.RangeTransferTests.player_slot
    reply = ranges.RangeTransferTests.reply
    outgoing = ranges.RangeTransferTests.outgoing
    hold_requests = ranges.RangeTransferTests.hold_requests
    start = ranges.RangeTransferTests.start

    def cursor(self, *values, **kwargs):
        self.set_slot(self.b.ContainerID.PLAYER_ONLY_UI, 0, self.stack(*values, **kwargs))

    @staticmethod
    def address(part):
        return part.full_container_name.name.name, part.slot, int(part.net_id_variant or 0)

    async def test_click_take_place_and_merge_use_one_request_across_windows(self):
        pending = self.hold_requests()
        for window, area, slot in (
            ("WORKBENCH", "inventory", 12), ("INVENTORY", "inventory", 12),
            ("single", "inventory", 12), ("single", "container", 12), ("double", "container", 40),
        ):
            with self.subTest(window=window, area=area):
                if window in ("WORKBENCH", "INVENTORY"):
                    self.open_window(window, width=None)
                else:
                    if window == "double":
                        self.observe_chest_pair()
                    self.open_chest(width=54 if window == "double" else 27)
                domain = ranges.PLAYER if area == "inventory" else ranges.CHEST

                def peer(count):
                    item = self.stack(ranges.PAPER, count, 32) if count else self.stack()
                    if area == "inventory":
                        self.player_slot(slot, item)
                    else:
                        self.set_slot(2, slot, item)

                for button, cursor_count, peer_count, action_kind, amount, peer_after, cursor_after in (
                    ("left", 0, 5, "Take", 5, 0, 5), ("right", 0, 5, "Take", 3, 2, 3),
                    ("left", 5, 0, "Place", 5, 5, 0), ("right", 5, 0, "Place", 1, 1, 4),
                    ("left", 5, 62, "Place", 2, 64, 3), ("right", 5, 62, "Place", 1, 63, 4),
                ):
                    with self.subTest(button=button, counts=(cursor_count, peer_count)):
                        self.cursor(ranges.PAPER, cursor_count, 31) if cursor_count else self.cursor()
                        peer(peer_count)
                        sent = len(self.outgoing())
                        click = self.start(self.bot.click_window_slot(slot, area=area, button=button))
                        request = await asyncio.wait_for(pending.get(), 1)
                        action, = request.actions
                        peer_address = domain, slot, 32 if peer_count else 0
                        cursor_address = CURSOR, 0, 31 if cursor_count else 0
                        self.assertEqual((type(action).__name__, action.amount), (action_kind + "ActionData", amount))
                        self.assertEqual((self.address(action.source), self.address(action.destination)),
                                         (peer_address, cursor_address) if action_kind == "Take"
                                         else (cursor_address, peer_address))
                        self.reply(request, [(domain, slot, peer_after, (32 if peer_count else 34) if peer_after else None),
                                             (CURSOR, 0, cursor_after, (31 if cursor_count else 33) if cursor_after else None)])
                        result = await click
                        self.assertIsInstance(result, self.b.ItemStackResponseInfo)
                        self.assertEqual((result.result.name, len(self.outgoing())), ("SUCCESS", sent + 1))
                        slots = self.bot.inventory_slots if area == "inventory" else self.bot.container_slots
                        self.assertEqual((slots[slot].stack_size, self.bot.last_cursor_observation.count),
                                         (peer_after, cursor_after))

    async def test_click_swaps_different_items_and_proven_names_for_both_buttons(self):
        self.open_chest()
        pending = self.hold_requests()
        orchard, market = named("Orchard Apples"), named("Market Apples")
        for button, area, item_id, metadata in (
            ("left", "inventory", ranges.STICK, b"different type"),
            ("right", "inventory", ranges.PAPER, market),
            ("left", "container", ranges.PAPER, market),
            ("right", "container", ranges.STICK, b"different type"),
        ):
            with self.subTest(button=button, area=area, item=item_id):
                self.cursor(ranges.PAPER, 3, 31, user_data=orchard)
                target = self.stack(item_id, 7, 32, user_data=metadata)
                if area == "inventory":
                    self.player_slot(11, target)
                else:
                    self.set_slot(2, 11, target)
                click = self.start(self.bot.click_window_slot(11, area=area, button=button))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertIsInstance(action, self.b.ItemStackRequestCereal.SwapActionData)
                domain = ranges.PLAYER if area == "inventory" else ranges.CHEST
                self.assertEqual((self.address(action.source), self.address(action.destination)),
                                 ((CURSOR, 0, 31), (domain, 11, 32)))
                self.reply(request, [(domain, 11, 3, 31), (CURSOR, 0, 7, 32)])
                self.assertEqual((await click).result.name, "SUCCESS")
                snapshot = self.bot.inventory_slots if area == "inventory" else self.bot.container_slots
                self.assertEqual(snapshot[11].user_data_buffer, orchard)
                self.assertEqual(self.bot._inventory._cursor_item.user_data_buffer, metadata)

        self.open_window("WORKBENCH", width=None)
        self.cursor(ranges.PAPER, 3, 31, user_data=orchard)
        self.player_slot(11, self.stack(ranges.PAPER, 4, 32, user_data=market))
        with self.assertRaisesRegex(ValueError, "different item types"):
            await self.bot.swap_cursor_with_inventory(11)
        self.open_chest(self.stack(ranges.PAPER, 4, 32, user_data=market))
        self.cursor(ranges.PAPER, 3, 31, user_data=orchard)
        with self.assertRaisesRegex(ValueError, "different item types"):
            await self.bot.swap_cursor_with_container(0)
        self.assertEqual(len(self.outgoing()), 4)

    async def test_click_no_action_requires_trusted_unowned_endpoints(self):
        self.open_chest()
        self.player_slot(11, self.stack())
        with self.assertRaisesRegex(RuntimeError, "observed"):
            await self.bot.click_window_slot(11)
        self.cursor()
        with self.assertRaisesRegex(RuntimeError, "observed"):
            await self.bot.click_window_slot(12)
        for button in ("left", "right"):
            self.assertIsNone(await self.bot.click_window_slot(11, button=button))
        self.cursor(ranges.PAPER, 2, 31)
        self.player_slot(11, self.stack(ranges.PAPER, 64, 32))
        for button in ("left", "right"):
            self.assertIsNone(await self.bot.click_window_slot(11, button=button))
        self.assertEqual(self.outgoing(), [])

        self.player_slot(11, self.stack(ranges.PAPER, 63, 32))
        pending = self.hold_requests()
        moving = self.start(self.bot.click_window_slot(11))
        request = await asyncio.wait_for(pending.get(), 1)
        self.cursor(ranges.PAPER, 1, 31)
        self.player_slot(11, self.stack(ranges.PAPER, 64, 32))
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.click_window_slot(11)
        self.reply(request, [(CURSOR, 0, 1, 31), (ranges.PLAYER, 11, 64, 32)])
        self.assertEqual((await moving).result.name, "SUCCESS")
        self.assertIsNone(await self.bot.click_window_slot(11))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_click_does_not_guess_unproven_metadata_capacity_or_stack_identity(self):
        self.open_window("WORKBENCH", width=None)
        orchard = named("Orchard Apples")
        self.cursor(ranges.PAPER, 3, 31, user_data=orchard)
        for data in (b"", b"broken", named("Market Apples", suffix=b"\0" * 9),
                     named("Market Apples", suffix=b"\0" * 9 + b"\1"), named("Orchard Apples") + b"extra"):
            self.player_slot(11, self.stack(ranges.PAPER, 7, 32, user_data=data))
            with self.assertRaisesRegex(RuntimeError, "compatibility"):
                await self.bot.click_window_slot(11)
        different_aux = self.stack(ranges.PAPER, 7, 32, user_data=named("Market Apples"))
        different_aux.aux_value = 1
        self.player_slot(11, different_aux)
        with self.assertRaisesRegex(RuntimeError, "compatibility"):
            await self.bot.click_window_slot(11)
        self.player_slot(11, self.stack(ranges.PAPER, 63, 31, user_data=orchard))
        with self.assertRaisesRegex(RuntimeError, "distinct"):
            await self.bot.click_window_slot(11)
        self.cursor(ranges.CUSTOM, 3, 31)
        self.player_slot(11, self.stack(ranges.CUSTOM, 7, 32))
        with self.assertRaisesRegex(RuntimeError, "capacity"):
            await self.bot.click_window_slot(11)
        self.assertEqual(self.outgoing(), [])

    async def test_click_validates_arguments_and_supported_layouts_before_writing(self):
        click = self.bot.click_window_slot
        for slot, options in ((True, {}), (-1, {}), (36, {}), (54, {"area": "container"}), (0, {"area": "armor"}),
                              (0, {"button": "middle"}), (0, {"timeout": float("nan")})):
            with self.assertRaises(ValueError):
                await click(slot, **options)
        with self.assertRaises(RuntimeError):
            await click(0)
        self.open_window("WORKBENCH", width=None)
        with self.assertRaisesRegex(RuntimeError, "container slot"):
            await click(0, area="container")
        self.open_chest(width=None)
        self.cursor()
        self.player_slot(0, self.stack())
        with self.assertRaisesRegex(RuntimeError, "complete slot layout"):
            await click(0)
        self.content(width=54)
        with self.assertRaisesRegex(RuntimeError, "complete slot layout"):
            await click(0, area="container")
        self.open_chest(self.stack(ranges.PAPER, 5, 32))
        self.cursor()
        with self.assertRaisesRegex(ValueError, "0..26"):
            await click(27, area="container")
        with self.assertRaises(TimeoutError):
            await click(0, area="container", timeout=0)
        self.observe_block("minecraft:barrel")
        self.open_chest()
        with self.assertRaises(RuntimeError):
            await click(0)
        self.assertEqual(self.outgoing(), [])

    async def test_click_checks_chest_layout_when_main_slot_swap_reaches_transport(self):
        self.observe_chest_pair()
        self.open_chest(width=54)
        self.cursor(ranges.PAPER, 3, 31)
        self.player_slot(11, self.stack(ranges.STICK, 7, 32))
        send = self.stream.send
        entered, release = asyncio.Event(), asyncio.Event()

        async def defer(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                entered.set()
                await release.wait()
            await send(packet, **kwargs)

        with patch.object(self.stream, "send", defer):
            clicking = self.start(self.bot.click_window_slot(11))
            await asyncio.wait_for(entered.wait(), 1)
            self.observe_chest_pair_root(ranges.EAST)
            release.set()
            with self.assertRaisesRegex(RuntimeError, "window changed"):
                await clicking
        self.assertEqual(self.outgoing(), [])

    async def test_click_late_move_cannot_authorize_new_window(self):
        self.open_chest()
        self.cursor(ranges.PAPER, 3, 31)
        self.player_slot(11, self.stack())
        pending = self.hold_requests()
        clicking = self.start(self.bot.click_window_slot(11, button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        clicking.cancel()
        with self.assertRaises(asyncio.CancelledError) as cancelled:
            await clicking
        self.assertEqual(cancelled.exception._item_stack_request_id, request.client_request_id.raw_id)
        self.open_chest()
        self.cursor(ranges.PAPER, 2, 41)
        self.player_slot(11, self.stack(ranges.PAPER, 42, 42))
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.click_window_slot(11)
        self.reply(request, [(CURSOR, 0, 2, 31), (ranges.PLAYER, 11, 1, 32)])
        self.assertEqual(self.bot.inventory_slots[11].net_id_variant, 42)
        self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 41)
        self.assertEqual(len(self.outgoing()), 1)


class WindowClickRegistryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = cursor_tests.CursorInventoryTests.asyncSetUp
    deliver = cursor_tests.CursorInventoryTests.deliver
    start = cursor_tests.CursorInventoryTests.start
    cancel = staticmethod(cursor_tests.CursorInventoryTests.cancel)
    apple = cursor_tests.CursorInventoryTests.apple
    window = cursor_tests.CursorInventoryTests.window
    cursor = cursor_tests.CursorInventoryTests.cursor
    slot = cursor_tests.CursorInventoryTests.slot
    pause_target = cursor_tests.CursorInventoryTests.pause_target
    requests = cursor_tests.CursorInventoryTests.requests
    request = cursor_tests.CursorInventoryTests.request
    verdict = cursor_tests.CursorInventoryTests.verdict

    def registry(self, name, *, extra="minecraft:stick"):
        return self.b.ItemRegistryPacket(items=[self.b.ItemData(id=cursor_tests._APPLE, name=name),
                                                self.b.ItemData(id=2, name=extra)])

    async def delayed_click(self, new_name, *, button="left", extra="minecraft:stick"):
        entered, release = self.pause_target(11)
        clicking = self.start(self.bot.click_window_slot(11, button=button))
        await asyncio.wait_for(entered.wait(), 1)
        await self.deliver(self.registry(new_name, extra=extra))
        self.assertEqual(self.bot.item_registry.name_for_id(cursor_tests._APPLE), new_name)
        release.set()
        return clicking

    async def test_click_rechecks_merge_capacity_and_can_retry_after_registry_change(self):
        await self.deliver(self.window())
        for new_name, retry_name, retry_amount in (
            ("minecraft:snowball", "minecraft:snowball", 1), ("click_fixture:unknown", "minecraft:paper", 5),
        ):
            with self.subTest(new_name=new_name):
                await self.deliver(self.registry("minecraft:paper"), self.cursor(self.apple(5, 31)),
                                   self.slot(11, self.apple(15, 32)))
                cursor = self.bot._inventory._cursor_item
                peer = self.bot.inventory_slots[11]
                before = len(self.requests)
                clicking = await self.delayed_click(new_name)
                written = self.start(self.request(before))
                await asyncio.wait((clicking, written), timeout=1, return_when=asyncio.FIRST_COMPLETED)
                if written.done():
                    request = written.result()
                    action, = request.actions
                    await self.verdict(request, result="FAILED_TO_VALIDATE_DST_SLOT")
                    await clicking
                    self.fail(f"obsolete Place({action.amount}) reached the transport")
                written.cancel()
                self.assertTrue(clicking.done())
                with self.assertRaisesRegex(RuntimeError, "capacity"):
                    await clicking
                self.assertEqual(len(self.requests), before)
                self.assertIs(self.bot._inventory._cursor_item, cursor)
                self.assertIs(self.bot.inventory_slots[11], peer)

                if new_name != retry_name:
                    await self.deliver(self.registry(retry_name))
                retry = self.start(self.bot.click_window_slot(11))
                request = await self.request(before)
                action, = request.actions
                self.assertEqual((action.amount, action.source.net_id_variant, action.destination.net_id_variant),
                                 (retry_amount, 31, 32))
                await self.verdict(request, (CURSOR, 0, 5 - retry_amount, 31 if retry_amount < 5 else 0),
                                   (ranges.PLAYER, 11, 15 + retry_amount, 32))
                self.assertEqual((await retry).result.name, "SUCCESS")
                self.assertEqual(len(self.requests), before + 1)

    async def test_click_accepts_reannouncement_that_preserves_the_button_amount(self):
        await self.deliver(self.window())
        for new_name, extra, count, button, amount in (
            ("minecraft:paper", "minecraft:diamond", 15, "left", 5),
            ("minecraft:snowball", "minecraft:stick", 15, "right", 1),
            ("minecraft:snowball", "minecraft:stick", 10, "left", 5),
            ("click_fixture:unknown", "minecraft:stick", 0, "left", 5),
        ):
            with self.subTest(new_name=new_name, count=count, button=button):
                await self.deliver(self.registry("minecraft:paper"), self.cursor(self.apple(5, 31)),
                                   self.slot(11, self.apple(count, 32 if count else None)))
                before = len(self.requests)
                clicking = await self.delayed_click(new_name, button=button, extra=extra)
                request = await self.request(before)
                action, = request.actions
                self.assertEqual(action.amount, amount)
                await self.verdict(request, (CURSOR, 0, 5 - amount, 31 if amount < 5 else 0),
                                   (ranges.PLAYER, 11, count + amount, 32))
                self.assertEqual((await clicking).result.name, "SUCCESS")
                self.assertEqual(len(self.requests), before + 1)
