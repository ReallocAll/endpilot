import asyncio
import unittest

from endpilot.protocol import RawPacket

import test_creative_armor_replace as armor_fixture
import test_creative_inventory as inventory_fixture


class CreativeArmorClearTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = armor_fixture.CreativeArmorReplaceTests.asyncSetUp
    join = armor_fixture.CreativeArmorReplaceTests.join
    deliver = armor_fixture.CreativeArmorReplaceTests.deliver
    open = armor_fixture.CreativeArmorReplaceTests.open
    close = armor_fixture.CreativeArmorReplaceTests.close
    request = armor_fixture.CreativeArmorReplaceTests.request
    armor = armor_fixture.CreativeArmorReplaceTests.armor
    item_slot = armor_fixture.CreativeArmorReplaceTests.item_slot
    receipt = armor_fixture.CreativeArmorReplaceTests.receipt
    start = armor_fixture.CreativeArmorReplaceTests.start
    cancel = staticmethod(armor_fixture.CreativeArmorReplaceTests.cancel)
    pause_request = armor_fixture.CreativeArmorReplaceTests.pause_request
    check_armor_action = inventory_fixture.CreativeInventoryTests.check_armor_action
    transfer_reply = inventory_fixture.CreativeInventoryTests.transfer_reply

    def full_inventory(self):
        return self.b.InventoryContentPacket(
            inventory_id=self.b.ContainerID.INVENTORY,
            slots=[self.item_slot("INVENTORY", index, 50 + index).item for index in range(36)],
        )

    def equipment(self, slot, item, *, actor=42):
        return self.b.MobEquipmentPacket(
            runtime_id=actor, slot=slot, selected_slot=slot, item=item, container_id=self.b.ContainerID.INVENTORY,
        )

    async def setup_slots(self, *, full=False):
        await self.join(self.mode.CREATIVE)
        occupied = [self.full_inventory()] if full else []
        await self.deliver(
            self.open(), self.armor(25), self.armor(26, slot=1), self.item_slot("ARMOR", 2, None),
            self.item_slot("ARMOR", 3, None), self.armor(40, slot=4), self.item_slot("OFFHAND", 0, 99), *occupied,
        )

    def destroy_reply(self, request, slot=0):
        return self.receipt(request, ("ARMOR_CONTAINER", slot, slot, 0, None, None))

    async def cleared(self, request, slot):
        await self.deliver(self.item_slot("ARMOR", slot, None), self.destroy_reply(request, slot))

    async def test_single_slot_validates_inputs_and_needs_a_trustworthy_observation(self):
        await self.join(self.mode.CREATIVE)
        with self.assertRaisesRegex(RuntimeError, "open the player inventory"):
            await self.bot.clear_creative_armor_slot(0)
        await self.deliver(self.open(), self.armor(40, slot=4), self.item_slot("ARMOR", 1, None))
        self.assertIsNone(await self.bot.clear_creative_armor_slot("chest"))
        for invalid in (False, 0.5, -1, 4, "feet "):
            with self.subTest(slot=invalid), self.assertRaises(ValueError):
                await self.bot.clear_creative_armor_slot(invalid)
        for observed in (None, self.armor(None), self.armor(41, count=2)):
            if observed is not None:
                await self.deliver(observed)
            with self.assertRaisesRegex(ValueError, "observed single stack"):
                await self.bot.clear_creative_armor_slot("head")
        self.assertEqual(self.bot.armor_slots[4].net_id_variant, 40)
        self.assertTrue(self.transport.sent.empty())

    async def test_full_inventory_bulk_clears_directly_and_records_each_verdict(self):
        await self.setup_slots(full=True)
        before = self.bot.inventory_slots
        await self.deliver(self.equipment(7, before[7]))
        pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
        for slot, net_id in ((0, 25), (1, 26)):
            request = await self.request()
            action = self.check_armor_action(request, "DestroyActionData", "ARMOR_CONTAINER", slot, net_id)
            self.assertIsNone(action.source.full_container_name.dynamic_id)
            await self.cleared(request, slot)
        result = await pending
        self.assertTrue(result.complete)
        self.assertEqual([row.status for row in result.armor], ["cleared", "cleared", "already_empty", "already_empty"])
        self.assertEqual([row.destroy.action for row in result.armor[:2]], ["destroy_armor", "destroy_armor"])
        self.assertEqual([row.destroy.verdict.client_request_id.raw_id for row in result.armor[:2]], [-1, -3])
        self.assertTrue(all(row.destroy.submitted for row in result.armor[:2]))
        self.assertTrue(all((row.unequip, row.staging_slot, row.staged) == (None, None, None) for row in result.armor))
        self.assertEqual(self.bot.inventory_slots, before)
        self.assertEqual(self.bot.armor_slots[4].net_id_variant, 40)
        self.assertEqual(self.bot.offhand_item.net_id_variant, 99)
        self.assertTrue(self.transport.sent.empty())

    async def test_full_bulk_requires_both_matching_clear_verdict_and_empty_observation(self):
        for event, status in (("no observation", "unconfirmed"), ("wrong receipt", "unconfirmed"), ("reject", "rejected")):
            with self.subTest(event=event):
                await self.setup_slots(full=True)
                pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
                request = await self.request()
                if event == "wrong receipt":
                    await self.deliver(self.item_slot("ARMOR", 0, None), self.destroy_reply(request, 1))
                elif event == "reject":
                    await self.deliver(self.armor(25), self.receipt(request, result="ERROR"))
                else:
                    await self.deliver(self.destroy_reply(request))
                result = await pending
                self.assertFalse(result.complete)
                self.assertEqual([row.status for row in result.armor], [status, "pending", "pending", "pending"])
                self.assertEqual(result.armor[0].destroy.verdict.client_request_id, request.client_request_id)
                if event == "reject":
                    self.assertEqual(self.bot.armor_slots[0].net_id_variant, 25)
                self.assertTrue(self.transport.sent.empty())
                await self.bot.close()

    async def test_full_looking_inventory_with_uncertain_slot_keeps_legacy_error(self):
        await self.setup_slots(full=True)
        # A submitted inventory action means this occupied slot is not dependable.
        removing = self.start(self.bot.destroy_creative_item(35, 1))
        request = await self.request()
        with self.assertRaisesRegex(RuntimeError, "no empty main inventory slot is confirmed") as caught:
            await self.bot.clear_creative_inventory([], include_armor=True)
        self.assertEqual(caught.exception.creative_progress.requests, ())
        self.assertTrue(self.transport.sent.empty())
        await self.deliver(self.receipt(request, result="ERROR"))
        await removing

    async def test_full_inventory_is_rechecked_at_write(self):
        await self.setup_slots(full=True)
        reached, release = self.pause_request()
        pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
        await asyncio.wait_for(reached.wait(), 1)
        await self.deliver(self.item_slot("INVENTORY", 7, None))
        release.set()
        with self.assertRaisesRegex(RuntimeError, "no longer confirmed full") as caught:
            await pending
        progress = caught.exception.creative_progress
        self.assertFalse(progress.requests[0].submitted)
        self.assertIs(progress.requests[0], progress.clear_result.armor[0].destroy)
        self.assertEqual(self.bot.armor_slots[0].net_id_variant, 25)
        self.assertTrue(self.transport.sent.empty())

    async def test_own_equipment_conflicts_block_full_clear_until_fresh_inventory(self):
        for conflict in ("empty", "count", "identity"):
            with self.subTest(conflict=conflict):
                await self.setup_slots(full=True)
                same = self.item_slot("INVENTORY", 7, 57).item
                conflicting = self.item_slot("INVENTORY", 7, {"empty": None, "count": 57, "identity": 97}[conflict]).item
                if conflict == "count":
                    conflicting.stack_size = 2
                await self.deliver(self.equipment(7, conflicting),
                                   self.equipment(8, self.item_slot("INVENTORY", 8, 58).item))
                self.assertEqual(self.bot.inventory_slots[7], same)
                with self.assertRaisesRegex(RuntimeError, "no empty main inventory slot is confirmed") as caught:
                    await self.bot.clear_creative_inventory([], include_armor=True, timeout=.2)
                self.assertEqual(caught.exception.creative_progress.requests, ())
                self.assertTrue(self.transport.sent.empty())

                await self.deliver(self.full_inventory(), self.equipment(7, conflicting, actor=43))
                pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
                request = await self.request()
                self.check_armor_action(request, "DestroyActionData", "ARMOR_CONTAINER", 0, 25)
                await self.deliver(self.receipt(request, result="ERROR"))
                self.assertEqual((await pending).armor[0].status, "rejected")
                self.assertTrue(self.transport.sent.empty())
                await self.bot.close()

    async def test_own_equipment_conflict_at_full_write_then_slot_update_restores_staging(self):
        await self.setup_slots(full=True)
        reached, release = self.pause_request()
        pending = self.start(self.bot.clear_creative_inventory([], include_armor=True, timeout=.5))
        await asyncio.wait_for(reached.wait(), 1)
        empty = self.item_slot("INVENTORY", 7, None)
        await self.deliver(self.equipment(7, empty.item))
        release.set()
        with self.assertRaisesRegex(RuntimeError, "no longer confirmed full") as caught:
            await pending
        self.assertFalse(caught.exception.creative_progress.requests[0].submitted)
        self.assertTrue(self.transport.sent.empty())

        await self.deliver(empty)
        pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
        request = await self.request()
        take = self.check_armor_action(request, "TakeActionData", "ARMOR_CONTAINER", 0, 25)
        self.assertEqual((take.destination.slot, take.destination.net_id_variant), (7, 0))
        await self.deliver(self.receipt(request, result="ERROR"))
        row = (await pending).armor[0]
        self.assertEqual((row.staging_slot, row.status, row.destroy), (7, "rejected", None))
        self.assertTrue(self.transport.sent.empty())

    async def test_equipment_conflict_on_empty_slot_does_not_stage_into_it(self):
        await self.setup_slots(full=True)
        empty = self.item_slot("INVENTORY", 7, None)
        await self.deliver(empty, self.equipment(7, self.item_slot("INVENTORY", 7, 97).item))
        with self.assertRaisesRegex(RuntimeError, "no empty main inventory slot is confirmed"):
            await self.bot.clear_creative_inventory([], include_armor=True, timeout=.2)
        self.assertTrue(self.transport.sent.empty())
        await self.deliver(self.item_slot("INVENTORY", 8, None))
        pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
        request = await self.request()
        take = self.check_armor_action(request, "TakeActionData", "ARMOR_CONTAINER", 0, 25)
        self.assertEqual(take.destination.slot, 8)
        await self.deliver(self.receipt(request, result="ERROR"))
        await pending

    async def test_take_receipt_cannot_hide_newer_conflicting_equipment(self):
        await self.setup_slots(full=True)
        await self.deliver(self.item_slot("INVENTORY", 7, None))
        pending = self.start(self.bot.clear_creative_inventory([], include_armor=True, timeout=.5))
        request = await self.request()
        take = self.check_armor_action(request, "TakeActionData", "ARMOR_CONTAINER", 0, 25)
        self.assertEqual(take.destination.slot, 7)
        await self.deliver(self.equipment(7, self.item_slot("INVENTORY", 7, 97).item), self.transfer_reply(request, slot=7))
        row = (await pending).armor[0]
        self.assertEqual((row.unequip.verdict.result.name, row.destroy, row.staged, row.status),
                         ("SUCCESS", None, "unknown", "unconfirmed"))
        self.assertTrue(self.transport.sent.empty())

    async def test_take_receipt_can_confirm_matching_equipment(self):
        await self.setup_slots(full=True)
        await self.deliver(self.item_slot("INVENTORY", 7, None))
        pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
        take = await self.request()
        await self.deliver(self.equipment(7, self.armor(51).item), self.transfer_reply(take, slot=7))
        destroy = await self.request()
        self.check_armor_action(destroy, "DestroyActionData", "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 7, 51)
        await self.deliver(self.receipt(destroy, result="ERROR"))
        row = (await pending).armor[0]
        self.assertEqual((row.status, row.staged), ("rejected", "confirmed"))
        self.assertTrue(self.transport.sent.empty())

    async def test_equipment_change_at_either_staging_write_prevents_submission(self):
        for stage in ("take", "destroy"):
            with self.subTest(stage=stage):
                await self.setup_slots(full=True)
                empty = self.item_slot("INVENTORY", 7, None)
                await self.deliver(empty)
                pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
                take = await self.request() if stage == "destroy" else None
                reached, release = self.pause_request()
                if take is not None:
                    await self.deliver(self.transfer_reply(take, slot=7))
                await asyncio.wait_for(reached.wait(), 1)
                held = empty.item if stage == "destroy" else self.item_slot("INVENTORY", 7, 97).item
                await self.deliver(self.equipment(7, held))
                release.set()
                with self.assertRaisesRegex(RuntimeError, "transfer.*changed before") as caught:
                    await pending
                progress = caught.exception.creative_progress
                row = progress.clear_result.armor[0]
                self.assertFalse(progress.requests[-1].submitted)
                self.assertEqual(row.status, "unconfirmed")
                if stage == "destroy":
                    self.assertEqual((row.unequip.verdict.result.name, row.staged), ("SUCCESS", "unknown"))
                self.assertTrue(self.transport.sent.empty())
                await self.bot.close()

    async def test_late_main_inventory_verdict_does_not_discard_equipment_conflict(self):
        await self.setup_slots(full=True)
        occupied = self.item_slot("INVENTORY", 7, 57)
        occupied.item.stack_size = 2
        await self.deliver(occupied)
        removing = self.start(self.bot.destroy_creative_item(7, 1))
        request = await self.request()
        await self.deliver(self.equipment(7, self.item_slot("INVENTORY", 7, None).item),
                           self.receipt(request, ("HOTBAR_CONTAINER", 7, 7, 1, 57, None)))
        self.assertEqual((await removing).result.name, "SUCCESS")
        self.assertEqual(self.bot.inventory_slots[7].stack_size, 1)
        with self.assertRaisesRegex(RuntimeError, "no empty main inventory slot is confirmed"):
            await self.bot.clear_creative_inventory([], include_armor=True, timeout=.2)
        self.assertTrue(self.transport.sent.empty())

    async def test_write_checks_window_mode_stack_and_connection(self):
        b = self.b
        for event in ("window", "mode", "stack", "disconnect"):
            with self.subTest(event=event):
                await self.setup_slots()
                reached, release = self.pause_request()
                pending = self.start(self.bot.clear_creative_armor_slot(0))
                await asyncio.wait_for(reached.wait(), 1)
                reports = {
                    "window": (self.close(), self.open()),
                    "mode": (b.SetPlayerGameTypePacket(player_game_type=self.mode.SURVIVAL),
                             b.SetPlayerGameTypePacket(player_game_type=self.mode.CREATIVE)),
                    "stack": (self.armor(31),),
                    "disconnect": (b.DisconnectPacket(),),
                }[event]
                await self.deliver(*reports)
                release.set()
                with self.assertRaisesRegex(RuntimeError if event != "disconnect" else ConnectionError,
                                            "window|mode|stack|connection") as caught:
                    await pending
                self.assertFalse(caught.exception.creative_progress.requests[0].submitted)
                self.assertTrue(self.transport.sent.empty())
                if event == "stack":
                    self.assertEqual(self.bot.armor_slots[0].net_id_variant, 31)
                await self.bot.close()

    async def test_direct_clear_and_survival_armor_requests_reserve_the_same_endpoint(self):
        await self.setup_slots(full=True)
        moving = self.start(self.bot.unequip_armor(0, destination_slot=0))
        exchange = await self.request()
        with self.assertRaisesRegex(RuntimeError, "in flight"):
            await self.bot.clear_creative_armor_slot(0)
        await self.deliver(self.receipt(exchange, result="ERROR"))
        await moving

        destroying = self.start(self.bot.clear_creative_armor_slot(0))
        destroy = await self.request()
        await self.deliver(self.armor(25))
        with self.assertRaisesRegex(RuntimeError, "in flight"):
            await self.bot.equip_armor(0, 0)
        with self.assertRaisesRegex(RuntimeError, "in flight"):
            await self.bot.clear_creative_armor_slot(0)
        await self.cleared(destroy, 0)
        self.assertEqual((await destroying).result.name, "SUCCESS")
        self.assertIsNone(await self.bot.clear_creative_armor_slot(0))
        self.assertTrue(self.transport.sent.empty())

    async def test_bulk_cancel_keeps_prefix_and_late_verdict_disproves_same_old_stack(self):
        await self.setup_slots(full=True)
        pending = self.start(self.bot.clear_creative_inventory([], include_armor=True))
        await self.cleared(await self.request(), 0)
        second = await self.request()
        pending.cancel("intentional")
        with self.assertRaisesRegex(asyncio.CancelledError, "intentional") as caught:
            await pending
        progress = caught.exception.creative_progress
        self.assertEqual([row.status for row in progress.clear_result.armor], ["cleared", "unconfirmed", "pending", "pending"])
        self.assertTrue(progress.requests[1].submitted)
        self.assertIsNone(progress.requests[1].verdict)
        await self.deliver(self.close(), self.open(), self.armor(26, slot=1), self.destroy_reply(second, 1))
        self.assertNotIn(1, self.bot.armor_slots)
        with self.assertRaisesRegex(ValueError, "observed single stack"):
            await self.bot.clear_creative_armor_slot("chest")
        self.assertTrue(self.transport.sent.empty())

    async def test_delayed_verdict_preserves_different_full_observation_after_decode_error(self):
        for identity, preserved in ((25, False), (44, True)):
            with self.subTest(identity=identity):
                await self.setup_slots()
                pending = self.start(self.bot.clear_creative_armor_slot(0))
                request = await self.request()
                await self.deliver(RawPacket(self.b.ItemStackResponsePacket.ID, b""))
                with self.assertRaisesRegex(ValueError, "could not decode item-stack response"):
                    await pending
                await self.deliver(self.armor(identity))
                with self.assertRaisesRegex(RuntimeError, "in flight"):
                    await self.bot.clear_creative_armor_slot(0)
                await self.deliver(self.destroy_reply(request))
                if preserved:
                    self.assertEqual(self.bot.armor_slots[0].net_id_variant, identity)
                else:
                    self.assertNotIn(0, self.bot.armor_slots)
                self.assertTrue(self.transport.sent.empty())
                await self.bot.close()
