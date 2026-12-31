"""Pickup inventory attribution through a local typed SDK peer."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import PickupGain, PickupInventory
from endpilot.entity_state import ItemPickup
import test_public_wire_receipts as core


class PickupInventoryContract(IsolatedAsyncioTestCase):
    bot, peer, connect, applied, slot, drop = (
        core.CoreContracts.bot, core.CoreContracts.peer, core.CoreContracts.connect,
        core.CoreContracts.applied, core.CoreContracts.slot, core.CoreContracts.drop,
    )

    async def fixture(self, *, slots=36):
        bot = self.bot(protocol=2259)
        wire = self.peer(bot)
        self.b = wire.protocol.binding
        await self.connect(bot, wire)
        b = self.b
        await self.applied(bot, wire, b.InventoryContentPacket(
            inventory_id=b.ContainerID.INVENTORY,
            slots=[b.SerializedNetworkItemStackDescriptor() for _ in range(slots)],
        ))
        return bot, wire

    async def take(self, bot, wire, runtime=191, *, collector=core.PLAYER, known=True):
        events = []
        stop = bot.subscribe_item_pickups(events.append)
        try:
            if known:
                await self.applied(bot, wire, self.drop(runtime))
            await self.applied(bot, wire, self.b.TakeItemActorPacket(item_id=runtime, actor_id=collector))
        finally:
            stop()
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], ItemPickup)
        return events[0]

    async def test_take_and_inventory_in_either_order(self):
        for inventory_first in (False, True):
            with self.subTest(inventory_first=inventory_first):
                bot, wire = await self.fixture()
                changes, closed = [], []
                with PickupInventory(bot, core.DIRT, on_change=changes.append,
                                     on_close=lambda: closed.append(True)) as obs:
                    self.assertFalse(obs.invalid)
                    self.assertTrue(obs.empty)
                    if inventory_first:
                        await self.applied(bot, wire, self.slot(core.DIRT, 1))
                    take = await self.take(bot, wire)
                    if not inventory_first:
                        await self.applied(bot, wire, self.slot(core.DIRT, 1))
                    self.assertEqual(changes, [None, take] if inventory_first else [take, None])
                    result = obs.read((take,))
                    self.assertEqual(len(result), 1)
                    self.assertIsInstance(result[0], PickupGain)
                    self.assertIs(result[0].take, take)
                    self.assertEqual((result[0].before, result[0].after), (0, 1))
                    self.assertTrue(obs.empty)
                    self.assertEqual(obs.read((take,)), ())
                obs.close()
                self.assertEqual(closed, [])

    async def test_wait_matches_the_buffered_take_without_consuming_the_batch(self):
        bot, wire = await self.fixture()
        with PickupInventory(bot, core.DIRT, max_pending=2) as obs:
            await self.applied(bot, wire, self.slot(core.DIRT, 1))
            first = await self.take(bot, wire, 191)
            self.assertEqual(await obs.wait_for_gain(first), PickupGain(first, 0, 1))
            second = await self.take(bot, wire, 192)
            self.assertIsNone(await obs.wait_for_gain(replace(second)))
            with self.assertRaises(TimeoutError):
                await obs.wait_for_gain(second, timeout=0)
            waiting = asyncio.create_task(obs.wait_for_gain(second, timeout=1))
            await asyncio.sleep(0)
            self.assertFalse(waiting.done())
            await self.applied(bot, wire, self.slot(core.DIRT, 2))
            self.assertEqual(await waiting, PickupGain(second, 1, 2))
            self.assertEqual(obs.read((first, second), required=second, interval=(0, 2)),
                             (PickupGain(first, 0, 1), PickupGain(second, 1, 2)))
            self.assertIsNone(await obs.wait_for_gain(second))

    async def test_shutdown_and_ambiguity_wake_a_pending_wait(self):
        for close in (False, True):
            bot, wire = await self.fixture()
            with PickupInventory(bot, core.DIRT, max_pending=2) as obs:
                take = await self.take(bot, wire)
                waiting = asyncio.create_task(obs.wait_for_gain(take, timeout=1))
                await asyncio.sleep(0)
                if close:
                    obs.close()
                else:
                    await self.take(bot, wire, 192)
                self.assertIsNone(await waiting)
                self.assertTrue(obs.invalid)

    async def test_identity_and_required_interval_do_not_consume_on_mismatch(self):
        bot, wire = await self.fixture()
        with PickupInventory(bot, core.DIRT) as obs:
            take = await self.take(bot, wire)
            await self.applied(bot, wire, self.slot(core.DIRT, 1))
            equal_but_distinct = replace(take)
            self.assertEqual(equal_but_distinct, take)
            self.assertIsNot(equal_but_distinct, take)
            self.assertEqual(obs.read((equal_but_distinct,)), ())
            self.assertIsNone(obs.read((take,), required=equal_but_distinct, interval=(0, 1)))
            self.assertIsNone(obs.read((take,), required=take, interval=(0, 2)))
            gains = obs.read((take,), required=take, interval=(0, 1))
            self.assertIs(gains[0].take, take)
            self.assertEqual((gains[0].before, gains[0].after), (0, 1))
            self.assertTrue(obs.empty)

    async def test_unknown_own_take_and_overflow_invalidate(self):
        for mode in ("unknown", "overflow"):
            with self.subTest(mode=mode):
                bot, wire = await self.fixture()
                with PickupInventory(bot, core.DIRT, max_pending=2) as obs:
                    if mode == "unknown":
                        await self.take(bot, wire, known=False)
                    else:
                        for runtime in (191, 192, 193):
                            await self.take(bot, wire, runtime)
                    self.assertTrue(obs.invalid)
                    self.assertFalse(obs.empty)
                    self.assertIsNone(obs.read(()))

    async def test_required_interval_matches_the_whole_batch(self):
        bot, wire = await self.fixture()
        with PickupInventory(bot, core.DIRT, max_pending=2) as obs:
            first = await self.take(bot, wire, 191)
            await self.applied(bot, wire, self.slot(core.DIRT, 1))
            second = await self.take(bot, wire, 192)
            await self.applied(bot, wire, self.slot(core.DIRT, 2))
            self.assertIsNone(obs.read((first,), required=first, interval=(0, 2)))
            gains = obs.read((first, second), required=second, interval=(0, 2))
            self.assertEqual(len(gains), 2)
            self.assertIs(gains[0].take, first)
            self.assertIs(gains[1].take, second)
            self.assertTrue(obs.empty)

    async def test_another_collector_does_not_invalidate(self):
        bot, wire = await self.fixture()
        with PickupInventory(bot, core.DIRT) as obs:
            other = await self.take(bot, wire, collector=42, known=False)
            self.assertFalse(obs.invalid)
            self.assertTrue(obs.empty)
            self.assertEqual(obs.read((other,)), ())
            await self.take(bot, wire, 192, collector=42)
            own = await self.take(bot, wire, 193)
            await self.applied(bot, wire, self.slot(core.DIRT, 1))
            self.assertIs(obs.read((own,))[0].take, own)

    async def test_slot_failure_and_recovery_break_the_original_interval(self):
        bot, wire = await self.fixture()
        inventory = bot._live.inventory
        with PickupInventory(bot, core.DIRT) as obs:
            first = bot.inventory_observation_epoch
            take = await self.take(bot, wire)
            packet = wire.protocol.encode(self.slot(core.DIRT, 1))
            with patch.object(inventory, "_set_slot", side_effect=ValueError("bad slot")):
                with self.assertRaisesRegex(ValueError, "bad slot"):
                    inventory._on_packet(packet)
            self.assertIsNone(bot.inventory_observation_epoch)
            inventory._on_packet(packet)
            self.assertIsNotNone(bot.inventory_observation_epoch)
            self.assertNotEqual(first, bot.inventory_observation_epoch)
            self.assertTrue(obs.invalid)
            self.assertIsNone(obs.read((take,)))

    async def test_overflow_never_evicts_an_earlier_unread_gain(self):
        bot, wire = await self.fixture()
        with PickupInventory(bot, core.DIRT) as obs:
            first = await self.take(bot, wire)
            await self.applied(bot, wire, self.slot(core.DIRT, 1))
            self.assertFalse(obs.invalid)
            await self.take(bot, wire, 192)
            self.assertTrue(obs.invalid)
            self.assertIsNone(obs.read((first,)))

    async def test_one_two_item_gain_cannot_prove_two_takes(self):
        bot, wire = await self.fixture()
        with PickupInventory(bot, core.DIRT, max_pending=2) as obs:
            first = await self.take(bot, wire, 191)
            second = await self.take(bot, wire, 192)
            await self.applied(bot, wire, self.slot(core.DIRT, 2))
            self.assertIsNone(obs.read((first, second), required=second, interval=(0, 2)))
            self.assertIsNone(obs.read((first, second), required=first, interval=(0, 2)))

    async def test_full_inventory_snapshot_required(self):
        bot, wire = await self.fixture(slots=35)
        with PickupInventory(bot, core.DIRT) as obs:
            self.assertTrue(obs.invalid)
            self.assertFalse(obs.empty)
            self.assertIsNone(obs.read(()))

    async def test_failed_second_subscription_unsubscribes_first(self):
        bot, wire = await self.fixture()
        unsubscribed = []
        subscribe = bot.subscribe_item_pickups

        def first(callback):
            remove = subscribe(callback)
            def unsubscribe():
                unsubscribed.append(True)
                remove()
            return unsubscribe

        with patch.object(bot, "subscribe_item_pickups", side_effect=first), patch.object(
            bot, "subscribe_inventory_changes", side_effect=RuntimeError("subscription failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "subscription failed"):
                with PickupInventory(bot, core.DIRT):
                    pass
        self.assertEqual(unsubscribed, [True])

    async def test_dimension_and_disconnect_close_once(self):
        for mode in ("dimension", "changing", "disconnect"):
            with self.subTest(mode=mode):
                bot, wire = await self.fixture()
                b = self.b
                closed = []
                with PickupInventory(bot, core.DIRT, on_close=lambda: closed.append(True)) as obs:
                    if mode == "changing":
                        await self.applied(bot, wire, b.ChangeDimensionPacket(
                            dimension_id=1, pos=b.Vec3(x=0, y=64, z=0)))
                        self.assertTrue(bot.is_changing_dimension)
                        self.assertIsNone(obs.read(()))
                    elif mode == "dimension":
                        await self.applied(bot, wire, b.ChangeDimensionPacket(
                            dimension_id=1, pos=b.Vec3(x=0, y=64, z=0)), b.PlayerActionPacket(
                            runtime_id=core.PLAYER, action=b.PlayerActionType.CHANGE_DIMENSION_ACK))
                    else:
                        ended = asyncio.create_task(bot.wait_for_session_end(timeout=1))
                        wire.emit(b.DisconnectPacket())
                        await ended
                    self.assertEqual(closed, [True])
                    self.assertTrue(obs.invalid)
                    self.assertFalse(obs.empty)
                    self.assertIsNone(obs.read(()))
                    obs.close()
                    self.assertEqual(closed, [True])
