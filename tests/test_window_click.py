import asyncio
from functools import partial
import unittest
from unittest.mock import patch

from endpilot import ItemRegistrySnapshot
from endpilot.protocol import RawPacket

import test_cursor_inventory as cursor_tests
import test_range_transfer as ranges


CURSOR = "CURSOR_CONTAINER"
GRID = "CRAFTING_INPUT_CONTAINER"
ARMOR = "ARMOR_CONTAINER"
OFFHAND = "OFFHAND_CONTAINER"
FURNACE_INPUT = "FURNACE_INGREDIENT_CONTAINER"
FUEL = "FURNACE_FUEL_CONTAINER"
FURNACE_RESULT = "FURNACE_RESULT_CONTAINER"
BREWING_RESULT = "BREWING_STAND_RESULT_CONTAINER"
BREWING_INPUT = "BREWING_STAND_INPUT_CONTAINER"
BREWING_FUEL = "BREWING_STAND_FUEL_CONTAINER"
POTION, SPLASH_POTION, LINGERING_POTION = 430, 571, 572
NETHER_WART, BLAZE_POWDER = 294, 433
SPECIALIZED_INPUTS = (
    ("SMOKER", "minecraft:smoker", "SMOKER_INGREDIENT_CONTAINER", 730, "minecraft:beef", "minecraft:raw_gold"),
    ("BLAST_FURNACE", "minecraft:blast_furnace", "BLAST_FURNACE_INGREDIENT_CONTAINER", 731,
     "minecraft:raw_gold", "minecraft:beef"),
)
COAL, IRON_INGOT = 304, 307
IRON_HELMET, GOLD_HELMET, IRON_CHEST, GOLD_CHEST = 346, 354, 347, 355
ARROW, SHIELD, TOTEM, DIRT = 303, 358, 578, 3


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

    def grid(self, slot, *values, **kwargs):
        self.set_slot(self.b.ContainerID.PLAYER_ONLY_UI, slot, self.stack(*values, **kwargs))

    def game_mode(self, mode):
        self.emit(self.b.SetPlayerGameTypePacket(player_game_type=self.b.GameType[mode]))

    def grid_item(self, slot):
        return self.bot._recipes._grid_slot(self.bot.open_window, slot)

    def armor(self, slot, *values, **kwargs):
        self.set_slot(self.b.ContainerID.ARMOR, slot, self.stack(*values, **kwargs))

    def offhand(self, *values, **kwargs):
        self.set_slot(self.b.ContainerID.OFFHAND, 0, self.stack(*values, **kwargs))

    def open_offhand_click(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.bot._session.item_registry = ItemRegistrySnapshot({ARROW: "minecraft:arrow"})
        self.cursor()

    def armor_registry(self, *, chest="minecraft:iron_chestplate"):
        self.emit(self.b.ItemRegistryPacket(items=[self.b.ItemData(id=key, name=name) for key, name in (
            (IRON_HELMET, "minecraft:iron_helmet"), (GOLD_HELMET, "minecraft:golden_helmet"), (IRON_CHEST, chest),
            (GOLD_CHEST, "minecraft:golden_chestplate"),
        )]))

    @staticmethod
    def address(part):
        return part.full_container_name.name.name, part.slot, int(part.net_id_variant or 0)

    def open_furnace(self, *slots, window_type="FURNACE", width=3, block="minecraft:furnace"):
        self.observe_block(block)
        self.game_mode("SURVIVAL")
        self.open_window(window_type, *slots, width=width)

    def open_brewing_stand(self, *slots, width=5):
        self.observe_block("minecraft:brewing_stand")
        self.game_mode("SURVIVAL")
        self.open_window("BREWING_STAND", *slots, width=width)

    def seed_furnace_return(self, *, window_type="FURNACE", block="minecraft:furnace"):
        self.open_furnace(window_type=window_type, block=block)
        self.bot._session.item_registry = ItemRegistrySnapshot({IRON_INGOT: "minecraft:iron_ingot"})
        self.cursor(IRON_INGOT, 4, 6)
        self.player_slot(11, self.stack())
        self.player_slot(12, self.stack(IRON_INGOT, 63, 4))
        self.player_slot(13, self.stack())

    def furnace_return_registry(self, name):
        self.emit(self.b.ItemRegistryPacket(items=[self.b.ItemData(id=IRON_INGOT, name=name)]))
        self.assertEqual(self.bot.item_registry.name_for_id(IRON_INGOT), name)

    def seed_workstation_swap(self, kind, *, observe_main=True):
        if kind == "brew":
            self.open_brewing_stand(self.stack(NETHER_WART, 2, 30))
        else:
            self.open_furnace(self.stack(IRON_INGOT, 5, 30), window_type="BLAST_FURNACE",
                              block="minecraft:blast_furnace")
        self.cursor(ranges.PAPER, 3, 6, user_data=named("Cursor paper"))
        if observe_main:
            self.player_slot(13, self.stack(ranges.STICK, 7, 9, user_data=named("Main sticks")))
            self.player_slot(35, self.stack(ranges.DIAMOND, 4, 12))

    async def assert_workstation_swap_needs_observation(self, entry, pending):
        blocked = self.start(entry(13))
        async with asyncio.timeout(1):
            while not blocked.done() and pending.empty():
                await asyncio.sleep(0)
        if not pending.empty():
            stale = pending.get_nowait()
            action, = stale.actions
            self.reply(stale, verdict="ERROR")
            await blocked
            self.fail(f"a disproved slot report allowed {self.address(action.source)} to {self.address(action.destination)}")
        with self.assertRaisesRegex(RuntimeError, "observed"):
            await blocked

    def workstation_swap_entries(self):
        right_click = partial(self.bot.click_window_slot, button="right")
        return (("brew", "left", self.bot.click_window_slot),
                ("blast", "explicit", self.bot.swap_cursor_with_inventory),
                ("brew", "right", right_click), ("blast", "right", right_click))

    async def test_attached_inventory_swaps_different_types_with_either_public_entry(self):
        pending = self.hold_requests()
        for kind in ("brew", "blast"):
            with self.subTest(kind=kind):
                self.seed_workstation_swap(kind)
                window = self.bot.open_window
                station, main = self.bot.container_slots, self.bot.inventory_slots
                cursor = self.bot._inventory._cursor_item
                peer = main[13]
                offset = len(self.outgoing())
                self.player_slot(12, self.stack(ranges.PAPER, 1, 8, user_data=named("Other paper")))
                for button in ("left", "right"):
                    with self.assertRaisesRegex(ValueError, "requires compatible stacks"):
                        await self.bot.click_window_slot(12, button=button)
                with self.assertRaisesRegex(ValueError, "different item types"):
                    await self.bot.swap_cursor_with_inventory(12)
                self.assertEqual(len(self.outgoing()), offset)

                for entry, before, after in (
                    (self.bot.click_window_slot, (cursor, peer), (peer, cursor)),
                    (partial(self.bot.click_window_slot, button="right"), (peer, cursor), (cursor, peer)),
                    (self.bot.swap_cursor_with_inventory, (cursor, peer), (peer, cursor)),
                ):
                    swapping = self.start(entry(13))
                    request = await asyncio.wait_for(pending.get(), 1)
                    action, = request.actions
                    self.assertIsInstance(action, self.b.ItemStackRequestCereal.SwapActionData)
                    self.assertEqual(self.address(action.source), (CURSOR, 0, before[0].net_id_variant))
                    self.assertEqual(self.address(action.destination), (ranges.PLAYER, 13, before[1].net_id_variant))
                    self.reply(request, [(CURSOR, 0, after[0].stack_size, after[0].net_id_variant),
                                         (ranges.PLAYER, 13, after[1].stack_size, after[1].net_id_variant)])
                    verdict = await swapping
                    self.assertEqual((verdict.result.name, verdict.client_request_id.raw_id),
                                     ("SUCCESS", request.client_request_id.raw_id))
                    self.assertEqual(self.bot._inventory._cursor_item, after[0])
                    self.assertEqual(self.bot.inventory_slots[13], after[1])
                    self.assertIs(self.bot.inventory_slots[35], main[35])
                    self.assertEqual(self.bot.container_slots, station)
                    self.assertIs(self.bot.open_window, window)

    async def test_attached_inventory_swap_requires_layout_and_rechecks_generations_at_write(self):
        for kind, entry in (("brew", self.bot.click_window_slot), ("blast", self.bot.swap_cursor_with_inventory)):
            with self.subTest(kind=kind):
                self.seed_workstation_swap(kind)
                width = len(self.bot.container_slots)
                self.content(width=width - 1, name="ANVIL_INPUT_CONTAINER")
                with self.assertRaisesRegex(RuntimeError, "before clicking|supported survival"):
                    await entry(13)
                self.assertEqual(self.outgoing(), [])

                for invalidation in ("mode", "layout"):
                    with self.subTest(invalidation=invalidation):
                        self.seed_workstation_swap(kind)
                        window = self.bot.open_window
                        entered, release = asyncio.Event(), asyncio.Event()
                        send = self.bot.packets.send

                        async def pause(packet, **kwargs):
                            if isinstance(packet, self.b.ItemStackRequestPacket):
                                entered.set()
                                await release.wait()
                            return await send(packet, **kwargs)

                        with patch.object(self.bot.packets, "send", pause):
                            swapping = self.start(entry(13))
                            await asyncio.wait_for(entered.wait(), 1)
                            if invalidation == "mode":
                                self.game_mode("CREATIVE")
                                self.game_mode("SURVIVAL")
                            else:
                                self.content(width=width - 1, name="ANVIL_INPUT_CONTAINER")
                                self.content(width=width, name="ANVIL_INPUT_CONTAINER")
                            self.assertIs(self.bot.open_window, window)
                            release.set()
                            with self.assertRaisesRegex(RuntimeError, "window changed before submission"):
                                await swapping
                        self.assertEqual(self.outgoing(), [])

    async def test_attached_inventory_swap_preserves_newer_observations_and_pending_endpoints(self):
        pending = self.hold_requests()
        for kind, entry in (("brew", self.bot.swap_cursor_with_inventory), ("blast", self.bot.click_window_slot)):
            for receipt in ("single", "newer", "reopened"):
                with self.subTest(kind=kind, receipt=receipt):
                    self.seed_workstation_swap(kind)
                    window = self.bot.open_window
                    offset = len(self.outgoing())
                    swapping = self.start(entry(13))
                    request = await asyncio.wait_for(pending.get(), 1)
                    with self.assertRaisesRegex(RuntimeError, "unsettled"):
                        await self.bot.click_window_slot(13)
                    with self.assertRaisesRegex(RuntimeError, "unsettled"):
                        await self.bot.swap_cursor_with_inventory(13)
                    offered = [(CURSOR, 0, 7, 9), (ranges.PLAYER, 13, 3, 6)]
                    if receipt == "single":
                        offered.pop()
                    elif receipt == "reopened":
                        self.emit(self.b.ContainerClosePacket(container_id=window.container_id,
                                                             container_type=self.b.ContainerType[window.container_type],
                                                             server_initiated_close=True))
                        self.seed_workstation_swap(kind)
                        self.assertIsNot(self.bot.open_window, window)
                        self.assertEqual(self.bot.open_window.container_id, window.container_id)
                    if receipt != "single":
                        self.cursor(ranges.DIAMOND, 2, 31)
                        self.player_slot(13, self.stack(ranges.SNOWBALL, 3, 6))
                    current_cursor = self.bot._inventory._cursor_item
                    current_peer = self.bot.inventory_slots[13]
                    self.reply(request, offered)
                    self.assertEqual((await swapping).result.name, "SUCCESS")
                    self.assertIs(self.bot._inventory._cursor_item, current_cursor)
                    self.assertIs(self.bot.inventory_slots[13], current_peer)
                    if receipt == "single":
                        self.assertIsNone(current_cursor)
                        self.cursor(ranges.PAPER, 3, 6, user_data=named("Cursor paper"))
                        with self.assertRaisesRegex(RuntimeError, "observed"):
                            await entry(13)
                    self.assertEqual(len(self.outgoing()), offset + 1)

    async def test_attached_inventory_partial_swap_retires_only_the_disproved_repeat(self):
        pending = self.hold_requests()
        for kind, button, entry in self.workstation_swap_entries():
            for corrected in ("main", "cursor"):
                with self.subTest(kind=kind, button=button, corrected=corrected):
                    self.seed_workstation_swap(kind)
                    offset = len(self.outgoing())
                    first = self.start(entry(13))
                    request = await asyncio.wait_for(pending.get(), 1)
                    self.cursor(ranges.PAPER, 3, 6, user_data=named("Cursor paper"))
                    self.player_slot(13, self.stack(ranges.STICK, 7, 9, user_data=named("Main sticks")))
                    repeated_main = self.bot.inventory_slots[13]
                    correction = (ranges.PLAYER, 13, 3, 6) if corrected == "main" else (CURSOR, 0, 7, 9)
                    self.reply(request, [correction])
                    verdict = await first
                    self.assertEqual((verdict.result.name, verdict.client_request_id.raw_id),
                                     ("SUCCESS", request.client_request_id.raw_id))
                    self.assertIs(self.bot.inventory_slots[13], repeated_main)

                    if corrected == "main":
                        self.cursor(ranges.DIAMOND, 2, 31)
                    else:
                        self.assertIsNone(self.bot._inventory._cursor_item)
                        self.player_slot(13, self.stack(ranges.DIAMOND, 2, 31))
                    await self.assert_workstation_swap_needs_observation(entry, pending)
                    self.assertEqual(len(self.outgoing()), offset + 1)

                    if corrected == "main":
                        self.player_slot(13, self.stack(ranges.PAPER, 3, 6, user_data=named("Cursor paper")))
                        source, destination = 31, 6
                    else:
                        self.cursor(ranges.STICK, 7, 9, user_data=named("Main sticks"))
                        source, destination = 9, 31
                    retry = self.start(entry(13))
                    outgoing = await asyncio.wait_for(pending.get(), 1)
                    action, = outgoing.actions
                    self.assertEqual(self.address(action.source), (CURSOR, 0, source))
                    self.assertEqual(self.address(action.destination), (ranges.PLAYER, 13, destination))
                    self.reply(outgoing, verdict="ERROR")
                    self.assertEqual((await retry).result.name, "ERROR")

    async def test_attached_inventory_partial_swap_preserves_a_new_report_or_window(self):
        pending = self.hold_requests()
        for kind, entry in (("brew", self.bot.click_window_slot), ("blast", self.bot.swap_cursor_with_inventory)):
            for reopened in (False, True):
                with self.subTest(kind=kind, reopened=reopened):
                    self.seed_workstation_swap(kind)
                    window = self.bot.open_window
                    first = self.start(entry(13))
                    request = await asyncio.wait_for(pending.get(), 1)
                    if reopened:
                        self.emit(self.b.ContainerClosePacket(container_id=window.container_id,
                                                             container_type=self.b.ContainerType[window.container_type],
                                                             server_initiated_close=True))
                        self.seed_workstation_swap(kind)
                        self.assertIsNot(self.bot.open_window, window)
                        self.assertEqual(self.bot.open_window.container_id, window.container_id)
                    else:
                        self.player_slot(13, self.stack(ranges.STICK, 7, 9, user_data=named("Updated sticks")))
                    latest = self.bot.inventory_slots[13]
                    self.cursor(ranges.DIAMOND, 2, 31)
                    cursor = self.bot._inventory._cursor_item
                    self.reply(request, [(ranges.PLAYER, 13, 3, 6)])
                    self.assertEqual((await first).result.name, "SUCCESS")
                    self.assertIs(self.bot.inventory_slots[13], latest)
                    self.assertIs(self.bot._inventory._cursor_item, cursor)
                    retry = self.start(entry(13))
                    outgoing = await asyncio.wait_for(pending.get(), 1)
                    action, = outgoing.actions
                    self.assertEqual(self.address(action.source), (CURSOR, 0, 31))
                    self.assertEqual(self.address(action.destination), (ranges.PLAYER, 13, 9))
                    self.reply(outgoing, [(CURSOR, 0, 7, 9), (ranges.PLAYER, 13, 2, 31)])
                    self.assertEqual((await retry).result.name, "SUCCESS")
                    self.assertEqual(self.bot._inventory._cursor_item, latest)

    async def test_late_workstation_swap_distinguishes_carried_and_reobserved_main_slot(self):
        pending = self.hold_requests()
        for kind, button, entry in self.workstation_swap_entries():
            for report in ("carried", "slot", "content"):
                for corrected in ("main", "cursor", "both"):
                    with self.subTest(kind=kind, button=button, report=report, corrected=corrected):
                        self.seed_workstation_swap(kind)
                        old_window = self.bot.open_window
                        offset = len(self.outgoing())
                        first = self.start(entry(13))
                        request = await asyncio.wait_for(pending.get(), 1)
                        repeat = self.stack(ranges.STICK, 7, 9, user_data=named("Main sticks"))
                        self.player_slot(13, repeat)
                        old_report = self.bot.inventory_slots[13]
                        self.emit(self.b.ContainerClosePacket(container_id=old_window.container_id,
                                                             container_type=self.b.ContainerType[old_window.container_type],
                                                             server_initiated_close=True))
                        self.seed_workstation_swap(kind, observe_main=False)
                        self.assertIsNot(self.bot.open_window, old_window)
                        self.assertEqual(self.bot.open_window.container_id, old_window.container_id)
                        self.assertIs(self.bot.inventory_slots[13], old_report)
                        if report == "slot":
                            self.player_slot(13, repeat)
                        elif report == "content":
                            main = [self.stack() for _ in range(36)]
                            main[13] = repeat
                            self.content(*main, width=36, inventory_id=0, name="ANVIL_INPUT_CONTAINER")
                        latest = self.bot.inventory_slots[13]
                        self.assertEqual(latest, old_report)
                        if report != "carried":
                            self.assertIsNot(latest, old_report)
                        self.cursor(ranges.DIAMOND, 2, 31)
                        cursor = self.bot._inventory._cursor_item
                        corrections = []
                        if corrected != "cursor":
                            corrections.append((ranges.PLAYER, 13, 3, 6))
                        if corrected != "main":
                            corrections.append((CURSOR, 0, 7, 9))
                        self.reply(request, corrections)
                        verdict = await first
                        self.assertEqual((verdict.result.name, verdict.client_request_id.raw_id),
                                         ("SUCCESS", request.client_request_id.raw_id))
                        self.assertIs(self.bot.inventory_slots[13], latest)
                        self.assertIs(self.bot._inventory._cursor_item, cursor)

                        if report == "carried" and corrected != "cursor":
                            await self.assert_workstation_swap_needs_observation(entry, pending)
                            self.assertEqual(len(self.outgoing()), offset + 1)
                            self.player_slot(13, repeat)
                        retry = self.start(entry(13))
                        outgoing = await asyncio.wait_for(pending.get(), 1)
                        action, = outgoing.actions
                        self.assertEqual(self.address(action.source), (CURSOR, 0, 31))
                        self.assertEqual(self.address(action.destination), (ranges.PLAYER, 13, 9))
                        self.reply(outgoing, [(CURSOR, 0, 7, 9), (ranges.PLAYER, 13, 2, 31)])
                        self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_drop_cursor_one_then_whole_uses_the_confirmed_remainder(self):
        pending = self.hold_requests()
        self.game_mode("SURVIVAL")
        for kind in ("personal", "single", "double"):
            with self.subTest(kind=kind):
                if kind == "personal":
                    self.open_window("INVENTORY", width=None)
                else:
                    if kind == "double":
                        self.observe_chest_pair()
                    self.open_chest(self.stack(ranges.STICK, 8, 52), width=54 if kind == "double" else 27)
                self.player_slot(9, self.stack(ranges.STICK, 4, 61))
                self.cursor(ranges.PAPER, 3, 40, user_data=b"cursor metadata")
                initial_main, initial_chest = self.bot.inventory_slots, self.bot.container_slots
                for whole, amount, remaining in ((False, 1, 2), (True, 2, 0)):
                    dropping = self.start(self.bot.drop_cursor_item(whole_stack=whole))
                    request = await asyncio.wait_for(pending.get(), 1)
                    action, = request.actions
                    self.assertIsInstance(action, self.b.ItemStackRequestCereal.DropActionData)
                    self.assertEqual((action.amount, action.randomly, self.address(action.source)),
                                     (amount, False, (CURSOR, 0, 40)))
                    self.reply(request, [(CURSOR, 0, remaining, 40 if remaining else None)])
                    verdict = await dropping
                    self.assertEqual((verdict.client_request_id, verdict.result.name),
                                     (request.client_request_id, "SUCCESS"))
                    self.assertEqual(self.bot.last_cursor_observation.count, remaining)
                    self.assertIsNone(self.bot.last_cursor_observation.observed_item)
                    if remaining:
                        self.assertEqual(self.bot._inventory._cursor_item.user_data_buffer, b"cursor metadata")
                before = len(self.outgoing())
                self.assertIsNone(await self.bot.drop_cursor_item())
                self.assertEqual(len(self.outgoing()), before)
                self.assertEqual((self.bot.inventory_slots, self.bot.container_slots), (initial_main, initial_chest))

    async def test_drop_cursor_requires_survival_layout_and_known_cursor(self):
        drop = self.bot.drop_cursor_item
        with self.assertRaisesRegex(ValueError, "whole_stack"):
            await drop(whole_stack=1)
        self.game_mode("SURVIVAL")
        self.open_window("WORKBENCH", width=None)
        self.cursor(ranges.PAPER, 3, 40)
        with self.assertRaisesRegex(RuntimeError, "personal inventory or an observed ordinary chest"):
            await drop()
        self.open_chest(width=26)
        self.cursor(ranges.PAPER, 3, 40)
        with self.assertRaisesRegex(RuntimeError, "observed ordinary chest"):
            await drop()
        self.open_window("INVENTORY", width=None)
        with self.assertRaisesRegex(RuntimeError, "observed cursor"):
            await drop()
        self.cursor(ranges.PAPER, 3, 40)
        self.game_mode("CREATIVE")
        with self.assertRaisesRegex(RuntimeError, "survival mode"):
            await drop()
        self.game_mode("SURVIVAL")
        with self.assertRaises(TimeoutError):
            await drop(timeout=0)
        with self.assertRaises(ValueError):
            await self.bot.click_window_slot(-999)
        self.assertEqual(self.outgoing(), [])

    async def test_drop_cursor_rechecks_at_write_and_withdraws_before_submission(self):
        self.game_mode("SURVIVAL")
        send = self.stream.send
        for cause in ("cursor", "mode", "layout", "cancel"):
            with self.subTest(cause=cause):
                if cause == "layout":
                    self.observe_chest_pair()
                    self.open_chest(width=54)
                else:
                    self.open_window("INVENTORY", width=None)
                self.cursor(ranges.PAPER, 3, 40)
                entered, release = asyncio.Event(), asyncio.Event()

                async def defer(packet, **kwargs):
                    entered.set()
                    await release.wait()
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", defer):
                    dropping = self.start(self.bot.drop_cursor_item())
                    await asyncio.wait_for(entered.wait(), 1)
                    if cause == "cancel":
                        dropping.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await dropping
                    else:
                        if cause == "layout":
                            self.observe_chest_pair_root(ranges.EAST)
                        elif cause == "mode":
                            self.game_mode("CREATIVE")
                            self.game_mode("SURVIVAL")
                        else:
                            self.cursor(ranges.PAPER, 2, 40)
                        release.set()
                        with self.assertRaisesRegex(RuntimeError, "changed before"):
                            await dropping
                self.assertEqual(self.outgoing(), [])

    async def test_drop_cursor_needs_an_exact_single_source_receipt(self):
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        correct = (CURSOR, 0, 2, 40)
        for rows, verdict in (
            ([], "SUCCESS"), ([], "FAILED_TO_VALIDATE_SRC_SLOT"),
            ([(ranges.PLAYER, 0, 2, 40)], "SUCCESS"),
            ([(CURSOR, 1, 2, 40)], "SUCCESS"), ([(CURSOR, 0, 1, 40)], "SUCCESS"),
            ([(CURSOR, 0, 2, 41)], "SUCCESS"), ([correct, correct], "SUCCESS"),
            ([correct, (ranges.PLAYER, 0, 2, 40)], "SUCCESS"),
        ):
            with self.subTest(rows=rows, verdict=verdict):
                self.open_window("INVENTORY", width=None)
                self.cursor(ranges.PAPER, 3, 40)
                dropping = self.start(self.bot.drop_cursor_item())
                request = await asyncio.wait_for(pending.get(), 1)
                self.cursor(ranges.PAPER, 3, 40)
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await self.bot.drop_cursor_item()
                self.reply(request, rows, verdict=verdict)
                self.assertEqual((await dropping).result.name, verdict)
                before = len(self.outgoing())
                with self.assertRaisesRegex(RuntimeError, "observed cursor"):
                    await self.bot.drop_cursor_item(timeout=0.2)
                self.assertEqual(len(self.outgoing()), before)
        self.cursor(ranges.PAPER, 2, 42)
        retry = self.start(self.bot.drop_cursor_item(whole_stack=True))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.amount, action.source.net_id_variant), (2, 42))
        self.reply(request, [(CURSOR, 0, 0, None)])
        self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_late_drop_keeps_new_observation_and_retires_repeated_input(self):
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        for stopped, observation in (("cancel", "repeated"), ("timeout", "changed"), ("cancel", "reopened")):
            with self.subTest(stopped=stopped, observation=observation):
                self.open_window("INVENTORY", width=None)
                self.cursor(ranges.PAPER, 3, 40)
                dropping = self.start(self.bot.drop_cursor_item(timeout=0.1 if stopped == "timeout" else 5))
                request = await asyncio.wait_for(pending.get(), 1)
                if stopped == "cancel":
                    dropping.cancel()
                with self.assertRaises(TimeoutError if stopped == "timeout" else asyncio.CancelledError):
                    await dropping
                if observation == "reopened":
                    self.open_window("INVENTORY", width=None)
                if observation == "repeated":
                    self.cursor(ranges.PAPER, 3, 40)
                else:
                    self.cursor(ranges.STICK, 4, 61)
                self.reply(request, [(CURSOR, 0, 2, 40)])
                self.assertEqual(self.bot.last_cursor_observation.count, 2)
                if observation == "repeated":
                    with self.assertRaisesRegex(RuntimeError, "observed cursor"):
                        await self.bot.drop_cursor_item()
                    self.cursor(ranges.STICK, 4, 61)
                retry = self.start(self.bot.drop_cursor_item(whole_stack=True))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.source)), (4, (CURSOR, 0, 61)))
                self.reply(request, [(CURSOR, 0, 0, None)])
                self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_drop_cursor_write_error_keeps_ownership_until_the_verdict(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.cursor(ranges.PAPER, 3, 40)
        pending = self.hold_requests()
        send = self.stream.send

        async def fail_after_write(packet, **kwargs):
            await send(packet, **kwargs)
            raise OSError("transport write outcome unknown")

        with patch.object(self.stream, "send", fail_after_write):
            with self.assertRaisesRegex(OSError, "write outcome unknown"):
                await self.bot.drop_cursor_item()
        request = await asyncio.wait_for(pending.get(), 1)
        self.cursor(ranges.PAPER, 3, 40)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.drop_cursor_item()
        self.reply(request, [(CURSOR, 0, 2, 40)])
        with self.assertRaisesRegex(RuntimeError, "observed cursor"):
            await self.bot.drop_cursor_item()
        self.assertEqual(len(self.outgoing()), 1)

    async def test_submitted_drop_uses_cursor_window_during_chest_layout_change(self):
        pending = self.hold_requests()
        self.game_mode("SURVIVAL")
        for variant, expected in (
            ("repeated", None), ("no_report", (2, 40)), ("newer", (4, 61)),
            ("reopened", (3, 40)), ("incomplete", None), ("mode", None),
        ):
            with self.subTest(variant=variant):
                self.open_chest()
                window = self.bot.open_window
                containers = self.bot._containers
                self.assertEqual(containers._ordinary_chest_width(window), 27)
                self.cursor(ranges.PAPER, 3, 40)
                dropping = self.start(self.bot.drop_cursor_item())
                request = await asyncio.wait_for(pending.get(), 1)
                if variant == "mode":
                    self.game_mode("CREATIVE")
                else:
                    self.observe_chest_pair()
                    self.assertIsNone(containers._ordinary_chest_width(window))
                self.assertIs(self.bot.open_window, window)
                if variant == "reopened":
                    # Re-open the same numbered chest window with the same cursor value.
                    self.observe_chest_pair_root(ranges.POSITION)
                    self.observe_chest_pair_root(ranges.EAST)
                    self.open_chest()
                    self.assertEqual(self.bot.open_window.container_id, window.container_id)
                    self.assertIsNot(self.bot.open_window, window)
                if variant in ("repeated", "reopened", "mode"):
                    self.cursor(ranges.PAPER, 3, 40)
                elif variant == "newer":
                    self.cursor(ranges.STICK, 4, 61)
                self.reply(request, [] if variant == "incomplete" else [(CURSOR, 0, 2, 40)])
                self.assertEqual((await dropping).result.name, "SUCCESS")
                self.game_mode("SURVIVAL")
                self.observe_chest_pair_root(ranges.POSITION)
                self.observe_chest_pair_root(ranges.EAST)
                self.content(width=27)
                self.assertEqual(containers._ordinary_chest_width(self.bot.open_window), 27)

                if expected is None:
                    before = len(self.outgoing())
                    try:
                        with self.assertRaisesRegex(RuntimeError, "observed cursor"):
                            await self.bot.drop_cursor_item(whole_stack=True, timeout=0.2)
                    finally:
                        if len(self.outgoing()) > before:
                            leaked = pending.get_nowait()
                            action, = leaked.actions
                            self.reply(leaked, verdict="FAILED_TO_VALIDATE_SRC_SLOT")
                            self.fail(f"stale cursor drop sent count={action.amount} stack={action.source.net_id_variant}")
                    continue
                retry = self.start(self.bot.drop_cursor_item(whole_stack=True))
                try:
                    sent = await asyncio.wait_for(pending.get(), 1)
                except TimeoutError:
                    retry.result()
                    raise
                action, = sent.actions
                self.assertEqual((action.amount, action.source.net_id_variant), expected)
                self.reply(sent, [(CURSOR, 0, 0, None)])
                self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_chest_drop_cannot_use_a_cursor_disproved_by_a_previous_move_or_swap(self):
        pending = self.hold_requests()
        self.game_mode("SURVIVAL")
        for motion, observation in (
            ("swap", "repeated"), ("take", "repeated"), ("place", "repeated"),
            ("swap", "newer"), ("swap", "reopened"),
        ):
            with self.subTest(motion=motion, observation=observation):
                self.open_chest(self.stack(ranges.STICK, 7, 52) if motion != "place" else self.stack())
                window = self.bot.open_window
                box_before = self.bot.container_slots[0]
                original = () if motion == "take" else (ranges.PAPER, 3, 40)
                self.cursor(*original)
                if motion == "swap":
                    operation = self.bot.swap_cursor_with_container(0)
                    corrections = [(CURSOR, 0, 7, 52), (ranges.CHEST, 0, 3, 40)]
                    fresh = (ranges.STICK, 7, 52)
                elif motion == "take":
                    operation = self.bot.take_container_to_cursor(0, half=True)
                    corrections = [(ranges.CHEST, 0, 3, 52), (CURSOR, 0, 4, 61)]
                    fresh = (ranges.STICK, 4, 61)
                else:
                    operation = self.bot.click_window_slot(0, area="container", button="right")
                    corrections = [(CURSOR, 0, 2, 40), (ranges.CHEST, 0, 1, 61)]
                    fresh = (ranges.PAPER, 2, 40)
                moving = self.start(operation)
                request = await asyncio.wait_for(pending.get(), 1)
                self.observe_chest_pair()
                self.assertIsNone(self.bot._containers._ordinary_chest_width(window))
                if observation == "newer":
                    fresh = (ranges.PAPER, 4, 61)
                    self.cursor(*fresh)
                else:
                    if observation == "reopened":
                        self.observe_chest_pair_root(ranges.POSITION)
                        self.observe_chest_pair_root(ranges.EAST)
                        self.open_chest(box_before)
                        self.assertEqual(self.bot.open_window.container_id, window.container_id)
                        self.assertIsNot(self.bot.open_window, window)
                        window = self.bot.open_window
                        fresh = original
                    self.cursor(*original)
                self.reply(request, corrections)
                await moving
                box_after = self.bot.container_slots[0]
                self.assertEqual((box_after.stack_size, box_after.net_id_variant),
                                 (box_before.stack_size, box_before.net_id_variant))
                self.observe_chest_pair_root(ranges.POSITION)
                self.observe_chest_pair_root(ranges.EAST)
                self.content(width=27)
                self.assertIs(self.bot.open_window, window)
                self.assertEqual(self.bot._containers._ordinary_chest_width(window), 27)

                if observation == "repeated":
                    before = len(self.outgoing())
                    try:
                        with self.assertRaisesRegex(RuntimeError, "observed cursor"):
                            await self.bot.drop_cursor_item(whole_stack=True, timeout=0.2)
                    finally:
                        if len(self.outgoing()) > before:
                            leaked = pending.get_nowait()
                            action, = leaked.actions
                            self.reply(leaked, verdict="FAILED_TO_VALIDATE_SRC_SLOT")
                            self.fail(f"stale Drop after {motion}: count={action.amount} stack={action.source.net_id_variant}")
                    self.assertEqual(len(self.outgoing()), before)
                    self.cursor(*fresh)
                dropping = self.start(self.bot.drop_cursor_item(whole_stack=True))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, action.source.net_id_variant), fresh[1:])
                self.reply(request, [(CURSOR, 0, 0, None)])
                self.assertEqual((await dropping).result.name, "SUCCESS")

    async def test_cursor_settles_when_a_peer_loses_layout_or_mode_authority(self):
        pending = self.hold_requests()
        self.game_mode("SURVIVAL")
        self.bot._session.item_registry = ItemRegistrySnapshot({IRON_HELMET: "minecraft:iron_helmet"})
        for motion in ("main_swap", "main_place", "armor_place", "grid_swap", "restored_main_swap"):
            with self.subTest(motion=motion):
                from_chest = motion in ("main_swap", "main_place", "restored_main_swap")
                if from_chest:
                    self.open_chest()
                    area, slot, domain = "inventory", 9, ranges.PLAYER
                    self.player_slot(slot, self.stack() if motion == "main_place" else self.stack(ranges.STICK, 7, 52))
                    read_peer = lambda: self.bot.inventory_slots[slot]
                else:
                    self.open_window("INVENTORY", width=None)
                    if motion == "armor_place":
                        area, slot, domain = "armor", 0, ARMOR
                        self.armor(slot)
                        read_peer = lambda: self.bot.armor_slots[slot]
                    else:
                        area, slot, domain = "crafting", 28, GRID
                        self.grid(slot, ranges.STICK, 7, 52)
                        read_peer = lambda: self.grid_item(slot)
                original = (IRON_HELMET, 1, 40) if motion == "armor_place" else (ranges.PAPER, 3, 40)
                if motion == "armor_place":
                    corrections, fresh = [(CURSOR, 0, 0, None), (domain, slot, 1, 40)], (ranges.PAPER, 2, 61)
                elif motion == "main_place":
                    corrections, fresh = [(CURSOR, 0, 2, 40), (domain, slot, 1, 61)], (ranges.PAPER, 2, 40)
                else:
                    corrections, fresh = [(CURSOR, 0, 7, 52), (domain, slot, 3, 40)], (ranges.STICK, 7, 52)
                self.cursor(*original)
                window = self.bot.open_window
                working = self.start(self.bot.click_window_slot(slot, area=area, button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                peer_at_write = read_peer()
                if from_chest:
                    self.observe_chest_pair()
                    self.assertIsNone(self.bot._containers._ordinary_chest_width(window))
                else:
                    self.game_mode("CREATIVE")
                self.cursor(*original)
                if motion == "restored_main_swap":
                    self.observe_chest_pair_root(ranges.POSITION)
                    self.observe_chest_pair_root(ranges.EAST)
                    self.content(width=27)
                    self.assertEqual(self.bot._containers._ordinary_chest_width(window), 27)
                self.reply(request, corrections)
                self.assertEqual((await working).result.name, "SUCCESS")
                if motion != "restored_main_swap":
                    self.assertIs(read_peer(), peer_at_write)
                if from_chest:
                    self.observe_chest_pair_root(ranges.POSITION)
                    self.observe_chest_pair_root(ranges.EAST)
                    self.content(width=27)
                    self.assertEqual(self.bot._containers._ordinary_chest_width(window), 27)
                else:
                    self.game_mode("SURVIVAL")
                self.assertIs(self.bot.open_window, window)
                before = len(self.outgoing())
                try:
                    with self.assertRaisesRegex(RuntimeError, "observed cursor"):
                        await self.bot.drop_cursor_item(whole_stack=True, timeout=0.2)
                finally:
                    if len(self.outgoing()) > before:
                        leaked = pending.get_nowait()
                        action, = leaked.actions
                        self.reply(leaked, verdict="FAILED_TO_VALIDATE_SRC_SLOT")
                        self.fail(f"stale Drop after {motion}: count={action.amount} stack={action.source.net_id_variant}")
                self.assertEqual(len(self.outgoing()), before)
                self.cursor(*fresh)
                dropping = self.start(self.bot.drop_cursor_item(whole_stack=True))
                submitted = await asyncio.wait_for(pending.get(), 1)
                action, = submitted.actions
                self.assertEqual((action.amount, action.source.net_id_variant), fresh[1:])
                self.reply(submitted, [(CURSOR, 0, 0, None)])
                self.assertEqual((await dropping).result.name, "SUCCESS")

    async def test_chest_main_cursor_receipt_preserves_new_reopened_and_unconfirmed_states(self):
        pending = self.hold_requests()
        self.game_mode("SURVIVAL")
        for observation in ("newer", "reopened", "partial", "wrong_domain"):
            with self.subTest(observation=observation):
                self.open_chest()
                original_window = self.bot.open_window
                self.player_slot(9, self.stack())
                self.cursor(ranges.PAPER, 3, 40)
                placing = self.start(self.bot.click_window_slot(9, button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                self.observe_chest_pair()
                corrections = [(CURSOR, 0, 2, 40), (ranges.PLAYER, 9, 1, 52)]
                if observation == "newer":
                    self.cursor(ranges.PAPER, 4, 63)
                    expected = (4, 63)
                elif observation == "reopened":
                    self.observe_chest_pair_root(ranges.POSITION)
                    self.observe_chest_pair_root(ranges.EAST)
                    self.open_chest()
                    self.assertEqual(self.bot.open_window.container_id, original_window.container_id)
                    self.assertIsNot(self.bot.open_window, original_window)
                    self.cursor(ranges.PAPER, 3, 40)
                    expected = (3, 40)
                else:
                    expected = None
                    if observation == "partial":
                        corrections.pop()
                    else:
                        corrections[1] = ("INVENTORY_CONTAINER", 9, 1, 52)
                self.reply(request, corrections)
                self.assertEqual((await placing).result.name, "SUCCESS")
                self.observe_chest_pair_root(ranges.POSITION)
                self.observe_chest_pair_root(ranges.EAST)
                self.content(width=27)
                if expected is None:
                    before = len(self.outgoing())
                    with self.assertRaisesRegex(RuntimeError, "observed cursor"):
                        await self.bot.drop_cursor_item(whole_stack=True, timeout=0.2)
                    self.assertEqual(len(self.outgoing()), before)
                    continue
                dropping = self.start(self.bot.drop_cursor_item(whole_stack=True))
                submitted = await asyncio.wait_for(pending.get(), 1)
                action, = submitted.actions
                self.assertEqual((action.amount, action.source.net_id_variant), expected)
                self.reply(submitted, [(CURSOR, 0, 0, None)])
                self.assertEqual((await dropping).result.name, "SUCCESS")

    async def test_partial_cursor_return_after_layout_change_keeps_only_the_confirmed_prefix(self):
        pending = self.hold_requests()
        self.game_mode("SURVIVAL")
        self.open_chest()
        window = self.bot.open_window
        self.player_slot(9, self.stack(ranges.PAPER, 63, 39))
        self.player_slot(10, self.stack())
        self.cursor(ranges.PAPER, 5, 40)
        returning = self.start(self.bot.return_cursor_to_inventory(range(9, 11)))
        first = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(first.actions[0].amount, 1)
        self.reply(first, [(CURSOR, 0, 4, 40), (ranges.PLAYER, 9, 64, 39)])
        second = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(second.actions[0].amount, 4)
        self.observe_chest_pair()
        self.assertIsNone(self.bot._containers._ordinary_chest_width(window))
        self.cursor(ranges.PAPER, 4, 40)
        # Only the cursor reports an outcome, and two of the four requested
        # items are missing. This disproves the old cursor without confirming a peer.
        self.reply(second, [(CURSOR, 0, 2, 40)])
        result = await returning
        self.assertEqual((result.confirmed_count, result.stop_reason), (1, "window_changed"))
        self.assertEqual([(step.confirmed, step.verdict) for step in result.steps],
                         [(1, "SUCCESS"), (None, "SUCCESS")])
        self.assertEqual((self.bot.inventory_slots[9].stack_size, self.bot.inventory_slots[10].stack_size), (64, 0))
        self.observe_chest_pair_root(ranges.POSITION)
        self.observe_chest_pair_root(ranges.EAST)
        self.content(width=27)
        self.assertIs(self.bot.open_window, window)
        before = len(self.outgoing())
        try:
            with self.assertRaisesRegex(RuntimeError, "observed cursor"):
                await self.bot.drop_cursor_item(whole_stack=True, timeout=0.2)
        finally:
            if len(self.outgoing()) > before:
                leaked = pending.get_nowait()
                action, = leaked.actions
                self.reply(leaked, verdict="FAILED_TO_VALIDATE_SRC_SLOT")
                self.fail(f"stale Drop after partial return: count={action.amount} stack={action.source.net_id_variant}")
        self.assertEqual(len(self.outgoing()), 2)
        self.cursor(ranges.PAPER, 2, 40)
        dropping = self.start(self.bot.drop_cursor_item(whole_stack=True))
        submitted = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual((submitted.actions[0].amount, submitted.actions[0].source.net_id_variant), (2, 40))
        self.reply(submitted, [(CURSOR, 0, 0, None)])
        self.assertEqual((await dropping).result.name, "SUCCESS")

    async def test_furnace_return_cannot_merge_two_slots_with_the_same_net_id(self):
        self.seed_furnace_return()
        self.player_slot(12, self.stack(IRON_INGOT, 63, 6))
        send = self.stream.send

        async def refuse_if_written(packet, **kwargs):
            await send(packet, **kwargs)
            request, = packet.requests
            self.reply(request, verdict="FAILED_TO_VALIDATE_DST_SLOT")

        with patch.object(self.stream, "send", refuse_if_written):
            blocked = await self.bot.return_cursor_to_inventory(range(12, 13))
        self.assertEqual([(action.amount, self.address(action.source), self.address(action.destination))
                          for request in self.outgoing() for action in request.actions], [])
        self.assertEqual((blocked.stop_reason, blocked.steps), ("unconfirmed", ()))

        pending = self.hold_requests()
        moving = self.start(self.bot.return_cursor_to_inventory(range(12, 14)))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.amount, self.address(action.destination)), (4, (ranges.PLAYER, 13, 0)))
        self.reply(request, [(CURSOR, 0, 0, None), (ranges.PLAYER, 13, 4, 6)])
        self.assertEqual((await moving).confirmed_count, 4)
        self.assertEqual(self.bot.inventory_slots[12].stack_size, 63)

    async def test_furnace_return_rechecks_merge_capacity_at_write_and_allows_an_empty_slot(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        pending = self.hold_requests()
        for latest_name in ("test:unknown", "minecraft:snowball"):
            with self.subTest(latest_name=latest_name):
                self.seed_furnace_return()
                sent = len(self.outgoing())
                send = self.stream.send

                async def change_registry(packet, **kwargs):
                    self.furnace_return_registry(latest_name)
                    await send(packet, **kwargs)
                    request = pending.get_nowait()
                    self.reply(request, verdict="FAILED_TO_VALIDATE_DST_SLOT")

                with patch.object(self.stream, "send", change_registry):
                    result = await self.bot.return_cursor_to_inventory(range(12, 14))
                self.assertEqual([(action.amount, self.address(action.destination))
                                  for request in self.outgoing()[sent:] for action in request.actions], [])
                self.assertEqual((result.stop_reason, result.steps), ("unconfirmed", ()))
                self.assertEqual(self.bot.inventory_slots[12].stack_size, 63)

                moving = self.start(self.bot.return_cursor_to_inventory(range(13, 14)))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.destination)), (4, (ranges.PLAYER, 13, 0)))
                self.reply(request, [(CURSOR, 0, 0, None), (ranges.PLAYER, 13, 4, 6)])
                self.assertEqual((await moving).confirmed_count, 4)

    async def test_furnace_return_keeps_confirmed_prefix_when_second_merge_loses_capacity(self):
        self.seed_furnace_return()
        self.player_slot(13, self.stack(IRON_INGOT, 63, 5))
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        pending = self.hold_requests()
        send = self.stream.send

        async def reannounce_registry(packet, **kwargs):
            action, = packet.requests[0].actions
            second = action.destination.slot == 13
            self.furnace_return_registry("test:unknown" if second else "minecraft:iron_ingot")
            await send(packet, **kwargs)
            if second:
                self.reply(pending.get_nowait(), verdict="FAILED_TO_VALIDATE_DST_SLOT")

        with patch.object(self.stream, "send", reannounce_registry):
            moving = self.start(self.bot.return_cursor_to_inventory(range(12, 14)))
            first = await asyncio.wait_for(pending.get(), 1)
            self.reply(first, [(CURSOR, 0, 3, 6), (ranges.PLAYER, 12, 64, 4)])
            result = await moving
        self.assertEqual((result.requested, result.confirmed_count, result.stop_reason), (4, 1, "unconfirmed"))
        self.assertEqual([(step.destination_slot, step.confirmed) for step in result.steps], [(12, 1)])
        self.assertEqual((len(self.outgoing()), self.bot.last_cursor_observation.count, self.bot.inventory_slots[13].stack_size),
                         (1, 3, 63))

    async def test_furnace_return_is_scoped_to_current_complete_survival_window(self):
        returning = self.bot.return_cursor_to_inventory
        for kind, block, width in (("FURNACE", "minecraft:furnace", 2),
                                   ("FURNACE", "minecraft:lit_smoker", 3),
                                   ("SMOKER", "minecraft:smoker", 2),
                                   ("BLAST_FURNACE", "minecraft:smoker", 3)):
            with self.subTest(kind=kind, block=block, width=width):
                self.open_furnace(window_type=kind, block=block, width=width)
                self.cursor(IRON_INGOT, 4, 6)
                with self.assertRaisesRegex(RuntimeError, "current ordinary furnace"):
                    await returning(range(11, 14))

        self.seed_furnace_return()
        self.game_mode("CREATIVE")
        with self.assertRaisesRegex(RuntimeError, "survival"):
            await returning(range(11, 14))
        self.open_furnace()
        self.assertEqual((await returning(range(11, 14))).stop_reason, "unobserved")
        self.cursor(IRON_INGOT, 4, 6)
        for method, argument in ((self.bot.take_container_to_cursor, 1),
                                 (self.bot.return_cursor_to_container, range(1, 2))):
            with self.subTest(action=method.__name__), self.assertRaises(RuntimeError):
                await method(argument)
        with self.assertRaisesRegex(ValueError, "different item types"):
            await self.bot.swap_cursor_with_inventory(12)
        self.assertEqual(self.outgoing(), [])

    async def test_workstation_main_slot_clicks_and_cursor_methods_share_main_domains(self):
        pending = self.hold_requests()
        workstations = (("FURNACE", "minecraft:furnace"), *(case[:2] for case in SPECIALIZED_INPUTS),
                        ("BREWING_STAND", "minecraft:brewing_stand"))
        for kind, block in workstations:
            with self.subTest(kind=kind):
                if kind == "BREWING_STAND":
                    self.open_brewing_stand()
                else:
                    self.open_furnace(window_type=kind, block=block)
                self.bot._session.item_registry = ItemRegistrySnapshot({IRON_INGOT: "minecraft:iron_ingot"})
                self.cursor()
                self.player_slot(11, self.stack(IRON_INGOT, 9, 30))
                self.player_slot(12, self.stack(IRON_INGOT, 63, 31))
                self.player_slot(13, self.stack())
                self.player_slot(14, self.stack())
                box = self.bot.container_slots
                for operation, take, index, amount, main, cursor in (
                    (self.bot.take_inventory_to_cursor(11, half=True), True, 11, 5, (4, 30), (5, 33)),
                    (self.bot.click_window_slot(12, button="right"), False, 12, 1, (64, 31), (4, 33)),
                    (self.bot.place_one_from_cursor(13), False, 13, 1, (1, 34), (3, 33)),
                    (self.bot.click_window_slot(14), False, 14, 3, (3, 33), (0, None)),
                    (self.bot.click_window_slot(11), True, 11, 4, (0, None), (4, 30)),
                    (self.bot.click_window_slot(11), False, 11, 4, (4, 30), (0, None)),
                    (self.bot.click_window_slot(11, button="right"), True, 11, 2, (2, 30), (2, 35)),
                ):
                    task = self.start(operation)
                    request = await asyncio.wait_for(pending.get(), 1)
                    action, = request.actions
                    peer, hand = (action.source, action.destination) if take else (action.destination, action.source)
                    self.assertEqual((int(peer.full_container_name.name), int(hand.full_container_name.name)), (12, 59))
                    self.assertEqual((peer.slot, hand.slot, action.amount), (index, 0, amount))
                    self.reply(request, [(ranges.PLAYER, index, *main), (CURSOR, 0, *cursor)])
                    result = await task
                    if hasattr(result, "confirmed_count"):
                        self.assertEqual(result.confirmed_count, amount)
                    self.assertEqual(self.bot.last_cursor_observation.count, cursor[0])
                    self.assertEqual(self.bot.inventory_slots[index].stack_size, main[0])
                    self.assertEqual(self.bot.container_slots, box)

    async def test_furnace_return_merges_before_earlier_empty_and_rechecks_natural_block_updates(self):
        self.seed_furnace_return()
        pending = self.hold_requests()
        window = self.bot.open_window
        returning = self.start(self.bot.return_cursor_to_inventory(range(11, 13)))
        merge = await asyncio.wait_for(pending.get(), 1)
        action, = merge.actions
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (1, (CURSOR, 0, 6), (ranges.PLAYER, 12, 4)))
        self.observe_block("minecraft:lit_furnace")
        self.reply(merge, [(CURSOR, 0, 3, 6), (ranges.PLAYER, 12, 64, 4)])
        empty = await asyncio.wait_for(pending.get(), 1)
        action, = empty.actions
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (3, (CURSOR, 0, 6), (ranges.PLAYER, 11, 0)))
        self.observe_block("minecraft:furnace")
        self.reply(empty, [(CURSOR, 0, 0, None), (ranges.PLAYER, 11, 3, 6)])
        result = await returning
        self.assertEqual((result.requested, result.confirmed_count, result.stop_reason), (4, 4, "complete"))
        self.assertEqual([step.destination_slot for step in result.steps], [12, 11])
        self.assertEqual((self.bot.inventory_slots[13].stack_size, self.bot.last_cursor_observation.count), (0, 0))
        self.assertIs(self.bot.open_window, window)
        self.assertEqual(len(self.outgoing()), 2)

    async def test_furnace_return_stops_unwritten_remainder_when_the_furnace_or_mode_is_replaced(self):
        pending = self.hold_requests()
        furnaces = (("FURNACE", "minecraft:furnace"), *(case[:2] for case in SPECIALIZED_INPUTS))
        for kind, block in furnaces:
            for change in ("block", "contents", "mode"):
                with self.subTest(kind=kind, change=change):
                    self.seed_furnace_return(window_type=kind, block=block)
                    sent = len(self.outgoing())
                    entered, release = asyncio.Event(), asyncio.Event()
                    send = self.stream.send

                    async def pause_second(packet, **kwargs):
                        request, = packet.requests
                        second = request.actions[0].destination.slot == 13
                        if second:
                            entered.set()
                            await release.wait()
                        await send(packet, **kwargs)
                        if second:
                            submitted = pending.get_nowait()
                            self.reply(submitted, [(CURSOR, 0, 0, None), (ranges.PLAYER, 13, 3, 6)])

                    with patch.object(self.stream, "send", pause_second):
                        returning = self.start(self.bot.return_cursor_to_inventory(range(12, 14)))
                        merge = await asyncio.wait_for(pending.get(), 1)
                        self.reply(merge, [(CURSOR, 0, 3, 6), (ranges.PLAYER, 12, 64, 4)])
                        await asyncio.wait_for(entered.wait(), 1)
                        if change == "block":
                            self.observe_block("minecraft:stone")
                            self.observe_block(block)
                        elif change == "contents":
                            self.content(width=2)
                            self.content(width=3)
                        else:
                            self.game_mode("CREATIVE")
                            self.game_mode("SURVIVAL")
                        release.set()
                        result = await returning
                    self.assertEqual(len(self.outgoing()), sent + 1)
                    self.assertEqual((result.requested, result.confirmed_count, result.stop_reason),
                                     (4, 1, "window_changed"))
                    self.assertEqual(len(result.steps), 1)
                    self.assertEqual(self.bot.inventory_slots[13].stack_size, 0)

    async def test_furnace_return_ignores_late_step_on_a_reopened_same_number_window(self):
        self.seed_furnace_return()
        pending = self.hold_requests()
        old = self.bot.open_window
        returning = self.start(self.bot.return_cursor_to_inventory(range(12, 14)))
        merge = await asyncio.wait_for(pending.get(), 1)
        self.reply(merge, [(CURSOR, 0, 3, 6), (ranges.PLAYER, 12, 64, 4)])
        empty = await asyncio.wait_for(pending.get(), 1)
        self.emit(self.b.ContainerClosePacket(container_id=2, container_type=self.b.ContainerType.FURNACE))
        self.open_furnace()
        self.cursor(IRON_INGOT, 2, 71)
        self.player_slot(13, self.stack(ranges.PAPER, 6, 81))
        new = self.bot.open_window
        self.assertIsNot(new, old)
        self.assertEqual(new.container_id, old.container_id)
        self.reply(empty, [(CURSOR, 0, 0, None), (ranges.PLAYER, 13, 3, 6)])
        result = await returning
        self.assertEqual((result.stop_reason, result.confirmed_count), ("window_changed", 1))
        self.assertEqual([(step.request_id, step.confirmed) for step in result.steps], [(-1, 1), (-3, None)])
        inventory = self.bot._inventory
        self.assertEqual((inventory._cursor_item.net_id_variant, self.bot.inventory_slots[13].net_id_variant), (71, 81))
        self.assertIs(self.bot.open_window, new)
        self.assertEqual(len(self.outgoing()), 2)

    async def test_furnace_return_needs_fresh_main_evidence_after_an_old_repeat_and_reopen(self):
        pending = self.hold_requests()
        for refresh_after_reopen in (False, True):
            with self.subTest(refresh_after_reopen=refresh_after_reopen):
                self.seed_furnace_return()
                destination = range(13, 14)
                returning = self.start(self.bot.return_cursor_to_inventory(destination))
                old = await asyncio.wait_for(pending.get(), 1)
                self.player_slot(13, self.stack())
                self.emit(self.b.ContainerClosePacket(container_id=2, container_type=self.b.ContainerType.FURNACE))
                self.open_furnace()
                self.cursor(IRON_INGOT, 2, 71)
                if refresh_after_reopen:
                    self.player_slot(13, self.stack())
                self.reply(old, [(CURSOR, 0, 0, None), (ranges.PLAYER, 13, 4, 6)])
                self.assertEqual((await returning).stop_reason, "window_changed")
                sent = len(self.outgoing())
                if not refresh_after_reopen:
                    blocked = await self.bot.return_cursor_to_inventory(destination)
                    self.assertEqual((blocked.stop_reason, blocked.steps, len(self.outgoing())), ("unobserved", (), sent))
                    self.player_slot(13, self.stack())
                returning = self.start(self.bot.return_cursor_to_inventory(destination))
                new = await asyncio.wait_for(pending.get(), 1)
                action, = new.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (2, (CURSOR, 0, 71), (ranges.PLAYER, 13, 0)))
                self.reply(new, [(CURSOR, 0, 0, None), (ranges.PLAYER, 13, 2, 71)])
                self.assertEqual((await returning).confirmed_count, 2)

    async def test_furnace_return_failed_second_step_preserves_progress_and_waits_for_both_slots(self):
        pending = self.hold_requests()
        for failure in ("cancel", "send", "decode"):
            with self.subTest(failure=failure):
                self.seed_furnace_return()
                sent = len(self.outgoing())
                send = self.stream.send
                error = OSError("controlled failure after the second write")

                async def possibly_fail(packet, **kwargs):
                    await send(packet, **kwargs)
                    if failure == "send" and packet.requests[0].actions[0].destination.slot == 13:
                        raise error

                with patch.object(self.stream, "send", possibly_fail):
                    returning = self.start(self.bot.return_cursor_to_inventory(range(12, 14)))
                    merge = await asyncio.wait_for(pending.get(), 1)
                    self.reply(merge, [(CURSOR, 0, 3, 6), (ranges.PLAYER, 12, 64, 4)])
                    empty = await asyncio.wait_for(pending.get(), 1)
                    if failure == "cancel":
                        returning.cancel()
                    elif failure == "decode":
                        self.stream.emit(RawPacket(self.b.ItemStackResponsePacket.ID, b"\x01"))
                    error_type = {"cancel": asyncio.CancelledError, "send": OSError, "decode": ValueError}[failure]
                    with self.assertRaises(error_type) as caught:
                        await returning
                if failure == "send":
                    self.assertIs(caught.exception, error)
                if failure == "decode":
                    self.assertIsNotNone(caught.exception.__cause__)
                progress = caught.exception.transfer_progress
                self.assertEqual((progress.requested, progress.confirmed_count), (4, 1))
                self.assertEqual([(step.request_id, step.confirmed) for step in progress.steps],
                                 [(int(merge.client_request_id.raw_id), 1), (int(empty.client_request_id.raw_id), None)])

                self.cursor(IRON_INGOT, 3, 6)
                self.player_slot(13, self.stack())
                blocked = await self.bot.return_cursor_to_inventory(range(13, 14))
                self.assertEqual(blocked.stop_reason, "unconfirmed")
                self.reply(empty, [(ranges.PLAYER, 13, 3, 6)])
                blocked = await self.bot.return_cursor_to_inventory(range(13, 14))
                self.assertEqual((blocked.stop_reason, blocked.steps), ("unobserved", ()))
                self.cursor(IRON_INGOT, 3, 99)
                blocked = await self.bot.return_cursor_to_inventory(range(13, 14))
                self.assertEqual((blocked.stop_reason, blocked.steps), ("unobserved", ()))
                self.assertEqual((len(self.outgoing()), progress.confirmed_count), (sent + 2, 1))

    async def test_furnace_return_preserves_newer_descriptions_on_an_invalid_success(self):
        self.seed_furnace_return()
        pending = self.hold_requests()
        returning = self.start(self.bot.return_cursor_to_inventory(range(12, 13)))
        merge = await asyncio.wait_for(pending.get(), 1)
        self.cursor(IRON_INGOT, 2, 81)
        self.player_slot(12, self.stack(IRON_INGOT, 63, 4))
        # The destination must retain its observed identity when a stack is merged.
        self.reply(merge, [(CURSOR, 0, 3, 6), (ranges.PLAYER, 12, 64, 82)])
        result = await returning
        self.assertEqual((result.stop_reason, result.confirmed_count), ("unconfirmed", 0))
        cursor = self.bot._inventory._cursor_item
        self.assertEqual((cursor.stack_size, cursor.net_id_variant), (2, 81))
        blocked = await self.bot.return_cursor_to_inventory(range(12, 13))
        self.assertEqual((blocked.stop_reason, blocked.steps), ("unobserved", ()))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_click_furnace_takes_half_or_all_and_preserves_the_early_slot_report(self):
        self.content(self.stack(), self.stack(ranges.PAPER, 2, 8), width=36, inventory_id=self.b.ContainerID.INVENTORY)
        main = self.bot.inventory_slots
        pending = self.hold_requests()
        for button, moved, remaining, cursor_id in (("right", 3, 2, 4), ("left", 5, 0, 3)):
            self.open_furnace(self.stack(), self.stack(COAL, 5, 3))
            self.content(width=57, inventory_id=self.b.ContainerID.PLAYER_ONLY_UI)
            click = self.start(self.bot.click_window_slot(1, area="container", button=button))
            request = await asyncio.wait_for(pending.get(), 1)
            action, = request.actions
            self.assertIsInstance(action, self.b.ItemStackRequestCereal.TakeActionData)
            self.assertEqual(action.amount, moved)
            self.assertEqual(self.address(action.source), (FUEL, 1, 3))
            self.assertEqual(self.address(action.destination), (CURSOR, 0, 0))
            self.set_slot(2, 1, self.stack(COAL, remaining, 3) if remaining else self.stack())
            reported = self.bot.container_slots[1]
            self.assertIsNone(self.bot._inventory._cursor_item)
            self.reply(request, [(FUEL, 1, remaining, 3 if remaining else None), (CURSOR, 0, moved, cursor_id)])
            self.assertEqual((await click).result.name, "SUCCESS")
            self.assertIs(self.bot.container_slots[1], reported)
            self.assertEqual((self.bot._inventory._cursor_item.stack_size, self.bot._inventory._cursor_item.net_id_variant),
                             (moved, cursor_id))
            self.assertEqual(self.bot.inventory_slots, main)
        self.assertEqual(len(self.outgoing()), 2)

    async def test_click_lit_furnace_fuel_preserves_unrelated_smelting_reports(self):
        self.open_furnace(self.stack(516, 5, 3), self.stack(COAL, 5, 4), self.stack(307, 1, 5),
                          block="minecraft:lit_furnace")
        self.cursor()
        pending = self.hold_requests()
        taking = self.start(self.bot.click_window_slot(1, area="container", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (3, (FUEL, 1, 4), (CURSOR, 0, 0)))
        self.set_slot(2, 2, self.stack(307, 2, 5))
        self.set_slot(2, 0, self.stack(516, 4, 3))
        self.set_slot(2, 1, self.stack(COAL, 2, 4))
        observed = self.bot.container_slots
        self.reply(request, [(FUEL, 1, 2, 4), (CURSOR, 0, 3, 6)])
        self.assertEqual((await taking).result.name, "SUCCESS")
        for slot in range(3):
            self.assertIs(self.bot.container_slots[slot], observed[slot])
        self.assertEqual((self.bot._inventory._cursor_item.stack_size, self.bot._inventory._cursor_item.net_id_variant),
                         (3, 6))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_click_furnace_keeps_the_same_window_through_ignition_and_extinction(self):
        self.open_furnace(self.stack(), self.stack(COAL, 5, 4))
        self.cursor()
        window = self.bot.open_window
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        taking = self.start(click(1, area="container", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        x, y, z = window.position
        self.observe_block("minecraft:lit_furnace", (x + 1, y, z))
        self.observe_block("minecraft:stone", (x + 1, y, z))
        self.observe_block("minecraft:lit_furnace")
        self.set_slot(2, 1, self.stack(COAL, 2, 4))
        self.reply(request, [(FUEL, 1, 2, 4), (CURSOR, 0, 3, 6)])
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertEqual(self.bot._inventory._cursor_item.stack_size, 3)
        self.observe_block("minecraft:furnace")
        self.assertIs(self.bot.open_window, window)
        self.bot._session.item_registry = ItemRegistrySnapshot({COAL: "minecraft:coal"})
        restoring = self.start(click(1, area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (3, (CURSOR, 0, 6), (FUEL, 1, 4)))
        self.set_slot(2, 1, self.stack(COAL, 5, 4))
        self.reply(request, [(FUEL, 1, 5, 4), (CURSOR, 0, 0, None)])
        self.assertEqual((await restoring).result.name, "SUCCESS")

        self.observe_block("minecraft:stone")
        self.observe_block("minecraft:lit_furnace")
        self.cursor()
        with self.assertRaises(RuntimeError):
            await click(1, area="container", button="right")
        self.assertEqual(len(self.outgoing()), 2)

    async def test_click_furnace_result_takes_the_whole_stack_with_an_empty_cursor(self):
        click = self.bot.click_window_slot
        self.open_furnace(self.stack(516, 5, 3), self.stack(COAL, 5, 4), self.stack(307, 2, 5),
                          block="minecraft:lit_furnace")
        with self.assertRaisesRegex(RuntimeError, "observed cursor"):
            await click(2, area="container")
        for item in (307, ranges.PAPER):
            self.cursor(item, 1, 7)
            for button in ("left", "right"):
                with self.assertRaisesRegex(ValueError, "requires an empty cursor"):
                    await click(2, area="container", button=button)
        self.assertEqual(self.outgoing(), [])

        self.cursor()
        pending = self.hold_requests()
        taking = self.start(click(2, area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.TakeActionData)
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (2, (FURNACE_RESULT, 2, 5), (CURSOR, 0, 0)))
        self.set_slot(2, 2, self.stack())
        result = self.bot.container_slots[2]
        self.reply(request, [(FURNACE_RESULT, 2, 0, None), (CURSOR, 0, 2, 5)])
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertIs(self.bot.container_slots[2], result)
        self.assertEqual(self.bot._inventory._cursor_item.stack_size, 2)
        self.cursor()
        self.assertIsNone(await click(2, area="container"))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_right_click_ordinary_furnace_result_takes_half_rounding_up(self):
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        self.player_slot(11, self.stack(ranges.PAPER, 8, 11))
        main = self.bot.inventory_slots
        for count, taken in ((4, 2), (3, 2), (1, 1)):
            with self.subTest(count=count):
                self.open_furnace(self.stack(), self.stack(COAL, 4, 4), self.stack(IRON_INGOT, count, 5))
                self.cursor()
                window = self.bot.open_window
                taking = self.start(click(2, area="container", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertIsInstance(action, self.b.ItemStackRequestCereal.TakeActionData)
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (taken, (FURNACE_RESULT, 2, 5), (CURSOR, 0, 0)))
                remaining = count - taken
                source_id, cursor_id = (5, 6) if remaining else (None, 5)
                self.set_slot(2, 2, self.stack(IRON_INGOT, remaining, source_id) if remaining else self.stack())
                product = self.bot.container_slots[2]
                self.reply(request, [(FURNACE_RESULT, 2, remaining, source_id), (CURSOR, 0, taken, cursor_id)])
                verdict = await taking
                self.assertEqual((verdict.result.name, verdict.client_request_id.raw_id),
                                 ("SUCCESS", request.client_request_id.raw_id))
                self.assertIs(self.bot.open_window, window)
                self.assertIs(self.bot.container_slots[2], product)
                self.assertEqual((self.bot.last_cursor_observation.count, self.bot.last_cursor_observation.stack_net_id),
                                 (taken, cursor_id))
                self.assertEqual(self.bot.inventory_slots, main)
                self.assertEqual(self.bot.container_slots[1].stack_size, 4)
        self.cursor()
        self.assertIsNone(await click(2, area="container", button="right"))
        for kind, block, *_ in SPECIALIZED_INPUTS:
            self.open_furnace(self.stack(), self.stack(), self.stack(IRON_INGOT, 4, 5), window_type=kind, block=block)
            self.cursor()
            with self.assertRaisesRegex(ValueError, "left click with an empty cursor"):
                await click(2, area="container", button="right")
        self.assertEqual(len(self.outgoing()), 3)

    async def test_right_click_furnace_result_requires_two_compatible_stack_ids(self):
        pending = self.hold_requests()
        for rows in ([(FURNACE_RESULT, 2, 1, 5)],
                     [(FURNACE_RESULT, 2, 1, 5), (CURSOR, 0, 2, 5)],
                     [(FURNACE_RESULT, 2, 1, 8), (CURSOR, 0, 2, 6)]):
            with self.subTest(rows=rows):
                self.open_furnace(self.stack(), self.stack(), self.stack(IRON_INGOT, 3, 5))
                self.cursor()
                taking = self.start(self.bot.click_window_slot(2, area="container", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                self.reply(request, rows)
                self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertIsNone(self.bot._inventory._cursor_item)
                self.assertIsNone(self.bot._containers._known_container_cursor_slot(2))
                sent = len(self.outgoing())
                with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                    await self.bot.click_window_slot(2, area="container", button="right")
                self.assertEqual(len(self.outgoing()), sent)

    async def test_furnace_split_does_not_adopt_an_id_occupied_in_main_or_the_active_window(self):
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        self.player_slot(11, self.stack(ranges.PAPER, 8, 11))
        main = self.bot.inventory_slots
        for occupied_id in (11, 12):
            for report in ("none", "result", "both", "new_result"):
                with self.subTest(occupied_id=occupied_id, report=report):
                    self.open_furnace(self.stack(), self.stack(COAL, 4, 12), self.stack(IRON_INGOT, 3, 5))
                    self.cursor()
                    task = self.start(click(2, area="container", button="right"))
                    request = await asyncio.wait_for(pending.get(), 1)
                    if report != "none":
                        self.set_slot(2, 2, self.stack(IRON_INGOT, 2 if report == "new_result" else 1, 5))
                    if report in ("both", "new_result"):
                        self.cursor(IRON_INGOT, 2, occupied_id)
                    produced = self.bot.container_slots[2]
                    self.reply(request, [(FURNACE_RESULT, 2, 1, 5), (CURSOR, 0, 2, occupied_id)])

                    verdict = await task
                    self.assertEqual((verdict.result.name, verdict.client_request_id.raw_id),
                                     ("SUCCESS", request.client_request_id.raw_id))
                    self.assertIsNone(self.bot._inventory._cursor_item)
                    self.assertIs(self.bot.container_slots[2], produced)
                    self.assertIs(self.bot._containers._known_container_cursor_slot(2),
                                  None if report == "none" else produced)
                    self.assertEqual(self.bot.inventory_slots, main)
                    self.assertEqual(self.bot.container_slots[1].net_id_variant, 12)
                    sent = len(self.outgoing())
                    with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                        await click(2, area="container", button="right")
                    self.assertEqual(len(self.outgoing()), sent)

    async def test_late_conflicting_furnace_receipt_preserves_new_descriptions_in_either_window(self):
        pending = self.hold_requests()
        self.player_slot(11, self.stack(ranges.PAPER, 8, 11))
        for reopen in (False, True):
            with self.subTest(reopen=reopen):
                self.open_furnace(self.stack(), self.stack(), self.stack(IRON_INGOT, 3, 5))
                self.cursor()
                old_window = self.bot.open_window
                task = self.start(self.bot.click_window_slot(2, area="container", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                if reopen:
                    self.open_furnace(self.stack(), self.stack(), self.stack(IRON_INGOT, 2, 21))
                    self.assertIsNot(self.bot.open_window, old_window)
                    self.assertEqual(self.bot.open_window.container_id, old_window.container_id)
                else:
                    self.set_slot(2, 2, self.stack(IRON_INGOT, 2, 21))
                self.cursor(IRON_INGOT, 1, 22)
                produced, held = self.bot.container_slots[2], self.bot._inventory._cursor_item
                self.reply(request, [(FURNACE_RESULT, 2, 1, 5), (CURSOR, 0, 2, 11)])
                self.assertIs(self.bot._inventory._cursor_item, held)
                self.assertIs(self.bot._containers._known_container_cursor_slot(2), produced)

    async def test_click_brewing_bottles_uses_result_domain_for_all_three_slots(self):
        pending = self.hold_requests()
        bottles = [self.stack(item, 1, net_id, user_data=named(name))
                   for net_id, item, name in ((7, POTION, "Awkward"), (8, SPLASH_POTION, "Healing"),
                                              (9, LINGERING_POTION, "Strength"))]
        for stack, effect in zip(bottles, (4, 21, 31), strict=True):
            stack.aux_value = effect
        self.open_brewing_stand(self.stack(516, 1, 4), *bottles, self.stack(433, 1, 5))
        self.content(self.stack(ranges.PAPER, 3, 10), width=36, inventory_id=self.b.ContainerID.INVENTORY)
        main = self.bot.inventory_slots

        for slot, bottle in enumerate(bottles, 1):
            with self.subTest(slot=slot, item=bottle.id, effect=bottle.aux_value):
                self.cursor()
                before = self.bot.container_slots
                taking = self.start(self.bot.click_window_slot(slot, area="container"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertIsInstance(action, self.b.ItemStackRequestCereal.TakeActionData)
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (1, (BREWING_RESULT, slot, bottle.net_id_variant), (CURSOR, 0, 0)))
                self.reply(request, [(BREWING_RESULT, slot, 0, None), (CURSOR, 0, 1, bottle.net_id_variant)])
                result = await taking
                self.assertEqual((result.client_request_id, result.result.name), (request.client_request_id, "SUCCESS"))
                after = self.bot.container_slots
                self.assertEqual((after[slot].id, after[slot].stack_size), (0, 0))
                self.assertEqual({i: stack for i, stack in after.items() if i != slot},
                                 {i: stack for i, stack in before.items() if i != slot})
                self.assertEqual(self.bot.inventory_slots, main)
                cursor = self.bot._inventory._cursor_item
                self.assertEqual((cursor.id, cursor.aux_value, cursor.net_id_variant, cursor.user_data_buffer),
                                 (bottle.id, bottle.aux_value, bottle.net_id_variant, bottle.user_data_buffer))
        self.cursor()
        self.assertIsNone(await self.bot.click_window_slot(1, area="container"))
        self.assertEqual(len(self.outgoing()), 3)

    async def test_brewing_click_requires_current_layout_and_an_observed_empty_cursor(self):
        click = self.bot.click_window_slot
        bottle = self.stack(POTION, 1, 7)
        self.game_mode("SURVIVAL")
        self.open_window("BREWING_STAND", self.stack(), bottle, width=5, position=ranges.EAST)
        self.observe_block("minecraft:brewing_stand", ranges.EAST)
        self.cursor()
        with self.assertRaises(RuntimeError):
            await click(1, area="container")

        self.open_brewing_stand(self.stack(), bottle, width=4)
        self.cursor()
        with self.assertRaisesRegex(RuntimeError, "current ordinary brewing stand"):
            await click(1, area="container")
        self.content(self.stack(), bottle, width=5)
        self.cursor()
        with self.assertRaises(RuntimeError):
            await click(1, area="container")

        self.open_brewing_stand(self.stack(), bottle)
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await click(1, area="container")
        self.cursor()
        with self.assertRaisesRegex(RuntimeError, "current ordinary brewing stand"):
            await click(5, area="container")
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await click(1)
        for slot in (0, 4):
            with self.subTest(slot=slot), self.assertRaisesRegex(RuntimeError, "requires an occupied cursor"):
                await click(slot, area="container")
        self.game_mode("CREATIVE")
        with self.assertRaisesRegex(RuntimeError, "survival mode"):
            await click(1, area="container")

        self.game_mode("SURVIVAL")
        self.set_slot(2, 1, self.stack(POTION, 2, 7))
        with self.assertRaisesRegex(RuntimeError, "single-item result"):
            await click(1, area="container")
        self.set_slot(2, 1, bottle)
        with self.assertRaisesRegex(RuntimeError, "left click with an empty cursor"):
            await click(1, area="container", button="right")
        self.cursor(ranges.PAPER, 1, 8)
        with self.assertRaisesRegex(RuntimeError, "left click with an empty cursor"):
            await click(1, area="container")
        returning = await self.bot.return_cursor_to_inventory(range(8, 9))
        self.assertEqual((returning.stop_reason, returning.confirmed_count), ("unobserved", 0))

        self.observe_block("minecraft:stone")
        self.observe_block("minecraft:brewing_stand")
        self.cursor()
        with self.assertRaises(RuntimeError):
            await click(1, area="container")
        self.assertEqual(self.outgoing(), [])

    async def test_brewing_click_requires_both_matching_endpoints_and_ignores_an_old_window_receipt(self):
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        bottle = self.stack(POTION, 1, 7)
        for corrections in (
            [(BREWING_RESULT, 1, 0, None)],
            [(ranges.CHEST, 1, 0, None), (CURSOR, 0, 1, 7)],
            [(BREWING_RESULT, 2, 0, None), (CURSOR, 0, 1, 7)],
            [(BREWING_RESULT, 1, 0, None), (CURSOR, 0, 1, 8)],
        ):
            with self.subTest(corrections=corrections):
                self.open_brewing_stand(self.stack(), bottle)
                self.cursor()
                taking = self.start(click(1, area="container"))
                request = await asyncio.wait_for(pending.get(), 1)
                self.reply(request, corrections)
                self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertEqual(self.bot.container_slots[1].net_id_variant, 7)
                self.assertIsNone(self.bot._inventory._cursor_item)
                self.cursor()
                with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                    await click(1, area="container")

        self.open_brewing_stand(self.stack(), bottle)
        self.cursor()
        taking = self.start(click(1, area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.emit(self.b.ContainerClosePacket(container_id=2, container_type=self.b.ContainerType.BREWING_STAND))
        self.open_brewing_stand(self.stack(), self.stack(SPLASH_POTION, 1, 9))
        self.cursor(ranges.PAPER, 1, 8)
        window = self.bot.open_window
        self.reply(request, [(BREWING_RESULT, 1, 0, None), (CURSOR, 0, 1, 7)])
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertIs(self.bot.open_window, window)
        self.assertEqual(self.bot.container_slots[1].net_id_variant, 9)
        self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 8)
        self.assertEqual(len(self.outgoing()), 5)

    async def test_brewing_material_click_respects_compatible_stacks_and_capacity(self):
        click = self.bot.click_window_slot
        place = self.bot.place_one_from_cursor
        pending = self.hold_requests()
        supplies = {NETHER_WART: "minecraft:nether_wart", BLAZE_POWDER: "minecraft:blaze_powder"}
        self.bot._session.item_registry = ItemRegistrySnapshot(supplies)
        for slot, domain, material in ((0, BREWING_INPUT, NETHER_WART), (4, BREWING_FUEL, BLAZE_POWDER)):
            with self.subTest(slot=slot):
                self.open_brewing_stand()
                self.cursor(material, 3, 7)
                with self.assertRaisesRegex(ValueError, "compatible destination stack"):
                    await click(slot, area="container")
                self.cursor(ranges.PAPER, 3, 7)
                with self.assertRaisesRegex(ValueError, "requires an observed stack"):
                    await click(slot, area="container", button="right")
                with self.assertRaisesRegex(ValueError, "requires an observed stack"):
                    await place(slot, destination_area="container")
                self.cursor(material, 65, 7)
                with self.assertRaisesRegex(ValueError, "requires an observed stack"):
                    await click(slot, area="container", button="right")
                self.cursor(material, 3, 7, user_data=named("Brew"))
                self.set_slot(2, slot, self.stack(material, 63, 8))
                with self.assertRaisesRegex(ValueError, "compatible stacks"):
                    await click(slot, area="container", button="right")
                report = await place(slot, destination_area="container")
                self.assertEqual((report.stop_reason, report.steps), ("destination_full", ()))

                self.cursor(material, 3, 7)
                before = len(self.outgoing())
                with self.assertRaisesRegex(ValueError, "room for the entire cursor stack"):
                    await click(slot, area="container")
                self.assertEqual(len(self.outgoing()), before)
                placing = self.start(place(slot, destination_area="container"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertIsInstance(action, self.b.ItemStackRequestCereal.PlaceActionData)
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (1, (CURSOR, 0, 7), (domain, slot, 8)))
                self.reply(request, [(CURSOR, 0, 2, 7), (domain, slot, 64, 8)])
                result = await placing
                self.assertEqual((result.confirmed_count, result.stop_reason), (1, "complete"))
                self.assertEqual(self.bot.container_slots[slot].stack_size, 64)
                self.assertEqual(self.bot.last_cursor_observation.count, 2)
                self.assertIsNone(await click(slot, area="container"))
                report = await place(slot, destination_area="container")
                self.assertEqual((report.stop_reason, report.steps), ("destination_full", ()))
                self.assertEqual(len(self.outgoing()), before + 1)

    async def test_place_brewing_material_requires_a_confirmed_cursor_and_matching_receipt(self):
        self.open_brewing_stand()
        self.bot._session.item_registry = ItemRegistrySnapshot({NETHER_WART: "minecraft:nether_wart"})
        place = self.bot.place_one_from_cursor
        report = await place(0, destination_area="container")
        self.assertEqual((report.stop_reason, report.steps), ("unobserved", ()))
        self.cursor(NETHER_WART, 3, 7)
        pending = self.hold_requests()
        placing = self.start(place(0, destination_area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(CURSOR, 0, 2, 7), (BREWING_RESULT, 0, 1, 8)])
        result = await placing
        self.assertEqual((result.stop_reason, result.confirmed_count), ("unconfirmed", 0))
        self.assertEqual((result.steps[0].request_id, result.steps[0].verdict), (request.client_request_id.raw_id, "SUCCESS"))
        self.assertEqual(self.bot.container_slots[0].id, 0)
        self.assertIsNone(self.bot._inventory._cursor_item)
        self.cursor(NETHER_WART, 2, 7)
        report = await place(0, destination_area="container")
        self.assertEqual((report.stop_reason, report.steps), ("unobserved", ()))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_brewing_material_rechecks_state_before_sending(self):
        send = self.stream.send
        for method in ("click", "place"):
            for change in ("registry", "mode", "window"):
                with self.subTest(method=method, change=change):
                    self.open_brewing_stand()
                    self.bot._session.item_registry = ItemRegistrySnapshot({NETHER_WART: "minecraft:nether_wart"})
                    self.cursor(NETHER_WART, 3, 7)

                    async def replace_state(packet, **kwargs):
                        if isinstance(packet, self.b.ItemStackRequestPacket):
                            if change == "registry":
                                self.bot._session.item_registry = ItemRegistrySnapshot({NETHER_WART: "minecraft:paper"})
                            elif change == "mode":
                                self.game_mode("CREATIVE")
                            else:
                                self.open_brewing_stand()
                        await send(packet, **kwargs)

                    with patch.object(self.stream, "send", replace_state):
                        if method == "click":
                            with self.assertRaises(RuntimeError):
                                await self.bot.click_window_slot(0, area="container", button="right", timeout=1)
                        else:
                            result = await self.bot.place_one_from_cursor(0, destination_area="container", timeout=1)
                            self.assertEqual(result.stop_reason, "unconfirmed" if change == "registry" else "window_changed")
                            self.assertEqual(result.steps, ())
        self.assertEqual(self.outgoing(), [])

    async def test_furnace_result_receipt_retires_stale_empty_cursor_when_smelting_adds_output(self):
        click = self.bot.click_window_slot
        pending = self.hold_requests()
        for timing in ("complete", "late", "partial"):
            with self.subTest(timing=timing):
                self.open_furnace(self.stack(), self.stack(COAL, 5, 4), self.stack(307, 2, 5),
                                  block="minecraft:lit_furnace")
                self.cursor()
                taking = self.start(click(2, area="container"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (2, (FURNACE_RESULT, 2, 5), (CURSOR, 0, 0)))
                if timing == "late":
                    taking.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await taking

                self.cursor()
                self.set_slot(2, 2, self.stack(307, 1, 6))
                produced = self.bot.container_slots[2]
                rows = [(CURSOR, 0, 2, 5)]
                if timing != "partial":
                    rows.insert(0, (FURNACE_RESULT, 2, 1, 6))
                self.reply(request, rows)
                if timing != "late":
                    self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertEqual((self.bot.last_cursor_observation.count, self.bot.last_cursor_observation.stack_net_id),
                                 (2, 5))
                self.assertIs(self.bot._containers._known_container_cursor_slot(2), produced)
                sent = len(self.outgoing())
                with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                    await click(2, area="container", timeout=.04)
                self.assertEqual(len(self.outgoing()), sent)

                self.cursor()
                retry = self.start(click(2, area="container"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (1, (FURNACE_RESULT, 2, 6), (CURSOR, 0, 0)))
                self.reply(request, [(FURNACE_RESULT, 2, 0, None), (CURSOR, 0, 1, 6)])
                self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_furnace_input_needs_a_matching_receipt_and_preserves_a_fresh_net_id(self):
        click = self.bot.click_window_slot
        pending = self.hold_requests()
        self.content(self.stack(), self.stack(ranges.PAPER, 2, 3), width=36, inventory_id=self.b.ContainerID.INVENTORY)
        main = self.bot.inventory_slots
        for scenario in ("complete", "late", "cursor_only", "input_only"):
            with self.subTest(scenario=scenario):
                self.open_furnace(self.stack(516, 5, 4), block="minecraft:lit_furnace")
                self.cursor()
                taking = self.start(click(0, area="container", button="right"))
                first = await asyncio.wait_for(pending.get(), 1)
                action, = first.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (3, (FURNACE_INPUT, 0, 4), (CURSOR, 0, 0)))
                # Smelting reports its input and output before the click verdict.
                self.set_slot(2, 2, self.stack(307, 1, 9))
                self.set_slot(2, 0, self.stack(516, 4, 4))
                self.assertFalse(taking.done())
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await click(0, area="container")
                if scenario == "late":
                    taking.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await taking

                # The count repeats on a different stack. The empty cursor report
                # is still the pre-click description and the verdict will disprove it.
                self.set_slot(2, 0, self.stack(516, 5, 8))
                fresh = self.bot.container_slots[0]
                self.cursor()
                rows = [] if scenario == "input_only" else [(CURSOR, 0, 3, 6)]
                if scenario != "cursor_only":
                    rows.insert(0, (FURNACE_INPUT, 0, 2, 4))
                self.reply(first, rows)
                if scenario != "late":
                    self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertIs(self.bot._containers._known_container_cursor_slot(0), fresh)
                self.assertEqual(self.bot.last_cursor_observation.count, 0 if scenario == "input_only" else 3)
                sent = len(self.outgoing())
                with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                    await click(0, area="container", timeout=.04)
                self.assertEqual(len(self.outgoing()), sent)

                self.cursor()
                retry = self.start(click(0, area="container"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (5, (FURNACE_INPUT, 0, 8), (CURSOR, 0, 0)))
                self.reply(request, [(FURNACE_INPUT, 0, 0, None), (CURSOR, 0, 5, 8)])
                self.assertEqual((await retry).result.name, "SUCCESS")
                self.assertEqual(self.bot.inventory_slots, main)

    async def test_furnace_input_rechecks_stack_identity_at_write(self):
        self.open_furnace(self.stack(516, 5, 4))
        self.cursor()
        started, release = asyncio.Event(), asyncio.Event()
        send = self.stream.send

        async def defer(packet, **kwargs):
            started.set()
            await release.wait()
            await send(packet, **kwargs)

        with patch.object(self.stream, "send", defer):
            clicking = self.start(self.bot.click_window_slot(0, area="container"))
            await asyncio.wait_for(started.wait(), 1)
            self.set_slot(2, 0, self.stack(516, 4, 4))
            self.set_slot(2, 0, self.stack(516, 5, 8))
            release.set()
            with self.assertRaises(RuntimeError):
                await clicking
        self.assertEqual(self.outgoing(), [])
        self.assertEqual(self.bot._containers._known_container_cursor_slot(0).net_id_variant, 8)

    async def test_specialized_furnace_input_click_and_return_use_the_native_domains(self):
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        for kind, block, domain, item_id, name, _ in SPECIALIZED_INPUTS:
            with self.subTest(kind=kind):
                self.open_furnace(self.stack(item_id, 5, 4), self.stack(), self.stack(COAL, 2, 8),
                                  window_type=kind, block=block)
                self.cursor()
                self.player_slot(12, self.stack())
                self.bot._session.item_registry = ItemRegistrySnapshot({item_id: name})
                output = self.bot.container_slots[2]

                taking = self.start(click(0, area="container", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (3, (domain, 0, 4), (CURSOR, 0, 0)))
                self.reply(request, [(domain, 0, 2, 4), (CURSOR, 0, 3, 5)])
                self.assertEqual((await taking).result.name, "SUCCESS")

                placing = self.start(click(0, area="container", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (1, (CURSOR, 0, 5), (domain, 0, 4)))
                self.reply(request, [(domain, 0, 3, 4), (CURSOR, 0, 2, 5)])
                self.assertEqual((await placing).result.name, "SUCCESS")

                returning = self.start(self.bot.return_cursor_to_inventory(range(12, 13)))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (2, (CURSOR, 0, 5), (ranges.PLAYER, 12, 0)))
                self.reply(request, [(CURSOR, 0, 0, None), (ranges.PLAYER, 12, 2, 5)])
                result = await returning
                self.assertEqual((result.confirmed_count, result.stop_reason), (2, "complete"))
                self.assertEqual((self.bot.container_slots[0].stack_size, self.bot.inventory_slots[12].id), (3, item_id))
                self.assertIs(self.bot.container_slots[2], output)

    async def test_specialized_furnace_checks_ingredient_registry_at_the_transport_write(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        click = self.bot.click_window_slot
        for kind, block, _, item_id, name, wrong_station in SPECIALIZED_INPUTS:
            for occupied in (False, True):
                with self.subTest(kind=kind, occupied=occupied):
                    item = self.stack(item_id, 2, 4) if occupied else self.stack()
                    self.open_furnace(item, window_type=kind, block=block)
                    self.cursor(item_id, 3, 5)
                    for excluded in (wrong_station, "minecraft:paper", "custom:" + name.split(":")[1]):
                        self.bot._session.item_registry = ItemRegistrySnapshot({item_id: excluded})
                        with self.assertRaisesRegex(ValueError, "no known recipe"):
                            await click(0, area="container", button="right")
                    self.bot._session.item_registry = ItemRegistrySnapshot({item_id: name})
                    started, release = asyncio.Event(), asyncio.Event()
                    send = self.stream.send

                    async def defer(packet, **kwargs):
                        started.set()
                        await release.wait()
                        await send(packet, **kwargs)

                    with patch.object(self.stream, "send", defer):
                        placing = self.start(click(0, area="container", button="right"))
                        await asyncio.wait_for(started.wait(), 1)
                        self.emit(self.b.ItemRegistryPacket(items=[self.b.ItemData(id=item_id, name=wrong_station)]))
                        release.set()
                        with self.assertRaisesRegex(RuntimeError, "ingredient registry changed"):
                            await placing
                    self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 5)
                    self.assertIsNotNone(self.bot._containers._known_container_cursor_slot(0))
        self.assertEqual(self.outgoing(), [])

    async def test_specialized_furnace_wrong_domain_and_replaced_window_do_not_confirm_a_move(self):
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        for kind, block, domain, item_id, _, _ in SPECIALIZED_INPUTS:
            with self.subTest(kind=kind):
                self.open_furnace(self.stack(item_id, 5, 4), window_type=kind, block=block)
                self.cursor()
                taking = self.start(click(0, area="container", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                self.reply(request, [(FURNACE_INPUT, 0, 2, 4), (CURSOR, 0, 3, 5)])
                self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertIsNone(self.bot._containers._known_container_cursor_slot(0))
                self.cursor()
                with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                    await click(0, area="container")

                self.set_slot(2, 0, self.stack(item_id, 5, 6))
                taking = self.start(click(0, area="container"))
                request = await asyncio.wait_for(pending.get(), 1)
                self.observe_block("minecraft:stone")
                self.observe_block(block)
                self.cursor()
                with self.assertRaises(RuntimeError):
                    await click(0, area="container")
                self.open_furnace(self.stack(item_id, 7, 8), window_type=kind, block=block)
                self.cursor()
                self.reply(request, [(domain, 0, 0, None), (CURSOR, 0, 5, 6)])
                self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertEqual(self.bot._inventory._cursor_item.id, 0)
                self.assertEqual(self.bot._containers._known_container_cursor_slot(0).net_id_variant, 8)
        self.assertEqual(len(self.outgoing()), 4)

    async def test_furnace_input_can_reuse_the_report_after_a_confirmed_intermediate_stack(self):
        self.bot._session.item_registry = ItemRegistrySnapshot({516: "minecraft:raw_iron"})
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        for order in ("before_reply", "after_reply", "only_old", "wrong_intermediate_id", "input_only"):
            with self.subTest(order=order):
                self.open_furnace(self.stack(516, 4, 10), block="minecraft:lit_furnace")
                self.cursor(516, 5, 11)
                placing = self.start(click(0, area="container", button="right"))
                first = await asyncio.wait_for(pending.get(), 1)
                action, = first.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (1, (CURSOR, 0, 11), (FURNACE_INPUT, 0, 10)))

                if order != "only_old":
                    self.set_slot(2, 0, self.stack(516, 5, 12 if order == "wrong_intermediate_id" else 10))
                self.cursor(516, 4, 11)
                if order != "after_reply":
                    self.content(self.stack(516, 4, 10), self.stack(), self.stack(307, 1, 13), width=3)
                before_reply = self.bot.container_slots[0]
                self.assertFalse(placing.done())
                rows = [(FURNACE_INPUT, 0, 5, 10)]
                if order != "input_only":
                    rows.append((CURSOR, 0, 4, 11))
                self.reply(first, rows)
                self.assertEqual((await placing).result.name, "SUCCESS")
                self.assertIs(self.bot.container_slots[0], before_reply)
                if order == "after_reply":
                    self.assertEqual(self.bot._containers._known_container_cursor_slot(0).stack_size, 5)
                    self.set_slot(2, 2, self.stack(307, 1, 13))
                    self.set_slot(2, 0, self.stack(516, 4, 10))

                self.assertEqual(self.bot.container_slots[0].stack_size, 4)
                self.assertEqual(self.bot.container_slots[2].stack_size, 1)
                if order in ("only_old", "wrong_intermediate_id", "input_only"):
                    sent = len(self.outgoing())
                    with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                        await click(0, area="container", button="right", timeout=.04)
                    self.assertEqual(len(self.outgoing()), sent)
                    continue

                second = self.start(click(0, area="container", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (1, (CURSOR, 0, 11), (FURNACE_INPUT, 0, 10)))
                self.reply(request, [(FURNACE_INPUT, 0, 5, 10), (CURSOR, 0, 3, 11)])
                self.assertEqual((await second).result.name, "SUCCESS")

    async def test_furnace_input_does_not_reuse_a_repeated_stack_after_a_cursor_only_receipt(self):
        self.open_furnace(self.stack(516, 5, 4), block="minecraft:lit_furnace")
        self.cursor()
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        taking = self.start(click(0, area="container", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)

        self.set_slot(2, 0, self.stack(516, 5, 4))
        self.cursor(516, 3, 6)
        held = self.bot._inventory._cursor_item
        self.reply(request, [(CURSOR, 0, 3, 6)])
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertIs(self.bot._inventory._cursor_item, held)
        self.assertEqual(self.bot.container_slots[0].stack_size, 5)
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await click(0, area="container", timeout=.04)
        self.assertEqual(len(self.outgoing()), 1)

    async def test_furnace_input_does_not_clip_left_merges_or_swap(self):
        self.open_furnace(self.stack(ranges.PAPER, 63, 6))
        click = self.bot.click_window_slot
        self.cursor(ranges.PAPER, 5, 7)
        with self.assertRaisesRegex(ValueError, "room for the entire stack"):
            await click(0, area="container")
        for different in (self.stack(COAL, 5, 7), self.stack(ranges.PAPER, 5, 7, user_data=named("other"))):
            self.set_slot(self.b.ContainerID.PLAYER_ONLY_UI, 0, different)
            with self.assertRaisesRegex(ValueError, "incompatible stacks"):
                await click(0, area="container")
        self.assertEqual(self.outgoing(), [])

        self.cursor(ranges.PAPER, 5, 7)
        pending = self.hold_requests()
        placing = self.start(click(0, area="container", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (1, (CURSOR, 0, 7), (FURNACE_INPUT, 0, 6)))
        self.reply(request, [(FURNACE_INPUT, 0, 64, 6), (CURSOR, 0, 4, 7)])
        self.assertEqual((await placing).result.name, "SUCCESS")
        self.assertIsNone(await click(0, area="container"))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_click_furnace_requires_complete_current_binding_and_cursor(self):
        click = self.bot.click_window_slot
        self.open_furnace(self.stack(), self.stack(COAL, 5, 3), width=2)
        self.cursor()
        with self.assertRaisesRegex(RuntimeError, "current ordinary furnace"):
            await click(1, area="container")
        self.open_furnace(self.stack(), self.stack(COAL, 5, 3))
        with self.assertRaisesRegex(RuntimeError, "observed cursor"):
            await click(1, area="container")
        self.cursor()
        for slot, area in ((3, "container"), (1, "inventory")):
            with self.subTest(slot=slot, area=area), self.assertRaises(RuntimeError):
                await click(slot, area=area)
        with self.assertRaises(ValueError):
            await click(range(1, 2), area="container")
        self.game_mode("CREATIVE")
        with self.assertRaisesRegex(RuntimeError, "survival"):
            await click(1, area="container")
        self.game_mode("SURVIVAL")
        self.observe_block("minecraft:stone")
        self.observe_block("minecraft:furnace")
        self.cursor()
        with self.assertRaises(RuntimeError):
            await click(1, area="container")
        for window_type in ("SMOKER", "BLAST_FURNACE"):
            self.open_furnace(self.stack(), self.stack(COAL, 5, 3), window_type=window_type)
            self.cursor()
            with self.assertRaises(RuntimeError):
                await click(1, area="container")
        self.open_furnace(self.stack(), self.stack(COAL, 5, 3), self.stack(307, 2, 5), block="minecraft:lit_smoker")
        self.cursor()
        for slot in (0, 1, 2):
            with self.assertRaises(RuntimeError):
                await click(slot, area="container")
        self.open_furnace()
        self.cursor()
        self.assertIsNone(await click(1, area="container"))
        self.assertEqual(self.outgoing(), [])

    async def test_click_furnace_preserves_a_conflicting_report_and_ignores_a_receipt_after_reopen(self):
        self.open_furnace(self.stack(), self.stack(COAL, 5, 3))
        self.cursor()
        pending = self.hold_requests()
        click = self.start(self.bot.click_window_slot(1, area="container", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.set_slot(2, 1, self.stack(COAL, 7, 3))
        reported = self.bot.container_slots[1]
        self.reply(request, [(FUEL, 1, 2, 3), (CURSOR, 0, 3, 4)])
        self.assertEqual((await click).result.name, "SUCCESS")
        self.assertIs(self.bot.container_slots[1], reported)
        self.assertIsNone(self.bot._inventory._cursor_item)

        self.cursor()
        click = self.start(self.bot.click_window_slot(1, area="container", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.emit(self.b.ContainerClosePacket(container_id=2, container_type=self.b.ContainerType.FURNACE))
        self.open_furnace(self.stack(), self.stack(COAL, 8, 9))
        self.cursor(ranges.PAPER, 3, 7)
        current = self.bot.open_window
        self.reply(request, [(FUEL, 1, 3, 3), (CURSOR, 0, 4, 4)])
        self.assertEqual((await click).result.name, "SUCCESS")
        self.assertIs(self.bot.open_window, current)
        self.assertEqual(self.bot.container_slots[1].stack_size, 8)
        self.assertEqual(self.bot._inventory._cursor_item.id, ranges.PAPER)

    async def test_click_furnace_places_only_into_empty_or_compatible_fuel_slot(self):
        self.bot._session.item_registry = ItemRegistrySnapshot({COAL: "minecraft:coal"})
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        for button, fuel, held, amount, new_id in (
            ("right", 0, 5, 1, 4), ("left", 0, 5, 5, 3),
            ("right", 2, 3, 1, 4), ("left", 2, 3, 3, 4), ("left", 63, 5, 1, 4),
        ):
            with self.subTest(button=button, fuel=fuel, held=held):
                self.open_furnace(self.stack(), self.stack(COAL, fuel, 4) if fuel else self.stack())
                self.cursor(COAL, held, 3)
                placing = self.start(click(1, area="container", button=button))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertIsInstance(action, self.b.ItemStackRequestCereal.PlaceActionData)
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (amount, (CURSOR, 0, 3), (FUEL, 1, 4 if fuel else 0)))
                self.set_slot(2, 1, self.stack(COAL, fuel + amount, new_id))
                reported = self.bot.container_slots[1]
                self.reply(request, [(FUEL, 1, fuel + amount, new_id),
                                     (CURSOR, 0, held - amount, 3 if held > amount else None)])
                self.assertEqual((await placing).result.name, "SUCCESS")
                self.assertIs(self.bot.container_slots[1], reported)
                self.assertEqual(self.bot._inventory._cursor_item.stack_size, held - amount)

        self.open_furnace(self.stack(), self.stack(COAL, 64, 4))
        self.cursor(COAL, 4, 3)
        for button in ("left", "right"):
            self.assertIsNone(await click(1, area="container", button=button))
        for variant in (self.stack(ranges.PAPER, 1, 3), self.stack(COAL, 1, 3, user_data=named("Coal"))):
            self.set_slot(self.b.ContainerID.PLAYER_ONLY_UI, 0, variant)
            with self.assertRaisesRegex(ValueError, "incompatible stacks"):
                await click(1, area="container")
        self.assertEqual(len(self.outgoing()), 5)

    async def test_click_furnace_returns_the_server_nonfuel_rejection(self):
        self.open_furnace()
        stone = 1
        self.cursor(stone, 1, 12)
        last_cursor = self.bot.last_cursor_observation
        pending = self.hold_requests()
        placing = self.start(self.bot.click_window_slot(1, area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (1, (CURSOR, 0, 12), (FUEL, 1, 0)))
        self.reply(request, verdict="CANNOT_PLACE_ITEM")
        verdict = await placing
        self.assertEqual(verdict.client_request_id, request.client_request_id)
        self.assertEqual(verdict.result.name, "CANNOT_PLACE_ITEM")
        self.assertEqual(self.bot.container_slots[1].stack_size, 0)
        self.assertIs(self.bot.last_cursor_observation, last_cursor)
        self.assertIsNone(self.bot._inventory._cursor_item)
        self.assertEqual(len(self.outgoing()), 1)

    async def test_click_furnace_needs_both_matching_corrections_and_exact_stack_ids(self):
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        for corrections in (
            [(FUEL, 1, 2, 3)],
            [(ranges.CHEST, 1, 2, 3), (CURSOR, 0, 3, 4)],
            [(FUEL, 2, 2, 3), (CURSOR, 0, 3, 4)],
            [(FUEL, 1, 2, 3), (CURSOR, 0, 3, 3)],
            [(FUEL, 1, 2, 4), (CURSOR, 0, 3, 5)],
            [(FUEL, 1, 3, 3), (CURSOR, 0, 2, 4)],
        ):
            with self.subTest(corrections=corrections):
                self.open_furnace(self.stack(), self.stack(COAL, 5, 3))
                self.cursor()
                take = self.start(click(1, area="container", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                self.reply(request, corrections)
                self.assertEqual((await take).result.name, "SUCCESS")
                self.assertEqual(self.bot.container_slots[1].stack_size, 5)
                self.assertIsNone(self.bot._inventory._cursor_item)
                self.cursor()
                with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                    await click(1, area="container", button="right")
        self.assertEqual(len(self.outgoing()), 6)

    async def test_furnace_partial_cursor_receipt_disproves_a_repeated_empty_cursor(self):
        self.open_furnace(self.stack(), self.stack(COAL, 5, 3))
        self.cursor()
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        taking = self.start(click(1, area="container", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.set_slot(2, 1, self.stack(COAL, 2, 3))
        fuel = self.bot.container_slots[1]
        self.cursor()
        self.reply(request, [(CURSOR, 0, 3, 4)])
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertEqual((self.bot.last_cursor_observation.count, self.bot.last_cursor_observation.stack_net_id), (3, 4))
        self.assertIs(self.bot._containers._known_container_cursor_slot(1), fuel)
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await click(1, area="container", button="right", timeout=.04)
        self.assertEqual(len(self.outgoing()), 1)

        self.cursor(COAL, 3, 4)
        self.bot._session.item_registry = ItemRegistrySnapshot({COAL: "minecraft:coal"})
        placing = self.start(click(1, area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.PlaceActionData)
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (3, (CURSOR, 0, 4), (FUEL, 1, 3)))
        self.reply(request, [(CURSOR, 0, 0, None), (FUEL, 1, 5, 3)])
        self.assertEqual((await placing).result.name, "SUCCESS")

    async def test_furnace_late_partial_fuel_receipt_disproves_a_repeated_old_fuel_stack(self):
        self.open_furnace(self.stack(), self.stack(COAL, 5, 3))
        self.cursor()
        self.bot._session.item_registry = ItemRegistrySnapshot({COAL: "minecraft:coal"})
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        taking = self.start(click(1, area="container", button="right"))
        first = await asyncio.wait_for(pending.get(), 1)
        taking.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await taking
        self.set_slot(2, 1, self.stack(COAL, 5, 3))
        self.cursor(COAL, 3, 4)
        observed_cursor = self.bot._inventory._cursor_item
        self.reply(first, [(FUEL, 1, 2, 3)])
        self.assertIs(self.bot._inventory._cursor_item, observed_cursor)
        self.assertEqual(self.bot.container_slots[1].stack_size, 5)
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await click(1, area="container", timeout=.04)
        self.assertEqual(len(self.outgoing()), 1)

        self.set_slot(2, 1, self.stack(COAL, 2, 3))
        placing = self.start(click(1, area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                         (3, (CURSOR, 0, 4), (FUEL, 1, 3)))
        self.reply(request, [(CURSOR, 0, 0, None), (FUEL, 1, 5, 3)])
        self.assertEqual((await placing).result.name, "SUCCESS")

    async def test_furnace_partial_receipt_preserves_newer_observations_and_a_reopened_window(self):
        pending = self.hold_requests()
        click = self.bot.click_window_slot
        for after in ("new cursor", "new fuel", "new fuel metadata", "reopened", "same count and stack ID"):
            with self.subTest(after=after):
                self.open_furnace(self.stack(), self.stack(COAL, 5, 3))
                self.cursor()
                taking = self.start(click(1, area="container", button="right"))
                first = await asyncio.wait_for(pending.get(), 1)

                if after == "reopened":
                    self.emit(self.b.ContainerClosePacket(container_id=2, container_type=self.b.ContainerType.FURNACE))
                    self.open_furnace(self.stack(), self.stack(COAL, 5, 3))
                count, net_id = (7, 8) if after == "new fuel" else (5, 3)
                user_data = named("new fuel") if after == "new fuel metadata" else b""
                self.set_slot(2, 1, self.stack(COAL, count, net_id, user_data=user_data))
                self.cursor(*((COAL, 6, 7) if after == "new cursor" else ()))
                known_fuel = self.bot._containers._known_container_cursor_slot(1)
                known_cursor = self.bot._inventory._cursor_item
                correction = (FUEL, 1, 2, 3) if after in ("new fuel", "new fuel metadata") else (CURSOR, 0, 3, 4)
                if after == "same count and stack ID":
                    correction = (FUEL, 1, 5, 3)
                self.reply(first, [correction])
                self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertIs(self.bot._containers._known_container_cursor_slot(1), known_fuel)
                self.assertIs(self.bot._inventory._cursor_item, known_cursor)

    async def test_click_take_place_and_merge_use_one_request_across_windows(self):
        pending = self.hold_requests()
        for window, area, slot in (
            ("WORKBENCH", "inventory", 12), ("WORKBENCH", "crafting", 40),
            ("INVENTORY", "inventory", 12), ("INVENTORY", "crafting", 31),
            ("single", "inventory", 12), ("single", "container", 12), ("double", "container", 40),
        ):
            with self.subTest(window=window, area=area):
                if window in ("WORKBENCH", "INVENTORY"):
                    self.open_window(window, width=None)
                    if area == "crafting":
                        self.game_mode("SURVIVAL")
                else:
                    if window == "double":
                        self.observe_chest_pair()
                    self.open_chest(width=54 if window == "double" else 27)
                domain = {"inventory": ranges.PLAYER, "container": ranges.CHEST, "crafting": GRID}[area]

                def peer(count):
                    item = self.stack(ranges.PAPER, count, 32) if count else self.stack()
                    if area == "inventory":
                        self.player_slot(slot, item)
                    elif area == "crafting":
                        self.set_slot(self.b.ContainerID.PLAYER_ONLY_UI, slot, item)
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
                        peer_id = (31 if not cursor_after else 34) if not peer_count else 32
                        cursor_id = (32 if not peer_after else 33) if not cursor_count else 31
                        self.reply(request, [(domain, slot, peer_after, peer_id if peer_after else None),
                                             (CURSOR, 0, cursor_after, cursor_id if cursor_after else None)])
                        result = await click
                        self.assertIsInstance(result, self.b.ItemStackResponseInfo)
                        self.assertEqual((result.result.name, len(self.outgoing())), ("SUCCESS", sent + 1))
                        observed_peer = (self.grid_item(slot) if area == "crafting" else
                                         (self.bot.inventory_slots if area == "inventory" else self.bot.container_slots)[slot])
                        self.assertEqual((observed_peer.stack_size, self.bot.last_cursor_observation.count),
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
        for slot, options in ((True, {}), (-1, {}), (36, {}), (54, {"area": "container"}), (0, {"area": "unknown"}),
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

    async def test_crafting_click_requires_a_survival_crafting_window_and_a_known_cell(self):
        click = self.bot.click_window_slot
        for slot in (True, 0, 27, 32, 50):
            with self.assertRaisesRegex(ValueError, "28..31"):
                await click(slot, area="crafting")
        self.game_mode("SURVIVAL")
        self.open_window("WORKBENCH", width=None)
        self.cursor()
        self.grid(28)
        for slot in (28, 31, 41, 50):
            with self.assertRaisesRegex(ValueError, "32..40"):
                await click(slot, area="crafting")
        with self.assertRaisesRegex(RuntimeError, "observed"):
            await click(40, area="crafting")
        self.grid(40)
        self.game_mode("CREATIVE")
        with self.assertRaisesRegex(RuntimeError, "survival"):
            await click(40, area="crafting")
        self.game_mode("SURVIVAL")
        self.assertIsNone(await click(40, area="crafting"))
        self.open_window("WORKBENCH", width=None, entity_unique_id=52)
        self.cursor()
        self.grid(40)
        with self.assertRaises(RuntimeError):
            await click(40, area="crafting")
        self.open_chest()
        self.cursor()
        self.grid(28)
        with self.assertRaises(RuntimeError):
            await click(28, area="crafting")
        self.open_window("INVENTORY", width=None, entity_unique_id=52)
        self.cursor()
        self.grid(28)
        with self.assertRaises(RuntimeError):
            await click(28, area="crafting")
        self.open_window("INVENTORY", width=None)
        self.cursor()
        self.player_slot(28, self.stack())
        with self.assertRaisesRegex(RuntimeError, "observed"):
            await click(28, area="crafting")
        self.grid(28)
        for mode in ("CREATIVE", "ADVENTURE", "SPECTATOR"):
            self.game_mode(mode)
            with self.assertRaisesRegex(RuntimeError, "survival"):
                await click(28, area="crafting")
        self.game_mode("SURVIVAL")
        for button in ("left", "right"):
            self.assertIsNone(await click(28, area="crafting", button=button))
        self.cursor(ranges.PAPER, 2, 31)
        self.grid(28, ranges.PAPER, 64, 42)
        for button in ("left", "right"):
            self.assertIsNone(await click(28, area="crafting", button=button))
        self.grid(28, ranges.PAPER, 64, 42, user_data=named("Market"))
        with self.assertRaisesRegex(RuntimeError, "compatibility"):
            await click(28, area="crafting")
        self.assertEqual(self.outgoing(), [])

    async def test_workbench_click_and_staging_conflict_on_the_same_observed_grid_slot(self):
        self.open_window("WORKBENCH", width=None)
        self.game_mode("SURVIVAL")
        self.cursor()
        self.grid(32)
        self.grid(40)
        self.player_slot(0, self.stack(ranges.PAPER, 5, 31))
        pending = self.hold_requests()
        staging = self.start(self.bot.stage_crafting_ingredient(0, 32, 5))
        request = await asyncio.wait_for(pending.get(), 1)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.click_window_slot(32, area="crafting")
        self.assertIsNone(await self.bot.click_window_slot(40, area="crafting"))
        self.reply(request, [(ranges.PLAYER, 0, 0, None), (GRID, 32, 5, 31)])
        self.assertEqual((await staging).result.name, "SUCCESS")

        taking = self.start(self.bot.click_window_slot(32, area="crafting", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((type(action).__name__, action.amount, self.address(action.source), self.address(action.destination)),
                         ("TakeActionData", 3, (GRID, 32, 31), (CURSOR, 0, 0)))
        self.player_slot(0, self.stack(ranges.PAPER, 3, 41))
        self.grid(32, ranges.PAPER, 5, 31)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.stage_crafting_ingredient(0, 32)
        self.reply(request, [(GRID, 32, 2, 31), (CURSOR, 0, 3, 42)])
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertIsNone(self.grid_item(32))
        with self.assertRaisesRegex(RuntimeError, "unconfirmed crafting inputs"):
            await self.bot.stage_crafting_ingredient(0, 32)
        self.assertEqual(len(self.outgoing()), 2)

    async def test_workbench_late_grid_verdict_cannot_repair_or_modify_a_reopened_window(self):
        self.open_window("WORKBENCH", width=None)
        self.game_mode("SURVIVAL")
        self.cursor(ranges.PAPER, 3, 31)
        self.grid(40)
        pending = self.hold_requests()
        placing = self.start(self.bot.click_window_slot(40, area="crafting", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        placing.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await placing
        old = self.bot.open_window
        self.open_window("WORKBENCH", width=None)
        self.assertEqual(self.bot.open_window, old)
        self.assertIsNot(self.bot.open_window, old)
        self.cursor()
        self.reply(request, [(CURSOR, 0, 2, 31), (GRID, 40, 1, 42)])
        with self.assertRaisesRegex(RuntimeError, "observed"):
            await self.bot.click_window_slot(40, area="crafting")
        self.grid(40)
        self.assertIsNone(await self.bot.click_window_slot(40, area="crafting"))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_failed_grid_transfers_cannot_authorize_writes_with_reannounced_old_stacks(self):
        self.game_mode("SURVIVAL")
        b = self.b
        self.emit(b.CraftingDataPacket(shapeless_recipes=[b.ShapelessRecipePayload(
            recipe_id="test:paper", net_id=17, tag="crafting_table",
            ingredients=[b.SerializedRecipeIngredient(descriptor={"name": "minecraft:paper"}, stack_size=1)],
            results=[b.SerializedNetworkItemInstanceDescriptor(id=ranges.STICK, stack_size=1)],
        )]))
        pending = self.hold_requests()
        for window, cell in (("WORKBENCH", 32), ("INVENTORY", 28)):
            for into_grid in (True, False):
                for failure in ("send", "decode"):
                    with self.subTest(window=window, into_grid=into_grid, failure=failure):
                        self.open_window(window, width=None)
                        main = (ranges.PAPER, 4, 61) if into_grid else ()
                        grid = () if into_grid else (ranges.PAPER, 2, 63)
                        self.player_slot(0, self.stack(*main))
                        self.grid(cell, *grid)
                        self.cursor(ranges.PAPER, 2, 51)
                        call = (self.bot.stage_crafting_ingredient(0, cell) if into_grid
                                else self.bot.return_crafting_ingredient(cell, 0))
                        if failure == "send":
                            request = await self.fail_submitted_cursor_call(call, pending, failure)
                        else:
                            transferring = self.start(call)
                            request = await asyncio.wait_for(pending.get(), 1)
                            self.stream.emit(RawPacket(self.b.ItemStackResponsePacket.ID, b"\x01"))
                            with self.assertRaisesRegex(ValueError, "could not decode"):
                                await transferring
                        self.player_slot(0, self.stack(*main))
                        self.grid(cell, *grid)
                        rows = [(ranges.PLAYER, 0, 3, 61), (GRID, cell, 1, 63)] if into_grid else (
                            [(ranges.PLAYER, 0, 1, 64), (GRID, cell, 1, 63)]
                        )
                        self.reply(request, rows)
                        before = len(self.outgoing())
                        try:
                            with self.assertRaisesRegex(RuntimeError, "observed"):
                                await self.bot.click_window_slot(cell, area="crafting", button="right", timeout=.05)
                        finally:
                            if len(self.outgoing()) > before:
                                wrong = await asyncio.wait_for(pending.get(), 1)
                                action, = wrong.actions
                                self.reply(wrong, verdict="FAILED_TO_VALIDATE_DST_SLOT")
                                self.fail(f"click submitted {self.address(action.destination)} after an ambiguous transfer")
                        self.assertIsNone(self.bot._inventory._known_main_transfer_slot(0))
                        if into_grid:
                            with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                                await self.bot.stage_crafting_ingredient(0, cell)
                        else:
                            with self.assertRaisesRegex(ValueError, "no observed item"):
                                await self.bot.return_crafting_ingredient(cell, 0)
                        with self.assertRaisesRegex(RuntimeError, "unconfirmed crafting inputs"):
                            await self.bot.craft_recipe_grid(17, 2)
                        self.assertEqual(len(self.outgoing()), before)
                        self.player_slot(0, self.stack(ranges.PAPER, rows[0][2], rows[0][3]))
                        self.grid(cell, ranges.PAPER, 64, rows[1][3])
                        self.assertIsNone(await self.bot.click_window_slot(cell, area="crafting"))

    async def test_late_grid_transfer_preserves_independently_observed_slots_in_their_context(self):
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        scenarios = ("new main", "new grid", "reopened", "mode changed", "unseen destination")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                self.open_window("WORKBENCH", width=None)
                before = (ranges.PAPER, 4, 61)
                self.player_slot(0, self.stack(*before))
                if scenario != "unseen destination":
                    self.grid(32)
                request = await self.fail_submitted_cursor_call(self.bot.stage_crafting_ingredient(0, 32),
                                                                pending, "send")
                if scenario == "reopened":
                    self.open_window("WORKBENCH", width=None)
                elif scenario == "mode changed":
                    self.game_mode("CREATIVE")
                    self.game_mode("SURVIVAL")
                self.player_slot(0, self.stack(*before, user_data=named("fresh paper") if scenario == "new main" else b""))
                if scenario == "new grid":
                    self.grid(32, ranges.STICK, 2, 71)
                else:
                    self.grid(32)
                player = self.bot.inventory_slots[0]
                grid = self.grid_item(32)
                self.reply(request, [(ranges.PLAYER, 0, 3, 61), (GRID, 32, 1, 63)])
                kept_player = scenario in ("new main", "reopened", "mode changed")
                kept_grid = scenario in ("new grid", "reopened", "mode changed")
                self.assertIs(self.bot._inventory._known_main_transfer_slot(0), player if kept_player else None)
                self.assertIs(self.grid_item(32), grid if kept_grid else None)


    async def test_crafting_click_swaps_both_complete_descriptions_and_keeps_main_slot_independent(self):
        self.open_window("INVENTORY", width=None)
        self.game_mode("SURVIVAL")
        self.cursor(ranges.PAPER, 3, 31, user_data=named("Paper"))
        self.grid(28, ranges.STICK, 2, 42, user_data=named("Sticks"))
        self.player_slot(28, self.stack(ranges.IRON_PICKAXE, 1, 51))
        self.player_slot(29, self.stack())
        queue = self.hold_requests()
        clicking = self.start(self.bot.click_window_slot(28, area="crafting", button="right"))
        request = await asyncio.wait_for(queue.get(), 1)
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.SwapActionData)
        self.assertEqual((self.address(action.source), self.address(action.destination)),
                         ((CURSOR, 0, 31), (GRID, 28, 42)))

        moving = self.start(self.bot.move_inventory_item(28, 29))
        main_request = await asyncio.wait_for(queue.get(), 1)
        action, = main_request.actions
        self.assertEqual(self.address(action.source), (ranges.PLAYER, 28, 51))
        self.reply(main_request, [(ranges.PLAYER, 28, 0, None), (ranges.PLAYER, 29, 1, 51)])
        self.assertEqual((await moving).result.name, "SUCCESS")
        self.reply(request, [(GRID, 28, 3, 31), (CURSOR, 0, 2, 42)])
        self.assertEqual((await clicking).result.name, "SUCCESS")
        self.assertEqual(self.grid_item(28).user_data_buffer, named("Paper"))
        self.assertEqual(self.bot._inventory._cursor_item.user_data_buffer, named("Sticks"))
        self.assertEqual(self.bot.inventory_slots[28].id, 0)
        self.assertEqual(self.bot.inventory_slots[29].id, ranges.IRON_PICKAXE)

    async def test_crafting_click_requires_complete_unique_consistent_corrections(self):
        self.game_mode("SURVIVAL")
        queue = self.hold_requests()

        def wrong_requested_slot(groups):
            row, = groups[-1].slots
            row.requested_slot = 29
            groups[-1].slots = [row]

        for rows, adjust in (
            ([(CURSOR, 0, 2, 31)], None),
            ([(CURSOR, 0, 2, 31), (ranges.PLAYER, 28, 1, 42)], None),
            ([(CURSOR, 0, 2, 31), (GRID, 28, 1, 42)], wrong_requested_slot),
            ([(CURSOR, 0, 2, 31), (GRID, 28, 1, 42), (GRID, 28, 1, 42)], None),
            ([(CURSOR, 0, 2, 31), (GRID, 28, 1, 31)], None),
            ([(CURSOR, 0, 2, 77), (GRID, 28, 1, 42)], None),
            ([(CURSOR, 0, 1, 31), (GRID, 28, 2, 42)], None),
        ):
            with self.subTest(rows=rows, adjust=adjust):
                self.open_window("INVENTORY", width=None)
                self.cursor(ranges.PAPER, 3, 31)
                self.grid(28)
                self.player_slot(0, self.stack(ranges.PAPER, 9, 51))
                clicking = self.start(self.bot.click_window_slot(28, area="crafting", button="right"))
                request = await asyncio.wait_for(queue.get(), 1)
                self.reply(request, rows, adjust=adjust)
                self.assertEqual((await clicking).result.name, "SUCCESS")
                self.assertIsNone(self.grid_item(28))
                self.assertIsNone(self.bot._inventory._cursor_item)
                self.assertIsNone(self.bot.last_cursor_observation.observed_item)
                self.cursor(ranges.PAPER, 2, 31)
                self.grid(28, ranges.PAPER, 1)
                before = len(self.outgoing())
                with self.assertRaisesRegex(RuntimeError, "observed"):
                    await self.bot.click_window_slot(28, area="crafting")
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    await self.bot.stage_crafting_ingredient(0, 28)
                self.assertEqual(len(self.outgoing()), before)
                self.grid(28)
                self.cursor()
                self.assertIsNone(await self.bot.click_window_slot(28, area="crafting"))

    async def test_crafting_click_preserves_new_complete_observations(self):
        self.open_window("INVENTORY", width=None)
        self.game_mode("SURVIVAL")
        queue = self.hold_requests()
        for item_id in (ranges.PAPER, ranges.STICK):
            with self.subTest(item_id=item_id):
                self.cursor(ranges.PAPER, 3, 31)
                self.grid(28)
                clicking = self.start(self.bot.click_window_slot(28, area="crafting", button="right"))
                request = await asyncio.wait_for(queue.get(), 1)
                self.grid(28, item_id, 1, 42)
                observed = self.grid_item(28)
                self.reply(request, [(CURSOR, 0, 2, 31), (GRID, 28, 1, 42)])
                self.assertEqual((await clicking).result.name, "SUCCESS")
                self.assertIs(self.grid_item(28), observed)
                cursor = self.bot._inventory._cursor_item
                if item_id == ranges.PAPER:
                    self.assertEqual(cursor.stack_size, 2)
                else:
                    self.assertIsNone(cursor)

    async def test_crafting_click_cannot_reconstruct_a_cell_omitted_by_a_new_ui_snapshot(self):
        self.open_window("INVENTORY", width=None)
        self.game_mode("SURVIVAL")
        self.cursor(ranges.PAPER, 3, 31)
        self.grid(28)
        queue = self.hold_requests()
        clicking = self.start(self.bot.click_window_slot(28, area="crafting", button="right"))
        request = await asyncio.wait_for(queue.get(), 1)
        self.content(self.stack(ranges.PAPER, 2, 31), width=1, inventory_id=self.b.ContainerID.PLAYER_ONLY_UI)
        self.reply(request, [(CURSOR, 0, 2, 31), (GRID, 28, 1, 42)])
        self.assertEqual((await clicking).result.name, "SUCCESS")
        self.assertIsNone(self.grid_item(28))
        self.assertEqual(self.bot._inventory._cursor_item.stack_size, 2)
        with self.assertRaisesRegex(RuntimeError, "observed"):
            await self.bot.click_window_slot(28, area="crafting")
        self.assertEqual(len(self.outgoing()), 1)

    async def test_crafting_click_keeps_grid_and_cursor_owned_after_an_undecodable_verdict(self):
        self.open_window("INVENTORY", width=None)
        self.game_mode("SURVIVAL")
        self.cursor(ranges.PAPER, 3, 31)
        self.grid(28)
        queue = self.hold_requests()
        clicking = self.start(self.bot.click_window_slot(28, area="crafting", button="right"))
        request = await asyncio.wait_for(queue.get(), 1)
        self.stream.emit(RawPacket(self.b.ItemStackResponsePacket.ID, b"\x01"))
        with self.assertRaisesRegex(ValueError, "decode"):
            await clicking
        self.cursor()
        self.grid(29)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.click_window_slot(29, area="crafting")
        self.reply(request, [(CURSOR, 0, 2, 31), (GRID, 28, 1, 42)])
        self.assertIsNone(self.grid_item(28))
        self.assertIsNone(await self.bot.click_window_slot(29, area="crafting"))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_crafting_click_and_staging_share_only_the_actual_grid_slot(self):
        self.open_window("INVENTORY", width=None)
        self.game_mode("SURVIVAL")
        self.cursor()
        self.grid(28)
        self.grid(29)
        self.player_slot(0, self.stack(ranges.PAPER, 4, 51))
        queue = self.hold_requests()
        staging = self.start(self.bot.stage_crafting_ingredient(0, 28))
        staged = await asyncio.wait_for(queue.get(), 1)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.click_window_slot(28, area="crafting")
        self.assertIsNone(await self.bot.click_window_slot(29, area="crafting"))
        self.reply(staged, [(ranges.PLAYER, 0, 3, 51), (GRID, 28, 1, 42)])
        self.assertEqual((await staging).result.name, "SUCCESS")

        clicking = self.start(self.bot.click_window_slot(28, area="crafting"))
        request = await asyncio.wait_for(queue.get(), 1)
        self.grid(28, ranges.PAPER, 1, 42)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.stage_crafting_ingredient(0, 28)
        self.game_mode("CREATIVE")
        result = await self.bot.clear_creative_inventory([], include_crafting_grid=True)
        self.assertEqual(result.crafting_grid[0].status, "unconfirmed")
        self.assertEqual(len(self.outgoing()), 2)
        self.game_mode("SURVIVAL")
        self.grid(28, ranges.STICK, 9, 61)
        self.cursor(ranges.STICK, 4, 62)
        self.reply(request, [(GRID, 28, 0, None), (CURSOR, 0, 1, 42)])
        self.assertEqual((await clicking).result.name, "SUCCESS")
        self.assertEqual((self.grid_item(28).net_id_variant, self.bot._inventory._cursor_item.net_id_variant), (61, 62))

    async def test_crafting_click_cancelled_write_can_settle_once_and_reopened_window_is_independent(self):
        self.open_window("INVENTORY", width=None)
        self.game_mode("SURVIVAL")
        queue = self.hold_requests()
        for reopen in (False, True):
            with self.subTest(reopen=reopen):
                self.cursor(ranges.PAPER, 3, 31)
                self.grid(28)
                clicking = self.start(self.bot.click_window_slot(28, area="crafting", button="right"))
                request = await asyncio.wait_for(queue.get(), 1)
                clicking.cancel()
                with self.assertRaises(asyncio.CancelledError) as cancelled:
                    await clicking
                self.assertEqual(cancelled.exception._item_stack_request_id, request.client_request_id.raw_id)
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await self.bot.click_window_slot(28, area="crafting")
                if reopen:
                    self.open_window("INVENTORY", width=None)
                    self.cursor()
                    self.grid(28)
                    self.assertIsNone(await self.bot.click_window_slot(28, area="crafting"))
                self.reply(request, [(CURSOR, 0, 2, 31), (GRID, 28, 1, 42)])
                self.assertEqual(self.grid_item(28).stack_size, 0 if reopen else 1)
                self.assertEqual(self.bot._inventory._cursor_item.stack_size, 0 if reopen else 2)
                self.cursor()
                self.grid(28)
                self.reply(request, [(CURSOR, 0, 2, 31), (GRID, 28, 1, 42)])
                self.assertIsNone(await self.bot.click_window_slot(28, area="crafting"))
        self.assertEqual(len(self.outgoing()), 2)

    async def test_crafting_click_rechecks_capacity_window_and_survival_at_actual_write(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        for change in ("capacity", "window changed", "mode changed", "cancel"):
            with self.subTest(change=change):
                self.open_window("INVENTORY", width=None)
                self.game_mode("SURVIVAL")
                self.emit(self.b.ItemRegistryPacket(items=[self.b.ItemData(id=ranges.PAPER, name="minecraft:paper")]))
                self.cursor(ranges.PAPER, 5, 31)
                self.grid(28, ranges.PAPER, 15, 42)
                send = self.stream.send
                entered, release = asyncio.Event(), asyncio.Event()

                async def defer(packet, **kwargs):
                    if isinstance(packet, self.b.ItemStackRequestPacket):
                        entered.set()
                        await release.wait()
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", defer):
                    click = self.start(self.bot.click_window_slot(28, area="crafting", timeout=2))
                    await asyncio.wait_for(entered.wait(), 1)
                    if change == "capacity":
                        self.emit(self.b.ItemRegistryPacket(items=[self.b.ItemData(id=ranges.PAPER,
                                                                                   name="minecraft:snowball")]))
                    elif change == "window changed":
                        self.open_window("INVENTORY", width=None)
                        self.cursor(ranges.PAPER, 5, 31)
                        self.grid(28, ranges.PAPER, 15, 42)
                    elif change == "mode changed":
                        self.game_mode("CREATIVE")
                        self.game_mode("SURVIVAL")
                    else:
                        click.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await click
                    if change != "cancel":
                        release.set()
                        with self.assertRaisesRegex(RuntimeError, "capacity" if change == "capacity" else "window_changed"):
                            await click
                self.assertEqual(self.outgoing(), [])
                self.assertEqual((self.grid_item(28).stack_size, self.bot._inventory._cursor_item.stack_size), (15, 5))

    async def test_late_cursor_click_success_revokes_reobserved_prewrite_stacks(self):
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        for area, domain, slot in (("crafting", GRID, 28), ("inventory", ranges.PLAYER, 28),
                                   ("container", ranges.CHEST, 0)):
            for operation in ("place", "take", "swap"):
                for abandon in ("cancel", "timeout"):
                    with self.subTest(area=area, operation=operation, abandon=abandon):
                        if area == "container":
                            self.open_chest()
                        else:
                            self.open_window("INVENTORY", width=None)

                        def observe_peer(*values):
                            if area == "crafting":
                                self.grid(slot, *values)
                            elif area == "inventory":
                                self.player_slot(slot, self.stack(*values))
                            else:
                                self.set_slot(2, slot, self.stack(*values))

                        original_peer = {"place": (), "take": (ranges.PAPER, 5, 42), "swap": (ranges.STICK, 2, 42)}[operation]
                        original_cursor = () if operation == "take" else (ranges.PAPER, 3, 31)
                        self.cursor(*original_cursor)
                        observe_peer(*original_peer)
                        clicking = self.start(self.bot.click_window_slot(
                            slot, area=area, button="right", timeout=0.04 if abandon == "timeout" else 4,
                        ))
                        request = await asyncio.wait_for(pending.get(), 1)
                        if abandon == "cancel":
                            clicking.cancel()
                        error_type = asyncio.CancelledError if abandon == "cancel" else TimeoutError
                        with self.assertRaises(error_type) as stopped:
                            await clicking
                        self.assertEqual(stopped.exception._item_stack_request_id, request.client_request_id.raw_id)
                        self.cursor(*original_cursor)
                        observe_peer(*original_peer)
                        before = len(self.outgoing())
                        with self.assertRaisesRegex(RuntimeError, "unsettled"):
                            await self.bot.click_window_slot(slot, area=area)
                        rows = {
                            "place": [(CURSOR, 0, 2, 31), (domain, slot, 1, 43)],
                            "take": [(CURSOR, 0, 3, 43), (domain, slot, 2, 42)],
                            "swap": [(CURSOR, 0, 2, 42), (domain, slot, 3, 31)],
                        }[operation]
                        self.reply(request, rows)
                        self.assertEqual(self.bot.last_cursor_observation.stack_net_id, rows[0][3])
                        cursor_after = self.bot._inventory._cursor_item
                        self.cursor(ranges.PAPER, 2, 51)
                        try:
                            with self.assertRaisesRegex(RuntimeError, "observed"):
                                await self.bot.click_window_slot(slot, area=area, timeout=0.04)
                        finally:
                            if len(self.outgoing()) > before:
                                stale = await asyncio.wait_for(pending.get(), 1)
                                action, = stale.actions
                                self.reply(stale, verdict="FAILED_TO_VALIDATE_DST_SLOT")
                                self.fail(f"second {type(action).__name__} used stale peer {self.address(action.destination)}")
                        self.assertIsNone(cursor_after)
                        if area == "crafting":
                            self.assertIsNone(self.grid_item(slot))
                            self.player_slot(28, self.stack(ranges.PAPER, 4, 51))
                            with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                                await self.bot.stage_crafting_ingredient(28, slot)
                            with self.assertRaisesRegex(ValueError, "no observed item"):
                                await self.bot.return_crafting_ingredient(slot, 29)
                            self.game_mode("CREATIVE")
                            cleared = await self.bot.clear_creative_inventory([], include_crafting_grid=True)
                            self.assertEqual(cleared.crafting_grid[0].status, "unknown")
                            self.game_mode("SURVIVAL")
                        elif area == "inventory":
                            self.assertIsNone(self.bot._inventory._known_main_transfer_slot(slot))
                            self.player_slot(29, self.stack(ranges.PAPER, 4, 71))
                            with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                                await self.bot.move_inventory_item(29, slot)
                        else:
                            self.assertIsNone(self.bot._containers._known_container_cursor_slot(slot))
                            self.player_slot(29, self.stack(ranges.PAPER, 4, 71))
                            with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                                await self.bot.put_into_container(29, slot)
                        self.assertEqual(len(self.outgoing()), before)

                        observe_peer(ranges.PAPER, 64, 61)
                        self.assertIsNone(await self.bot.click_window_slot(slot, area=area))
                        self.assertEqual(len(self.outgoing()), before)

    async def test_late_crafting_click_revokes_only_the_disproved_current_observation(self):
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        scenarios = ("new cursor", "new grid", "rejected", "incomplete", "peer only", "reopened", "mode changed")
        for swap in (False, True):
            for scenario in scenarios:
                with self.subTest(swap=swap, scenario=scenario):
                    self.open_window("INVENTORY", width=None)
                    cursor = (ranges.PAPER, 3, 31)
                    peer = (ranges.STICK, 2, 42) if swap else ()
                    self.cursor(*cursor)
                    self.grid(28, *peer)
                    clicking = self.start(self.bot.click_window_slot(28, area="crafting", button="right"))
                    request = await asyncio.wait_for(pending.get(), 1)
                    clicking.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await clicking
                    if scenario == "reopened":
                        self.open_window("INVENTORY", width=None)
                    elif scenario == "mode changed":
                        self.game_mode("CREATIVE")
                        self.game_mode("SURVIVAL")
                    if scenario == "new cursor":
                        self.cursor(*cursor, user_data=named("new paper"))
                    else:
                        self.cursor(*cursor)
                    if scenario == "new grid":
                        self.grid(28, ranges.STICK, 2, 42, user_data=named("new sticks"))
                    else:
                        self.grid(28, *peer)
                    before_cursor = self.bot._inventory._cursor_item
                    before_peer = self.grid_item(28)
                    rows = [(CURSOR, 0, 2, 42), (GRID, 28, 3, 31)] if swap else (
                        [(CURSOR, 0, 2, 31), (GRID, 28, 1, 43)]
                    )
                    if scenario == "rejected":
                        self.reply(request, verdict="FAILED_TO_VALIDATE_DST_SLOT")
                    else:
                        self.reply(request, rows[:1] if scenario == "incomplete" else
                                   rows[1:] if scenario == "peer only" else rows)
                    cursor_disproved = scenario in ("new grid", "incomplete", "mode changed")
                    self.assertIs(self.bot._inventory._cursor_item, None if cursor_disproved else before_cursor)
                    self.assertIs(self.grid_item(28), None if scenario == "new cursor" else before_peer)

    async def test_late_exact_place_protects_new_cursor_but_revokes_old_workbench_and_chest_peer(self):
        pending = self.hold_requests()
        for area, domain, slot in (("inventory", ranges.PLAYER, 28), ("container", ranges.CHEST, 0)):
            with self.subTest(area=area):
                if area == "inventory":
                    self.open_window("WORKBENCH", width=None)
                else:
                    self.open_chest()

                def observe_peer(*values):
                    if area == "inventory":
                        self.player_slot(slot, self.stack(*values))
                    else:
                        self.set_slot(2, slot, self.stack(*values))

                self.cursor(ranges.PAPER, 3, 31)
                observe_peer()
                placing = self.start(self.bot.place_one_from_cursor(slot, destination_area=area))
                request = await asyncio.wait_for(pending.get(), 1)
                placing.cancel()
                with self.assertRaises(asyncio.CancelledError) as error:
                    await placing
                progress = error.exception.transfer_progress
                self.cursor(ranges.PAPER, 4, 51)
                current = self.bot._inventory._cursor_item
                observe_peer()
                self.reply(request, [(CURSOR, 0, 2, 31), (domain, slot, 1, 43)])
                self.assertIs(self.bot._inventory._cursor_item, current)
                before = len(self.outgoing())
                blocked = await self.bot.place_one_from_cursor(slot, destination_area=area)
                self.assertEqual((blocked.stop_reason, blocked.steps, len(self.outgoing())), ("unobserved", (), before))
                self.assertEqual((progress.confirmed_count, progress.steps[0].request_id),
                                 (0, request.client_request_id.raw_id))
                observe_peer(ranges.PAPER, 1, 43)
                retry = self.start(self.bot.place_one_from_cursor(slot, destination_area=area))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertEqual((self.address(action.source), self.address(action.destination)),
                                 ((CURSOR, 0, 51), (domain, slot, 43)))
                self.reply(request, [(CURSOR, 0, 3, 51), (domain, slot, 2, 43)])
                self.assertEqual((await retry).confirmed_count, 1)

    async def fail_submitted_cursor_call(self, operation, pending, failure, *, observe_at_failure=None):
        if failure == "send":
            send = self.stream.send

            async def fail_after_write(packet, **kwargs):
                await send(packet, **kwargs)
                if isinstance(packet, self.b.ItemStackRequestPacket):
                    if observe_at_failure is not None:
                        observe_at_failure()
                    raise OSError("controlled transport failure after the write")

            with patch.object(self.stream, "send", fail_after_write):
                call = self.start(operation)
                request = await asyncio.wait_for(pending.get(), 1)
                with self.assertRaisesRegex(OSError, "transport failure after the write"):
                    await call
        else:
            call = self.start(operation)
            request = await asyncio.wait_for(pending.get(), 1)
            call.cancel()
            with self.assertRaises(asyncio.CancelledError) as stopped:
                await call
            self.assertEqual(stopped.exception._item_stack_request_id, request.client_request_id.raw_id)
            if observe_at_failure is not None:
                observe_at_failure()
            self.stream.emit(RawPacket(self.b.ItemStackResponsePacket.ID, b"\x01"))
        return request

    async def test_retained_cursor_verdict_revokes_old_reports_for_both_actions_and_all_areas(self):
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        areas = (("crafting", GRID, 28, "INVENTORY"), ("inventory", ranges.PLAYER, 28, "INVENTORY"),
                 ("container", ranges.CHEST, 0, "CONTAINER"), ("inventory", ranges.PLAYER, 28, "WORKBENCH"),
                 ("offhand", OFFHAND, 0, "INVENTORY"))
        for area, domain, slot, window in areas:
            for swap in (False, True):
                for failure in ("send", "decode"):
                    with self.subTest(window=window, area=area, swap=swap, failure=failure):
                        if area == "offhand":
                            self.open_offhand_click()
                        elif window == "CONTAINER":
                            self.open_chest()
                        else:
                            self.open_window(window, width=None)

                        def observe_peer(*values):
                            if area == "crafting":
                                self.grid(slot, *values)
                            elif area == "container":
                                self.set_slot(2, slot, self.stack(*values))
                            elif area == "offhand":
                                self.offhand(*values)
                            else:
                                self.player_slot(slot, self.stack(*values))

                        item = ARROW if area == "offhand" else ranges.PAPER
                        peer = (SHIELD, 1, 42) if area == "offhand" else (ranges.STICK, 2, 42)
                        wire_slot = 1 if area == "offhand" else slot
                        original = peer if swap else ()
                        self.cursor(item, 3, 31)
                        observe_peer(*original)
                        if window == "WORKBENCH":
                            call = (self.bot.swap_cursor_with_inventory(slot) if swap
                                    else self.bot.place_one_from_cursor(slot))
                        else:
                            call = self.bot.click_window_slot(slot, area=area, button="right")
                        request = await self.fail_submitted_cursor_call(call, pending, failure)
                        self.cursor(item, 3, 31)
                        observe_peer(*original)
                        cursor_count = peer[1] if swap else 2
                        rows = [(CURSOR, 0, cursor_count, 42), (domain, wire_slot, 3, 31)] if swap else (
                            [(CURSOR, 0, cursor_count, 31), (domain, wire_slot, 1, 43)]
                        )
                        before = len(self.outgoing())
                        self.reply(request, rows)
                        self.assertEqual(self.bot.last_cursor_observation.count, cursor_count)
                        cursor = self.bot._inventory._cursor_item
                        self.cursor(item, 2, 51)
                        try:
                            with self.assertRaisesRegex(RuntimeError, "observed"):
                                await self.bot.click_window_slot(slot, area=area, timeout=0.04)
                        finally:
                            if len(self.outgoing()) > before:
                                stale = await asyncio.wait_for(pending.get(), 1)
                                action, = stale.actions
                                self.reply(stale, verdict="FAILED_TO_VALIDATE_DST_SLOT")
                                self.fail(f"second {type(action).__name__} used stale peer {self.address(action.destination)}")
                        self.assertIsNone(cursor)
                        observe_peer(item, 64, 61)
                        self.assertIsNone(await self.bot.click_window_slot(slot, area=area))
                        self.assertEqual(len(self.outgoing()), before)

    async def test_retained_cursor_reservation_and_later_reports_respect_verdict_and_window(self):
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        for failure in ("send", "decode"):
            for scenario in ("new cursor", "new grid", "rejected", "incomplete", "peer only", "reopened", "mode changed"):
                with self.subTest(failure=failure, scenario=scenario):
                    self.open_window("INVENTORY", width=None)
                    self.cursor(ranges.PAPER, 3, 31)
                    self.grid(28)
                    call = self.bot.click_window_slot(28, area="crafting", button="right")
                    request = await self.fail_submitted_cursor_call(call, pending, failure)
                    if scenario == "reopened":
                        self.open_window("INVENTORY", width=None)
                    elif scenario == "mode changed":
                        self.game_mode("CREATIVE")
                        self.game_mode("SURVIVAL")
                    self.cursor(ranges.PAPER, 3, 31, user_data=named("new paper") if scenario == "new cursor" else b"")
                    if scenario == "new grid":
                        self.grid(28, ranges.STICK, 4, 51)
                    else:
                        self.grid(28)
                    cursor = self.bot._inventory._cursor_item
                    peer = self.grid_item(28)
                    if scenario != "reopened":
                        with self.assertRaisesRegex(RuntimeError, "unsettled"):
                            await self.bot.click_window_slot(28, area="crafting")
                    rows = [(CURSOR, 0, 2, 31), (GRID, 28, 1, 42)]
                    if scenario == "rejected":
                        self.reply(request, verdict="FAILED_TO_VALIDATE_DST_SLOT")
                    else:
                        self.reply(request, rows[:1] if scenario == "incomplete" else
                                   rows[1:] if scenario == "peer only" else rows)
                    cursor_disproved = scenario in ("new grid", "incomplete", "mode changed")
                    self.assertIs(self.bot._inventory._cursor_item, None if cursor_disproved else cursor)
                    self.assertIs(self.grid_item(28), None if scenario == "new cursor" else peer)

    async def test_retained_legacy_place_preserves_the_new_cursor_even_before_the_fault(self):
        pending = self.hold_requests()
        for area, domain, slot in (("inventory", ranges.PLAYER, 28), ("container", ranges.CHEST, 0)):
            for failure in ("send", "decode"):
                with self.subTest(area=area, failure=failure):
                    if area == "inventory":
                        self.open_window("WORKBENCH", width=None)
                        self.player_slot(slot, self.stack())
                    else:
                        self.open_chest()
                        self.set_slot(2, slot, self.stack())
                    self.cursor(ranges.PAPER, 3, 31)

                    def observe():
                        self.cursor(ranges.PAPER, 5, 51)
                        if area == "inventory":
                            self.player_slot(slot, self.stack())
                        else:
                            self.set_slot(2, slot, self.stack())

                    call = self.bot.place_one_from_cursor(slot, destination_area=area)
                    request = await self.fail_submitted_cursor_call(call, pending, failure, observe_at_failure=observe)
                    current = self.bot._inventory._cursor_item
                    self.assertEqual((current.stack_size, current.net_id_variant), (5, 51))
                    before = len(self.outgoing())
                    self.reply(request, [(CURSOR, 0, 2, 31), (domain, slot, 1, 43)])
                    self.assertIs(self.bot._inventory._cursor_item, current)
                    blocked = await self.bot.place_one_from_cursor(slot, destination_area=area)
                    self.assertEqual((blocked.stop_reason, len(self.outgoing())), ("unobserved", before))

    async def test_offhand_click_requires_a_current_survival_slot_and_distinct_stacks(self):
        self.open_offhand_click()
        self.player_slot(0, self.stack(ARROW, 5, 39))
        self.armor(0, IRON_HELMET, 1, 41)
        click = self.bot.click_window_slot
        for slot in (-1, 1, True):
            with self.subTest(slot=slot), self.assertRaisesRegex(ValueError, "0..0"):
                await click(slot, area="offhand")
        # An offhand update uses inventory index 0, even though requests use slot 1.
        self.set_slot(self.b.ContainerID.OFFHAND, 1, self.stack(ARROW, 5, 55))
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await click(0, area="offhand")
        self.offhand()
        self.assertIsNone(await click(0, area="offhand"))
        self.offhand(ARROW, 64, 40)
        self.cursor(ARROW, 3, 40)
        with self.assertRaisesRegex(RuntimeError, "distinct stack network IDs"):
            await click(0, area="offhand")
        self.cursor(ARROW, 3, 42)
        self.assertIsNone(await click(0, area="offhand", button="right"))
        self.open_window("INVENTORY", width=None, entity_unique_id=9999)
        self.cursor()
        with self.assertRaisesRegex(RuntimeError, "open a supported"):
            await click(0, area="offhand")
        self.open_window("WORKBENCH", width=None)
        self.cursor()
        with self.assertRaisesRegex(RuntimeError, "personal inventory"):
            await click(0, area="offhand")
        self.open_window("INVENTORY", width=None)
        self.cursor()
        self.game_mode("CREATIVE")
        with self.assertRaisesRegex(RuntimeError, "survival mode"):
            await click(0, area="offhand")
        self.assertEqual(self.outgoing(), [])

    async def test_offhand_click_uses_wire_slot_one_and_preserves_reports_and_other_domains(self):
        self.open_offhand_click()
        self.offhand(ARROW, 5, 39)
        self.player_slot(0, self.stack(ARROW, 7, 29))
        self.armor(0, IRON_HELMET, 1, 41)
        changes = []
        self.addCleanup(self.bot.subscribe_equipment_slot_changes(changes.append, slot="offhand"))
        pending = self.hold_requests()
        clicking = self.start(self.bot.click_window_slot(0, area="offhand", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((type(action).__name__, action.amount), ("TakeActionData", 3))
        self.assertEqual((self.address(action.source), self.address(action.destination)), ((OFFHAND, 1, 39), (CURSOR, 0, 0)))
        self.offhand(ARROW, 2, 39)
        observed = self.bot.offhand_item
        self.reply(request, [(OFFHAND, 1, 2, 39), (CURSOR, 0, 3, 40)])
        self.assertEqual((await clicking).result.name, "SUCCESS")
        self.assertIs(self.bot.offhand_item, observed)
        self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 40)
        self.assertEqual(self.bot.inventory_slots[0].net_id_variant, 29)
        self.assertEqual(self.bot.armor_slots[0].net_id_variant, 41)
        self.assertEqual(len(changes), 1)
        self.assertEqual((changes[0].before.count, changes[0].after.count), (5, 2))

    async def test_offhand_click_rechecks_window_mode_and_merge_capacity_at_write(self):
        for change in ("window", "mode", "capacity", "stack"):
            with self.subTest(change=change):
                self.open_offhand_click()
                self.cursor(ARROW, 5, 39)
                self.offhand(SHIELD if change == "stack" else ARROW, 1, 41)
                send = self.stream.send
                entered, release = asyncio.Event(), asyncio.Event()

                async def defer(packet, **kwargs):
                    entered.set()
                    await release.wait()
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", defer):
                    clicking = self.start(self.bot.click_window_slot(0, area="offhand"))
                    await asyncio.wait_for(entered.wait(), 1)
                    if change == "window":
                        self.open_window("INVENTORY", width=None)
                        self.cursor(ARROW, 5, 39)
                    elif change == "mode":
                        self.game_mode("CREATIVE")
                        self.game_mode("SURVIVAL")
                    elif change == "capacity":
                        self.bot._session.item_registry = ItemRegistrySnapshot({ARROW: "fixture:unknown"})
                    else:
                        self.offhand(SHIELD, 1, 42)
                    release.set()
                    with self.assertRaisesRegex(RuntimeError, "window|capacity|slots changed"):
                        await clicking
                self.assertEqual(self.outgoing(), [])
                self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 39)

    async def test_offhand_click_rejection_requires_authoritative_refresh(self):
        self.open_offhand_click()
        self.offhand()
        self.cursor(DIRT, 1, 42)
        pending = self.hold_requests()
        clicking = self.start(self.bot.click_window_slot(0, area="offhand"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual(self.address(action.destination), (OFFHAND, 1, 0))
        self.reply(request, verdict="CANNOT_PLACE_ITEM")
        self.assertEqual((await clicking).result.name, "CANNOT_PLACE_ITEM")
        self.assertEqual(self.bot.offhand_item.id, 0)
        self.cursor(DIRT, 1, 42)
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await self.bot.click_window_slot(0, area="offhand")
        self.offhand()
        self.cursor(SHIELD, 1, 43)
        placing = self.start(self.bot.click_window_slot(0, area="offhand"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(OFFHAND, 1, 1, 43), (CURSOR, 0, 0, None)])
        self.assertEqual((await placing).result.name, "SUCCESS")
        self.assertEqual(self.bot.offhand_item.net_id_variant, 43)
        self.assertEqual(self.bot._inventory._cursor_item.id, 0)
        self.assertEqual(len(self.outgoing()), 2)

    async def test_offhand_click_does_not_settle_from_partial_or_wrong_domain_receipts(self):
        self.open_offhand_click()
        pending = self.hold_requests()
        for mode, peer_row in (("move", None), ("move", (OFFHAND, 0, 1, 42)), ("swap", (ARMOR, 1, 1, 42))):
            with self.subTest(mode=mode, peer_row=peer_row):
                initial_offhand = (SHIELD, 1, 41) if mode == "swap" else ()
                self.cursor(TOTEM, 1, 42)
                self.offhand(*initial_offhand)
                clicking = self.start(self.bot.click_window_slot(0, area="offhand"))
                request = await asyncio.wait_for(pending.get(), 1)
                self.cursor(TOTEM, 1, 42)
                self.offhand(*initial_offhand)
                rows = [(CURSOR, 0, 1, 41)] if mode == "swap" else [(CURSOR, 0, 0, None)]
                if peer_row is not None:
                    rows.append(peer_row)
                self.reply(request, rows)
                self.assertEqual((await clicking).result.name, "SUCCESS")
                self.assertIsNone(self.bot._inventory._cursor_item)
                self.cursor()
                with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                    await self.bot.click_window_slot(0, area="offhand")
        self.assertEqual(len(self.outgoing()), 3)

    async def test_abandoned_offhand_click_settles_the_persistent_slot_without_touching_reopened_cursor(self):
        pending = self.hold_requests()
        for report in ("absent", "old", "new"):
            with self.subTest(report=report):
                self.open_offhand_click()
                self.cursor(TOTEM, 1, 42)
                self.offhand(SHIELD, 1, 41)
                clicking = self.start(self.bot.click_window_slot(0, area="offhand"))
                request = await asyncio.wait_for(pending.get(), 1)
                clicking.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await clicking
                self.open_window("INVENTORY", width=None)
                self.cursor(DIRT, 1, 57)
                if report == "old":
                    self.offhand(SHIELD, 1, 41)
                elif report == "new":
                    self.offhand(ARROW, 5, 55)
                new_cursor = self.bot._inventory._cursor_item
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await self.bot.click_window_slot(0, area="offhand")
                self.reply(request, [(CURSOR, 0, 1, 41), (OFFHAND, 1, 1, 42)])
                self.assertIs(self.bot._inventory._cursor_item, new_cursor)
                if report == "old":
                    with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                        await self.bot.click_window_slot(0, area="offhand")
                    self.offhand(TOTEM, 1, 42)
                self.assertEqual(self.bot.offhand_item.net_id_variant, 55 if report == "new" else 42)
        self.assertEqual(len(self.outgoing()), 3)

    async def test_offhand_click_shares_the_pending_slot_with_both_equipment_directions(self):
        self.open_offhand_click()
        self.offhand(ARROW, 5, 39)
        self.player_slot(0, self.stack(SHIELD, 1, 41))
        self.player_slot(1, self.stack())
        pending = self.hold_requests()
        equip = self.start(self.bot.equip_offhand(0))
        request = await asyncio.wait_for(pending.get(), 1)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.click_window_slot(0, area="offhand")
        self.reply(request, [(OFFHAND, 1, 1, 41), (ranges.PLAYER, 0, 5, 39)])
        self.assertEqual((await equip).result.name, "SUCCESS")

        self.cursor(TOTEM, 1, 42)
        swapping = self.start(self.bot.click_window_slot(0, area="offhand"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.offhand(TOTEM, 1, 42)  # An authoritative report does not finish the pending request.
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.equip_offhand(0, timeout=1)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.unequip_offhand(1, timeout=1)
        self.reply(request, [(OFFHAND, 1, 1, 42), (CURSOR, 0, 1, 41)])
        self.assertEqual((await swapping).result.name, "SUCCESS")
        self.assertEqual(self.bot.inventory_slots[0].net_id_variant, 39)
        self.assertEqual(len(self.outgoing()), 2)

    async def expect_click_to_require_observation(self, pending, slot, area):
        before = len(self.outgoing())
        try:
            with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                await self.bot.click_window_slot(slot, area=area, timeout=0.2)
        finally:
            if len(self.outgoing()) > before:
                leaked = await asyncio.wait_for(pending.get(), 1)
                action, = leaked.actions
                self.reply(leaked, verdict="CANNOT_PLACE_ITEM")
                self.fail(f"stale stack sent: {self.address(action.source)} -> {self.address(action.destination)}")

    async def test_equipment_verdict_revokes_a_repeated_offhand_when_either_end_confirms(self):
        pending = self.hold_requests()
        for equip, evidence, cancelled, freshness in (
            (False, "both", False, "repeated"),
            (True, "both", False, "repeated"),
            (False, "main", True, "repeated"),
            (True, "main", True, "repeated"),
            (False, "offhand", False, "repeated"),
            (False, "both", True, "changed"),
            (True, "main", True, "changed"),
            (False, "both", False, "restored"),
            (False, "unrelated", False, "repeated"),
            (True, "unrelated", False, "repeated"),
        ):
            with self.subTest(equip=equip, evidence=evidence, cancelled=cancelled, freshness=freshness):
                self.open_offhand_click()
                old = () if equip else (SHIELD, 1, 41)
                self.offhand(*old)
                self.player_slot(9, self.stack(SHIELD, 1, 41) if equip else self.stack())
                self.player_slot(10, self.stack(TOTEM, 1, 61))
                if equip:
                    self.cursor(TOTEM, 1, 42)
                operation = self.bot.equip_offhand(9) if equip else self.bot.unequip_offhand(9)
                equipping = self.start(operation)
                request = await asyncio.wait_for(pending.get(), 1)
                if cancelled:
                    equipping.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await equipping
                if freshness == "restored":
                    self.offhand(ARROW, 5, 55)
                current_stack = (ARROW, 5, 55) if freshness == "changed" else old
                self.offhand(*current_stack)
                observed = self.bot.offhand_item
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await self.bot.click_window_slot(0, area="offhand")
                main = (ranges.PLAYER, 9, 0, None) if equip else (ranges.PLAYER, 9, 1, 41)
                peer = (OFFHAND, 1, 1, 41) if equip else (OFFHAND, 1, 0, None)
                rows = {"both": [main, peer], "main": [main], "offhand": [peer],
                        "unrelated": [(ranges.PLAYER, 9, 1, 57)]}[evidence]
                self.reply(request, rows)
                if not cancelled:
                    self.assertEqual((await equipping).result.name, "SUCCESS")
                if evidence in ("both", "main"):
                    self.assertEqual(self.bot.inventory_slots[9].net_id_variant, main[3])
                self.assertIs(self.bot.offhand_item, observed)
                before = len(self.outgoing())
                stale = evidence != "unrelated" and freshness == "repeated"
                if stale:
                    await self.expect_click_to_require_observation(pending, 0, "offhand")
                    with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                        await self.bot.equip_offhand(10, timeout=0.2)
                    self.assertEqual(len(self.outgoing()), before)
                    self.offhand(ARROW, 5, 55)
                clicking = self.start(self.bot.click_window_slot(0, area="offhand"))
                retry = await asyncio.wait_for(pending.get(), 1)
                action, = retry.actions
                peer_id = 55 if stale or freshness == "changed" else (0 if equip else 41)
                self.assertEqual(self.address(action.destination if equip else action.source), (OFFHAND, 1, peer_id))
                self.reply(retry, verdict="CANNOT_PLACE_ITEM")
                self.assertEqual((await clicking).result.name, "CANNOT_PLACE_ITEM")

    async def test_partial_offhand_take_needs_the_exact_main_receipt_to_retire_an_old_stack(self):
        pending = self.hold_requests()
        for target_id, proved in ((51, True), (41, False)):
            with self.subTest(target_id=target_id):
                self.open_offhand_click()
                self.offhand(ARROW, 5, 41)
                self.player_slot(9, self.stack())
                unequipping = self.start(self.bot.unequip_offhand(9, amount=2))
                request = await asyncio.wait_for(pending.get(), 1)
                self.offhand(ARROW, 5, 41)
                self.reply(request, [(ranges.PLAYER, 9, 2, target_id)])
                self.assertEqual((await unequipping).result.name, "SUCCESS")
                if proved:
                    await self.expect_click_to_require_observation(pending, 0, "offhand")
                    self.offhand(ARROW, 3, 41)
                clicking = self.start(self.bot.click_window_slot(0, area="offhand"))
                retry = await asyncio.wait_for(pending.get(), 1)
                action, = retry.actions
                self.assertEqual((action.amount, self.address(action.source)), (3 if proved else 5, (OFFHAND, 1, 41)))
                self.reply(retry, verdict="CANNOT_PLACE_ITEM")
                self.assertEqual((await clicking).result.name, "CANNOT_PLACE_ITEM")

    async def test_submitted_offhand_click_uses_cursor_window_after_mode_change(self):
        pending = self.hold_requests()
        for swap in (False, True):
            for reopen in (False, True):
                with self.subTest(swap=swap, reopen=reopen):
                    self.open_offhand_click()
                    self.offhand(*((SHIELD, 1, 41) if swap else ()))
                    self.cursor(TOTEM, 1, 42)
                    self.player_slot(9, self.stack())
                    clicking = self.start(self.bot.click_window_slot(0, area="offhand"))
                    request = await asyncio.wait_for(pending.get(), 1)
                    self.cursor(TOTEM, 1, 42)
                    self.game_mode("CREATIVE")
                    self.game_mode("SURVIVAL")
                    if reopen:
                        self.open_window("INVENTORY", width=None)
                        self.cursor(DIRT, 1, 57)
                    current = self.bot._inventory._cursor_item
                    self.offhand(TOTEM, 1, 42)
                    cursor_reply = (CURSOR, 0, 1, 41) if swap else (CURSOR, 0, 0, None)
                    self.reply(request, [(OFFHAND, 1, 1, 42), cursor_reply])
                    self.assertEqual((await clicking).result.name, "SUCCESS")
                    if not reopen:
                        await self.expect_click_to_require_observation(pending, 9, "inventory")
                        self.cursor(*((SHIELD, 1, 41) if swap else ()))
                        if not swap:
                            self.assertIsNone(await self.bot.click_window_slot(9))
                            continue
                    else:
                        self.assertIs(self.bot._inventory._cursor_item, current)
                    placing = self.start(self.bot.click_window_slot(9))
                    retry = await asyncio.wait_for(pending.get(), 1)
                    action, = retry.actions
                    net_id = 57 if reopen else 41
                    self.assertEqual(self.address(action.source), (CURSOR, 0, net_id))
                    self.reply(retry, [(CURSOR, 0, 0, None), (ranges.PLAYER, 9, 1, net_id)])
                    self.assertEqual((await placing).result.name, "SUCCESS")

    async def test_armor_click_requires_a_current_survival_slot_and_matching_equipment(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.armor_registry()
        self.game_mode("SURVIVAL")
        self.armor(0, IRON_HELMET, 1, 41)
        self.open_window("WORKBENCH", width=None)
        self.cursor()
        with self.assertRaisesRegex(RuntimeError, "open personal inventory"):
            await self.bot.click_window_slot(0, area="armor")
        self.open_window("INVENTORY", width=None)
        self.cursor()
        self.player_slot(0, self.stack(ranges.PAPER, 5, 27))
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await self.bot.click_window_slot(0, area="armor")
        self.armor(0)
        self.armor(4)
        self.assertIsNone(await self.bot.click_window_slot(0, area="armor"))
        for slot in (True, -1, 4):
            with self.subTest(slot=slot), self.assertRaisesRegex(ValueError, "0..3"):
                await self.bot.click_window_slot(slot, area="armor")

        for item, count, slot, custom in (
            (IRON_CHEST, 1, 0, None), (IRON_HELMET, 2, 0, None),
            (IRON_CHEST, 1, 1, "custom:iron_chestplate"),
        ):
            with self.subTest(item=item, count=count, custom=custom):
                self.armor(slot)
                self.armor_registry(chest=custom or "minecraft:iron_chestplate")
                self.cursor(item, count, 51)
                with self.assertRaisesRegex(ValueError, "matching the selected slot"):
                    await self.bot.click_window_slot(slot, area="armor")
        self.armor(0, IRON_HELMET, 1, 41)
        self.cursor(IRON_HELMET, 1, 51)
        self.assertIsNone(await self.bot.click_window_slot(0, area="armor"))
        self.cursor(IRON_HELMET, 1, 51, user_data=named("distinct"))
        with self.assertRaisesRegex(RuntimeError, "compatibility"):
            await self.bot.click_window_slot(0, area="armor")
        self.game_mode("CREATIVE")
        with self.assertRaisesRegex(RuntimeError, "survival mode"):
            await self.bot.click_window_slot(0, area="armor")
        self.assertEqual(self.outgoing(), [])
        self.assertEqual(self.bot.inventory_slots[0].id, ranges.PAPER)

    async def test_special_wearable_click_moves_one_item_between_its_armor_slot_and_cursor(self):
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        for item, name, slot, wrong, ordinary in (
            (574, "minecraft:elytra", 1, 0, IRON_CHEST),
            (-155, "minecraft:carved_pumpkin", 0, 1, IRON_HELMET),
        ):
            with self.subTest(item=name):
                self.open_window("INVENTORY", width=None)
                self.bot._session.item_registry = ItemRegistrySnapshot({
                    item: name, IRON_HELMET: "minecraft:iron_helmet", IRON_CHEST: "minecraft:iron_chestplate",
                })
                self.armor(wrong)
                self.armor(slot)
                self.cursor(item, 1, 7)
                click = self.bot.click_window_slot
                before = len(self.outgoing())
                for button in ("left", "right"):
                    with self.assertRaisesRegex(ValueError, "matching the selected slot"):
                        await click(wrong, area="armor", button=button)
                    self.armor(slot, ordinary, 1, 8)
                    with self.assertRaisesRegex(ValueError, "matching the selected slot"):
                        await click(slot, area="armor", button=button)
                    self.armor(slot, item, 1, 8)
                    with self.assertRaisesRegex(ValueError, "matching the selected slot"):
                        await click(slot, area="armor", button=button)
                    self.armor(slot)
                self.cursor(item, 2, 7)
                with self.assertRaisesRegex(ValueError, "matching the selected slot"):
                    await click(slot, area="armor", button="right")
                self.cursor(item, 1, 7)
                self.game_mode("CREATIVE")
                with self.assertRaisesRegex(RuntimeError, "survival mode"):
                    await click(slot, area="armor")
                self.game_mode("SURVIVAL")
                self.armor(slot)
                self.cursor(item, 1, 7)
                self.assertEqual(len(self.outgoing()), before)

                placing = self.start(click(slot, area="armor", button="left"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertIsInstance(action, self.b.ItemStackRequestCereal.PlaceActionData)
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (1, (CURSOR, 0, 7), (ARMOR, slot, 0)))
                self.reply(request, [(CURSOR, 0, 0, None), (ARMOR, slot, 1, 7)])
                self.assertEqual((await placing).result.name, "SUCCESS")
                self.assertEqual(self.bot.armor_slots[slot].id, item)

                taking = self.start(click(slot, area="armor", button="right"))
                request = await asyncio.wait_for(pending.get(), 1)
                action, = request.actions
                self.assertIsInstance(action, self.b.ItemStackRequestCereal.TakeActionData)
                self.assertEqual((action.amount, self.address(action.source), self.address(action.destination)),
                                 (1, (ARMOR, slot, 7), (CURSOR, 0, 0)))
                self.reply(request, [(ARMOR, slot, 0, None), (CURSOR, 0, 1, 7)])
                self.assertEqual((await taking).result.name, "SUCCESS")
                self.assertEqual(self.bot.armor_slots[slot].id, 0)
                self.assertEqual(self.bot._inventory._cursor_item.id, item)

    async def test_special_wearable_click_rechecks_registry_before_sending(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.emit(self.b.ItemRegistryPacket(items=[self.b.ItemData(id=574, name="minecraft:elytra")]))
        self.armor(1)
        self.cursor(574, 1, 7)
        send = self.stream.send

        async def change_registry(packet, **kwargs):
            self.emit(self.b.ItemRegistryPacket(items=[self.b.ItemData(id=574, name="minecraft:paper")]))
            await send(packet, **kwargs)

        with patch.object(self.stream, "send", change_registry):
            with self.assertRaisesRegex(RuntimeError, "armor item registry changed"):
                await self.bot.click_window_slot(1, area="armor", timeout=1)
        self.assertEqual(self.outgoing(), [])
        self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 7)
        self.assertEqual(self.bot.armor_slots[1].id, 0)

    async def test_armor_click_confirms_a_whole_move_and_preserves_authoritative_reports(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.armor_registry()
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        pending = self.hold_requests()
        data = named("survival helmet")
        self.cursor()
        self.armor(0, IRON_HELMET, 1, 41, user_data=data)
        taking = self.start(self.bot.click_window_slot(0, area="armor", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual((type(action).__name__, action.amount), ("TakeActionData", 1))
        self.assertEqual((self.address(action.source), self.address(action.destination)), ((ARMOR, 0, 41), (CURSOR, 0, 0)))
        self.armor(0)
        new_armor = self.bot._inventory.armor_slots[0]
        self.reply(request, [(ARMOR, 0, 0, None), (CURSOR, 0, 1, 41)])
        self.assertEqual((await taking).result.name, "SUCCESS")
        self.assertIs(self.bot._inventory.armor_slots[0], new_armor)
        self.assertEqual(self.bot._inventory._cursor_item.user_data_buffer, data)

        placing = self.start(self.bot.click_window_slot(0, area="armor"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, verdict="CANNOT_PLACE_ITEM")
        self.assertEqual((await placing).result.name, "CANNOT_PLACE_ITEM")
        self.cursor(IRON_HELMET, 1, 41, user_data=data)
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await self.bot.click_window_slot(0, area="armor")

        self.armor(0, GOLD_HELMET, 1, 42)
        swapping = self.start(self.bot.click_window_slot(0, area="armor", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.armor(0, GOLD_HELMET, 1, 57, user_data=named("new observation"))
        new_armor = self.bot._inventory.armor_slots[0]
        self.reply(request, [(CURSOR, 0, 1, 42), (ARMOR, 0, 1, 41)])
        self.assertEqual((await swapping).result.name, "SUCCESS")
        self.assertIs(self.bot._inventory.armor_slots[0], new_armor)
        self.assertIsNone(self.bot._inventory._cursor_item)

    async def test_armor_click_rechecks_registry_slots_window_and_mode_at_write(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        for change in ("registry", "peer", "window", "mode"):
            with self.subTest(change=change):
                self.game_mode("SURVIVAL")
                self.open_window("INVENTORY", width=None)
                self.armor_registry()
                self.cursor(IRON_CHEST, 1, 51)
                # Distinct valid chestplates make this branch exercise the Swap write gate.
                if change == "peer":
                    self.armor(1, GOLD_CHEST, 1, 41)
                else:
                    self.armor(1)
                send = self.stream.send
                started, release = asyncio.Event(), asyncio.Event()

                async def defer(packet, **kwargs):
                    started.set()
                    await release.wait()
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", defer):
                    clicking = self.start(self.bot.click_window_slot(1, area="armor"))
                    await asyncio.wait_for(started.wait(), 1)
                    if change == "registry":
                        self.armor_registry(chest="custom:iron_chestplate")
                    elif change == "peer":
                        self.armor(1, GOLD_CHEST, 1, 57)
                    elif change == "window":
                        self.open_window("INVENTORY", width=None)
                        self.cursor(IRON_CHEST, 1, 51)
                        self.armor(1)
                    else:
                        self.game_mode("CREATIVE")
                        self.game_mode("SURVIVAL")
                    release.set()
                    with self.assertRaisesRegex(RuntimeError, "registry|window|slots changed"):
                        await clicking
                self.assertEqual(self.outgoing(), [])
                self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 51)

    async def test_armor_click_does_not_use_partial_or_mismatched_success(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.armor_registry()
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        pending = self.hold_requests()
        for armor_result in (None, (ARMOR, 0, 1, 42), (ranges.PLAYER, 0, 1, 41)):
            with self.subTest(armor_result=armor_result):
                self.armor(0)
                self.cursor(IRON_HELMET, 1, 41)
                self.player_slot(0, self.stack(ranges.PAPER, 5, 57))
                clicking = self.start(self.bot.click_window_slot(0, area="armor"))
                request = await asyncio.wait_for(pending.get(), 1)
                corrections = [(CURSOR, 0, 0, None)]
                if armor_result is not None:
                    corrections.append(armor_result)
                self.reply(request, corrections)
                self.assertEqual((await clicking).result.name, "SUCCESS")
                self.assertIsNone(self.bot._inventory._cursor_item)
                self.assertEqual(self.bot.armor_slots[0].id, 0)
                self.assertEqual(self.bot.inventory_slots[0].id, ranges.PAPER)
                self.cursor(IRON_HELMET, 1, 41)
                with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                    await self.bot.click_window_slot(0, area="armor")

    async def test_late_armor_click_uses_physical_slot_ownership_and_window_generation(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.armor_registry()
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        for reopen in (False, True):
            with self.subTest(reopen=reopen):
                self.open_window("INVENTORY", width=None)
                self.armor(0)
                self.cursor(IRON_HELMET, 1, 41)
                clicking = self.start(self.bot.click_window_slot(0, area="armor"))
                request = await asyncio.wait_for(pending.get(), 1)
                clicking.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await clicking
                self.player_slot(0, self.stack(GOLD_HELMET, 1, 42))
                if reopen:
                    self.open_window("INVENTORY", width=None)
                self.armor(0)
                self.cursor(IRON_HELMET, 1, 41)
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await self.bot.click_window_slot(0, area="armor")
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    await self.bot.equip_armor(0, 0)
                self.reply(request, [(CURSOR, 0, 0, None), (ARMOR, 0, 1, 41)])
                if reopen:
                    self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 41)
                    self.assertEqual(self.bot._inventory.armor_slots[0].id, 0)
                else:
                    with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                        await self.bot.click_window_slot(0, area="armor")
        self.assertEqual(len(self.outgoing()), 2)

    async def test_armor_click_needs_evidence_after_an_ordinary_armor_request(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.armor_registry()
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.player_slot(9, self.stack(IRON_HELMET, 1, 41))
        self.cursor(GOLD_HELMET, 1, 51)
        pending = self.hold_requests()
        self.armor(0)
        equipping = self.start(self.bot.equip_armor(9, 0))
        request = await asyncio.wait_for(pending.get(), 1)
        with self.assertRaisesRegex(RuntimeError, "unsettled"):
            await self.bot.click_window_slot(0, area="armor")
        self.reply(request)
        self.assertEqual((await equipping).result.name, "SUCCESS")
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await self.bot.click_window_slot(0, area="armor")
        self.assertEqual(len(self.outgoing()), 1)

    async def ordinary_armor_receipt_revokes_prewrite_armor(self, *, equip):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.armor_registry()
        self.game_mode("SURVIVAL")
        pending = self.hold_requests()
        self.open_window("INVENTORY", width=None)
        original = () if equip else (IRON_HELMET, 1, 41)
        cursor = (GOLD_HELMET, 1, 51) if equip else ()
        self.armor(0, *original)
        self.armor(1)
        self.cursor(*cursor)
        self.player_slot(9, self.stack(IRON_HELMET, 1, 41) if equip else self.stack())
        operation = self.bot.equip_armor(9, 0, timeout=1) if equip else self.bot.unequip_armor(0, 9, timeout=1)
        old = self.start(operation)
        request = await asyncio.wait_for(pending.get(), 1)
        self.armor(0, *original)
        self.reply(request, [(ranges.PLAYER, 9, 0, None) if equip else (ranges.PLAYER, 9, 1, 41)])
        self.assertEqual((await old).result.name, "SUCCESS")

        sent = len(self.outgoing())
        try:
            with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                await self.bot.click_window_slot(0, area="armor", timeout=0.05)
        except TimeoutError:
            leaked, = self.outgoing()[sent:]
            action, = leaked.actions
            self.fail(f"stale armor reached the wire: {self.address(action.source)} -> {self.address(action.destination)}")
        self.assertEqual(len(self.outgoing()), sent)
        self.player_slot(10, self.stack(GOLD_HELMET, 1, 61))
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.equip_armor(10, 0)
        self.assertEqual(len(self.outgoing()), sent)
        self.cursor()
        self.assertIsNone(await self.bot.click_window_slot(1, area="armor"))

        write_complete = asyncio.Event()
        send = self.stream.send

        async def observe_refresh(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                self.assertIsInstance(packet.variant_transaction, self.b.InventoryMismatchData)
                write_complete.set()

        with patch.object(self.stream, "send", observe_refresh):
            refreshing = self.start(self.bot.refresh_personal_inventory())
            await asyncio.wait_for(write_complete.wait(), 1)
            main = self.bot.inventory_slots
            self.content(*(main[index] if index in main else self.stack() for index in range(36)),
                         width=36, inventory_id=self.b.ContainerID.INVENTORY, name=ranges.PLAYER)
            self.content(self.stack(IRON_HELMET, 1, 57), width=5, inventory_id=self.b.ContainerID.ARMOR, name=ARMOR)
            self.content(width=1, inventory_id=self.b.ContainerID.PLAYER_ONLY_UI, name=CURSOR)
            await refreshing
        clicking = self.start(self.bot.click_window_slot(0, area="armor"))
        retry = await asyncio.wait_for(pending.get(), 1)
        action, = retry.actions
        self.assertEqual(self.address(action.source), (ARMOR, 0, 57))
        self.reply(retry, [(ARMOR, 0, 0, None), (CURSOR, 0, 1, 57)])
        self.assertEqual((await clicking).result.name, "SUCCESS")

    async def test_equip_receipt_revokes_reobserved_empty_armor(self):
        await self.ordinary_armor_receipt_revokes_prewrite_armor(equip=True)

    async def test_unequip_receipt_revokes_reobserved_old_armor(self):
        await self.ordinary_armor_receipt_revokes_prewrite_armor(equip=False)

    async def test_abandoned_ordinary_armor_request_keeps_newer_authority(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.armor_registry()
        pending = self.hold_requests()
        for scenario in ("stale", "armor_changed", "window_changed", "mode_changed", "different_inventory_net_id"):
            with self.subTest(scenario=scenario):
                self.game_mode("SURVIVAL")
                self.open_window("INVENTORY", width=None)
                self.armor(0, IRON_HELMET, 1, 41)
                self.cursor()
                self.player_slot(9, self.stack())
                old = self.start(self.bot.unequip_armor(0, 9))
                request = await asyncio.wait_for(pending.get(), 1)
                old.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await old

                if scenario == "window_changed":
                    self.open_window("INVENTORY", width=None)
                    self.cursor()
                if scenario == "mode_changed":
                    self.game_mode("CREATIVE")
                    self.game_mode("SURVIVAL")
                net_id = 57 if scenario == "armor_changed" else 41
                self.armor(0, IRON_HELMET, 1, net_id)
                with self.assertRaisesRegex(RuntimeError, "unsettled"):
                    await self.bot.click_window_slot(0, area="armor")
                main_id = 61 if scenario == "different_inventory_net_id" else 41
                corrections = [(ranges.PLAYER, 9, 1, main_id)]
                if scenario == "armor_changed":
                    corrections.append((ARMOR, 0, 0, None))
                self.reply(request, corrections)

                if scenario == "stale":
                    with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
                        await self.bot.click_window_slot(0, area="armor")
                    continue

                click = self.start(self.bot.click_window_slot(0, area="armor"))
                retry = await asyncio.wait_for(pending.get(), 1)
                action, = retry.actions
                self.assertEqual(self.address(action.source), (ARMOR, 0, net_id))
                self.reply(retry, [(ARMOR, 0, 0, None), (CURSOR, 0, 1, net_id)])
                self.assertEqual((await click).result.name, "SUCCESS")

    async def test_automatic_unequip_partial_receipt_revokes_prewrite_armor(self):
        self.addCleanup(self.stream.subscribe_raw(self.bot._session._on_item_registry))
        self.armor_registry()
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.armor(0, IRON_HELMET, 1, 41)
        self.cursor()
        self.player_slot(9, self.stack())
        pending = self.hold_requests()
        unequipping = self.start(self.bot.unequip_armor(0))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertEqual(self.address(action.destination), (ranges.PLAYER, 9, 0))
        self.armor(0, IRON_HELMET, 1, 41)
        self.reply(request, [(ranges.PLAYER, 9, 1, 41)])
        self.assertEqual((await unequipping).result.name, "SUCCESS")
        with self.assertRaisesRegex(RuntimeError, "observed cursor and slot"):
            await self.bot.click_window_slot(0, area="armor")
        self.assertEqual(len(self.outgoing()), 1)

    async def test_cursor_transport_failure_before_the_write_does_not_retain_the_slots(self):
        self.open_window("INVENTORY", width=None)
        self.game_mode("SURVIVAL")
        self.cursor(ranges.PAPER, 3, 31)
        self.grid(28)

        async def fail_before_write(packet, **kwargs):
            raise OSError("controlled transport failure before the write")

        with patch.object(self.stream, "send", fail_before_write):
            with self.assertRaisesRegex(OSError, "transport failure before the write"):
                await self.bot.click_window_slot(28, area="crafting", button="right")
        self.assertEqual(self.outgoing(), [])
        pending = self.hold_requests()
        call = self.start(self.bot.click_window_slot(28, area="crafting", button="right"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.reply(request, [(CURSOR, 0, 2, 31), (GRID, 28, 1, 43)])
        self.assertEqual((await call).result.name, "SUCCESS")


    async def test_organization_quick_move_merges_then_moves_across_a_chest_without_the_cursor(self):
        self.game_mode("SURVIVAL")
        self.open_chest(self.stack(ranges.PAPER, 7, 17, user_data=bytes(10)))
        self.player_slot(0, self.stack())
        self.player_slot(3, self.stack(ranges.PAPER, 62, 33, user_data=bytes(10)))
        self.cursor(ranges.STICK, 9, 44)
        pending = self.hold_requests()
        operation = self.start(self.bot.quick_move_window_slot(0, area="container"))
        first = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(first), (0, 3, 2, 17, 33))
        self.reply(first, [(ranges.CHEST, 0, 5, 17), (ranges.PLAYER, 3, 64, 33)])
        second = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(second), (0, 0, 5, 17, 0))
        self.reply(second, verdict="ERROR")
        result = await operation
        self.assertEqual((result.requested, result.confirmed_count, result.stop_reason), (7, 2, "rejected"))
        self.assertEqual([step.confirmed for step in result.steps], [2, 0])
        self.assertEqual(self.bot.container_slots[0].stack_size + self.bot.inventory_slots[3].stack_size, 69)
        self.assertEqual(self.bot._inventory._cursor_item.stack_size, 9)

    async def test_organization_quick_move_uses_the_opposite_personal_inventory_section(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.player_slot(0, self.stack())
        self.player_slot(5, self.stack(ranges.PAPER, 4, 77))
        self.player_slot(9, self.stack())
        self.player_slot(11, self.stack())
        pending = self.hold_requests()
        forward = self.start(self.bot.quick_move_window_slot(5))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(request), (5, 9, 4, 77, 0))
        self.reply(request, [(ranges.PLAYER, 5, 0, None), (ranges.PLAYER, 9, 4, 77)])
        self.assertEqual((await forward).confirmed_count, 4)
        back = self.start(self.bot.quick_move_window_slot(9))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(request), (9, 0, 4, 77, 0))
        self.reply(request, [(ranges.PLAYER, 9, 0, None), (ranges.PLAYER, 0, 4, 77)])
        self.assertEqual((await back).confirmed_count, 4)

    async def test_organization_quick_move_does_not_confirm_a_changed_merge_stack_id(self):
        self.game_mode("SURVIVAL")
        metadata = bytes(10)
        self.open_chest(self.stack(ranges.PAPER, 5, 17, user_data=metadata))
        self.player_slot(1, self.stack(ranges.PAPER, 63, 21, user_data=metadata))
        self.player_slot(3, self.stack(ranges.PAPER, 62, 33, user_data=metadata))
        pending = self.hold_requests()
        moving = self.start(self.bot.quick_move_window_slot(0, area="container"))
        first = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(first), (0, 1, 1, 17, 21))
        self.reply(first, [(ranges.CHEST, 0, 4, 17), (ranges.PLAYER, 1, 64, 21)])
        second = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(second), (0, 3, 2, 17, 33))
        self.reply(second, [(ranges.CHEST, 0, 2, 17), (ranges.PLAYER, 3, 64, 99)])
        result = await moving
        self.assertEqual((result.confirmed_count, result.stop_reason), (1, "unconfirmed"))
        self.assertEqual([step.confirmed for step in result.steps], [1, None])
        self.assertEqual(self.bot.inventory_slots[1].stack_size, 64)
        self.assertEqual(self.bot.inventory_slots[3].net_id_variant, 33)
        self.assertIsNone(self.bot._inventory._known_main_transfer_slot(3))
        self.assertIsNone(self.bot._containers._known_container_cursor_slot(0))

    async def test_organization_quick_move_does_not_replace_its_original_source(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.player_slot(5, self.stack(ranges.PAPER, 7, 77, user_data=bytes(10)))
        self.player_slot(9, self.stack(ranges.PAPER, 62, 33, user_data=bytes(10)))
        self.player_slot(10, self.stack())
        pending = self.hold_requests()
        moving = self.start(self.bot.quick_move_window_slot(5))
        first = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(first), (5, 9, 2, 77, 33))
        self.reply(first, [(ranges.PLAYER, 5, 5, 77), (ranges.PLAYER, 9, 64, 33)])
        self.player_slot(5, self.stack(ranges.PAPER, 5, 88, user_data=bytes(10)))
        result = await asyncio.wait_for(moving, 1)
        self.assertEqual((result.confirmed_count, result.stop_reason), (2, "unconfirmed"))
        self.assertEqual(len(self.outgoing()), 1)

    async def test_organization_swaps_hotbar_and_storage_then_uses_a_move_for_empty_hotbar(self):
        self.game_mode("SURVIVAL")
        self.open_chest(self.stack(ranges.PAPER, 7, 17))
        self.player_slot(0, self.stack(ranges.STICK, 5, 33))
        self.player_slot(1, self.stack())
        self.cursor(ranges.DIAMOND, 6, 66)
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_window_slot_with_hotbar(0, 0, area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.SwapActionData)
        self.assertEqual(self.address(action.source), (ranges.CHEST, 0, 17))
        self.assertEqual(self.address(action.destination), (ranges.PLAYER, 0, 33))
        self.reply(request, [(ranges.CHEST, 0, 5, 33), (ranges.PLAYER, 0, 7, 17)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        move = self.start(self.bot.swap_window_slot_with_hotbar(0, 1, area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(request), (0, 1, 5, 33, 0))
        self.reply(request, [(ranges.CHEST, 0, 0, None), (ranges.PLAYER, 1, 5, 33)])
        self.assertEqual((await move).result.name, "SUCCESS")
        self.assertEqual(self.bot._inventory._cursor_item.net_id_variant, 66)

    async def test_organization_personal_hotbar_swap_keeps_an_independent_newer_observation(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.player_slot(1, self.stack(ranges.STICK, 5, 33))
        self.player_slot(12, self.stack(ranges.PAPER, 7, 17))
        pending = self.hold_requests()
        swap = self.start(self.bot.swap_window_slot_with_hotbar(12, 1))
        request = await asyncio.wait_for(pending.get(), 1)
        action, = request.actions
        self.assertIsInstance(action, self.b.ItemStackRequestCereal.SwapActionData)
        self.player_slot(12, self.stack(ranges.DIAMOND, 1, 91))
        self.reply(request, [(ranges.PLAYER, 1, 7, 17), (ranges.PLAYER, 12, 5, 33)])
        self.assertEqual((await swap).result.name, "SUCCESS")
        self.assertEqual(int(self.bot.inventory_slots[12].net_id_variant), 91)
        self.assertEqual(int(self.bot.inventory_slots[1].net_id_variant), 17)

    async def test_organization_personal_hotbar_swap_retains_ownership_after_uncertain_send(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.player_slot(1, self.stack(ranges.STICK, 5, 33))
        self.player_slot(12, self.stack(ranges.PAPER, 7, 17))
        original = self.stream.send

        async def uncertain_send(packet, **kwargs):
            await original(packet, **kwargs)
            raise OSError("uncertain send")

        with patch.object(self.stream, "send", uncertain_send):
            with self.assertRaisesRegex(OSError, "uncertain send"):
                await self.bot.swap_window_slot_with_hotbar(12, 1)
        self.assertIsNone(self.bot._inventory._known_main_transfer_slot(12))
        self.assertIsNone(self.bot._inventory._known_main_transfer_slot(1))
        request, = self.outgoing()
        self.reply(request, [(ranges.PLAYER, 1, 7, 17), (ranges.PLAYER, 12, 5, 33)])
        self.assertEqual(self.bot._inventory._known_main_transfer_slot(12).net_id_variant, 33)
        self.assertEqual(self.bot._inventory._known_main_transfer_slot(1).net_id_variant, 17)

    async def test_organization_even_distribution_leaves_remainder_and_respects_each_slot_capacity(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        identity = named("Notes")
        self.cursor(ranges.PAPER, 7, 17, user_data=identity)
        self.player_slot(7, self.stack(ranges.PAPER, 63, 23, user_data=identity))
        self.player_slot(4, self.stack(ranges.PAPER, 50, 24, user_data=named("Drafts")))
        self.player_slot(2, self.stack())
        self.player_slot(5, self.stack())
        pending = self.hold_requests()
        distribute = self.start(self.bot.distribute_cursor([7, 4, 5, 2]))
        for index, amount, target_id, target_count, receipt_id, count in (
            (7, 1, 23, 64, 23, 6), (5, 2, 0, 2, 51, 4), (2, 2, 0, 2, 52, 2),
        ):
            request = await asyncio.wait_for(pending.get(), 1)
            self.assertEqual(ranges.RangeTransferTests.action(request), (0, index, amount, 17, target_id))
            self.reply(request, [(CURSOR, 0, count, 17), (ranges.PLAYER, index, target_count, receipt_id)])
        result = await distribute
        self.assertEqual((result.requested, result.confirmed_count, result.stop_reason), (5, 5, "complete"))
        self.assertEqual(self.bot._inventory._cursor_item.stack_size, 2)

    async def test_organization_one_per_slot_stops_on_a_changed_next_slot(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.cursor(ranges.PAPER, 5, 17, user_data=bytes(10))
        for index in (3, 5, 7):
            self.player_slot(index, self.stack())
        pending = self.hold_requests()
        distribute = self.start(self.bot.distribute_cursor([7, 3, 5], mode="one"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(request), (0, 7, 1, 17, 0))
        self.player_slot(3, self.stack(ranges.DIAMOND, 2, 66))
        self.reply(request, [(CURSOR, 0, 4, 17), (ranges.PLAYER, 7, 1, 23)])
        result = await distribute
        self.assertEqual((result.requested, result.confirmed_count, result.stop_reason), (3, 1, "unconfirmed"))
        self.assertEqual(len(self.outgoing()), 1)
        self.assertEqual(self.bot._inventory._cursor_item.stack_size, 4)

    async def test_organization_distribution_retires_a_repeated_stack_after_a_different_merge_id(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        metadata = bytes(10)
        self.cursor(ranges.PAPER, 5, 17, user_data=metadata)
        self.player_slot(5, self.stack())
        self.player_slot(7, self.stack(ranges.PAPER, 2, 33, user_data=metadata))
        pending = self.hold_requests()
        distribute = self.start(self.bot.distribute_cursor([5, 7], mode="one"))
        first = await asyncio.wait_for(pending.get(), 1)
        self.reply(first, [(ranges.PLAYER, 5, 1, 23), (CURSOR, 0, 4, 17)])
        second = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(second), (0, 7, 1, 17, 33))
        self.cursor(ranges.PAPER, 4, 17, user_data=metadata)
        self.player_slot(7, self.stack(ranges.PAPER, 2, 33, user_data=metadata))
        self.reply(second, [(ranges.PLAYER, 7, 3, 99), (CURSOR, 0, 3, 17)])
        result = await distribute
        self.assertEqual((result.confirmed_count, result.stop_reason), (1, "unconfirmed"))
        self.assertEqual(self.bot.inventory_slots[5].stack_size, 1)
        self.assertEqual(self.bot.inventory_slots[7].net_id_variant, 33)
        self.assertIsNone(self.bot._inventory._known_main_transfer_slot(7))
        self.assertIsNone(self.bot._inventory._cursor_item)

    async def test_organization_collect_matches_exact_metadata_and_stops_at_native_capacity(self):
        self.game_mode("SURVIVAL")
        identity = named("Notes")
        self.open_chest(self.stack(ranges.PAPER, 3, 23, user_data=identity),
                        self.stack(ranges.PAPER, 6, 24, user_data=named("Drafts")),
                        self.stack(ranges.PAPER, 6, 25, user_data=identity))
        self.cursor(ranges.PAPER, 60, 17, user_data=identity)
        pending = self.hold_requests()
        collect = self.start(self.bot.collect_to_cursor([1, 0, 2], area="container"))
        first = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(first), (0, 0, 3, 23, 17))
        self.reply(first, [(ranges.CHEST, 0, 0, None), (CURSOR, 0, 63, 17)])
        second = await asyncio.wait_for(pending.get(), 1)
        self.assertEqual(ranges.RangeTransferTests.action(second), (2, 0, 1, 25, 17))
        self.reply(second, [(ranges.CHEST, 2, 5, 25), (CURSOR, 0, 64, 17)])
        result = await collect
        self.assertEqual((result.requested, result.confirmed_count, result.stop_reason), (4, 4, "complete"))
        self.assertEqual(self.bot._inventory._cursor_item.stack_size, 64)
        self.assertEqual([self.bot.container_slots[index].stack_size for index in range(3)], [0, 6, 5])

    async def test_organization_collect_rejects_an_unidentified_cursor_stack(self):
        self.game_mode("SURVIVAL")
        metadata = bytes(10)
        self.open_chest(self.stack(ranges.PAPER, 3, 23, user_data=metadata))
        self.cursor(ranges.PAPER, 60, 17, user_data=metadata)
        pending = self.hold_requests()
        collect = self.start(self.bot.collect_to_cursor([0], area="container"))
        request = await asyncio.wait_for(pending.get(), 1)
        self.cursor(ranges.PAPER, 60, 17, user_data=metadata)
        self.reply(request, [(ranges.CHEST, 0, 0, None), (CURSOR, 0, 63, 99)])
        result = await collect
        self.assertEqual((result.confirmed_count, result.stop_reason), (0, "unconfirmed"))
        self.assertIsNone(self.bot._inventory._cursor_item)
        self.assertIsNone(self.bot._containers._known_container_cursor_slot(0))

    async def test_organization_rejects_unknown_item_data_duplicates_and_special_slots_before_sending(self):
        self.game_mode("SURVIVAL")
        self.open_window("INVENTORY", width=None)
        self.cursor(ranges.PAPER, 4, 17, user_data=bytes(10))
        self.player_slot(1, self.stack(ranges.PAPER, 5, 18))
        result = await self.bot.collect_to_cursor([1])
        self.assertEqual((result.confirmed_count, result.stop_reason), (0, "unobserved"))
        with self.assertRaisesRegex(ValueError, "distinct"):
            await self.bot.distribute_cursor([1, 1])
        with self.assertRaisesRegex(ValueError, "area"):
            await self.bot.quick_move_window_slot(0, area="offhand")
        self.open_furnace(self.stack(), self.stack(), self.stack(ranges.PAPER, 4, 25))
        with self.assertRaisesRegex(RuntimeError, "storage window"):
            await self.bot.quick_move_window_slot(2, area="container")
        self.assertEqual(self.outgoing(), [])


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
