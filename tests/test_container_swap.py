import asyncio
from itertools import product
import unittest
from unittest.mock import patch

from endpilot import RecipeItemAmount, transfer_container_range, transfer_inventory_range, transfer_item, transfer_range
from endpilot.harvest import equip_harvest_tool_from_chest
from endpilot.protocol import RawPacket

import test_range_transfer as range_tests


CHEST = range_tests.CHEST
PLAYER = range_tests.PLAYER
PAPER = range_tests.PAPER
STICK = range_tests.STICK
DIAMOND = range_tests.DIAMOND
CHEST_MINECART = "minecraft:chest_minecart"


class ContainerSwapTests(unittest.IsolatedAsyncioTestCase):
    observe_block = range_tests.RangeTransferTests.observe_block
    observe_chest_pair = range_tests.RangeTransferTests.observe_chest_pair
    observe_chest_pair_root = range_tests.RangeTransferTests.observe_chest_pair_root
    emit = range_tests.RangeTransferTests.emit
    stack = range_tests.RangeTransferTests.stack
    open_chest = range_tests.RangeTransferTests.open_chest
    open_window = range_tests.RangeTransferTests.open_window
    content = range_tests.RangeTransferTests.content
    set_slot = range_tests.RangeTransferTests.set_slot
    player_slot = range_tests.RangeTransferTests.player_slot
    reply = range_tests.RangeTransferTests.reply
    outgoing = range_tests.RangeTransferTests.outgoing
    hold_requests = range_tests.RangeTransferTests.hold_requests
    start = range_tests.RangeTransferTests.start

    async def asyncSetUp(self):
        await range_tests.RangeTransferTests.asyncSetUp(self)
        self.stream._reader_task = None

    def occupied_chest(self, *, width=27):
        self.open_chest(self.stack(PAPER, 5, 31), self.stack(STICK, 7, 39),
                        self.stack(DIAMOND, 2, 44), width=width)

    def observe_storage_actor(self, entity_id, runtime_id, kind=CHEST_MINECART):
        self.emit(self.b.AddActorPacket(entity_id=entity_id, runtime_id=runtime_id, actor_type=kind,
                                        pos=self.b.Vec3(x=1.5, y=100, z=0.5)))

    def open_cart_slots(self, entity_id=-201, *, width=27, window_type="CONTAINER", ids=(37, 63)):
        slots = [self.stack() for _ in range(width or 0)]
        for index, stack in ((0, self.stack(PAPER, 7, ids[0])), (2, self.stack(DIAMOND, 9, 81)),
                             (26, self.stack(STICK, 11, ids[1]))):
            if index < len(slots):
                slots[index] = stack
        self.open_window(window_type, *slots, width=width, entity_unique_id=entity_id)

    async def test_bound_chest_minecart_swaps_whole_stacks_at_arbitrary_slots(self):
        self.observe_storage_actor(-201, 31)
        self.open_cart_slots()
        self.set_slot(2, 3, self.stack(PAPER, 7, 87, user_data=b"paper"))
        self.set_slot(2, 24, self.stack(STICK, 11, 88, user_data=b"stick"))
        self.player_slot(9, self.stack(DIAMOND, 2, 52))
        before = {index: self.descriptor(item) for index, item in self.bot.container_slots.items()}
        main = self.bot.inventory_slots
        pending = self.hold_requests()
        task = self.start(self.bot.swap_container_items(3, 24))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 3, 87), (CHEST, 24, 88))
        self.reply(request, [(CHEST, 3, 11, 88), (CHEST, 24, 7, 87)])
        self.assertEqual((await task).result.name, "SUCCESS")
        before[3], before[24] = before[24], before[3]
        self.assertEqual({index: self.descriptor(item) for index, item in self.bot.container_slots.items()}, before)
        self.assertEqual(self.bot.inventory_slots, main)
        self.assertIsNone(self.bot.last_cursor_observation)

    async def test_chest_minecart_swap_requires_its_bound_window_and_full_27_slots(self):
        swap = self.bot.swap_container_items
        self.player_slot(26, self.stack(DIAMOND, 2, 52))
        self.observe_storage_actor(-202, 32)
        with self.assertRaisesRegex(RuntimeError, "bound chest minecart"):
            await swap(0, 26)
        self.open_cart_slots()
        self.observe_storage_actor(-201, 31)
        with self.assertRaisesRegex(RuntimeError, "bound chest minecart"):
            await swap(0, 26)

        for width in (None, 26, 28):
            with self.subTest(width=width):
                self.open_cart_slots(width=width)
                self.set_slot(2, 0, self.stack(PAPER, 7, 37))
                self.set_slot(2, 26, self.stack(STICK, 11, 63))
                for area in ("container", "inventory"):
                    with self.assertRaisesRegex(RuntimeError, "bound chest minecart"):
                        await swap(0, 26, other_area=area)

        self.open_cart_slots()
        with self.assertRaisesRegex(ValueError, "0..26"):
            await swap(0, 27)
        with self.assertRaisesRegex(RuntimeError, "ordinary single or verified double chest"):
            await self.bot.swap_cursor_with_container(0)

        for uid, runtime, kind, type_, width in (
            (-203, 33, "minecraft:hopper_minecart", "HOPPER", 5),
            (-204, 34, "minecraft:chest_boat", "CONTAINER", 27),
            (-205, 35, "minecraft:minecart", "CONTAINER", 27),
        ):
            with self.subTest(kind=kind):
                self.observe_storage_actor(uid, runtime, kind)
                self.open_cart_slots(uid, width=width, window_type=type_)
                for area in ("container", "inventory"):
                    with self.assertRaisesRegex(RuntimeError, "bound chest minecart"):
                        await swap(0, 2, other_area=area)
        self.assertEqual(self.outgoing(), [])

    async def test_mixed_minecart_swap_reads_and_updates_same_number_slots_independently(self):
        self.observe_storage_actor(-201, 31)
        self.open_cart_slots()
        self.player_slot(26, self.stack(DIAMOND, 9, 27, user_data=b"main"))
        self.player_slot(27, self.stack(PAPER, 3, 28))
        before_cart = {slot: self.descriptor(item) for slot, item in self.bot.container_slots.items()}
        before_main = {slot: self.descriptor(item) for slot, item in self.bot.inventory_slots.items()}
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(26, 26, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 26, 63), (PLAYER, 26, 27))
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.swap_container_items(26, 0)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.move_inventory_item(26, 27)
        self.assertEqual(len(self.outgoing()), 1)
        self.set_slot(2, 26, self.stack(DIAMOND, 9, 27, user_data=b"main"))
        cart_observed = self.bot.container_slots[26]
        self.reply(request, [(CHEST, 26, 9, 27), (PLAYER, 26, 11, 63)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertIs(self.bot.container_slots[26], cart_observed)
        before_cart[26], before_main[26] = before_main[26], before_cart[26]
        self.assertEqual({slot: self.descriptor(item) for slot, item in self.bot.container_slots.items()}, before_cart)
        self.assertEqual({slot: self.descriptor(item) for slot, item in self.bot.inventory_slots.items()}, before_main)
        self.assertIsNone(self.bot.last_cursor_observation)

    async def test_mixed_minecart_swap_requires_distinct_valid_stacks_and_rechecks_both_at_write(self):
        self.observe_storage_actor(-201, 31)
        self.open_cart_slots()
        swap = self.bot.swap_container_items
        for target in (None, self.stack(), self.stack(DIAMOND, 2), self.stack(DIAMOND, 2, 63)):
            with self.subTest(target=target):
                if target is not None:
                    self.player_slot(26, target)
                with self.assertRaisesRegex(RuntimeError, "observed occupied|distinct stack network IDs"):
                    await swap(26, 26, other_area="inventory")
        self.player_slot(26, self.stack(STICK, 2, 27))
        with self.assertRaisesRegex(ValueError, "different item types"):
            await swap(26, 26, other_area="inventory")

        send = self.stream.send
        for changed in ("cart", "main", "entity"):
            with self.subTest(changed=changed):
                self.open_cart_slots()
                self.player_slot(26, self.stack(DIAMOND, 9, 27))

                async def change_before_write(packet, **kwargs):
                    if changed == "cart":
                        self.set_slot(2, 26, self.stack(STICK, 10, 63))
                    elif changed == "main":
                        self.player_slot(26, self.stack(DIAMOND, 8, 27))
                    else:
                        self.emit(self.b.RemoveActorPacket(entity_id=-201))
                        self.observe_storage_actor(-201, 31)
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", change_before_write):
                    with self.assertRaisesRegex(RuntimeError, "changed before submission"):
                        await swap(26, 26, other_area="inventory")
        self.assertEqual(self.outgoing(), [])

    async def test_mixed_minecart_receipt_needs_both_exact_domains_and_net_ids(self):
        self.observe_storage_actor(-201, 31)
        pending = self.hold_requests()
        for corrections in (
            [(CHEST, 26, 9, 27)], [(PLAYER, 26, 11, 63)],
            [(CHEST, 26, 9, 27), ("INVENTORY_CONTAINER", 26, 11, 63)],
            [(CHEST, 26, 9, 27), (PLAYER, 26, 11, 63), ("INVENTORY_CONTAINER", 26, 3, 85)],
            [(CHEST, 26, 9, 27), (PLAYER, 26, 11, 83)],
            [(CHEST, 26, 9, 82), (PLAYER, 26, 11, 63)],
        ):
            with self.subTest(corrections=corrections):
                self.open_cart_slots()
                self.player_slot(26, self.stack(DIAMOND, 9, 27))
                self.player_slot(27, self.stack())
                before_cart, before_main = self.bot.container_slots[26], self.bot.inventory_slots[26]
                swap = self.start(self.bot.swap_container_items(26, 26, other_area="inventory"))
                request = await asyncio.wait_for(pending.get(), 1)
                sent = len(self.outgoing())
                self.reply(request, corrections)
                self.assertEqual((await swap).result.name, "SUCCESS")
                self.assertIs(self.bot.container_slots[26], before_cart)
                self.assertIs(self.bot.inventory_slots[26], before_main)
                with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                    await self.bot.move_inventory_item(26, 27)
                self.player_slot(26, self.stack(STICK, 11, 63))
                with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                    await self.bot.swap_container_items(26, 0)
                self.assertEqual(len(self.outgoing()), sent)
                independent = self.start(self.bot.move_inventory_item(26, 27))
                request = await asyncio.wait_for(pending.get(), 1)
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await self.bot.swap_container_items(0, 26, other_area="inventory")
                self.reply(request, [(PLAYER, 26, 10, 63), (PLAYER, 27, 1, 71)])
                self.assertEqual((await independent).result.name, "SUCCESS")

    async def test_late_mixed_minecart_receipt_cannot_replace_reopened_observations(self):
        self.observe_storage_actor(-201, 31)
        pending = self.hold_requests()
        for main_report in ("none", "pre_swap", "new_stack", "after_exchange"):
            with self.subTest(main_report=main_report):
                self.open_cart_slots()
                self.player_slot(26, self.stack(DIAMOND, 9, 27))
                self.player_slot(27, self.stack())
                swap = self.start(self.bot.swap_container_items(26, 26, other_area="inventory"))
                request = await asyncio.wait_for(pending.get(), 1)
                swap.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await swap
                self.player_slot(26, self.stack(DIAMOND, 9, 27))
                old = self.bot.open_window
                self.open_cart_slots(ids=(91, 92))
                self.assertIsNot(self.bot.open_window, old)
                self.assertEqual(self.bot.open_window.container_id, old.container_id)
                if main_report == "after_exchange":
                    self.player_slot(26, self.stack(STICK, 11, 63))
                if main_report in ("pre_swap", "after_exchange"):
                    self.player_slot(26, self.stack(DIAMOND, 9, 27))
                elif main_report == "new_stack":
                    self.player_slot(26, self.stack(PAPER, 6, 83))
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await self.bot.swap_container_items(26, 0)
                corrections = [(PLAYER, 26, 11, 63)]
                if main_report != "pre_swap":
                    corrections.append((CHEST, 26, 9, 27))
                self.reply(request, corrections)
                self.assertEqual(self.bot.container_slots[26].net_id_variant, 92)
                latest_id = 83 if main_report == "new_stack" else 27
                self.assertEqual(self.bot.inventory_slots[26].net_id_variant, latest_id)
                if main_report in ("none", "pre_swap"):
                    with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                        await self.bot.move_inventory_item(26, 27)
                    self.player_slot(26, self.stack(STICK, 11, 63))
                    latest_id = 63
                latest_count = self.bot.inventory_slots[26].stack_size
                moving = self.start(self.bot.move_inventory_item(26, 27))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.source.slot, action.source.net_id_variant), (26, latest_id))
                self.reply(request, [(PLAYER, 26, latest_count - 1, latest_id), (PLAYER, 27, 1, 93)])
                self.assertEqual((await moving).result.name, "SUCCESS")

    async def test_chest_minecart_at_write_checks_actor_instance(self):
        self.observe_storage_actor(-201, 31)
        self.open_cart_slots()
        send = self.stream.send

        async def replace_cart(packet, **kwargs):
            self.emit(self.b.RemoveActorPacket(entity_id=-201))
            self.observe_storage_actor(-201, 31)
            await send(packet, **kwargs)

        self.stream.send = replace_cart
        with self.assertRaisesRegex(RuntimeError, "window changed before submission"):
            await self.bot.swap_container_items(0, 26)
        self.assertEqual(self.outgoing(), [])

    async def test_cancelled_minecart_swap_cannot_apply_a_late_receipt_to_a_reopened_window(self):
        pending = self.hold_requests()
        self.observe_storage_actor(-201, 31)
        self.open_cart_slots()
        old_window = self.bot.open_window
        task = self.start(self.bot.swap_container_items(0, 26))
        request = await asyncio.wait_for(pending.get(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.open_cart_slots(ids=(91, 92))
        self.assertIsNot(self.bot.open_window, old_window)
        self.assertEqual(self.bot.open_window.container_id, old_window.container_id)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.swap_container_items(0, 26)
        self.reply(request, [(CHEST, 0, 11, 63), (CHEST, 26, 7, 37)])
        self.assertEqual([self.bot.container_slots[index].net_id_variant for index in (0, 26)], [91, 92])

        task = self.start(self.bot.swap_container_items(0, 26))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 0, 91), (CHEST, 26, 92))
        self.reply(request, [(CHEST, 0, 11, 92)])
        self.assertEqual((await task).result.name, "SUCCESS")
        self.assertEqual([self.bot.container_slots[index].net_id_variant for index in (0, 26)], [91, 92])
        with self.assertRaisesRegex(RuntimeError, "observed occupied"):
            await self.bot.swap_container_items(0, 26)
        self.set_slot(2, 0, self.stack(PAPER, 7, 91))
        self.set_slot(2, 26, self.stack(STICK, 11, 92))
        task = self.start(self.bot.swap_container_items(0, 26))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(CHEST, 0, 11, 92), (CHEST, 26, 7, 91)])
        self.assertEqual((await task).result.name, "SUCCESS")
        self.assertEqual([self.bot.container_slots[index].net_id_variant for index in (0, 26)], [92, 91])

    async def submit_swap(self, operation, pending, *, failure=None):
        if failure == "send":
            send = self.stream.send
            transport_error = OSError("controlled transport failure after the write")

            async def fail_after_write(packet, **kwargs):
                await send(packet, **kwargs)
                if isinstance(packet, self.b.ItemStackRequestPacket):
                    raise transport_error

            with patch.object(self.stream, "send", fail_after_write):
                call = self.start(operation)
                request = await asyncio.wait_for(pending.get(), 1)
                with self.assertRaises(OSError) as raised:
                    await call
            self.assertIs(raised.exception, transport_error)
        else:
            call = self.start(operation)
            request = await asyncio.wait_for(pending.get(), 1)
            if failure == "decode":
                self.stream.emit(RawPacket(self.b.ItemStackResponsePacket.ID, b"\x01"))
                with self.assertRaisesRegex(ValueError, "could not decode item-stack response") as raised:
                    await call
                self.assertIsNotNone(raised.exception.__cause__)
        return call, request

    async def test_old_repeats_after_swap_submission_cannot_authorize_another_write(self):
        pending = self.hold_requests()
        self.observe_storage_actor(-201, 31)
        outcomes = ("waiting", "cancelled", "send", "decode")
        for layout, outcome in product(("minecart", "minecart-mixed", "chest", "mixed"), outcomes):
            with self.subTest(layout=layout, outcome=outcome):
                if layout.startswith("minecart"):
                    self.open_cart_slots()
                    second, domain, count, net_id = 26, CHEST, 11, 63
                else:
                    self.occupied_chest()
                    second, domain, count, net_id = 1, CHEST, 7, 39
                source_count, source_id = (7, 37) if layout.startswith("minecart") else (5, 31)
                if layout.endswith("mixed"):
                    domain, net_id = PLAYER, 97
                    if layout == "minecart-mixed":
                        second = 0
                    self.player_slot(second, self.stack(STICK, count, net_id))
                refresh_second = self.player_slot if domain == PLAYER else lambda slot, item: self.set_slot(2, slot, item)
                area = "inventory" if domain == PLAYER else "container"

                swap, request = await self.submit_swap(
                    self.bot.swap_container_items(0, second, other_area=area), pending, failure=outcome,
                )
                if outcome == "cancelled":
                    swap.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await swap
                self.set_slot(2, 0, self.stack(PAPER, source_count, source_id))
                refresh_second(second, self.stack(STICK, count, net_id))
                self.reply(request, [(CHEST, 0, count, net_id), (domain, second, source_count, source_id)])
                if outcome == "waiting":
                    self.assertEqual((await swap).result.name, "SUCCESS")
                self.assertEqual(self.bot.container_slots[0].net_id_variant, source_id)
                sent = len(self.outgoing())
                with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                    try:
                        await self.bot.swap_container_items(0, second, other_area=area, timeout=.05)
                    except TimeoutError:
                        stale, = self.outgoing()[sent:]
                        pending.get_nowait()
                        self.reply(stale, verdict="ERROR")
                        action, = stale.actions
                        self.fail("obsolete swap endpoints reached the transport: "
                                  f"{action.source.slot}/{action.source.net_id_variant} -> "
                                  f"{action.destination.slot}/{action.destination.net_id_variant}")
                self.assertEqual(len(self.outgoing()), sent)

                self.set_slot(2, 0, self.stack(STICK, count, net_id))
                with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                    await self.bot.swap_container_items(0, second, other_area=area, timeout=.05)
                refresh_second(second, self.stack(PAPER, source_count, source_id))
                retry = self.start(self.bot.swap_container_items(0, second, other_area=area))
                fresh = await asyncio.wait_for(pending.get(), 1)
                self.assert_action(fresh, (CHEST, 0, net_id), (domain, second, source_id))
                self.reply(fresh, [(CHEST, 0, source_count, source_id), (domain, second, count, net_id)])
                self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_minecart_swap_preserves_new_slots_after_observed_exchange(self):
        self.observe_storage_actor(-201, 31)
        pending = self.hold_requests()
        for failure in (None, "send", "decode"):
            with self.subTest(failure=failure):
                self.open_cart_slots()
                swap, request = await self.submit_swap(self.bot.swap_container_items(0, 26), pending, failure=failure)
                self.set_slot(2, 0, self.stack(STICK, 11, 63))
                self.set_slot(2, 26, self.stack(PAPER, 7, 37))
                self.set_slot(2, 0, self.stack(PAPER, 7, 37))
                self.set_slot(2, 26, self.stack(STICK, 9, 63))
                self.reply(request, [(CHEST, 0, 11, 63), (CHEST, 26, 7, 37)])
                if failure is None:
                    self.assertEqual((await swap).result.name, "SUCCESS")
                self.assertEqual([self.bot.container_slots[index].stack_size for index in (0, 26)], [7, 9])

                retry, request = await self.submit_swap(self.bot.swap_container_items(0, 26), pending)
                self.assert_action(request, (CHEST, 0, 37), (CHEST, 26, 63))
                self.reply(request, [(CHEST, 0, 9, 63), (CHEST, 26, 7, 37)])
                self.assertEqual((await retry).result.name, "SUCCESS")
                self.assertEqual([self.bot.container_slots[index].stack_size for index in (0, 26)], [9, 7])

    async def test_minecart_partial_success_only_retires_a_disproved_observation(self):
        self.observe_storage_actor(-201, 31)
        pending = self.hold_requests()
        for failure in (None, "send", "decode"):
            with self.subTest(failure=failure):
                self.open_cart_slots()
                swap, request = await self.submit_swap(self.bot.swap_container_items(0, 26), pending, failure=failure)
                self.set_slot(2, 0, self.stack(PAPER, 7, 37))
                self.set_slot(2, 26, self.stack(STICK, 11, 63))
                sent = len(self.outgoing())
                if failure is not None:
                    with self.assertRaisesRegex(RuntimeError, "unsettled"):
                        await self.bot.swap_container_items(0, 26, timeout=.05)
                self.reply(request, [(CHEST, 0, 11, 63)])
                if failure is None:
                    self.assertEqual((await swap).result.name, "SUCCESS")
                self.assertEqual([self.bot.container_slots[index].net_id_variant for index in (0, 26)], [37, 63])
                with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                    await self.bot.swap_container_items(0, 26)
                self.assertEqual(len(self.outgoing()), sent)

                self.set_slot(2, 0, self.stack(PAPER, 7, 37))
                retry, request = await self.submit_swap(self.bot.swap_container_items(0, 26), pending)
                self.assert_action(request, (CHEST, 0, 37), (CHEST, 26, 63))
                self.set_slot(2, 0, self.stack(PAPER, 7, 37))
                self.set_slot(2, 26, self.stack(STICK, 11, 63))
                self.reply(request, verdict="ERROR")
                self.assertEqual((await retry).result.name, "ERROR")
                retry, request = await self.submit_swap(self.bot.swap_container_items(0, 26), pending)
                self.assert_action(request, (CHEST, 0, 37), (CHEST, 26, 63))
                self.reply(request, [(CHEST, 0, 11, 63), (CHEST, 26, 7, 37)])
                self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_swap_write_failure_does_not_reserve_unsubmitted_or_settled_endpoints(self):
        self.observe_storage_actor(-201, 31)
        self.open_cart_slots()
        transport_error = OSError("controlled transport failure")

        async def fail_before_write(packet, **kwargs):
            raise transport_error

        with patch.object(self.stream, "send", fail_before_write):
            with self.assertRaises(OSError) as raised:
                await self.bot.swap_container_items(0, 26)
        self.assertIs(raised.exception, transport_error)
        self.assertEqual(len(self.outgoing()), 0)

        send = self.stream.send

        async def verdict_before_write_failure(packet, **kwargs):
            await send(packet, **kwargs)
            request, = packet.requests
            self.assert_action(request, (CHEST, 0, 37), (CHEST, 26, 63))
            self.reply(request, [(CHEST, 0, 11, 63), (CHEST, 26, 7, 37)])
            raise transport_error

        with patch.object(self.stream, "send", verdict_before_write_failure):
            self.assertEqual((await self.bot.swap_container_items(0, 26)).result.name, "SUCCESS")

        pending = self.hold_requests()
        retry, request = await self.submit_swap(self.bot.swap_container_items(0, 26), pending)
        self.assert_action(request, (CHEST, 0, 63), (CHEST, 26, 37))
        self.reply(request, [(CHEST, 0, 7, 37), (CHEST, 26, 11, 63)])
        self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_retained_minecart_verdict_stays_with_its_window_and_stream(self):
        self.observe_storage_actor(-201, 31)
        self.open_cart_slots()
        pending = self.hold_requests()
        _, request = await self.submit_swap(self.bot.swap_container_items(0, 26), pending, failure="send")

        self.open_cart_slots(ids=(91, 92))
        observed = self.bot.container_slots
        unrelated = self.b.ItemStackResponseInfo(
            client_request_id=self.b.ItemStackRequestId(raw_id=-999), result=self.b.ItemStackNetResult.ERROR,
        )
        self.emit(self.b.ItemStackResponsePacket(responses=[unrelated]))
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.swap_container_items(0, 26, timeout=.05)
        self.reply(request, [(CHEST, 0, 11, 63), (CHEST, 26, 7, 37)])
        self.assertEqual(self.bot.container_slots, observed)
        self.assertEqual(len(self.outgoing()), 1)

        _, request = await self.submit_swap(self.bot.swap_container_items(0, 26), pending, failure="decode")
        self.assert_action(request, (CHEST, 0, 91), (CHEST, 26, 92))
        inventory = self.bot._inventory
        self.assertIn(int(request.client_request_id.raw_id), inventory._pending_requests)
        await self.bot.close()
        self.assertEqual(inventory._pending_requests, {})

    def occupied_double_chest(self, *, position=range_tests.POSITION, paper_id=52, stick_id=80):
        cells = [self.stack() for _ in range(41)]
        cells[12] = self.stack(PAPER, 5, paper_id, user_data=b"paper")
        cells[40] = self.stack(STICK, 7, stick_id, user_data=b"stick")
        self.open_chest(*cells, position=position, width=54)

    def occupied_double_mixed(self, *, position=range_tests.POSITION, chest_id=31, player_id=39):
        self.occupied_double_chest(position=position)
        self.set_slot(2, 31, self.stack(PAPER, 5, chest_id, user_data=b"paper"))
        self.player_slot(31, self.stack(STICK, 7, player_id, user_data=b"stick"))

    @staticmethod
    def descriptor(item):
        return item.id, item.stack_size, item.net_id_variant, bytes(item.user_data_buffer)

    def assert_action(self, request, source, destination):
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.SwapActionData)
        for operand, wanted in ((action.source, source), (action.destination, destination)):
            address = operand.full_container_name
            self.assertEqual((address.name.name, operand.slot, int(operand.net_id_variant)), wanted)
            self.assertIsNone(address.dynamic_id)

    async def test_box_swap_commits_both_slots_and_keeps_whole_descriptors(self):
        self.open_chest(self.stack(PAPER, 5, 31, user_data=b"paper"),
                        self.stack(STICK, 7, 39, user_data=b"stick"), self.stack(DIAMOND, 2, 44))
        pending = self.hold_requests()
        original = {slot: self.descriptor(item) for slot, item in self.bot.container_slots.items()}
        events = []
        self.bot.subscribe_container_slot_changes(lambda change: events.append(
            (change.slot, tuple(self.descriptor(self.bot.container_slots[i]) for i in (0, 1))),
        ))
        swap = self.start(self.bot.swap_container_items(0, 1))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 0, 31), (CHEST, 1, 39))
        self.reply(request, [(CHEST, 0, 7, 39), (CHEST, 1, 5, 31)])
        verdict = await swap
        self.assertIsInstance(verdict, self.b.ItemStackResponseInfo)
        self.assertEqual((verdict.client_request_id.raw_id, verdict.result.name), (request.client_request_id.raw_id, "SUCCESS"))
        expected = dict(original)
        expected[0], expected[1] = original[1], original[0]
        self.assertEqual({slot: self.descriptor(item) for slot, item in self.bot.container_slots.items()}, expected)
        self.assertEqual(events, [(0, (expected[0], expected[1])), (1, (expected[0], expected[1]))])
        self.assertEqual(len(self.outgoing()), 1)

    async def test_verified_double_swaps_cross_half_slots_from_either_side(self):
        self.observe_chest_pair()
        pending = self.hold_requests()
        for position in (range_tests.POSITION, range_tests.EAST):
            with self.subTest(position=position):
                self.occupied_double_chest(position=position)
                swap = self.start(self.bot.swap_container_items(12, 40))
                request = await asyncio.wait_for(pending.get(), 1)
                self.assert_action(request, (CHEST, 12, 52), (CHEST, 40, 80))
                self.reply(request, [(CHEST, 12, 7, 80), (CHEST, 40, 5, 52)])
                self.assertEqual((await swap).result.name, "SUCCESS")
                self.assertEqual(self.descriptor(self.bot.container_slots[12]), (STICK, 7, 80, b"stick"))
                self.assertEqual(self.descriptor(self.bot.container_slots[40]), (PAPER, 5, 52, b"paper"))

    async def test_verified_double_rejects_out_of_range_in_each_area(self):
        self.observe_chest_pair()
        self.occupied_double_chest()
        for first, second, area in ((12, 54, "container"), (54, 40, "container"), (40, 40, "container"),
                                    (-1, 40, "container"), (12, True, "container"), (31, 36, "inventory"),
                                    (54, 31, "inventory"), (True, 31, "inventory")):
            with self.subTest(first=first, second=second, area=area), self.assertRaises(ValueError):
                await self.bot.swap_container_items(first, second, other_area=area)
        self.observe_chest_pair_root(range_tests.POSITION)
        self.observe_chest_pair_root(range_tests.EAST)
        self.occupied_chest()
        with self.assertRaisesRegex(ValueError, "0..26"):
            await self.bot.swap_container_items(31, 31, other_area="inventory")
        self.assertEqual(self.outgoing(), [])

    async def test_verified_double_mixed_same_number_swap_and_swap_back(self):
        self.observe_chest_pair()
        pending = self.hold_requests()
        for position in (range_tests.POSITION, range_tests.EAST):
            with self.subTest(position=position):
                self.occupied_double_mixed(position=position)
                paper, stick = (PAPER, 5, 31, b"paper"), (STICK, 7, 39, b"stick")
                for box, player in ((paper, stick), (stick, paper)):
                    swap = self.start(self.bot.swap_container_items(31, 31, other_area="inventory"))
                    request = await asyncio.wait_for(pending.get(), 1)
                    self.assert_action(request, (CHEST, 31, box[2]), (PLAYER, 31, player[2]))
                    self.reply(request, [(PLAYER, 31, box[1], box[2]), (CHEST, 31, player[1], player[2])])
                    result = await swap
                    self.assertEqual((result.result.name, result.client_request_id.raw_id),
                                     ("SUCCESS", request.client_request_id.raw_id))
                    self.assertEqual(self.descriptor(self.bot.container_slots[31]), player)
                    self.assertEqual(self.descriptor(self.bot.inventory_slots[31]), box)
                    self.assertEqual(self.descriptor(self.bot.container_slots[40]), (STICK, 7, 80, b"stick"))
        self.assertEqual(len(self.outgoing()), 4)

    async def test_double_mixed_window_and_pair_still_required_at_write(self):
        original = self.stream.send
        for change in ("unpair", "reopen"):
            with self.subTest(change=change):
                self.observe_chest_pair()
                self.occupied_double_mixed()
                entered, release = asyncio.Event(), asyncio.Event()

                async def gated(packet, **kwargs):
                    if isinstance(packet, self.b.ItemStackRequestPacket):
                        entered.set()
                        await release.wait()
                    await original(packet, **kwargs)

                self.stream.send = gated
                swapping = self.start(self.bot.swap_container_items(31, 31, other_area="inventory"))
                await asyncio.wait_for(entered.wait(), 1)
                if change == "unpair":
                    self.observe_chest_pair_root(range_tests.EAST)
                    self.observe_chest_pair()
                else:
                    self.occupied_double_mixed(position=range_tests.EAST, chest_id=62, player_id=63)
                release.set()
                with self.assertRaisesRegex(RuntimeError, "window changed"):
                    await swapping
                if change == "unpair":
                    with self.assertRaisesRegex(RuntimeError, "verified double chest"):
                        await self.bot.swap_container_items(31, 31, other_area="inventory")
        self.assertEqual(self.outgoing(), [])

    async def test_double_mixed_late_reply_releases_both_endpoints_without_touching_reopened_values(self):
        self.observe_chest_pair()
        self.occupied_double_mixed()
        pending = self.hold_requests()
        old = self.start(self.bot.swap_container_items(31, 31, other_area="inventory"))
        first = await asyncio.wait_for(pending.get(), 1)
        old.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await old
        window = self.bot.open_window
        self.occupied_double_mixed(position=range_tests.EAST, chest_id=62, player_id=63)
        self.assertIsNot(self.bot.open_window, window)
        self.assertEqual(self.bot.open_window.container_id, window.container_id)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.swap_container_items(31, 31, other_area="inventory")
        self.reply(first, [(CHEST, 31, 7, 39), (PLAYER, 31, 5, 31)])
        self.assertEqual(self.descriptor(self.bot.container_slots[31]), (PAPER, 5, 62, b"paper"))
        self.assertEqual(self.descriptor(self.bot.inventory_slots[31]), (STICK, 7, 63, b"stick"))
        self.assertEqual(len(self.outgoing()), 1)

        next_swap = self.start(self.bot.swap_container_items(31, 31, other_area="inventory"))
        second = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(second, (CHEST, 31, 62), (PLAYER, 31, 63))
        self.reply(second, [(CHEST, 31, 7, 63), (PLAYER, 31, 5, 62)])
        self.assertEqual((await next_swap).result.name, "SUCCESS")

    async def test_double_mixed_one_sided_receipt_cannot_authorize_either_slot_without_fresh_data(self):
        self.observe_chest_pair()
        self.occupied_double_mixed()
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(31, 31, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(CHEST, 31, 7, 39)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(self.descriptor(self.bot.container_slots[31]), (PAPER, 5, 31, b"paper"))
        self.assertEqual(self.descriptor(self.bot.inventory_slots[31]), (STICK, 7, 39, b"stick"))
        self.set_slot(2, 31, self.stack(PAPER, 5, 62, user_data=b"paper"))
        with self.assertRaisesRegex(RuntimeError, "observed occupied"):
            await self.bot.swap_container_items(31, 31, other_area="inventory")
        self.assertEqual(len(self.outgoing()), 1)
        self.player_slot(31, self.stack(STICK, 7, 63, user_data=b"stick"))
        retry = self.start(self.bot.swap_container_items(31, 31, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 31, 62), (PLAYER, 31, 63))
        self.reply(request, [(CHEST, 31, 7, 63), (PLAYER, 31, 5, 62)])
        self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_double_pair_change_before_write_requires_a_fresh_window(self):
        self.observe_chest_pair()
        self.occupied_double_chest()
        original = self.stream.send
        entered, release = asyncio.Event(), asyncio.Event()

        async def gated(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                entered.set()
                await release.wait()
            await original(packet, **kwargs)

        self.stream.send = gated
        swapping = self.start(self.bot.swap_container_items(12, 40))
        await asyncio.wait_for(entered.wait(), 1)
        self.observe_chest_pair_root(range_tests.EAST)
        self.observe_chest_pair()
        release.set()
        with self.assertRaisesRegex(RuntimeError, "window changed"):
            await swapping
        with self.assertRaisesRegex(RuntimeError, "verified double chest"):
            await self.bot.swap_container_items(12, 40)
        self.assertEqual(self.outgoing(), [])

    async def test_double_cancelled_swap_reserves_physical_slots_through_reopen_and_ignores_late_receipt(self):
        self.observe_chest_pair()
        self.occupied_double_chest()
        pending = self.hold_requests()
        old = self.start(self.bot.swap_container_items(12, 40))
        old_request = await asyncio.wait_for(pending.get(), 1)
        old.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await old
        self.emit(self.b.ContainerClosePacket(container_id=2, container_type=self.b.ContainerType.CONTAINER))
        self.occupied_double_chest(position=range_tests.EAST, paper_id=64, stick_id=88)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.swap_container_items(40, 12)
        self.assertEqual(len(self.outgoing()), 1)
        self.reply(old_request, [(CHEST, 12, 7, 80), (CHEST, 40, 5, 52)])
        self.assertEqual(self.descriptor(self.bot.container_slots[12]), (PAPER, 5, 64, b"paper"))
        self.assertEqual(self.descriptor(self.bot.container_slots[40]), (STICK, 7, 88, b"stick"))

        current = self.start(self.bot.swap_container_items(40, 12))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 40, 88), (CHEST, 12, 64))
        self.reply(request, [(CHEST, 12, 7, 88), (CHEST, 40, 5, 64)])
        self.assertEqual((await current).result.name, "SUCCESS")

    async def test_mixed_same_number_swap_uses_distinct_domains_and_observer_views(self):
        self.occupied_chest()
        self.player_slot(0, self.stack(DIAMOND, 9, 52))
        pending = self.hold_requests()
        original = tuple(self.descriptor(items[0]) for items in (self.bot.container_slots, self.bot.inventory_slots))
        events = []

        def record(area):
            events.append((area, tuple(self.descriptor(items[0])
                                       for items in (self.bot.container_slots, self.bot.inventory_slots))))

        self.bot.subscribe_container_slot_changes(lambda _: record("container"))
        self.bot.subscribe_inventory_changes(lambda _: record("inventory"))
        swap = self.start(self.bot.swap_container_items(0, 0, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 0, 31), (PLAYER, 0, 52))
        self.reply(request, [(PLAYER, 0, 5, 31), (CHEST, 0, 9, 52)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(events, [("container", original[::-1]), ("inventory", original[::-1])])
        self.assertEqual(self.descriptor(self.bot.container_slots[1]), (STICK, 7, 39, b""))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_invalid_and_unobserved_slots_fail_before_sending(self):
        self.occupied_chest()
        for first, second, area in ((0, 0, "container"), (0, 1, "chest"), (27, 1, "container"),
                                    (0, 27, "container"), (0, 36, "inventory"), (True, 1, "container")):
            with self.subTest(first=first, second=second, area=area), self.assertRaises(ValueError):
                await self.bot.swap_container_items(first, second, other_area=area)
        for item in (self.stack(STICK, 7), self.stack(), self.stack(STICK, 7, 31)):
            self.set_slot(2, 1, item)
            with self.assertRaisesRegex(RuntimeError, "stack network IDs"):
                await self.bot.swap_container_items(0, 1)
        self.set_slot(2, 1, self.stack(PAPER, 7, 52))
        with self.assertRaisesRegex(ValueError, "different item types"):
            await self.bot.swap_container_items(0, 1)
        with self.assertRaisesRegex(RuntimeError, "observed occupied"):
            await self.bot.swap_container_items(0, 1, other_area="inventory")
        self.assertEqual(self.outgoing(), [])

    async def test_rejects_other_block_and_incomplete_or_double_window(self):
        for block, width in (("minecraft:chest", None), ("minecraft:chest", 26), ("minecraft:chest", 54),
                             ("minecraft:barrel", 27), ("minecraft:trapped_chest", 27)):
            with self.subTest(block=block, width=width):
                self.observe_block(block)
                self.occupied_chest(width=width)
                with self.assertRaisesRegex(RuntimeError, "ordinary single chest"):
                    await self.bot.swap_container_items(0, 1)
                with self.assertRaisesRegex(RuntimeError, "verified double chest"):
                    await self.bot.swap_container_items(31, 31, other_area="inventory")
        self.observe_chest_pair()
        self.open_chest(width=54, entity_unique_id=35)
        with self.assertRaisesRegex(RuntimeError, "verified double chest"):
            await self.bot.swap_container_items(31, 31, other_area="inventory")
        self.assertEqual(self.outgoing(), [])

    async def test_before_write_checks_window_generation_and_fresh_slot(self):
        original = self.stream.send
        for area, change, message in (
            ("container", lambda: self.set_slot(2, 1, self.stack(STICK, 6, 48)), "slots changed"),
            ("inventory", lambda: self.player_slot(1, self.stack(STICK, 2, 61)), "slots changed"),
            ("container", self.occupied_chest, "window changed"),
            ("container", lambda: (self.observe_block("minecraft:air"), self.observe_block("minecraft:chest")),
             "window changed"),
        ):
            with self.subTest(area=area, message=message):
                self.occupied_chest()
                self.player_slot(1, self.stack(STICK, 5, 60))
                entered, release = asyncio.Event(), asyncio.Event()

                async def gated(packet, **kwargs):
                    if isinstance(packet, self.b.ItemStackRequestPacket):
                        entered.set()
                        await release.wait()
                    await original(packet, **kwargs)

                self.stream.send = gated
                swapping = self.start(self.bot.swap_container_items(0, 1, other_area=area))
                await asyncio.wait_for(entered.wait(), 1)
                change()
                release.set()
                with self.assertRaisesRegex(RuntimeError, message):
                    await swapping
        self.assertEqual(self.outgoing(), [])

    async def test_one_sided_or_wrong_identity_success_keeps_history_and_blocks_reuse(self):
        pending = self.hold_requests()
        for verdict, corrections in (
            ("ERROR", []),
            ("SUCCESS", [(CHEST, 0, 7, 39)]),
            ("SUCCESS", [(CHEST, 0, 7, 39), (CHEST, 1, 5, 39)]),
            ("SUCCESS", [(CHEST, 0, 7, 39), (CHEST, 1, 5, 31), (CHEST, 1, 5, 31)]),
        ):
            with self.subTest(verdict=verdict, corrections=corrections):
                self.occupied_chest()
                events = []
                self.bot.subscribe_container_slot_changes(events.append)
                swap = self.start(self.bot.swap_container_items(0, 1))
                request = await asyncio.wait_for(pending.get(), 1)
                self.reply(request, corrections, verdict=verdict)
                self.assertEqual((await swap).result.name, verdict)
                self.assertEqual(self.descriptor(self.bot.container_slots[0]), (PAPER, 5, 31, b""))
                self.assertEqual(self.descriptor(self.bot.container_slots[1]), (STICK, 7, 39, b""))
                self.assertEqual(events, [])
                self.set_slot(2, 0, self.stack(PAPER, 5, 33))
                with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                    await self.bot.swap_container_items(0, 1)
        self.assertEqual(len(self.outgoing()), 4)

        self.set_slot(2, 1, self.stack(STICK, 7, 41))
        swap = self.start(self.bot.swap_container_items(0, 1))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 0, 33), (CHEST, 1, 41))
        self.reply(request, [(CHEST, 0, 7, 41), (CHEST, 1, 5, 33)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(self.descriptor(self.bot.container_slots[0]), (STICK, 7, 41, b""))

    async def test_inflight_mixed_exchange_blocks_overlaps_and_preserves_newer_values(self):
        self.occupied_chest()
        self.player_slot(0, self.stack(DIAMOND, 9, 52))
        self.player_slot(1, self.stack())
        self.player_slot(2, self.stack(STICK, 5, 60))
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 0, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.swap_container_items(0, 1)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.move_inventory_item(0, 1)
        self.assertEqual(len(self.outgoing()), 1)
        ordinary = self.start(self.bot.move_inventory_item(2, 1))
        move = await asyncio.wait_for(pending.get(), 1)
        self.reply(move, [(PLAYER, 2, 4, 60), (PLAYER, 1, 1, 63)])
        self.assertEqual((await ordinary).result.name, "SUCCESS")

        self.player_slot(0, self.stack(DIAMOND, 6, 62))
        self.reply(request, [(CHEST, 0, 9, 52), (PLAYER, 0, 5, 31)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(self.descriptor(self.bot.inventory_slots[0]), (DIAMOND, 6, 62, b""))
        self.assertEqual(self.descriptor(self.bot.container_slots[0]), (PAPER, 5, 31, b""))

    async def test_newer_matching_observation_is_retained_on_dual_receipt(self):
        self.occupied_chest()
        self.player_slot(0, self.stack(DIAMOND, 9, 52))
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 0, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.player_slot(0, self.stack(DIAMOND, 9, 52))
        self.player_slot(0, self.stack(PAPER, 5, 31))
        received = self.bot.inventory_slots[0]
        self.reply(request, [(CHEST, 0, 9, 52), (PLAYER, 0, 5, 31)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertIs(self.bot.inventory_slots[0], received)
        self.assertEqual(self.descriptor(self.bot.container_slots[0]), (DIAMOND, 9, 52, b""))

    async def test_box_swap_and_explicit_armor_equip_only_lock_overlapping_endpoints(self):
        armor = "ARMOR_CONTAINER"
        helmet = 1236
        pending = self.hold_requests()
        for box_first in (True, False):
            with self.subTest(box_first=box_first):
                chest_item, player_item = (helmet, PAPER) if box_first else (PAPER, helmet)
                self.open_chest(self.stack(chest_item, 1, 31))
                self.player_slot(12, self.stack(player_item, 1, 52))
                self.player_slot(13, self.stack(helmet, 1, 53))
                self.set_slot(self.b.ContainerID.ARMOR, 0, self.stack())
                self.set_slot(self.b.ContainerID.ARMOR, 1, self.stack())

                if box_first:
                    exchange = self.start(self.bot.swap_container_items(0, 12, other_area="inventory"))
                    swap_request = await asyncio.wait_for(pending.get(), 1)
                    self.set_slot(2, 0, self.stack(PAPER, 1, 52))
                    self.player_slot(12, self.stack(helmet, 1, 31))
                    with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                        await self.bot.equip_armor(12, 1)
                    self.assertTrue(pending.empty())
                    equip = self.start(self.bot.equip_armor(13, 0))
                    equip_request = await asyncio.wait_for(pending.get(), 1)
                    equipped_source = 13
                    swapped_player = 12
                    swap_receipts = [(CHEST, 0, 1, 52), (PLAYER, swapped_player, 1, 31)]
                else:
                    equip = self.start(self.bot.equip_armor(12, 0))
                    equip_request = await asyncio.wait_for(pending.get(), 1)
                    with self.assertRaisesRegex(RuntimeError, "unsettled item-stack request"):
                        await self.bot.swap_container_items(0, 12, other_area="inventory")
                    self.assertTrue(pending.empty())
                    swapped_player = 13
                    exchange = self.start(self.bot.swap_container_items(0, swapped_player, other_area="inventory"))
                    swap_request = await asyncio.wait_for(pending.get(), 1)
                    equipped_source = 12
                    swap_receipts = [(CHEST, 0, 1, 53), (PLAYER, swapped_player, 1, 31)]

                action, = equip_request.actions
                self.assertEqual((action.source.slot, action.destination.full_container_name.name.name,
                                  action.destination.slot), (equipped_source, armor, 0))
                self.reply(equip_request, [(PLAYER, equipped_source, 0, None), (armor, 0, 1, 61)])
                self.assertEqual((await equip).result.name, "SUCCESS")
                self.assertEqual(self.bot.armor_slots[0].id, helmet)
                self.assertFalse(exchange.done())
                self.reply(swap_request, swap_receipts)
                self.assertEqual((await exchange).result.name, "SUCCESS")
                self.assertEqual(self.bot.inventory_slots[swapped_player].id, chest_item)

    async def test_late_mixed_receipt_does_not_write_to_same_number_reopened_window(self):
        self.occupied_chest()
        self.player_slot(0, self.stack(DIAMOND, 9, 52))
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 0, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        old = self.bot.open_window
        self.open_chest(self.stack(STICK, 4, 80), self.stack(DIAMOND, 2, 81))
        self.assertEqual(self.bot.open_window.container_id, old.container_id)
        self.assertIsNot(self.bot.open_window, old)
        self.player_slot(0, self.stack(PAPER, 3, 83))
        self.reply(request, [(CHEST, 0, 9, 52), (PLAYER, 0, 5, 31)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(self.descriptor(self.bot.container_slots[0]), (STICK, 4, 80, b""))
        self.assertEqual(self.descriptor(self.bot.inventory_slots[0]), (PAPER, 3, 83, b""))

    async def test_close_submission_expires_swap_authority_before_acknowledgment(self):
        self.occupied_chest()
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 1))
        request = await asyncio.wait_for(pending.get(), 1)
        window = self.bot.open_window
        close = self.start(self.bot.close_container())
        async with asyncio.timeout(1):
            while not any(isinstance(packet, self.b.ContainerClosePacket) for packet in self.stream.sent):
                await asyncio.sleep(0)
        self.assertIs(self.bot.open_window, window)
        self.reply(request, [(CHEST, 0, 7, 39), (CHEST, 1, 5, 31)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(self.descriptor(self.bot.container_slots[0]), (PAPER, 5, 31, b""))
        with self.assertRaisesRegex(RuntimeError, "ordinary single chest"):
            await self.bot.swap_container_items(0, 1)
        self.assertEqual(len(self.outgoing()), 1)
        self.emit(self.b.ContainerClosePacket(container_id=window.container_id,
                                              container_type=self.b.ContainerType.CONTAINER))
        self.assertIs(await close, window)

    async def test_close_submission_does_not_make_a_stale_main_swap_slot_writable(self):
        self.observe_storage_actor(-201, 31)
        pending = self.hold_requests()
        for layout, cancelled in product(("minecart", "ordinary_chest"), (False, True)):
            with self.subTest(layout=layout, cancelled=cancelled):
                if layout == "minecart":
                    self.open_cart_slots()
                else:
                    self.occupied_chest()
                    self.set_slot(2, 26, self.stack(STICK, 11, 63))
                self.player_slot(26, self.stack(DIAMOND, 9, 27))
                self.player_slot(27, self.stack())
                self.player_slot(9, self.stack(PAPER, 3, 51))
                self.player_slot(10, self.stack())
                swap = self.start(self.bot.swap_container_items(26, 26, other_area="inventory"))
                request = await asyncio.wait_for(pending.get(), 1)
                self.assert_action(request, (CHEST, 26, 63), (PLAYER, 26, 27))
                if cancelled:
                    swap.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await swap
                window = self.bot.open_window
                sent_close = sum(isinstance(packet, self.b.ContainerClosePacket) for packet in self.stream.sent)
                closing = self.start(self.bot.close_container())
                try:
                    async with asyncio.timeout(1):
                        while sum(isinstance(packet, self.b.ContainerClosePacket) for packet in self.stream.sent) == sent_close:
                            await asyncio.sleep(0)
                    self.assertIs(self.bot.open_window, window)
                    self.player_slot(26, self.stack(DIAMOND, 9, 27))
                    self.reply(request, [(CHEST, 26, 9, 27), (PLAYER, 26, 11, 63)])
                    if not cancelled:
                        self.assertEqual((await swap).result.name, "SUCCESS")
                    self.assertEqual(self.bot.container_slots[26].net_id_variant, 63)
                    self.assertEqual(self.bot.inventory_slots[26].net_id_variant, 27)
                    sent = len(self.outgoing())
                    with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                        try:
                            await self.bot.move_inventory_item(26, 27, timeout=.1)
                        except TimeoutError:
                            stale = pending.get_nowait()
                            self.reply(stale, verdict="ERROR")
                            self.fail(f"stale main stack reached transport: {range_tests.RangeTransferTests.action(stale)}")
                    self.assertEqual(len(self.outgoing()), sent)

                    moving = self.start(self.bot.move_inventory_item(9, 10))
                    other = await asyncio.wait_for(pending.get(), 1)
                    self.reply(other, [(PLAYER, 9, 2, 51), (PLAYER, 10, 1, 84)])
                    self.assertEqual((await moving).result.name, "SUCCESS")

                    self.player_slot(26, self.stack(STICK, 11, 63))
                    moving = self.start(self.bot.move_inventory_item(26, 27))
                    fresh = await asyncio.wait_for(pending.get(), 1)
                    action, = fresh.actions
                    self.assertEqual((action.source.slot, action.source.net_id_variant), (26, 63))
                    self.reply(fresh, [(PLAYER, 26, 10, 63), (PLAYER, 27, 1, 85)])
                    self.assertEqual((await moving).result.name, "SUCCESS")
                finally:
                    self.emit(self.b.ContainerClosePacket(container_id=window.container_id,
                                                          container_type=self.b.ContainerType.CONTAINER))
                    self.assertIs(await closing, window)

    async def test_incomplete_mixed_receipt_blocks_each_normal_write_until_its_slot_refreshes(self):
        self.occupied_chest()
        self.player_slot(0, self.stack(DIAMOND, 9, 52))
        self.player_slot(1, self.stack())
        self.player_slot(3, self.stack(STICK, 2, 55))
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 0, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        queued_take = self.start(self.bot.take_from_container(0, 1, timeout=0.25))
        await asyncio.sleep(0)
        self.reply(request, [(CHEST, 0, 9, 52)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await queued_take

        for operation in (
            lambda: self.bot.take_from_container(0, 1, timeout=0.25),
            lambda: self.bot.put_into_container(3, 0, timeout=0.25),
            lambda: self.bot.take_from_container(1, 0, timeout=0.25),
            lambda: self.bot.move_inventory_item(0, 1, timeout=0.25),
            lambda: self.bot.swap_inventory_items(0, 3, timeout=0.25),
            lambda: self.bot.drop_inventory_item(0, timeout=0.25),
        ):
            with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
                await operation()
        self.assertEqual(len(self.outgoing()), 1)
        self.assertEqual(self.descriptor(self.bot.container_slots[0]), (PAPER, 5, 31, b""))
        self.assertEqual(self.descriptor(self.bot.inventory_slots[0]), (DIAMOND, 9, 52, b""))

        self.set_slot(2, 2, self.stack(PAPER, 3, 44))
        self.player_slot(2, self.stack())
        independent_range = self.start(transfer_range(
            self.bot, direction="take", item="minecraft:paper", count=1,
            source_slots=range(0, 3), destination_slots=range(2, 3),
        ))
        range_request = await asyncio.wait_for(pending.get(), 1)
        action, = range_request.actions
        self.assertEqual((action.source.slot, action.source.net_id_variant), (2, 44))
        self.reply(range_request, [(CHEST, 2, 2, 44), (PLAYER, 2, 1, 61)])
        self.assertEqual((await independent_range).confirmed_count, 1)

        self.set_slot(2, 0, self.stack(DIAMOND, 9))
        self.player_slot(0, self.stack(PAPER, 5))
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.move_inventory_item(0, 1, timeout=0.25)
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.take_from_container(0, 1, timeout=0.25)
        self.assertEqual(len(self.outgoing()), 2)

        independent = self.start(self.bot.take_from_container(1, 3))
        independent_request = await asyncio.wait_for(pending.get(), 1)
        self.reply(independent_request, [(CHEST, 1, 6, 39), (PLAYER, 3, 3, 55)])
        self.assertEqual((await independent).result.name, "SUCCESS")

        self.set_slot(2, 0, self.stack(DIAMOND, 9, 62))
        from_chest = self.start(self.bot.take_from_container(0, 1))
        take_request = await asyncio.wait_for(pending.get(), 1)
        action, = take_request.actions
        self.assertEqual((action.source.net_id_variant, action.destination.net_id_variant), (62, 0))
        self.reply(take_request, [(CHEST, 0, 8, 62), (PLAYER, 1, 1, 63)])
        self.assertEqual((await from_chest).result.name, "SUCCESS")
        with self.assertRaisesRegex(RuntimeError, "fresh server observation"):
            await self.bot.move_inventory_item(0, 3, timeout=0.25)

        self.content(self.stack(PAPER, 5, 64), width=36,
                     inventory_id=self.b.ContainerID.INVENTORY, name=PLAYER)
        retry = self.start(self.bot.swap_container_items(0, 0, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 0, 62), (PLAYER, 0, 64))
        self.reply(request, [(CHEST, 0, 5, 64), (PLAYER, 0, 8, 62)])
        self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_recipe_queries_count_only_confirmed_player_slots_after_mixed_swap(self):
        b = self.b
        self.open_chest(self.stack(PAPER, 1, 31))
        self.player_slot(12, self.stack(DIAMOND, 1, 52))
        self.player_slot(13, self.stack(PAPER, 1, 55))
        self.emit(b.GameRulesChangedPacket(rule_data=b.GameRulesChangedPacketData(
            rules=[b.GameRule(name="doLimitedCrafting", value=False)],
        )))
        self.emit(b.CraftingDataPacket(shapeless_recipes=[
            b.ShapelessRecipePayload(
                recipe_id=f"test:{material}", net_id=net_id, tag="crafting_table",
                ingredients=[b.SerializedRecipeIngredient(
                    descriptor={"name": f"minecraft:{material}"}, stack_size=1, aux_value=0,
                )],
                results=[b.SerializedNetworkItemInstanceDescriptor(id=result, stack_size=1)],
            )
            for material, net_id, result in (("diamond", 1, STICK), ("paper", 2, range_tests.SNOWBALL))
        ]))

        self.assertEqual(self.bot.recipes_for("minecraft:stick"), (self.bot.get_recipe(1),))
        self.assertEqual(self.bot.plan_recipe_delta(1).materials, ((RecipeItemAmount(
            DIAMOND, 0, 1, "minecraft:diamond",
        ),),))

        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 12, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(CHEST, 0, 1, 52)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(self.descriptor(self.bot.inventory_slots[12]), (DIAMOND, 1, 52, b""))
        self.assertEqual(self.bot.inventory_count(DIAMOND), 1)

        with self.subTest(query="discovery"):
            self.assertEqual(self.bot.recipes_for("minecraft:stick"), ())
        with self.subTest(query="allocation"):
            self.assertIsNone(self.bot.plan_recipe_delta(1))
        self.assertEqual(self.bot.recipes_for("minecraft:snowball"), (self.bot.get_recipe(2),))
        self.assertEqual(self.bot.plan_recipe_delta(2).materials, ((RecipeItemAmount(
            PAPER, 0, 1, "minecraft:paper",
        ),),))
        self.assertEqual(self.bot.recipes_for("minecraft:snowball", min_result_count=2), ())
        self.assertIsNone(self.bot.plan_recipe_delta(2, times=2))

        self.player_slot(12, self.stack(PAPER, 1, 61))
        self.assertEqual(self.bot.recipes_for("minecraft:stick"), ())
        self.assertIsNone(self.bot.plan_recipe_delta(1))
        self.assertEqual(self.bot.recipes_for("minecraft:snowball", min_result_count=2), (self.bot.get_recipe(2),))
        self.assertEqual(self.bot.plan_recipe_delta(2, times=2).materials, ((RecipeItemAmount(
            PAPER, 0, 2, "minecraft:paper",
        ),),))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_harvest_selection_skips_mixed_swap_slot_until_a_complete_observation(self):
        b = self.b
        pickaxe = range_tests.IRON_PICKAXE
        target = (3, 100, 0)
        self.observe_block("minecraft:stone", target)
        self.open_chest(self.stack(PAPER, 1, 31))
        self.player_slot(0, self.stack())
        self.player_slot(12, self.stack(pickaxe, 1, 52))
        self.player_slot(13, self.stack(pickaxe, 1, 55))
        self.assertEqual(self.bot.best_harvest_tool(target).slot, 12)

        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 12, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(CHEST, 0, 1, 52)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.emit(b.ContainerClosePacket(container_id=2, container_type=b.ContainerType.CONTAINER))
        self.emit(b.ContainerOpenPacket(container_id=b.ContainerID.INVENTORY, type=b.ContainerType.INVENTORY))
        self.assertEqual(self.bot.inventory_slots[12].net_id_variant, 52)
        self.assertEqual(self.bot.best_harvest_tool(target).slot, 13)

        async def equip_from(source, net_id, equipped_id):
            equip = self.start(self.bot.equip_harvest_tool(target, timeout=1))
            request = await asyncio.wait_for(pending.get(), 1)
            action, = request.actions
            self.assertEqual((action.source.slot, action.source.net_id_variant, action.destination.slot),
                             (source, net_id, 0))
            self.reply(request, [(PLAYER, source, 0, None), (PLAYER, 0, 1, equipped_id)])
            self.assertEqual((await equip).slot, 0)
            self.assertEqual(self.stream.sent[-1].item.net_id_variant, equipped_id)

        await equip_from(13, 55, 61)
        self.player_slot(0, self.stack())
        sent = tuple(self.stream.sent)
        self.assertIsNone(self.bot.best_harvest_tool(target))
        self.assertIsNone(await self.bot.equip_harvest_tool(target))
        self.assertEqual(tuple(self.stream.sent), sent)

        self.player_slot(12, self.stack(pickaxe, 1, 62))
        self.assertEqual(self.bot.best_harvest_tool(target).slot, 12)
        await equip_from(12, 62, 63)

    async def test_chest_refill_skips_unconfirmed_tool_and_recovers_after_observation(self):
        pickaxe = range_tests.IRON_PICKAXE
        target = (3, 100, 0)
        self.observe_block("minecraft:stone", target)
        self.content(width=36, inventory_id=self.b.ContainerID.INVENTORY, name=PLAYER)
        self.open_chest(self.stack(pickaxe, 1, 52), self.stack(pickaxe, 1, 55), self.stack(PAPER, 1, 31))
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 2))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(CHEST, 2, 1, 52)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(self.bot.container_slots[0].net_id_variant, 52)

        async def refill(indices, *, max_tools=1):
            return await equip_harvest_tool_from_chest(
                self.bot, target, chest=range_tests.POSITION, chest_slots=indices, timeout=1, max_tools=max_tools,
            )

        async def take_once(indices, slot, network_id, received_id, *, max_tools=1):
            task = self.start(refill(indices, max_tools=max_tools))
            request = await asyncio.wait_for(pending.get(), 1)
            action, = request.actions
            self.assertEqual((action.source.slot, action.source.net_id_variant), (slot, network_id))
            self.reply(request, [(CHEST, slot, 0, None), (PLAYER, 0, 1, received_id)])
            return await task

        sent = tuple(self.stream.sent)
        self.assertEqual((await refill(range(1))).status, "unobserved")
        self.assertEqual(tuple(self.stream.sent), sent)
        result = await take_once(range(2), 1, 55, 61)
        self.assertEqual((result.status, result.tool.slot, result.transfer.confirmed_count), ("equipped", 0, 1))

        self.player_slot(0, self.stack())
        self.set_slot(2, 0, self.stack(pickaxe, 1))
        self.set_slot(2, 1, self.stack(pickaxe, 1, 56))
        result = await take_once(range(2), 1, 56, 64, max_tools=2)
        self.assertEqual((result.status, result.tool, result.transfer.confirmed_count), ("unobserved", None, 1))

        self.player_slot(0, self.stack())
        self.set_slot(2, 0, self.stack(pickaxe, 1, 62))
        result = await take_once(range(1), 0, 62, 63)
        self.assertEqual((result.status, result.tool.slot, result.transfer.confirmed_count), ("equipped", 0, 1))

    async def test_put_range_skips_unknown_endpoints_and_player_refresh_is_independent(self):
        self.open_chest(self.stack(PAPER, 5, 31))
        self.player_slot(12, self.stack(DIAMOND, 2, 52))
        self.player_slot(13, self.stack(DIAMOND, 2, 55))
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 12, other_area="inventory"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(CHEST, 0, 2, 52)])
        self.assertEqual((await swap).result.name, "SUCCESS")

        async def put(name, source, target):
            return await transfer_range(
                self.bot, direction="put", item=name, count=1, source_slots=source, destination_slots=target,
            )

        for source, target in ((range(12, 13), range(1, 2)), (range(13, 14), range(1))):
            result = await put("minecraft:diamond", source, target)
            self.assertEqual((result.stop_reason, result.steps), ("unobserved", ()))
        self.assertEqual(len(self.outgoing()), 1)

        task = self.start(put("minecraft:diamond", range(12, 14), range(2)))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.source.slot, action.source.net_id_variant, action.destination.slot), (13, 55, 1))
        self.reply(request, [(PLAYER, 13, 1, 55), (CHEST, 1, 1, 61)])
        self.assertEqual((await task).confirmed_count, 1)

        self.player_slot(12, self.stack(PAPER, 5, 62))
        result = await put("minecraft:paper", range(12, 13), range(1))
        self.assertEqual((result.stop_reason, result.steps), ("unobserved", ()))
        self.assertEqual(len(self.outgoing()), 2)
        task = self.start(put("minecraft:paper", range(12, 13), range(3)))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.source.slot, action.source.net_id_variant, action.destination.slot), (12, 62, 2))
        self.reply(request, [(PLAYER, 12, 4, 62), (CHEST, 2, 1, 63)])
        self.assertEqual((await task).confirmed_count, 1)

    async def range_request(self, pending, operation):
        packet = self.start(pending.get())
        ready, _ = await asyncio.wait((operation, packet), timeout=1, return_when=asyncio.FIRST_COMPLETED)
        if operation in ready:
            self.fail(f"range stopped before writing: {(await operation).stop_reason}")
        self.assertIn(packet, ready, "range request was not sent")
        return packet.result()

    async def test_cross_container_ranges_skip_slots_missing_ordinary_transfer_corrections(self):
        self.open_chest(self.stack(PAPER, 5, 31), self.stack(PAPER, 5, 39))
        self.player_slot(9, self.stack(PAPER, 60, 52))
        self.player_slot(10, self.stack())
        pending = self.hold_requests()
        ordinary = self.start(self.bot.take_from_container(0, 9, 1))
        self.reply(await asyncio.wait_for(pending.get(), 1))
        self.assertIsNone((await ordinary).containers)

        options = dict(direction="take", item="minecraft:paper", count=1)
        unavailable = await transfer_range(self.bot, source_slots=range(1), destination_slots=range(9, 10), **options)
        self.assertEqual((unavailable.stop_reason, unavailable.steps, len(self.outgoing())), ("unconfirmed", (), 1))
        bounds = dict(source_slots=range(2), destination_slots=range(9, 11))
        for operation, arguments, source_count, destination_count in (
            (transfer_range, bounds, 4, 1), (transfer_item, {}, 3, 2),
        ):
            taking = self.start(operation(self.bot, **options, **arguments))
            request = await self.range_request(pending, taking)
            action, = request.actions
            self.assertEqual((action.source.slot, action.source.net_id_variant, action.destination.slot), (1, 39, 10))
            self.reply(request, [(CHEST, 1, source_count, 39), (PLAYER, 10, destination_count, 61)])
            self.assertEqual((await taking).confirmed_count, 1)

    async def test_range_plans_skip_fresh_descriptors_owned_by_pending_exchange(self):
        self.open_chest(self.stack(PAPER, 5, 31), self.stack(DIAMOND, 5, 39))
        self.player_slot(0, self.stack(DIAMOND, 5, 52))
        self.player_slot(1, self.stack(PAPER, 5, 55))
        self.player_slot(2, self.stack())
        self.player_slot(3, self.stack())
        self.player_slot(4, self.stack())
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 0, other_area="inventory"))
        exchange = await asyncio.wait_for(pending.get(), 1)
        self.set_slot(2, 0, self.stack(DIAMOND, 5, 52))
        self.player_slot(0, self.stack(PAPER, 5, 31))
        self.assertEqual((self.bot.container_slots[0].id, self.bot.inventory_slots[0].id), (DIAMOND, PAPER))

        options = dict(item="minecraft:diamond", count=1, destination_slots=range(2, 3))
        blocked = await transfer_range(self.bot, direction="take", source_slots=range(1), **options)
        self.assertEqual((blocked.stop_reason, blocked.steps, len(self.outgoing())), ("unconfirmed", (), 1))
        operations = (
            (transfer_range, dict(direction="take", source_slots=range(2), **options),
             (CHEST, 1, 4, 39), (PLAYER, 2, 1, 61)),
            (transfer_container_range, dict(source_slots=range(2), **options),
             (CHEST, 1, 3, 39), (CHEST, 2, 1, 62)),
        )
        for operation, arguments, source, destination in operations:
            moving = self.start(operation(self.bot, **arguments))
            request = await self.range_request(pending, moving)
            action, = request.actions
            self.assertEqual((action.source.slot, action.source.net_id_variant), (source[1], source[3]))
            self.reply(request, [source, destination])
            self.assertEqual((await moving).confirmed_count, 1)

        b = self.b
        self.emit(b.ContainerClosePacket(container_id=2, container_type=b.ContainerType.CONTAINER))
        self.emit(b.ContainerOpenPacket(container_id=b.ContainerID.INVENTORY, type=b.ContainerType.INVENTORY))

        self.emit(b.GameRulesChangedPacket(rule_data=b.GameRulesChangedPacketData(
            rules=[b.GameRule(name="doLimitedCrafting", value=False)],
        )))
        self.emit(b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
            recipe_id="test:paper", net_id=3587, tag="crafting_table",
            ingredients=[b.SerializedRecipeIngredient(
                descriptor={"name": "minecraft:paper"}, stack_size=1, aux_value=0,
            )],
            results=[b.SerializedNetworkItemInstanceDescriptor(id=STICK, stack_size=1)],
        )]))
        self.assertEqual(self.bot.recipes_for("minecraft:stick", min_result_count=6), (self.bot.get_recipe(3587),))
        sent = len(self.outgoing())
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.craft_recipe_auto(3587, 4, times=6)
        self.assertEqual(len(self.outgoing()), sent)
        crafting = self.start(self.bot.craft_recipe_auto(3587, 4))
        request = await asyncio.wait_for(pending.get(), 1)
        consumed = request.actions[2].source
        self.assertEqual((consumed.slot, consumed.net_id_variant), (1, 55))
        self.reply(request, [(PLAYER, 1, 4, 55), (PLAYER, 4, 1, 64)])
        self.assertEqual((await crafting).result.name, "SUCCESS")

        async def inventory_move(indices, slot, net_id, source_count, resulting_count):
            task = self.start(transfer_inventory_range(
                self.bot, item="minecraft:paper", count=1, source_slots=indices, destination_slots=range(3, 4),
            ))
            request = await asyncio.wait_for(pending.get(), 1)
            action, = request.actions
            self.assertEqual((action.source.slot, action.source.net_id_variant), (slot, net_id))
            self.reply(request, [(PLAYER, slot, source_count, net_id), (PLAYER, 3, resulting_count, 63)])
            self.assertEqual((await task).confirmed_count, 1)

        await inventory_move(range(2), 1, 55, 3, 1)
        self.assertFalse(swap.done())
        self.reply(exchange, [(CHEST, 0, 5, 52), (PLAYER, 0, 5, 31)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        await inventory_move(range(1), 0, 31, 4, 2)

    async def test_chest_replaced_before_swap_needs_reopen_and_new_contents(self):
        self.occupied_chest()
        first_window = self.bot.open_window
        self.observe_block("minecraft:air")
        self.observe_block("minecraft:chest")
        with self.assertRaisesRegex(RuntimeError, "ordinary single chest"):
            await self.bot.swap_container_items(0, 1, timeout=0.25)
        with self.assertRaisesRegex(RuntimeError, "endpoint changed"):
            await self.bot.take_from_container(0, 5, timeout=0.25)
        new_first, new_second = self.stack(PAPER, 2, 71), self.stack(STICK, 11, 73)
        self.content(new_first, new_second, width=27)
        with self.assertRaisesRegex(RuntimeError, "ordinary single chest"):
            await self.bot.swap_container_items(0, 1, timeout=0.25)

        self.open_chest(width=None)
        self.assertIsNot(self.bot.open_window, first_window)
        self.assertEqual(self.bot.open_window.container_id, first_window.container_id)
        with self.assertRaisesRegex(RuntimeError, "ordinary single chest"):
            await self.bot.swap_container_items(0, 1, timeout=0.25)
        self.assertEqual(self.outgoing(), [])
        self.content(new_first, new_second, width=27)
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_container_items(0, 1))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assert_action(request, (CHEST, 0, 71), (CHEST, 1, 73))
        self.reply(request, [(CHEST, 0, 11, 73), (CHEST, 1, 2, 71)])
        self.assertEqual((await swap).result.name, "SUCCESS")
