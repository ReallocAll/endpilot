"""A pickup window binds observed drop appearances to this player's Takes."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import ObservedPickup, PickupWindow
from endpilot._run_scope import RunSubscriptionScope
from endpilot.entity_state import EntityState, ItemPickup
import test_public_wire_receipts as core


class PickupWindowContract(IsolatedAsyncioTestCase):
    bot, peer, connect, applied, drop, slot = (
        core.CoreContracts.bot, core.CoreContracts.peer, core.CoreContracts.connect,
        core.CoreContracts.applied, core.CoreContracts.drop, core.CoreContracts.slot,
    )

    async def fixture(self, protocol=2259):
        bot = self.bot(protocol=protocol)
        wire = self.peer(bot)
        self.b = wire.protocol.binding
        await self.connect(bot, wire)
        return bot, wire

    async def take(self, bot, wire, runtime, collector=core.PLAYER):
        await self.applied(bot, wire, self.b.TakeItemActorPacket(item_id=runtime, actor_id=collector))

    async def inventory_baseline(self, bot, wire):
        b = self.b
        await self.applied(bot, wire, b.InventoryContentPacket(
            inventory_id=b.ContainerID.INVENTORY,
            slots=[b.SerializedNetworkItemStackDescriptor() for _ in range(36)],
        ))

    async def test_appearance_then_own_take_is_ordered_without_inventory(self):
        bot, wire = await self.fixture()
        received = []
        stop = bot.subscribe_item_pickups(received.append)
        try:
            with PickupWindow(bot, core.DIRT) as window:
                self.assertEqual(window.read(), ())
                await self.applied(bot, wire, self.drop(191), self.drop(192))
                first, second = sorted(bot.observed_drops, key=lambda item: item.runtime_id)
                self.assertIsInstance(first, EntityState)
                await self.take(bot, wire, 192)
                await self.take(bot, wire, 191)
                result = window.read()
                self.assertEqual(len(result), 2)
                self.assertTrue(all(isinstance(entry, ObservedPickup) for entry in result))
                self.assertTrue(result[0].appearance.same_actor(second))
                self.assertTrue(result[1].appearance.same_actor(first))
                self.assertIsInstance(result[0].take, ItemPickup)
                self.assertIs(result[0].take, received[0])
                self.assertIs(result[1].take, received[1])
                self.assertEqual(bot.inventory_count(core.DIRT), 0)
                with self.assertRaises(RuntimeError):
                    window.read_settled()
            self.assertIsNone(window.read())
            window.close()
        finally:
            stop()

    async def test_multiple_takes_settle_together_only_after_the_receive_batch(self):
        bot, wire = await self.fixture()
        await self.inventory_baseline(bot, wire)
        b = self.b
        with PickupWindow(bot, core.DIRT, track_inventory=True) as window:
            self.assertEqual(window.read_settled(), ())
            await self.applied(bot, wire, self.drop(191), self.drop(192), self.drop(193))
            during_batch = []

            def observe(raw):
                if raw.packet_id in (b.TakeItemActorPacket.ID, b.InventorySlotPacket.ID):
                    during_batch.append(window.read_settled())

            stop = bot.packets.subscribe_raw(observe)
            try:
                await self.applied(
                    bot, wire,
                    b.TakeItemActorPacket(item_id=192, actor_id=core.PLAYER),
                    b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER),
                    self.slot(core.DIRT, 2),
                )
            finally:
                stop()
            self.assertEqual(during_batch, [(), (), ()])
            matched = window.read()
            self.assertEqual([row.take.item_runtime_id for row in matched], [192, 191])
            self.assertEqual(window.read_settled(), matched)

            await self.applied(
                bot, wire, b.TakeItemActorPacket(item_id=193, actor_id=core.PLAYER),
                self.slot(core.DIRT, 5),
            )
            self.assertEqual([row.take.item_runtime_id for row in window.read()], [192, 191, 193])
            self.assertEqual(bot.inventory_count(core.DIRT), 5)
            self.assertEqual(window.read_settled(), matched)
        self.assertIsNone(window.read_settled())

    async def test_transient_balance_inside_one_batch_cannot_settle(self):
        bot, wire = await self.fixture()
        await self.inventory_baseline(bot, wire)
        b = self.b
        with PickupWindow(bot, core.DIRT, track_inventory=True) as window:
            await self.applied(bot, wire, self.drop(191))
            await self.applied(bot, wire, b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER),
                               self.slot(core.DIRT, 1), self.slot(core.DIRT, 3))
            self.assertEqual(len(window.read()), 1)
            self.assertEqual(window.read_settled(), ())

    async def test_inventory_before_take_must_match_its_exact_count(self):
        for amount in (1, 3):
            with self.subTest(amount=amount):
                bot, wire = await self.fixture()
                await self.inventory_baseline(bot, wire)
                with PickupWindow(bot, core.DIRT, track_inventory=True) as window:
                    await self.applied(bot, wire, self.drop(191), self.slot(core.DIRT, amount))
                    self.assertEqual(window.read_settled(), ())
                    await self.take(bot, wire, 191)
                    observed = window.read()
                    self.assertEqual(len(observed), 1)
                    self.assertEqual(window.read_settled(), observed if amount == 1 else ())
                    await self.take(bot, wire, 191)
                    self.assertIsNone(window.read_settled())

    async def test_moving_item_keeps_its_original_position(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                bot, wire = await self.fixture(protocol)
                b = self.b
                with PickupWindow(bot, core.DIRT) as window:
                    start = (1.5, 100.125, 3.5)
                    move = b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
                        runtime_id=191, header=1, pos=b.Vec3(x=2.5, y=98.125, z=3.5)))
                    await self.applied(bot, wire, self.drop(191, position=start), move)
                    await self.take(bot, wire, 191)
                    pickup, = window.read()
                    self.assertEqual(pickup.appearance.position, start)
                    self.assertEqual(pickup.take.item.position, (2.5, 98.125, 3.5))
                    self.assertTrue(pickup.appearance.same_actor(pickup.take.item))

    async def test_unknown_duplicate_and_preexisting_own_takes_invalidate(self):
        for mode in ("unknown", "duplicate", "preexisting"):
            with self.subTest(mode=mode):
                bot, wire = await self.fixture()
                if mode == "preexisting":
                    await self.applied(bot, wire, self.drop(191))
                with PickupWindow(bot, core.DIRT) as window:
                    if mode == "duplicate":
                        await self.applied(bot, wire, self.drop(191))
                    await self.take(bot, wire, 191)
                    if mode == "duplicate":
                        self.assertEqual(len(window.read()), 1)
                        await self.take(bot, wire, 191)
                    self.assertIsNone(window.read())

    async def test_foreign_and_known_other_item_do_not_invalidate(self):
        bot, wire = await self.fixture()
        with PickupWindow(bot, core.DIRT) as window:
            other = self.drop(192)
            other.item = self.b.SerializedNetworkItemStackDescriptor(id=core.DIRT + 1, stack_size=1)
            await self.applied(bot, wire, self.drop(191), other)
            await self.take(bot, wire, 191, collector=42)
            await self.take(bot, wire, 192)
            self.assertEqual(window.read(), ())
            await self.applied(bot, wire, self.drop(193))
            await self.take(bot, wire, 193)
            result = window.read()
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].take.item_runtime_id, 193)

    async def test_reused_identity_and_changed_stack_do_not_bind(self):
        for mode in ("reuse", "stack"):
            with self.subTest(mode=mode):
                bot, wire = await self.fixture()
                with PickupWindow(bot, core.DIRT) as window:
                    original = self.drop(191)
                    await self.applied(bot, wire, original)
                    if mode == "reuse":
                        replacement = self.drop(191)
                        replacement.id += 1
                        await self.applied(bot, wire, self.b.RemoveActorPacket(entity_id=original.id), replacement)
                    else:
                        replacement = self.drop(191)
                        replacement.item = self.b.SerializedNetworkItemStackDescriptor(id=core.DIRT, stack_size=2)
                        await self.applied(bot, wire, replacement)
                    await self.take(bot, wire, 191)
                    self.assertIsNone(window.read())

    async def test_dimension_disconnect_and_close_end_window(self):
        for mode in ("dimension", "disconnect", "close"):
            with self.subTest(mode=mode):
                bot, wire = await self.fixture()
                b = self.b
                with PickupWindow(bot, core.DIRT) as window:
                    if mode == "dimension":
                        await self.applied(bot, wire, b.ChangeDimensionPacket(
                            dimension_id=1, pos=b.Vec3(x=0, y=64, z=0)), b.PlayerActionPacket(
                            runtime_id=core.PLAYER, action=b.PlayerActionType.CHANGE_DIMENSION_ACK))
                    elif mode == "disconnect":
                        ended = asyncio.create_task(bot.wait_for_session_end(timeout=1))
                        wire.emit(b.DisconnectPacket())
                        await ended
                    else:
                        window.close()
                    self.assertIsNone(window.read())
                    window.close()

    async def test_run_cleanup_invalidates_retained_observation(self):
        bot, wire = await self.fixture()
        scope = RunSubscriptionScope(object())
        with scope.active():
            window = PickupWindow(bot, core.DIRT)
        await self.applied(bot, wire, self.drop(191))
        await self.take(bot, wire, 191)
        self.assertEqual(len(window.read()), 1)
        scope.close()
        self.assertIsNone(window.read())
        window.close()

    async def test_subscription_failure_releases_prior_subscription(self):
        bot, _ = await self.fixture()
        removed = []
        subscribe = bot.subscribe_entity_lifecycle

        def first(callback):
            unsubscribe = subscribe(callback)
            def close():
                removed.append(True)
                unsubscribe()
            return close

        with patch.object(bot, "subscribe_entity_lifecycle", side_effect=first), patch.object(
            bot, "subscribe_item_pickups", side_effect=RuntimeError("subscription failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "subscription failed"):
                with PickupWindow(bot, core.DIRT):
                    pass
        self.assertEqual(removed, [True])
