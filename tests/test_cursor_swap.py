import asyncio
import unittest

from endpilot import CursorObservation

import test_cursor_inventory as fixture


_APPLE = fixture._APPLE
_STICK = 323
_PAPER = 386
_CURSOR, _MAIN = fixture._CURSOR, fixture._MAIN
_SLOT = 11


class CursorSwapTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.CursorInventoryTests.asyncSetUp
    deliver = fixture.CursorInventoryTests.deliver
    cursor = fixture.CursorInventoryTests.cursor
    window = fixture.CursorInventoryTests.window
    slot = fixture.CursorInventoryTests.slot
    content = fixture.CursorInventoryTests.content
    requests = fixture.CursorInventoryTests.requests
    request = fixture.CursorInventoryTests.request
    start = fixture.CursorInventoryTests.start
    cancel = staticmethod(fixture.CursorInventoryTests.cancel)
    pause_target = fixture.CursorInventoryTests.pause_target
    verdict = fixture.CursorInventoryTests.verdict

    def item(self, item_id=0, amount=0, net_id=None, *, aux=0, block=0, data=b""):
        return self.b.SerializedNetworkItemStackDescriptor(
            id=item_id, stack_size=amount, net_id_variant=net_id, aux_value=aux,
            block_runtime_id=block, user_data_buffer=data,
        )

    @staticmethod
    def description(item):
        if item is None:
            return None
        return (item.id, item.stack_size, item.net_id_variant, item.aux_value,
                item.block_runtime_id, bytes(item.user_data_buffer))

    @property
    def current_cursor(self):
        return self.bot._inventory._cursor_item

    async def seed(self, *, slot=_SLOT):
        main = [self.item() for _ in range(36)]
        main[slot] = self.item(_STICK, 2, 1, aux=2, data=b"stick")
        main[12] = self.item(_APPLE, 2, 2)
        main[13] = self.item(_APPLE, 7, 3)
        await self.deliver(self.content(*main), self.window(),
                           self.cursor(self.item(_APPLE, 3, 5, aux=4, block=9, data=b"apple")))

    def assert_swap(self, request, cursor_id, main_id, *, slot=_SLOT):
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.SwapActionData)
        for part, expected in ((action.source, (_CURSOR, 0, cursor_id)),
                               (action.destination, (_MAIN, slot, main_id))):
            address = part.full_container_name
            self.assertEqual((address.name.name, part.slot, part.net_id_variant), expected)
            self.assertIsNone(address.dynamic_id)

    def success(self, request, *, slot=_SLOT, duplicate=False):
        return self.verdict(request, (_CURSOR, 0, 2, 1), (_MAIN, slot, 3, 5), duplicate=duplicate)

    async def test_round_trip_updates_both_descriptions_before_observers_run(self):
        for slot in (_SLOT, 0):
            with self.subTest(slot=slot):
                await self.seed(slot=slot)
                original = {index: self.description(item) for index, item in self.bot.inventory_slots.items()}
                cursor = self.description(self.current_cursor)
                observed = []
                def on_change(change):
                    observed.append((change.slot, self.description(self.current_cursor),
                                     self.description(self.bot.inventory_slots[slot])))

                stop = self.bot.subscribe_inventory_changes(on_change, slot=slot)
                offset = len(self.requests)
                try:
                    swapping = self.start(self.bot.swap_cursor_with_inventory(slot))
                    outgoing = await self.request(offset)
                    self.assert_swap(outgoing, 5, 1, slot=slot)
                    await self.success(outgoing, slot=slot)
                    reply = await swapping
                    self.assertIsInstance(reply, self.b.ItemStackResponseInfo)
                    self.assertEqual((reply.result.name, reply.client_request_id.raw_id),
                                     ("SUCCESS", outgoing.client_request_id.raw_id))
                    self.assertEqual(observed, [(slot, original[slot], cursor)])
                    self.assertEqual(self.bot.last_cursor_observation,
                                     CursorObservation("item_stack_response", 2, 1, None))
                    expected = original | {slot: cursor}
                    self.assertEqual({i: self.description(item) for i, item in self.bot.inventory_slots.items()}, expected)

                    returning = self.start(self.bot.swap_cursor_with_inventory(slot))
                    outgoing = await self.request(offset + 1)
                    self.assert_swap(outgoing, 1, 5, slot=slot)
                    await self.verdict(outgoing, (_CURSOR, 0, 3, 5), (_MAIN, slot, 2, 1))
                    self.assertEqual((await returning).result.name, "SUCCESS")
                    self.assertEqual(observed[-1], (slot, cursor, original[slot]))
                    self.assertEqual({i: self.description(item) for i, item in self.bot.inventory_slots.items()}, original)
                finally:
                    stop()

    async def test_invalid_or_unobserved_endpoints_send_nothing(self):
        for slot in (-1, 36, True, 11.0):
            with self.assertRaisesRegex(ValueError, "0..35"):
                await self.bot.swap_cursor_with_inventory(slot)
        for timeout in (-1, float("inf"), float("nan")):
            with self.assertRaisesRegex(ValueError, "timeout"):
                await self.bot.swap_cursor_with_inventory(_SLOT, timeout=timeout)
        with self.assertRaisesRegex(RuntimeError, "workbench"):
            await self.bot.swap_cursor_with_inventory(_SLOT)
        await self.seed()
        with self.assertRaisesRegex(ValueError, "different item types"):
            await self.bot.swap_cursor_with_inventory(13)
        with self.assertRaisesRegex(RuntimeError, "observed occupied"):
            await self.bot.swap_cursor_with_inventory(14)
        for item, error in ((self.item(), "observed occupied"),
                            (self.item(_APPLE, 3), "observed occupied"),
                            (self.item(_APPLE, 3, 1), "distinct stack network IDs")):
            await self.deliver(self.cursor(item))
            with self.assertRaisesRegex(RuntimeError, error):
                await self.bot.swap_cursor_with_inventory(_SLOT)
        await self.deliver(self.window())
        with self.assertRaisesRegex(RuntimeError, "observed occupied"):
            await self.bot.swap_cursor_with_inventory(_SLOT)
        self.assertEqual(self.requests, [])

    async def test_bad_receipts_leave_both_endpoints_unconfirmed_until_each_is_observed(self):
        cursor, main = (_CURSOR, 0, 2, 1), (_MAIN, _SLOT, 3, 5)
        for receipts in ((cursor,), (main,), (cursor, main, main),
                         (cursor, (_MAIN, _SLOT, 3, 5, 10)),
                         (cursor, (_MAIN, _SLOT, 3, 8)),
                         ((_CURSOR, 0, 1, 1), main)):
            with self.subTest(receipts=receipts):
                await self.seed()
                offset = len(self.requests)
                swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
                pending = await self.request(offset)
                await self.verdict(pending, *receipts)
                self.assertEqual((await swapping).result.name, "SUCCESS")
                self.assertEqual(self.bot.inventory_slots[_SLOT].id, _STICK)
                self.assertIsNone(self.current_cursor)
                await self.deliver(self.cursor(self.item(_APPLE, 3, 5)))
                with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                    await self.bot.swap_cursor_with_inventory(_SLOT)
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    await self.bot.move_inventory_item(_SLOT, 14)
                self.assertEqual(len(self.requests), offset + 1)
        await self.deliver(self.slot(_SLOT, self.item(_STICK, 2, 9)))
        retry = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
        self.assert_swap(await self.request(len(self.requests)), 5, 9)
        await self.cancel(retry)

    async def test_main_receipt_requires_domain_12_and_no_other_domain_for_the_same_slot(self):
        domains = ("HOTBAR_CONTAINER", "INVENTORY_CONTAINER")
        self.assertEqual({int(self.b.ContainerEnumName[name]) for name in domains}, {28, 29})
        cursor, main = (_CURSOR, 0, 2, 1), (_MAIN, _SLOT, 3, 5)
        for domain in domains:
            for has_combined in (False, True):
                with self.subTest(domain=domain, has_combined=has_combined):
                    await self.seed()
                    original = self.bot.inventory_slots[_SLOT]
                    offset = len(self.requests)
                    swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
                    outgoing = await self.request(offset)
                    self.assert_swap(outgoing, 5, 1)
                    player = (main, (domain, _SLOT, 7, 8)) if has_combined else ((domain, _SLOT, 3, 5),)
                    await self.verdict(outgoing, cursor, *player)
                    reply = await swapping
                    self.assertEqual((reply.result.name, reply.client_request_id.raw_id),
                                     ("SUCCESS", outgoing.client_request_id.raw_id))
                    self.assertEqual([group.full_container_name.name.name for group in reply.containers],
                                     [_CURSOR, *(receipt[0] for receipt in player)])
                    self.assertIs(self.bot.inventory_slots[_SLOT], original)
                    self.assertIsNone(self.current_cursor)
                    self.assertEqual(self.bot.last_cursor_observation,
                                     CursorObservation("item_stack_response", 2, 1, None))
                    with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                        await self.bot.swap_cursor_with_inventory(_SLOT)
                    self.assertEqual(len(self.requests), offset + 1)

                    refresh = (self.cursor(self.item(_APPLE, 4, 17)), self.slot(_SLOT, self.item(_STICK, 6, 22)))
                    first, second = refresh[::-1] if has_combined else refresh
                    await self.deliver(first)
                    with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                        await self.bot.swap_cursor_with_inventory(_SLOT)
                    self.assertEqual(len(self.requests), offset + 1)

                    await self.deliver(second)
                    retry = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
                    fresh = await self.request(offset + 1)
                    self.assert_swap(fresh, 17, 22)
                    await self.verdict(fresh, (_CURSOR, 0, 6, 22), (_MAIN, _SLOT, 4, 17), (domain, 14, 1, 31))
                    self.assertEqual((await retry).result.name, "SUCCESS")
                    self.assertEqual(self.description(self.current_cursor)[:3], (_STICK, 6, 22))
                    self.assertEqual(self.description(self.bot.inventory_slots[_SLOT])[:3], (_APPLE, 4, 17))
                    self.assertEqual(self.bot.inventory_slots[14].id, 0)
                    self.assertEqual(len(self.requests), offset + 2)

    async def test_duplicate_verdict_or_dynamic_endpoint_does_not_publish_either_stack(self):
        for duplicate in (False, True):
            await self.seed()
            offset = len(self.requests)
            swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
            pending = await self.request(offset)
            if duplicate:
                await self.success(pending, duplicate=True)
                with self.assertRaisesRegex(ValueError, "duplicate verdict"):
                    await swapping
            else:
                b = self.b
                dynamic = b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName.CURSOR_CONTAINER, dynamic_id=17),
                    slots=[b.ItemStackResponseSlotInfo(
                        slot=0, requested_slot=0, amount=2, item_stack_net_id=b.ItemStackNetId(raw_id=1),
                    )],
                )
                main = b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName[_MAIN]),
                    slots=[b.ItemStackResponseSlotInfo(
                        slot=_SLOT, requested_slot=_SLOT, amount=3, item_stack_net_id=b.ItemStackNetId(raw_id=5),
                    )],
                )
                await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                    client_request_id=pending.client_request_id, result=b.ItemStackNetResult.SUCCESS,
                    containers=[dynamic, main],
                )]))
                self.assertEqual((await swapping).result.name, "SUCCESS")
            self.assertIsNone(self.current_cursor)
            self.assertEqual(self.bot.inventory_slots[_SLOT].id, _STICK)

    async def test_fresh_same_count_and_id_of_a_different_item_prevents_both_inferred_writes(self):
        for refresh_cursor in (False, True):
            with self.subTest(refresh_cursor=refresh_cursor):
                await self.seed()
                offset = len(self.requests)
                swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
                pending = await self.request(offset)
                if refresh_cursor:
                    await self.deliver(self.cursor(self.item(_PAPER, 2, 1, aux=8, data=b"new cursor")))
                else:
                    await self.deliver(self.slot(_SLOT, self.item(_PAPER, 3, 5, aux=9, data=b"new main")))
                fresh_cursor = self.current_cursor
                fresh_main = self.bot.inventory_slots[_SLOT]
                await self.success(pending)
                self.assertEqual((await swapping).result.name, "SUCCESS")
                self.assertIs(self.current_cursor, fresh_cursor)
                self.assertIs(self.bot.inventory_slots[_SLOT], fresh_main)
                self.assertEqual((fresh_cursor if refresh_cursor else fresh_main).id, _PAPER)
                with self.assertRaisesRegex(RuntimeError, "observed occupied"):
                    await self.bot.swap_cursor_with_inventory(_SLOT)
                self.assertEqual(len(self.requests), offset + 1)

    async def test_matching_full_observation_is_retained_with_dual_receipt(self):
        await self.seed()
        swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
        pending = await self.request()
        await self.deliver(self.cursor(self.item(_STICK, 2, 1, aux=2, data=b"stick")))
        current = self.current_cursor
        await self.success(pending)
        self.assertEqual((await swapping).result.name, "SUCCESS")
        self.assertIs(self.current_cursor, current)
        self.assertEqual(self.description(self.bot.inventory_slots[_SLOT]), (_APPLE, 3, 5, 4, 9, b"apple"))
        self.assertEqual(self.bot.last_cursor_observation, CursorObservation("item_stack_response", 2, 1, None))

    async def test_refresh_or_cancellation_before_write_sends_nothing(self):
        await self.seed()
        entered, release = self.pause_target(_SLOT)
        swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
        await asyncio.wait_for(entered.wait(), 1)
        # A new packet with identical fields still invalidates this queued write.
        await self.deliver(self.slot(_SLOT, self.item(_STICK, 2, 1, aux=2, data=b"stick")))
        release.set()
        with self.assertRaisesRegex(RuntimeError, "changed before submission"):
            await swapping
        self.assertEqual(self.requests, [])

        entered, release = self.pause_target(_SLOT)
        swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
        await asyncio.wait_for(entered.wait(), 1)
        await self.cancel(swapping)
        release.set()
        self.assertEqual(self.requests, [])
        self.assertEqual((self.current_cursor.id, self.bot.inventory_slots[_SLOT].id), (_APPLE, _STICK))

        _, release = self.pause_target(_SLOT)
        with self.assertRaises(TimeoutError):
            await self.bot.swap_cursor_with_inventory(_SLOT, timeout=0)
        release.set()
        self.assertEqual(self.requests, [])

    async def test_pending_exchange_locks_both_endpoints_but_not_an_independent_main_slot(self):
        await self.seed()
        swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
        pending = await self.request()
        await self.deliver(self.slot(_SLOT, self.item(_STICK, 2, 1, aux=2, data=b"stick")))
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.swap_cursor_with_inventory(13)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.move_inventory_item(_SLOT, 14)
        taking = await self.bot.take_inventory_to_cursor(13)
        self.assertEqual((taking.stop_reason, len(self.requests)), ("unconfirmed", 1))
        moving = self.start(self.bot.move_inventory_item(13, 14))
        independent = await self.request(1)
        await self.verdict(independent, (_MAIN, 13, 6, 3), (_MAIN, 14, 1, 6))
        self.assertEqual((await moving).result.name, "SUCCESS")
        await self.cancel(swapping)
        await self.success(pending)
        # The historical main report remains visible, but the receipt disproves it for writes.
        self.assertIsNone(self.current_cursor)
        self.assertEqual(self.bot.inventory_slots[_SLOT].id, _STICK)
        await self.deliver(self.cursor(self.item(_APPLE, 3, 5)))
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.move_inventory_item(_SLOT, 15)
        self.assertEqual(len(self.requests), 2)
        await self.deliver(self.slot(_SLOT, self.item(_STICK, 2, 1, aux=2, data=b"stick")))
        moving = self.start(self.bot.move_inventory_item(_SLOT, 15))
        ordinary = await self.request(2)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.swap_cursor_with_inventory(_SLOT)
        await self.verdict(ordinary, (_MAIN, _SLOT, 1, 1), (_MAIN, 15, 1, 7))
        self.assertEqual((await moving).result.name, "SUCCESS")

    async def test_cancelled_after_write_accepts_a_late_receipt_only_in_the_same_window(self):
        await self.seed()
        swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
        pending = await self.request()
        await self.cancel(swapping)
        await self.success(pending)
        self.assertEqual((self.current_cursor.id, self.bot.inventory_slots[_SLOT].id), (_STICK, _APPLE))
        cursor, main = self.current_cursor, self.bot.inventory_slots[_SLOT]
        await self.success(pending)
        self.assertIs(self.current_cursor, cursor)
        self.assertIs(self.bot.inventory_slots[_SLOT], main)

    async def test_late_receipt_cannot_overwrite_fresh_same_number_window_or_main_slot(self):
        for dimension_change in (False, True):
            with self.subTest(dimension_change=dimension_change):
                await self.seed()
                offset = len(self.requests)
                swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
                pending = await self.request(offset)
                await self.cancel(swapping)
                previous = self.bot.open_window
                change = (self.b.ChangeDimensionPacket(dimension_id=1) if dimension_change else
                          self.b.ContainerClosePacket(container_id=previous.container_id,
                              container_type=self.b.ContainerType.WORKBENCH, server_initiated_close=True))
                await self.deliver(change, self.window(), self.cursor(self.item(_APPLE, 9, 13)),
                                   self.slot(_SLOT, self.item(_STICK, 2, 1, aux=2, data=b"stick")))
                self.assertIsNot(self.bot.open_window, previous)
                self.assertEqual(self.bot.open_window.container_id, previous.container_id)
                cursor, main = self.current_cursor, self.bot.inventory_slots[_SLOT]
                await self.success(pending)
                self.assertIs(self.current_cursor, cursor)
                self.assertIs(self.bot.inventory_slots[_SLOT], main)
                self.assertEqual(self.bot.last_cursor_observation, CursorObservation("item_stack_response", 2, 1, None))
                fresh = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
                outgoing = await self.request(offset + 1)
                self.assert_swap(outgoing, 13, 1)
                await self.verdict(outgoing, (_CURSOR, 0, 2, 1), (_MAIN, _SLOT, 9, 13))
                self.assertEqual((await fresh).result.name, "SUCCESS")

    async def test_disconnect_ends_a_submitted_exchange(self):
        await self.seed()
        swapping = self.start(self.bot.swap_cursor_with_inventory(_SLOT))
        pending = await self.request()
        await self.deliver(self.b.DisconnectPacket())
        with self.assertRaisesRegex(ConnectionError, "connection ended"):
            await swapping
        await self.success(pending)
        self.assertIsNone(self.current_cursor)
        self.assertIsNone(self.bot.last_cursor_observation)
        self.assertEqual(self.bot.inventory_slots[_SLOT].id, _STICK)
