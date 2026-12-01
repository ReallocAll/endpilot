import asyncio
from fractions import Fraction
import unittest
from unittest.mock import patch

from endpilot import Bot
from endpilot.data.v2225.armor_values import ARMOR_VALUES

import test_creative_inventory as fixture


_OLD_NBT = fixture._NBT
_CATALOG_NBT = _OLD_NBT.replace(b"\x07\x00\x00\x00", b"\x00\x00\x00\x00", 1)
_SERVER_NBT = _OLD_NBT.replace(b"\x07\x00\x00\x00", b"\x02\x00\x00\x00", 1)
_ARMOR = "ARMOR_CONTAINER"


class CreativeArmorReplaceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.CreativeInventoryTests.asyncSetUp
    join = fixture.CreativeInventoryTests.join
    deliver = fixture.CreativeInventoryTests.deliver
    open = fixture.CreativeInventoryTests.open
    close = fixture.CreativeInventoryTests.close
    request = fixture.CreativeInventoryTests.request
    catalog = fixture.CreativeInventoryTests.catalog
    registry = fixture.CreativeInventoryTests.registry
    item_slot = fixture.CreativeInventoryTests.item_slot

    def armor(self, net_id, *, slot=0, item_id=9, count=1, aux=3, data=_OLD_NBT):
        b = self.b
        item = b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=count, aux_value=aux,
                                                       net_id_variant=net_id, user_data_buffer=data)
        return b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=slot, item=item)

    async def ready(self, *, old_id=9, name="minecraft:diamond_helmet"):
        await self.join(self.mode.CREATIVE, self.catalog(data=_CATALOG_NBT), self.registry(7, name))
        await self.deliver(self.open(), self.armor(80, item_id=old_id), self.item_slot("INVENTORY", 1, 47))
        return self.bot.creative_catalog.entries[0]

    def receipt(self, request, *groups, result="SUCCESS", duplicate=False):
        b = self.b
        response = b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult[result],
            containers=[
                b.ItemStackResponseContainerInfo(
                    full_container_name=b.FullContainerName(name=b.ContainerEnumName[domain], dynamic_id=dynamic),
                    slots=[b.ItemStackResponseSlotInfo(
                        slot=slot, requested_slot=requested, amount=amount,
                        item_stack_net_id=None if net_id is None else b.ItemStackNetId(raw_id=net_id),
                    )],
                )
                for domain, slot, requested, amount, net_id, dynamic in groups
            ] or None,
        )
        return b.ItemStackResponsePacket(responses=[response] * (2 if duplicate else 1))

    def success(self, request, *, slot=0, net_id=156):
        return self.receipt(request, (_ARMOR, slot, slot, 1, net_id, None))

    def start(self, operation):
        pending = asyncio.create_task(operation)
        self.addAsyncCleanup(self.cancel, pending)
        return pending

    @staticmethod
    async def cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def assert_destroy(self, request, old_id, *, slot=0, catalog_id=73):
        cereal = self.b.ItemStackRequestCereal
        destroy, craft, place = request.actions
        self.assertIsInstance(destroy, cereal.DestroyActionData)
        self.assertIsInstance(craft, cereal.CraftCreativeActionData)
        self.assertIsInstance(place, cereal.PlaceActionData)
        self.assertEqual((destroy.amount, craft.num_crafts, place.amount, craft.creative_item_net_id), (1, 1, 1, catalog_id))
        for address, expected in (
            (destroy.source, (6, slot, old_id)),
            (place.source, (60, 50, request.client_request_id.raw_id)),
            (place.destination, (6, slot, 0)),
        ):
            self.assertEqual((int(address.full_container_name.name), address.slot, int(address.net_id_variant or 0)), expected)
            self.assertIsNone(address.full_container_name.dynamic_id)

    def pause_request(self):
        reached, release = asyncio.Event(), asyncio.Event()
        send = self.bot.packets.send

        async def pause(packet, **kwargs):
            if isinstance(packet, self.b.ItemStackRequestPacket):
                reached.set()
                await release.wait()
            return await send(packet, **kwargs)

        self.enterContext(patch.object(self.bot.packets, "send", pause))
        return reached, release

    async def test_only_exact_vanilla_catalog_names_for_the_selected_slot(self):
        b = self.b
        vanilla = tuple(ARMOR_VALUES)
        self.assertEqual(len(vanilla), 30)
        names = (*vanilla, "custom:diamond_helmet", "minecraft:fake_helmet")
        entries = [
            b.CreativeItemEntryPayload(creative_item_net_id=100 + index, group_index=0,
                                       item_descriptor=self.catalog(index + 1).entries[0].item_descriptor)
            for index, _ in enumerate(names)
        ]
        group = b.CreativeGroupInfoPayload(name="minecraft:creative.helmet",
                                           creative_item_category=b.CreativeItemCategory.EQUIPMENT,
                                           icon=entries[0].item_descriptor)
        catalog = b.CreativeContentPacket(groups=[group], entries=entries)
        registry = b.ItemRegistryPacket(items=[b.ItemData(id=index + 1, name=name) for index, name in enumerate(names)])
        await self.join(self.mode.CREATIVE, registry, catalog)
        await self.deliver(self.open(), *(self.item_slot("ARMOR", slot, None) for slot in range(4)))
        slot_for_piece = {"helmet": 0, "chestplate": 1, "elytra": 1, "leggings": 2, "boots": 3}
        for index, entry in enumerate(self.bot.creative_catalog.entries):
            name = names[index]
            with self.subTest(name=name):
                if name not in vanilla:
                    with self.assertRaisesRegex(ValueError, "not supported"):
                        await self.bot.equip_creative_armor(entry, 0, replace=True)
                    self.assertTrue(self.transport.sent.empty())
                    continue
                slot = slot_for_piece[name.split(":")[1].split("_")[-1]]
                with self.assertRaisesRegex(ValueError, "not supported"):
                    await self.bot.equip_creative_armor(entry, (slot + 1) % 4, replace=True)
                self.assertTrue(self.transport.sent.empty())
                equipping = self.start(self.bot.equip_creative_armor(entry, slot, replace=True))
                request = await self.request()
                craft, place = request.actions
                self.assertEqual((craft.creative_item_net_id, place.destination.slot), (entry.net_id, slot))
                await self.deliver(self.success(request, slot=slot))
                self.assertEqual((await equipping).result.name, "SUCCESS")
                self.assertEqual(self.bot.armor_slots[slot].id, entry.item.item_id)
                await self.deliver(self.item_slot("ARMOR", slot, None))

    async def test_carved_pumpkin_uses_one_empty_head_equip_with_a_full_inventory(self):
        item_id = -155
        await self.join(self.mode.CREATIVE, self.catalog(item_id, data=bytes(10)),
                        self.registry(item_id, "minecraft:carved_pumpkin"))
        b = self.b
        occupied = [self.item_slot("INVENTORY", index, 100 + index).item for index in range(36)]
        await self.deliver(self.open(), self.item_slot("ARMOR", 0, None), self.armor(81, slot=1),
                           b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=occupied))
        main = self.bot.inventory_slots
        entry, = self.bot.creative_catalog.entries
        pending = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
        request = await self.request()
        craft, place = request.actions
        self.assertIsInstance(craft, b.ItemStackRequestCereal.CraftCreativeActionData)
        self.assertIsInstance(place, b.ItemStackRequestCereal.PlaceActionData)
        self.assertEqual((craft.creative_item_net_id, craft.num_crafts, place.amount), (entry.net_id, 1, 1))
        self.assertEqual((int(place.source.full_container_name.name), place.source.slot, place.source.net_id_variant),
                         (60, 50, request.client_request_id.raw_id))
        self.assertEqual((int(place.destination.full_container_name.name), place.destination.slot,
                          place.destination.net_id_variant), (6, 0, 0))
        await self.deliver(self.success(request, net_id=82))
        result = await pending
        self.assertEqual((result.result.name, result.client_request_id), ("SUCCESS", request.client_request_id))
        head = self.bot.armor_slots[0]
        self.assertEqual((head.id, head.stack_size, head.net_id_variant), (item_id, 1, 82))
        self.assertEqual(self.bot.inventory_slots, main)
        self.assertEqual(self.bot.armor_slots[1].net_id_variant, 81)
        self.assertTrue(self.transport.sent.empty())

    async def test_carved_pumpkin_admission_rejects_other_slots_and_occupied_or_unknown_head(self):
        item_id = -155
        await self.join(self.mode.CREATIVE, self.catalog(item_id), self.registry(item_id, "minecraft:carved_pumpkin"))
        b = self.b
        await self.deliver(self.open(), *(self.item_slot("ARMOR", slot, None) for slot in range(4)))
        pumpkin, = self.bot.creative_catalog.entries
        for slot in (1, 2, 3):
            with self.subTest(slot=slot), self.assertRaisesRegex(ValueError, "not supported"):
                await self.bot.equip_creative_armor(pumpkin, slot, replace=True)
        for observed in (self.armor(80), self.armor(82, item_id=item_id),
                         b.InventoryContentPacket(inventory_id=b.ContainerID.ARMOR, slots=[])):
            await self.deliver(observed)
            for replacing in (False, True):
                with self.subTest(observed=observed, replace=replacing), self.assertRaisesRegex(ValueError, "not supported"):
                    await self.bot.equip_creative_armor(pumpkin, 0, replace=replacing)
        await self.deliver(self.item_slot("ARMOR", 0, None))
        for alias in ("minecraft:pumpkin", "minecraft:lit_pumpkin", "custom:carved_pumpkin", "minecraft:stone"):
            await self.deliver(self.registry(item_id, alias))
            entry, = self.bot.creative_catalog.entries
            with self.subTest(alias=alias), self.assertRaisesRegex(ValueError, "not supported"):
                await self.bot.equip_creative_armor(entry, 0)
        self.assertTrue(self.transport.sent.empty())

    def headwear_catalog(self, item_id, *, data=bytes(10)):
        b = self.b
        fixture = self.catalog(item_id, data=data)
        item = b.SerializedNetworkItemInstanceDescriptor(
            id=item_id, stack_size=1, aux_value=0, block_runtime_id=1460883779, user_data_buffer=data,
        )
        return b.CreativeContentPacket(groups=fixture.groups, entries=[b.CreativeItemEntryPayload(
            creative_item_net_id=73, group_index=0, item_descriptor=item,
        )])

    async def test_seven_standard_mob_heads_fit_only_the_empty_head_slot(self):
        heads = (
            (-970, "minecraft:piglin_head"), (144, "minecraft:skeleton_skull"), (-968, "minecraft:creeper_head"),
            (-965, "minecraft:wither_skeleton_skull"), (-966, "minecraft:zombie_head"),
            (-969, "minecraft:dragon_head"), (-967, "minecraft:player_head"),
        )
        b = self.b
        await self.join(self.mode.CREATIVE, b.ItemRegistryPacket(items=[b.ItemData(id=id_, name=name) for id_, name in heads]))
        await self.deliver(self.open())
        for item_id, name in heads:
            with self.subTest(name=name):
                await self.deliver(self.headwear_catalog(item_id),
                                   *(self.item_slot("ARMOR", slot, None) for slot in range(4)))
                entry, = self.bot.creative_catalog.entries
                self.assertEqual(entry.item.name, name)
                for slot in (1, 2, 3):
                    with self.assertRaisesRegex(ValueError, "not supported"):
                        await self.bot.equip_creative_armor(entry, slot, replace=True)
                self.assertTrue(self.transport.sent.empty())
                pending = self.start(self.bot.equip_creative_armor(entry, 0))
                request = await self.request()
                craft, place = request.actions
                self.assertIsInstance(craft, b.ItemStackRequestCereal.CraftCreativeActionData)
                self.assertIsInstance(place, b.ItemStackRequestCereal.PlaceActionData)
                self.assertEqual((craft.creative_item_net_id, place.destination.slot), (entry.net_id, 0))
                await self.deliver(self.success(request))
                self.assertEqual((await pending).result.name, "SUCCESS")
                self.assertEqual(self.bot.armor_slots[0].id, item_id)
                with self.assertRaisesRegex(ValueError, "fully observed single helmet or standard headwear"):
                    await self.bot.equip_creative_armor(entry, 0, replace=True)
                self.assertTrue(self.transport.sent.empty())

    async def test_headwear_rejects_legacy_custom_and_stale_catalog_entries(self):
        item_id = -967
        await self.join(self.mode.CREATIVE)
        await self.deliver(self.open(), self.item_slot("ARMOR", 0, None))
        for name, descriptor_data in (
            ("minecraft:skull", bytes(10)),
            ("custom:player_head", bytes(10)),
            ("minecraft:zombie_villager_head", bytes(10)),
            ("minecraft:player_head", _CATALOG_NBT),
        ):
            with self.subTest(name=name, data=descriptor_data):
                await self.deliver(self.registry(item_id, name), self.headwear_catalog(item_id, data=descriptor_data))
                entry, = self.bot.creative_catalog.entries
                self.assertEqual((entry.item.name, entry.item.user_data_buffer), (name, descriptor_data))
                with self.assertRaisesRegex(ValueError, "not supported"):
                    await self.bot.equip_creative_armor(entry, 0)
        await self.deliver(self.headwear_catalog(item_id))
        stale, = self.bot.creative_catalog.entries
        await self.deliver(self.headwear_catalog(item_id))
        with self.assertRaisesRegex(ValueError, "current creative catalog"):
            await self.bot.equip_creative_armor(stale, 0)
        self.assertTrue(self.transport.sent.empty())

    def headwear_slot(self, item_id, net_id, *, data=bytes(10)):
        b = self.b
        item = b.SerializedNetworkItemStackDescriptor(
            id=item_id, stack_size=1, aux_value=0, block_runtime_id=1460883779,
            net_id_variant=net_id, user_data_buffer=data,
        )
        return b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=0, item=item)

    async def replacement_headwear(self, item_id):
        b = self.b
        names = {
            -155: "minecraft:carved_pumpkin", -970: "minecraft:piglin_head", 144: "minecraft:skeleton_skull",
            7: "minecraft:iron_helmet", 718: "minecraft:skull",
        }
        registry = b.ItemRegistryPacket(items=[b.ItemData(id=id_, name=name) for id_, name in names.items()])
        await self.join(self.mode.CREATIVE, self.headwear_catalog(item_id), registry)
        await self.deliver(self.open())
        entry, = self.bot.creative_catalog.entries
        return entry

    async def test_replace_standard_headwear_requires_a_known_single_helmet_or_head(self):
        skull = await self.replacement_headwear(144)
        for prior in (self.armor(81), self.headwear_slot(718, 80), self.headwear_slot(-970, None),
                      self.headwear_slot(-970, 80, data=_OLD_NBT)):
            await self.deliver(prior)
            with self.assertRaisesRegex(ValueError, "fully observed single helmet or standard headwear"):
                await self.bot.equip_creative_armor(skull, 0, replace=True)
        await self.deliver(self.armor(80, item_id=7))
        with self.assertRaisesRegex(ValueError, "observed empty"):
            await self.bot.equip_creative_armor(skull, 0)
        self.assertTrue(self.transport.sent.empty())

        pending = self.start(self.bot.equip_creative_armor(skull, 0, replace=True))
        request = await self.request()
        self.assert_destroy(request, 80, catalog_id=skull.net_id)
        await self.deliver(self.headwear_slot(144, 82), self.success(request, net_id=82))
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertEqual((self.bot.armor_slots[0].id, self.bot.armor_slots[0].net_id_variant), (144, 82))
        self.assertTrue(self.transport.sent.empty())

    async def test_headwear_replacement_checks_the_old_stack_at_write(self):
        pumpkin = await self.replacement_headwear(-155)
        await self.deliver(self.headwear_slot(-970, 80))
        reached, release = self.pause_request()
        pending = self.start(self.bot.equip_creative_armor(pumpkin, 0, replace=True))
        await asyncio.wait_for(reached.wait(), 1)
        await self.deliver(self.headwear_slot(144, 81))
        release.set()
        with self.assertRaisesRegex(RuntimeError, "changed before submission"):
            await pending
        self.assertEqual(self.bot.armor_slots[0].net_id_variant, 81)
        self.assertTrue(self.transport.sent.empty())

    async def test_occupied_requires_explicit_opt_in_and_a_known_single_stack(self):
        entry = await self.ready()
        for options in ({}, {"replace": False}, {"replace": 1}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                await self.bot.equip_creative_armor(entry, 0, **options)
        for invalid in (self.armor(None), self.armor(0), self.armor(80, count=2)):
            await self.deliver(invalid)
            with self.assertRaisesRegex(ValueError, "observed single"):
                await self.bot.equip_creative_armor(entry, 0, replace=True)
        await self.deliver(self.b.InventoryContentPacket(inventory_id=self.b.ContainerID.ARMOR, slots=[]))
        with self.assertRaisesRegex(ValueError, "observed single"):
            await self.bot.equip_creative_armor(entry, 0, replace=True)
        self.assertTrue(self.transport.sent.empty())

    async def test_same_name_replacement_does_not_carry_old_damage_or_aux(self):
        entry = await self.ready(old_id=7)
        original = self.bot.armor_slots[0]
        pending = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
        request = await self.request()
        self.assert_destroy(request, 80)
        self.assertNotIn(0, self.bot.armor_slots)
        await self.deliver(self.catalog(data=_CATALOG_NBT))
        await self.deliver(self.success(request))
        verdict = await pending
        self.assertEqual((verdict.result.name, verdict.client_request_id.raw_id),
                         ("SUCCESS", request.client_request_id.raw_id))
        item = self.bot.armor_slots[0]
        self.assertEqual((original.id, original.aux_value, original.user_data_buffer), (7, 3, _OLD_NBT))
        self.assertEqual((item.id, item.stack_size, item.net_id_variant, item.aux_value, item.user_data_buffer),
                         (7, 1, 156, entry.item.aux_value, _CATALOG_NBT))
        self.assertTrue(self.transport.sent.empty())

    async def test_newer_full_armor_report_wins_over_receipt(self):
        entry = await self.ready()
        for report in (
            self.armor(156, item_id=7, aux=12, data=_SERVER_NBT),
            self.armor(80),
            self.item_slot("ARMOR", 0, None),
            self.b.InventoryContentPacket(inventory_id=self.b.ContainerID.ARMOR, slots=[]),
        ):
            await self.deliver(self.armor(80))
            pending = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
            request = await self.request()
            await self.deliver(report)
            observed = self.bot.armor_slots.get(0)
            await self.deliver(self.success(request))
            self.assertEqual((await pending).result.name, "SUCCESS")
            self.assertIs(self.bot.armor_slots.get(0), observed)

    async def test_write_rechecks_metadata_catalog_mode_and_window(self):
        b = self.b
        for reports, error in (
            (lambda: self.armor(80, data=_SERVER_NBT), RuntimeError),
            (lambda: self.armor(80, aux=5), RuntimeError),
            (lambda: self.registry(7, "custom:diamond_helmet"), ValueError),
            (lambda: self.catalog(data=_CATALOG_NBT), ValueError),
            (lambda: b.SetPlayerGameTypePacket(player_game_type=self.mode.SURVIVAL), PermissionError),
            (self.open, RuntimeError),
        ):
            entry = await self.ready()
            reached, release = self.pause_request()
            replacing = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
            await asyncio.wait_for(reached.wait(), 1)
            await self.deliver(reports())
            preserved = self.bot.armor_slots[0]
            release.set()
            with self.assertRaises(error):
                await replacing
            self.assertIs(self.bot.armor_slots[0], preserved)
            self.assertTrue(self.transport.sent.empty())
            await self.bot.close()

    async def test_uncertain_receipts_require_a_new_observation_before_regular_or_creative_writes(self):
        entry = await self.ready()
        events = []
        self.bot.subscribe_equipment_slot_changes(events.append, slot="head")
        good = (_ARMOR, 0, 0, 1, 156, None)
        for groups, status, duplicate in (
            ((), "SUCCESS", False),
            ((("HOTBAR_CONTAINER", 0, 0, 1, 156, None),), "SUCCESS", False),
            (((_ARMOR, 0, 1, 1, 156, None),), "SUCCESS", False),
            (((_ARMOR, 1, 0, 1, 156, None),), "SUCCESS", False),
            (((_ARMOR, 0, 0, 1, 80, None),), "SUCCESS", False),
            (((_ARMOR, 0, 0, 2, 156, None),), "SUCCESS", False),
            (((_ARMOR, 0, 0, 1, 156, 9),), "SUCCESS", False),
            ((good, good), "SUCCESS", False),
            ((), "ERROR", False),
            ((good,), "SUCCESS", True),
        ):
            with self.subTest(groups=groups, status=status, duplicate=duplicate):
                await self.deliver(self.armor(80))
                pending = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
                request = await self.request()
                self.assert_destroy(request, 80)
                self.assertFalse(events)
                await self.deliver(self.receipt(request, *groups, result=status, duplicate=duplicate))
                if duplicate:
                    with self.assertRaisesRegex(ValueError, "duplicate verdict"):
                        await pending
                else:
                    verdict = await pending
                    self.assertEqual((verdict.result.name, verdict.client_request_id.raw_id),
                                     (status, request.client_request_id.raw_id))
                self.assertNotIn(0, self.bot.armor_slots)
                self.assertFalse(events)
                with self.assertRaisesRegex(ValueError, "observed single"):
                    await self.bot.equip_creative_armor(entry, 0, replace=True)
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    await self.bot.equip_armor(1, 0)
                self.assertTrue(self.transport.sent.empty())
        await self.deliver(self.armor(81))
        retry = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
        request = await self.request()
        self.assert_destroy(request, 81)
        await self.deliver(self.success(request))
        self.assertEqual((await retry).result.name, "SUCCESS")
        self.assertEqual([(event.before.net_id, event.after.net_id) for event in events], [(80, 81), (81, 156)])

    async def test_changed_catalog_while_in_flight_cannot_confirm_old_descriptor(self):
        entry = await self.ready()
        pending = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
        request = await self.request()
        await self.deliver(self.catalog(data=_SERVER_NBT), self.catalog(data=_CATALOG_NBT))
        await self.deliver(self.success(request))
        self.assertEqual((await pending).result.name, "SUCCESS")
        self.assertNotIn(0, self.bot.armor_slots)
        self.assertTrue(self.transport.sent.empty())

    async def test_cancellation_before_write_keeps_the_observed_stack(self):
        entry = await self.ready()
        original = self.bot.armor_slots[0]
        reached, release = self.pause_request()
        pending = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
        await asyncio.wait_for(reached.wait(), 1)
        await self.cancel(pending)
        release.set()
        self.assertTrue(self.transport.sent.empty())
        self.assertIs(self.bot.armor_slots[0], original)

    async def test_cancelled_sent_request_holds_the_slot_and_can_settle_once(self):
        entry = await self.ready()
        replacing = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
        request = await self.request()
        await self.cancel(replacing)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            await self.bot.equip_armor(1, 0)
        self.assertTrue(self.transport.sent.empty())
        await self.deliver(self.success(request))
        successful = self.bot.armor_slots[0]
        self.assertEqual(successful.net_id_variant, 156)
        await self.deliver(self.success(request))
        self.assertIs(self.bot.armor_slots[0], successful)

    async def test_invalid_armor_timeout_does_not_start_or_register_a_request(self):
        for timeout in ("15", 1 + 0j):
            with self.subTest(timeout=timeout):
                entry = await self.ready()
                inventory = self.bot._inventory
                observed = self.bot.armor_slots[0]
                try:
                    with self.assertRaises(TypeError):
                        await self.bot.equip_creative_armor(entry, 0, replace=True, timeout=timeout)
                    await self.deliver()
                    self.assertEqual((self.transport.sent.qsize(), len(inventory._pending_requests)), (0, 0))
                    self.assertFalse(inventory._request_sends)
                    self.assertIs(self.bot.armor_slots[0], observed)
                finally:
                    await self.bot.close()

    async def test_armor_timeout_accepts_asyncio_delay_values_and_returns_the_verdict(self):
        entry = await self.ready()
        for timeout in (None, 1, 1.0, True, Fraction(3, 2)):
            with self.subTest(timeout=timeout):
                await self.deliver(self.armor(80))
                equipping = self.start(self.bot.equip_creative_armor(entry, 0, replace=True, timeout=timeout))
                request = await self.request()
                self.assert_destroy(request, 80)
                await self.deliver(self.success(request))
                verdict = await equipping
                self.assertEqual((verdict.result.name, verdict.client_request_id), ("SUCCESS", request.client_request_id))
                self.assertEqual(self.bot.armor_slots[0].net_id_variant, 156)

    async def test_sent_armor_request_can_settle_after_its_deadline(self):
        entry = await self.ready()
        inventory = self.bot._inventory
        for timeout in (False, 0, -1, 0.2):
            with self.subTest(timeout=timeout):
                await self.deliver(self.armor(80))
                equipping = self.start(self.bot.equip_creative_armor(entry, 0, replace=True, timeout=timeout))
                request = await self.request()
                self.assert_destroy(request, 80)
                with self.assertRaises(TimeoutError):
                    await equipping
                request_id = request.client_request_id.raw_id
                self.assertTrue(inventory._pending_requests[request_id].submitted)
                self.assertNotIn(0, self.bot.armor_slots)
                await self.deliver(self.success(request))
                self.assertEqual(self.bot.armor_slots[0].net_id_variant, 156)
                self.assertNotIn(request_id, inventory._pending_requests)
                self.assertTrue(self.transport.sent.empty())

    async def test_queued_inventory_request_ignores_its_unused_timeout(self):
        await self.ready()
        inventory = self.bot._inventory
        for timeout in ("15", 1 + 0j):
            with self.subTest(timeout=timeout):
                await self.deliver(self.item_slot("INVENTORY", 1, 47))
                request_id = await inventory.drop_item(1, timeout=timeout, _queued=True)
                self.assertIsNone(inventory._qa_response(request_id))
                request = await self.request()
                self.assertEqual(request.client_request_id.raw_id, request_id)
                await self.deliver(self.receipt(request, ("HOTBAR_CONTAINER", 1, 1, 0, None, None)))
                self.assertEqual(inventory._qa_response(request_id).result.name, "SUCCESS")
                self.assertFalse(self.bot.inventory_slots[1].id)

    async def test_cancelled_sent_request_cannot_authorize_another_window(self):
        entry = await self.ready()
        for fresh_report in (False, True):
            await self.deliver(self.armor(80))
            replacing = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
            request = await self.request()
            await self.cancel(replacing)
            old_window = self.bot.open_window
            await self.deliver(self.close(), self.open())
            self.assertIsNot(self.bot.open_window, old_window)
            self.assertEqual(self.bot.open_window.container_id, old_window.container_id)
            if fresh_report:
                await self.deliver(self.armor(81, aux=12, data=_SERVER_NBT))
                with self.assertRaisesRegex(RuntimeError, "in flight"):
                    await self.bot.equip_armor(1, 0)
                self.assertTrue(self.transport.sent.empty())
            newer = self.bot.armor_slots.get(0)
            await self.deliver(self.success(request))
            self.assertIs(self.bot.armor_slots.get(0), newer)
            if not fresh_report:
                with self.assertRaisesRegex(ValueError, "observed single"):
                    await self.bot.equip_creative_armor(entry, 0, replace=True)
                self.assertTrue(self.transport.sent.empty())
        retry = self.start(self.bot.equip_creative_armor(entry, 0, replace=True))
        request = await self.request()
        self.assert_destroy(request, 81)
        await self.deliver(self.success(request))
        self.assertEqual((await retry).result.name, "SUCCESS")

    async def test_protocol_2193_keeps_empty_iron_only(self):
        self.bot = Bot("LegacyArmor", protocol=2193)
        self.addAsyncCleanup(self.bot.close)
        self.b = self.bot.protocol.binding
        self.mode = self.b.GameType
        entry = await self.ready(name="minecraft:iron_helmet")
        with self.assertRaisesRegex(ValueError, "observed empty"):
            await self.bot.equip_creative_armor(entry, 0, replace=True)
        await self.deliver(self.item_slot("ARMOR", 0, None), self.registry(7, "minecraft:diamond_helmet"))
        with self.assertRaisesRegex(ValueError, "not supported"):
            await self.bot.equip_creative_armor(self.bot.creative_catalog.entries[0], 0)
        self.assertTrue(self.transport.sent.empty())
        await self.deliver(self.registry(7, "minecraft:iron_helmet"))
        equipping = self.start(self.bot.equip_creative_armor(self.bot.creative_catalog.entries[0], 0))
        request = await self.request()
        self.assertEqual([type(action).__name__ for action in request.actions], ["CraftCreativeActionData", "PlaceActionData"])
        await self.deliver(self.success(request))
        self.assertEqual((await equipping).result.name, "SUCCESS")
