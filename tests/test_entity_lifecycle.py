"""Exercise visible entity lifecycles through the native packet reader."""

import asyncio
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import UUID

from bedrock_protocol import DecodeError, nbt

from endpilot import Bot, EntityLifecycleEvent, EntityMetadataUpdate, EntityMetadataValue, HeldItemStack, PaintingSnapshot
from endpilot.entities import EntityState
from endpilot.protocol import RawPacket, write_batch
from test_scheduled_input import ManualClock, Wire


class EntityLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(ManualClock().patch_scheduler())
        self.bot = Bot("LifecycleWatch", protocol=2225)
        self.addAsyncCleanup(self.bot.close)
        self.protocol = self.bot.protocol
        self.b = self.protocol.binding

    async def join(self, *before_spawn):
        b = self.b
        self.wire = Wire(self.protocol)
        self.wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        self.wire.incoming.put_nowait(write_batch(map(self.protocol.encode, (
            b.StartGamePacket(runtime_id=7, entity_id=17),
            *before_spawn,
            b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
        ))))
        with patch("endpilot.transport.nethernet.connect", return_value=self.wire):
            await self.bot.join_nethernet("http://127.0.0.1:19132", timeout=1)

    async def deliver(self, *packets):
        marker = self.b.SetTimePacket(time=23)
        processed = asyncio.create_task(self.bot.packets.wait_for_packet(marker.ID, timeout=1))
        await asyncio.sleep(0)
        self.wire.incoming.put_nowait(write_batch(
            packet if isinstance(packet, RawPacket) else self.protocol.encode(packet)
            for packet in (*packets, marker)
        ))
        await processed

    def actor(self, entity_id=108, runtime_id=8, *, actor_type="minecraft:zombie"):
        b = self.b
        return b.AddActorPacket(entity_id=entity_id, runtime_id=runtime_id, actor_type=actor_type,
                                pos=b.Vec3(x=1.5, y=100, z=2.5))

    def player(self, uuid, runtime_id, entity_id=0):
        b = self.b
        return b.AddPlayerPacket(uuid=uuid, runtime_id=runtime_id, name="Peer",
                                 abilities_data=b.SerializedAbilitiesData(target_player=entity_id))

    def roster_add(self, uuid, entity_id):
        b = self.b
        return b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
            action=b.PlayerListPacketType.ADD, uuid=uuid, id=entity_id, name="Peer",
        )])

    def roster_remove(self, *uuids):
        b = self.b
        return b.PlayerListPacket(entries=[b.PlayerListPacket.RemoveEntry(
            action=b.PlayerListPacketType.REMOVE, uuid=uuid,
        ) for uuid in uuids])

    def item(self):
        b = self.b
        return b.AddItemActorPacket(id=109, runtime_id=9, pos=b.Vec3(x=2, y=3, z=4),
                                    item=b.SerializedNetworkItemStackDescriptor(id=5, stack_size=2))

    def name_metadata(self, label=None, *, filtered=None, other=()):
        b = self.b
        entries = list(other)
        for field, value in ((b.ActorDataIDs.NAME, label), (b.ActorDataIDs.FILTERED_NAME, filtered)):
            if value is not None:
                entries.append(b.DataItemEntry(id=int(field), payload=b.DataItemStringPayload(value=value)))
        return b.SynchedActorData.CopyableDataList(data=entries)

    def name_update(self, runtime_id, label=None, **fields):
        return self.b.SetActorDataPacket(id=runtime_id, packed_items=self.name_metadata(label, **fields))

    async def test_metadata_starts_with_all_spawn_families_and_silent_login_reports(self):
        b = self.b
        self.assertIsNone(self.bot.observed_entity_metadata(8))
        with self.assertRaises(RuntimeError):
            self.bot.subscribe_entity_metadata_updates(lambda _: None)
        cow = self.actor(actor_type="minecraft:cow")
        cow.data = self.name_metadata("spawn")
        await self.join(cow, self.name_update(8, "login update"))
        self.assertEqual(self.bot.observed_entity_metadata(8)[4], EntityMetadataValue(4, "login update"))
        entered, updates = [], []

        def observe_entry(event):
            if event.kind == "entered":
                entered.append((event.entity.runtime_id, self.bot.observed_entity_metadata(event.entity.runtime_id)))

        self.bot.subscribe_entity_lifecycle(observe_entry)
        self.bot.subscribe_entity_metadata_updates(updates.append)
        peer = self.player(UUID(int=10), 10, 110)
        peer.unpack = self.name_metadata("player")
        item = self.item()
        item.data = self.name_metadata("item")
        await self.deliver(self.roster_add(peer.uuid, 110), peer, item,
                           b.AddPaintingPacket(entity_id=111, runtime_id=11, motif="unpacked"),
                           self.player(UUID(int=7), 7, 17))
        self.assertEqual(entered, [(10, {4: EntityMetadataValue(4, "player")}),
                                   (9, {4: EntityMetadataValue(4, "item")}), (11, {})])
        self.assertEqual(updates, [])
        self.assertIsNone(self.bot.observed_entity_metadata(7))
        self.assertIsNone(self.bot.observed_entity_metadata(999))

    async def test_metadata_reports_keep_all_wire_types_order_and_independent_nbt(self):
        b = self.b
        cow = self.actor(actor_type="minecraft:cow")
        cow.data = self.name_metadata("original")
        await self.join(cow)
        initial = self.bot.observed_entity_metadata(8)
        root = nbt.CompoundTag({"child": nbt.CompoundTag({"value": nbt.Int64Tag(2**60 + 3)})})
        cases = (
            (40000, b.DataItemBytePayload(value=42), 42),
            (7, b.DataItemShortPayload(value=300), 300),
            (40002, b.DataItemIntPayload(value=-12345), -12345),
            (40003, b.DataItemFloatPayload(value=1.25), 1.25),
            (4, b.DataItemStringPayload(value="final"), "final"),
            (40005, b.DataItemCompoundTagPayload(value=root), root),
            (40006, b.DataItemPosPayload(value=b.BlockPos(x=-2, y=222, z=3)), (-2, 222, 3)),
            (131, b.DataItemInt64Payload(value=2**60 + 1), 2**60 + 1),
            (40008, b.DataItemVec3Payload(value=b.Vec3(x=-1.5, y=2, z=3.125)), (-1.5, 2.0, 3.125)),
        )
        duplicate = b.DataItemEntry(id=4, payload=b.DataItemStringPayload(value="earlier"))
        entries = [duplicate, *(b.DataItemEntry(id=key, payload=payload) for key, payload, _ in cases)]
        report = b.SetActorDataPacket(id=8, tick=2**42 + 5, packed_items=b.SynchedActorData.CopyableDataList(data=entries))
        seen, scoped = [], []

        def observe(event):
            seen.append((event, self.bot.observed_entities[0], self.bot.observed_entity_metadata(8)))

        self.bot.subscribe_entity_metadata_updates(observe)
        stop = self.bot.subscribe_entity_metadata_updates(scoped.append, runtime_id=8)
        before = len(self.wire.sent)
        malformed = RawPacket(b.SetActorDataPacket.ID, bytes((8, 1, 4, 127)))
        with self.assertRaises(DecodeError):
            self.protocol.decode(malformed)
        with patch.object(asyncio.get_running_loop(), "call_exception_handler"):
            await self.deliver(malformed)
        self.assertEqual(seen, [])
        self.assertIs(self.bot.observed_entity_metadata(8), initial)
        await self.deliver(
            b.SetActorDataPacket(id=7, packed_items=report.packed_items),
            b.SetActorDataPacket(id=99, packed_items=report.packed_items),
            report, report, b.SetActorDataPacket(id=8, tick=9),
        )
        update, current, queried = seen[0]
        self.assertIsInstance(update, EntityMetadataUpdate)
        self.assertIs(update.entity, current)
        self.assertIs(update.metadata, queried)
        self.assertEqual(update.tick, 2**42 + 5)
        self.assertEqual(update.reported_keys, (4, *(key for key, _, _ in cases)))
        self.assertEqual((update.entity.name_tag, update.entity.visible_effects_value), ("final", 2**60 + 1))
        self.assertEqual({key: (item.type_id, item.value) for key, item in update.metadata.items()},
                         {key: (type_id, value) for type_id, (key, _, value) in enumerate(cases)})
        self.assertEqual([event for event, _, _ in seen], scoped)
        self.assertEqual([event.reported_keys for event in scoped], [update.reported_keys, update.reported_keys, ()])
        self.assertEqual([event.tick for event in scoped], [2**42 + 5, 2**42 + 5, 9])
        self.assertEqual(scoped[1].metadata, update.metadata)
        self.assertIs(scoped[2].metadata, scoped[1].metadata)
        self.assertEqual(initial, {4: EntityMetadataValue(4, "original")})

        with self.assertRaises(TypeError):
            update.metadata[4] = update.metadata[7]
        with self.assertRaises(FrozenInstanceError):
            update.metadata[4].type_id = 3
        with self.assertRaises(FrozenInstanceError):
            update.tick = 30
        independent = update.metadata[40005].value
        child = independent["child"]
        child["value"] = nbt.Int64Tag(17)
        independent["child"] = child
        self.assertEqual(update.metadata[40005].value["child"]["value"].value, 2**60 + 3)
        self.assertEqual(self.bot.observed_entity_metadata(8)[40005].value["child"]["value"].value, 2**60 + 3)
        wrapped = EntityMetadataValue(5, root)
        root["child"] = child
        self.assertEqual(wrapped.value["child"]["value"].value, 2**60 + 3)
        stop()
        stop()
        await self.deliver(self.name_update(8, "later"))
        self.assertEqual(len(scoped), 3)
        self.assertEqual(self.bot.observed_entity_metadata(8)[4].value, "later")
        self.assertEqual(update.metadata[4].value, "final")
        self.assertIs(self.bot.observed_entity_metadata(8)[40005], scoped[2].metadata[40005])
        self.assertEqual(len(self.wire.sent), before)

    async def test_metadata_observes_post_commit_player_state_and_rejects_identity_conflicts(self):
        b = self.b
        peer_uuid = UUID(int=10)
        peer = self.player(peer_uuid, 10, 110)
        flags = b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=0))
        peer.unpack = self.name_metadata("peer", other=(flags,))
        await self.join(self.roster_add(peer_uuid, 110), peer)
        broad, scoped = [], []
        self.bot.subscribe_entity_metadata_updates(broad.append)
        self.bot.subscribe_entity_metadata_updates(scoped.append, runtime_id=10)
        received = asyncio.Queue()
        self.bot.subscribe_entity_metadata_updates(received.put_nowait, runtime_id=10)
        crouch = b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=1 << int(b.ActorFlags.SNEAKING)))
        affected = b.DataItemEntry(id=131, payload=b.DataItemInt64Payload(value=3))
        send = asyncio.create_task(self.deliver(self.name_update(10, "changed", other=(crouch, affected))))
        update = await asyncio.wait_for(received.get(), 1)
        await send
        self.assertIs(update.entity, self.bot.observed_entities[0])
        self.assertEqual((update.entity.name_tag, update.entity.sneaking, update.entity.visible_effect_ids),
                         ("changed", True, (1,)))
        self.assertEqual(update.reported_keys, (0, 131, 4))
        self.assertEqual((broad, scoped), ([update], [update]))

        await self.deliver(self.roster_add(peer_uuid, 111), self.name_update(10, "late conflict"))
        self.assertIsNone(self.bot.observed_entity_metadata(10))
        self.assertEqual((broad, scoped), ([update], [update]))
        with self.assertRaises(LookupError):
            self.bot.subscribe_entity_metadata_updates(broad.append, runtime_id=10)
        conflicted = self.player(UUID(int=12), 12, 112)
        conflicted.unpack = self.name_metadata("conflicting spawn")
        await self.deliver(self.roster_add(conflicted.uuid, 113), conflicted, self.name_update(12, "conflicting report"))
        self.assertIsNone(self.bot.observed_entity_metadata(12))
        self.assertEqual(broad, [update])

        restored = self.player(peer_uuid, 10, 111)
        restored.unpack = self.name_metadata("fresh")
        await self.deliver(restored, self.name_update(10, "recovered"))
        self.assertEqual([event.metadata[4].value for event in broad], ["changed", "recovered"])
        self.assertEqual(scoped, [update])
        self.assertEqual(update.metadata[4].value, "changed")

    async def test_metadata_filters_end_on_same_id_replacement_removal_dimension_and_disconnect(self):
        b = self.b
        actor = self.actor()
        actor.data = self.name_metadata("first")
        await self.join(actor)
        broad, scoped = [], []
        self.bot.subscribe_entity_metadata_updates(broad.append)
        self.bot.subscribe_entity_metadata_updates(scoped.append, runtime_id=8)
        await self.deliver(self.name_update(8, "old"), self.actor(), self.name_update(8, "new"))
        self.assertEqual([event.metadata[4].value for event in broad], ["old", "new"])
        self.assertEqual(scoped, broad[:1])
        self.bot.subscribe_entity_metadata_updates(scoped.append, runtime_id=8)
        await self.deliver(b.RemoveActorPacket(entity_id=108), self.name_update(8, "removed"))
        self.assertIsNone(self.bot.observed_entity_metadata(8))
        await self.deliver(self.actor())
        self.assertEqual(self.bot.observed_entity_metadata(8), {})
        self.bot.subscribe_entity_metadata_updates(scoped.append, runtime_id=8)
        await self.deliver(b.ChangeDimensionPacket(dimension_id=1), self.name_update(8, "old dimension"),
                           self.actor(), self.name_update(8, "new dimension"))
        self.assertEqual([event.metadata[4].value for event in broad], ["old", "new", "new dimension"])
        self.assertEqual(scoped, broad[:1])

        await self.deliver(b.DisconnectPacket(), self.name_update(8, "disconnected"))
        self.assertIsNone(self.bot.observed_entity_metadata(8))
        self.assertEqual(len(broad), 3)
        self.assertEqual(broad[0].metadata[4].value, "old")

    async def test_name_tag_edits_apply_to_the_complete_snapshot_and_preserve_sparse_values(self):
        b = self.b
        cow = self.actor(actor_type="minecraft:cow")
        cow.data = self.name_metadata("First", filtered="filtered on spawn")
        await self.join(cow)
        initial, = self.bot.observed_entities
        self.assertEqual((initial.name_tag, initial.name), ("First", None))
        seen = []

        def observe(state):
            current, = self.bot.observed_entities
            self.assertIs(state, current)
            seen.append(state)

        before = tuple(self.wire.sent)
        stop = self.bot.subscribe_entity_name_tag_changes(observe, runtime_id=8)
        waiting = asyncio.create_task(self.bot.wait_for_entity_name_tag_change(runtime_id=8, timeout=1))
        await asyncio.sleep(0)
        effects = b.DataItemEntry(id=int(b.ActorDataIDs.VISIBLE_MOB_EFFECTS), payload=b.DataItemInt64Payload(value=2))
        await self.deliver(self.name_update(8, "Meadow Birch", filtered="ignored", other=(effects,)))
        changed, = seen
        self.assertIs(await waiting, changed)
        self.assertEqual((changed.name_tag, changed.name, changed.visible_effects_value), ("Meadow Birch", None, 2))

        malformed = b.DataItemEntry(id=int(b.ActorDataIDs.NAME), payload=b.DataItemIntPayload(value=5))
        await self.deliver(self.name_update(8, "Meadow Birch"), self.name_update(8, filtered="alternate"),
                           self.name_update(8, other=(malformed,)))
        self.assertEqual(seen, [changed])
        self.assertEqual(self.bot.observed_entities, (changed,))
        self.assertEqual(self.bot.observed_entity_metadata(8)[4], EntityMetadataValue(2, 5))

        await self.deliver(self.name_update(8, ""))
        self.assertEqual([event.name_tag for event in seen], ["Meadow Birch", ""])
        self.assertEqual(self.bot.observed_entities[0].name_tag, "")
        self.assertEqual(initial.name_tag, "First")
        with self.assertRaises(FrozenInstanceError):
            initial.name_tag = "new"
        self.assertEqual(tuple(self.wire.sent), before)
        stop()
        stop()
        await self.deliver(self.name_update(8, "After unsubscribe"))
        self.assertEqual(self.bot.observed_entities[0].name_tag, "After unsubscribe")
        self.assertEqual(len(seen), 2)

    async def test_player_name_tag_is_separate_from_identity_roster_and_filtered_labels(self):
        b = self.b
        uuid = UUID(int=8)
        player = self.player(uuid, 8, 108)
        player.unpack = self.name_metadata("Custom name", filtered="Filtered source")
        roster = b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
            action=b.PlayerListPacketType.ADD, uuid=uuid, id=108, name="Roster name",
        )])
        await self.join(roster, player)
        current, = self.bot.observed_entities
        self.assertEqual((current.name, current.name_tag), ("Peer", "Custom name"))
        self.assertEqual(self.bot.observed_players[0].name, "Roster name")
        seen = []
        self.bot.subscribe_entity_name_tag_changes(seen.append)
        await self.deliver(self.name_update(8, filtered="Changed filter"), self.name_update(8, "New custom name"))
        changed, = seen
        self.assertEqual((changed.name, changed.name_tag), ("Peer", "New custom name"))
        self.assertEqual(self.bot.observed_players[0].name, "Roster name")

    async def test_name_tag_ignores_a_player_spawn_that_conflicts_with_the_existing_roster(self):
        uuid = UUID(int=8)
        player = self.player(uuid, 8, 108)
        player.unpack = self.name_metadata("Conflicting spawn")
        await self.join(self.roster_add(uuid, 109), player, self.actor(220, 9, actor_type="minecraft:cow"))
        peer, cow = self.bot.observed_entities
        self.assertEqual((peer.entity_id, peer.name, peer.name_tag), (109, "Peer", None))
        self.assertEqual((cow.runtime_id, cow.name_tag), (9, None))

        with self.assertRaisesRegex(LookupError, "remote entity is not currently observed"):
            self.bot.subscribe_entity_name_tag_changes(lambda _: None, runtime_id=8)
        with self.assertRaisesRegex(LookupError, "remote entity is not currently observed"):
            await self.bot.wait_for_entity_name_tag_change(runtime_id=8, timeout=1)
        broad, cows = [], []
        self.bot.subscribe_entity_name_tag_changes(broad.append)
        self.bot.subscribe_entity_name_tag_changes(cows.append, runtime_id=9)
        await self.deliver(self.name_update(8, "Conflicting update"), self.name_update(9, "Cow"))
        peer, cow = self.bot.observed_entities
        self.assertEqual((peer.entity_id, peer.name, peer.name_tag), (109, "Peer", None))
        self.assertEqual(cow.name_tag, "Cow")
        self.assertEqual(broad, [cow])
        self.assertEqual(cows, [cow])

    async def test_name_tag_stops_when_a_late_roster_entry_conflicts_with_the_player_spawn(self):
        uuid = UUID(int=8)
        player = self.player(uuid, 8, 108)
        player.unpack = self.name_metadata("Original")
        await self.join(self.roster_add(uuid, 108), player, self.actor(220, 9, actor_type="minecraft:cow"))
        broad, scoped = [], []
        self.bot.subscribe_entity_name_tag_changes(broad.append)
        self.bot.subscribe_entity_name_tag_changes(scoped.append, runtime_id=8)
        change = asyncio.create_task(self.bot.wait_for_entity_name_tag_change(runtime_id=8, timeout=1))
        await asyncio.sleep(0)
        await self.deliver(self.name_update(8, "Original"))
        self.assertFalse(change.done())
        self.assertEqual((broad, scoped), ([], []))
        await self.deliver(self.name_update(8, "Verified"))
        verified = await change
        self.assertEqual(broad, [verified])
        self.assertEqual(scoped, [verified])
        self.assertEqual((verified.entity_id, verified.name, verified.name_tag), (108, "Peer", "Verified"))

        pending = asyncio.create_task(self.bot.wait_for_entity_name_tag_change(runtime_id=8, timeout=1))
        await asyncio.sleep(0)
        await self.deliver(self.roster_add(uuid, 109), self.name_update(8, "Late unconfirmed name"),
                           self.name_update(9, "Cow"))
        with self.assertRaisesRegex(LookupError, "entity is no longer observed"):
            await pending
        peer, cow = self.bot.observed_entities
        self.assertEqual((peer.entity_id, peer.name, peer.name_tag), (109, "Peer", None))
        self.assertEqual(cow.name_tag, "Cow")
        self.assertEqual(broad, [verified, cow])
        self.assertEqual(scoped, [verified])
        with self.assertRaisesRegex(LookupError, "remote entity is not currently observed"):
            self.bot.subscribe_entity_name_tag_changes(scoped.append, runtime_id=8)

        restored = self.player(uuid, 8, 109)
        restored.unpack = self.name_metadata("Confirmed again")
        await self.deliver(restored)
        resumed = []
        self.bot.subscribe_entity_name_tag_changes(resumed.append, runtime_id=8)
        await self.deliver(self.name_update(8, "Restored change"))
        current = next(actor for actor in self.bot.observed_entities if actor.runtime_id == 8)
        self.assertEqual((current.entity_id, current.name, current.name_tag), (109, "Peer", "Restored change"))
        self.assertEqual(broad, [verified, cow, current])
        self.assertEqual(scoped, [verified])
        self.assertEqual(resumed, [current])

    async def test_name_tag_subscriptions_follow_visibility_and_instance_lifetime(self):
        b = self.b
        old = self.actor()
        old.data = self.name_metadata("Old instance")
        with self.assertRaisesRegex(RuntimeError, "player has not joined"):
            self.bot.subscribe_entity_name_tag_changes(lambda _: None)
        await self.join(old)
        for invalid in (7, 999):
            with self.assertRaisesRegex(LookupError, "remote entity is not currently observed"):
                self.bot.subscribe_entity_name_tag_changes(lambda _: None, runtime_id=invalid)
        broad, scoped = [], []
        self.bot.subscribe_entity_name_tag_changes(broad.append)
        off = self.bot.subscribe_entity_name_tag_changes(scoped.append, runtime_id=8)
        original = self.bot.observed_entities[0]
        pending = asyncio.create_task(self.bot.wait_for_entity_name_tag_change(runtime_id=8, timeout=1))
        await asyncio.sleep(0)
        await self.deliver(b.RemoveActorPacket(entity_id=108), self.name_update(8, "Discarded"), self.actor(entity_id=208))
        with self.assertRaisesRegex(LookupError, "entity is no longer observed"):
            await pending
        current, = self.bot.observed_entities
        self.assertIsNone(current.name_tag)
        self.assertEqual(original.name_tag, "Old instance")
        self.assertEqual((broad, scoped), ([], []))
        off()

        self.bot.subscribe_entity_name_tag_changes(scoped.append, runtime_id=8)
        await self.deliver(self.name_update(8, ""))
        self.assertEqual([(event.entity_id, event.name_tag) for event in scoped], [(208, "")])
        self.assertEqual(broad, scoped)
        pending = asyncio.create_task(self.bot.wait_for_entity_name_tag_change(runtime_id=8, timeout=1))
        await asyncio.sleep(0)
        await self.deliver(b.ChangeDimensionPacket(dimension_id=1), self.actor(entity_id=308), self.name_update(8, "Third"))
        with self.assertRaisesRegex(RuntimeError, "dimension changed"):
            await pending
        self.assertEqual(len(scoped), 1)
        self.assertEqual([(event.entity_id, event.name_tag) for event in broad], [(208, ""), (308, "Third")])
        ending = asyncio.create_task(self.bot.wait_for_entity_name_tag_change(timeout=1))
        await asyncio.sleep(0)
        await self.deliver(b.DisconnectPacket(), self.name_update(8, "Discarded"))
        with self.assertRaisesRegex(ConnectionError, "entity session is closed"):
            await ending
        self.assertEqual(len(broad), 2)

    def owner_metadata(self, owner, *, tamed=True, owner_type=None, sitting=False):
        b = self.b
        flags = (1 << int(b.ActorFlags.TAMED)) if tamed else 0
        if sitting:
            flags |= 1 << int(b.ActorFlags.SITTING)
        fields = [b.DataItemEntry(id=int(b.ActorDataIDs.RESERVED_0),
                                  payload=b.DataItemInt64Payload(value=flags))]
        if owner is not None:
            payload = owner_type or b.DataItemInt64Payload
            fields.append(b.DataItemEntry(id=int(b.ActorDataIDs.OWNER), payload=payload(value=owner)))
        return b.SynchedActorData.CopyableDataList(data=fields)

    def test_trade_progress_defaults_to_unknown(self):
        entity = EntityState(108, 8, "minecraft:villager_v2", (1.5, 100, 2.5))
        self.assertIsNone(entity.trade_tier)
        self.assertIsNone(entity.trade_experience)

    def villager_metadata(self, *, tier=None, experience=None, other=()):
        b = self.b
        fields = list(other)
        for field, value in ((b.ActorDataIDs.TRADE_TIER, tier), (b.ActorDataIDs.TRADE_EXPERIENCE, experience)):
            if value is not None:
                fields.append(b.DataItemEntry(id=int(field), payload=b.DataItemIntPayload(value=value)))
        return b.SynchedActorData.CopyableDataList(data=fields)

    async def test_villager_trade_progress_merges_only_typed_metadata(self):
        b = self.b
        villager = self.actor(actor_type="minecraft:villager_v2")
        wrong_tier = b.DataItemEntry(id=int(b.ActorDataIDs.TRADE_TIER), payload=b.DataItemInt64Payload(value=7))
        wrong_experience = b.DataItemEntry(id=int(b.ActorDataIDs.TRADE_EXPERIENCE),
                                           payload=b.DataItemShortPayload(value=9))
        max_tier = b.DataItemEntry(id=int(b.ActorDataIDs.MAX_TRADE_TIER), payload=b.DataItemIntPayload(value=4))
        villager.data = self.villager_metadata(tier=0, other=(wrong_experience, max_tier))
        await self.join(villager)
        initial, = self.bot.observed_entities
        self.assertEqual((initial.trade_tier, initial.trade_experience), (0, None))

        async def update(**entries):
            await self.deliver(b.SetActorDataPacket(id=villager.runtime_id,
                                                   packed_items=self.villager_metadata(**entries)))
            current, = self.bot.observed_entities
            return current

        novice = await update(experience=0)
        promoted = await update(tier=1, other=(wrong_experience,))
        current = await update(experience=10, other=(wrong_tier, max_tier))
        self.assertEqual((novice.trade_tier, novice.trade_experience), (0, 0))
        self.assertEqual((promoted.trade_tier, promoted.trade_experience), (1, 0))
        self.assertEqual((current.trade_tier, current.trade_experience), (1, 10))
        self.assertIs(await update(other=(wrong_tier, wrong_experience, max_tier)), current)
        self.assertEqual((initial.trade_tier, initial.trade_experience), (0, None))

    async def test_villager_trade_progress_is_scoped_to_the_visible_actor_instance(self):
        b = self.b
        await self.join()
        villager = self.actor(actor_type="minecraft:villager_v2")
        villager.data = self.villager_metadata(tier=1, experience=10)
        neighbor = self.actor(entity_id=109, runtime_id=9, actor_type="minecraft:villager_v2")
        other = self.actor(entity_id=110, runtime_id=10, actor_type="minecraft:wandering_trader")
        other.data = villager.data
        update = b.SetActorDataPacket(id=other.runtime_id, packed_items=villager.data)
        await self.deliver(villager, neighbor, other, update)

        def states():
            return {entity.runtime_id: entity for entity in self.bot.observed_entities}

        def progress(entity):
            return entity.trade_tier, entity.trade_experience

        original = states()[villager.runtime_id]
        self.assertEqual(progress(original), (1, 10))
        self.assertEqual(progress(states()[neighbor.runtime_id]), (None, None))
        self.assertEqual(progress(states()[other.runtime_id]), (None, None))

        replacement = self.actor(entity_id=111, actor_type="minecraft:villager_v2")
        replacement.data = self.villager_metadata(experience=0)
        await self.deliver(replacement)
        new = states()[villager.runtime_id]
        self.assertEqual((new.entity_id, progress(new)), (replacement.entity_id, (None, 0)))
        await self.deliver(b.RemoveActorPacket(entity_id=replacement.entity_id),
                           b.SetActorDataPacket(id=villager.runtime_id, packed_items=villager.data))
        self.assertNotIn(villager.runtime_id, states())
        await self.deliver(self.actor(actor_type="minecraft:villager_v2"))
        self.assertEqual(progress(states()[villager.runtime_id]), (None, None))
        self.assertEqual(progress(original), (1, 10))

    async def test_wolf_owner_updates_only_from_typed_owner_metadata(self):
        b = self.b
        owner_id = -4294967295
        wolf = self.actor(actor_type="minecraft:wolf")
        wolf.data = self.owner_metadata(-1, tamed=False)
        await self.join()
        await self.deliver(wolf)
        untamed, = self.bot.observed_entities
        self.assertIsNone(untamed.owner_entity_id)

        async def update(owner, *, owner_type=None):
            await self.deliver(b.SetActorDataPacket(id=wolf.runtime_id,
                                                   packed_items=self.owner_metadata(owner, owner_type=owner_type)))
            current, = self.bot.observed_entities
            return current.owner_entity_id

        self.assertIsNone(await update(None))
        self.assertIsNone(await update(17, owner_type=b.DataItemIntPayload))
        self.assertEqual(await update(owner_id), owner_id)
        self.assertEqual(await update(None), owner_id)
        self.assertEqual(await update(17, owner_type=b.DataItemIntPayload), owner_id)
        self.assertIsNone(await update(-1))
        self.assertIsNone(untamed.owner_entity_id)

    async def test_wolf_owner_is_available_on_spawn_and_cleared_by_actor_replacement(self):
        b = self.b
        owner_id = -4294967295
        wolf = self.actor(actor_type="minecraft:wolf")
        wolf.data = self.owner_metadata(owner_id)
        await self.join(wolf)
        initial, = self.bot.observed_entities
        self.assertEqual(initial.owner_entity_id, owner_id)
        self.assertEqual(self.bot.observed_players, ())

        replacement = self.actor(entity_id=109, actor_type="minecraft:wolf")
        await self.deliver(b.RemoveActorPacket(entity_id=wolf.entity_id), replacement)
        current, = self.bot.observed_entities
        self.assertEqual((current.entity_id, current.owner_entity_id), (replacement.entity_id, None))
        self.assertEqual(initial.owner_entity_id, owner_id)

    async def test_wolf_sitting_tracks_valid_flags_across_sparse_updates(self):
        b = self.b
        owner_id = -4294967295
        wolf = self.actor(actor_type="minecraft:wolf")
        wolf.data = self.owner_metadata(owner_id)
        control = self.actor(entity_id=109, runtime_id=9, actor_type="minecraft:wolf")
        control.data = self.owner_metadata(-1, tamed=False)
        await self.join()
        await self.deliver(wolf, control)

        def observed(runtime_id):
            return next(actor for actor in self.bot.observed_entities if actor.runtime_id == runtime_id)

        initial = observed(wolf.runtime_id)
        self.assertIs(initial.sitting, False)
        await self.deliver(b.SetActorDataPacket(id=wolf.runtime_id, packed_items=self.owner_metadata(None, sitting=True)))
        sitting = observed(wolf.runtime_id)
        self.assertIs(sitting.sitting, True)
        self.assertIs(initial.sitting, False)
        self.assertEqual(sitting.owner_entity_id, owner_id)

        owner_only = b.DataItemEntry(id=int(b.ActorDataIDs.OWNER), payload=b.DataItemInt64Payload(value=owner_id))
        wrong_flags = b.DataItemEntry(id=int(b.ActorDataIDs.RESERVED_0), payload=b.DataItemIntPayload(value=0))
        for entry in (owner_only, wrong_flags):
            metadata = b.SynchedActorData.CopyableDataList(data=[entry])
            await self.deliver(b.SetActorDataPacket(id=wolf.runtime_id, packed_items=metadata))
            self.assertIs(observed(wolf.runtime_id).sitting, True)

        await self.deliver(b.SetActorDataPacket(id=wolf.runtime_id, packed_items=self.owner_metadata(None)))
        self.assertIs(observed(wolf.runtime_id).sitting, False)
        self.assertIs(sitting.sitting, True)
        self.assertIs(observed(control.runtime_id).sitting, False)

    async def test_wolf_sitting_is_scoped_to_the_visible_actor_instance(self):
        b = self.b
        wolf = self.actor(actor_type="minecraft:wolf")
        wolf.data = self.owner_metadata(-4294967295, sitting=True)
        other = self.actor(entity_id=109, runtime_id=9, actor_type="minecraft:zombie")
        other.data = wolf.data
        await self.join(wolf, other)
        initial, observed_other = self.bot.observed_entities
        self.assertIs(initial.sitting, True)
        self.assertIsNone(observed_other.sitting)

        replacement = self.actor(entity_id=110, actor_type="minecraft:wolf")
        wrong_flags = b.DataItemEntry(id=int(b.ActorDataIDs.RESERVED_0), payload=b.DataItemIntPayload(value=0))
        await self.deliver(b.RemoveActorPacket(entity_id=wolf.entity_id), replacement,
                           b.SetActorDataPacket(id=replacement.runtime_id,
                                                packed_items=b.SynchedActorData.CopyableDataList(data=[wrong_flags])))
        current = next(actor for actor in self.bot.observed_entities if actor.runtime_id == replacement.runtime_id)
        self.assertEqual(current.entity_id, replacement.entity_id)
        self.assertIsNone(current.sitting)
        self.assertIs(initial.sitting, True)

    async def test_all_add_families_publish_immutable_physical_snapshots(self):
        await self.join()
        b = self.b
        player_fixture = Path(__file__).with_name("fixtures") / "v2225/remote-player-add.hex"
        raw_player = RawPacket(b.AddPlayerPacket.ID, bytes.fromhex(player_fixture.read_text(encoding="ascii")))
        player = UUID("00000000-0000-4000-8000-000000000001")
        painting = PaintingSnapshot(-4294967287, 10, (8.0, 223.0, 13.96875), 2, "unpacked")
        seen = []
        self.bot.subscribe_entity_lifecycle(
            lambda event: seen.append((event, self.bot.observed_entities)),
        )
        await self.deliver(
            self.roster_add(player, 0x1122334455667788),
            b.ItemRegistryPacket(items=[b.ItemData(id=5, name="minecraft:diamond")]),
            self.actor(), raw_player, self.item(),
            b.AddPaintingPacket(entity_id=painting.entity_id, runtime_id=painting.runtime_id,
                                pos=b.Vec3(x=8, y=223, z=13.96875), dir=painting.dir, motif=painting.motif),
            self.player(UUID(int=7), 7, 17),
        )
        self.assertEqual([(event.kind, event.reason, event.entity.actor_type) for event, _ in seen], [
            ("entered", "spawn_packet", "minecraft:zombie"),
            ("entered", "spawn_packet", "minecraft:player"),
            ("entered", "spawn_packet", "minecraft:item"),
            ("entered", "spawn_packet", "minecraft:painting"),
        ])
        actor, remote, drop, artwork = [event.entity for event, _ in seen]
        self.assertEqual(actor, EntityState(
            108, 8, "minecraft:zombie", (1.5, 100, 2.5), pitch=0, yaw=0, head_yaw=0, reported_velocity=(0, 0, 0),
        ))
        self.assertEqual((remote.entity_id, remote.runtime_id, remote.name, remote.position),
                         (0x1122334455667788, 1, "FixtureActor", (8.5, 220, 8.5)))
        self.assertEqual(drop, EntityState(
            109, 9, "minecraft:item", (2, 3, 4), "minecraft:diamond", 2, 5, reported_velocity=(0, 0, 0),
            item_stack=HeldItemStack(5, 2, 0, None, 0, b""),
        ))
        self.assertEqual(artwork, EntityState(
            painting.entity_id, 10, "minecraft:painting", painting.position, painting=painting,
        ))
        self.assertEqual([states for _, states in seen], [
            (actor,), (actor, remote), (actor, remote, drop), (actor, remote, drop, artwork),
        ])
        with self.assertRaises(FrozenInstanceError):
            seen[0][0].kind = "left"
        with self.assertRaises(FrozenInstanceError):
            actor.position = (0, 0, 0)

    async def test_same_ids_reenter_and_replacement_publishes_old_before_new(self):
        await self.join()
        b = self.b
        uuid = UUID(int=1)
        player = self.player(uuid, 8, 108)
        seen = []
        self.bot.subscribe_entity_lifecycle(
            lambda event: seen.append((event, self.bot.observed_entities)),
        )
        await self.deliver(
            self.roster_add(uuid, 108),
            player,
            b.MovePlayerPacket(player_id=8, pos=b.Vec3(x=2, y=72, z=5)),
            b.RemoveActorPacket(entity_id=108),
            b.RemoveActorPacket(entity_id=108),
            b.RemoveActorPacket(entity_id=8),
            player,
            self.actor(entity_id=208),
        )
        entered = EntityState(108, 8, "minecraft:player", (0, 0, 0), name="Peer", pitch=0, yaw=0, head_yaw=0,
                              reported_velocity=(0, 0, 0))
        moved = replace(entered, position=(2, 72, 5))
        replacement = EntityState(208, 8, "minecraft:zombie", (1.5, 100, 2.5), pitch=0, yaw=0, head_yaw=0,
                                  reported_velocity=(0, 0, 0))
        self.assertEqual(seen, [
            (EntityLifecycleEvent(kind="entered", entity=entered, reason="spawn_packet"), (entered,)),
            (EntityLifecycleEvent(kind="left", entity=moved, reason="remove_actor"), ()),
            (EntityLifecycleEvent(kind="entered", entity=entered, reason="spawn_packet"), (entered,)),
            (EntityLifecycleEvent(kind="left", entity=entered, reason="replaced"), (replacement,)),
            (EntityLifecycleEvent(kind="entered", entity=replacement, reason="spawn_packet"), (replacement,)),
        ])

    async def test_pickup_then_unique_id_removal_leaves_a_tracked_drop_once(self):
        await self.join()
        b = self.b
        seen = []
        self.bot.subscribe_entity_lifecycle(seen.append)
        await self.deliver(
            self.item(),
            b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
                runtime_id=9, pos=b.Vec3(x=5, y=6, z=7),
            )),
            b.TakeItemActorPacket(item_id=9, actor_id=7),
            b.RemoveActorPacket(entity_id=109),
            b.TakeItemActorPacket(item_id=9, actor_id=7),
            b.TakeItemActorPacket(item_id=999, actor_id=7),
        )
        drop = EntityState(109, 9, "minecraft:item", (2, 3, 4), "#5", 2, 5, reported_velocity=(0, 0, 0),
                           item_stack=HeldItemStack(5, 2, 0, None, 0, b""))
        self.assertEqual(seen, [
            EntityLifecycleEvent(kind="entered", entity=drop, reason="spawn_packet"),
            EntityLifecycleEvent(kind="left", entity=replace(drop, position=(5, 6, 7), pitch=0, yaw=0, head_yaw=0),
                                 reason="pickup"),
        ])
        self.assertEqual(self.bot.observed_entities, ())

    async def test_same_item_id_preserves_distinct_stack_descriptions_through_pickup(self):
        await self.join()
        b = self.b
        data_prefix = b"\xff\xff\x01\x0a\0\0\x0a\x07\0display\x08\x04\0Name\x04\0"
        blue_data = data_prefix + b"Blue" + bytes(10)
        gold_data = data_prefix + b"Gold" + bytes(10)
        blue = b.SerializedNetworkItemStackDescriptor(
            id=5, stack_size=2, aux_value=7, net_id_variant=53, block_runtime_id=123, user_data_buffer=blue_data,
        )
        gold = b.SerializedNetworkItemStackDescriptor(
            id=5, stack_size=2, aux_value=7, block_runtime_id=123, user_data_buffer=gold_data,
        )
        lifecycle, inventory = [], []
        self.bot.subscribe_entity_lifecycle(lifecycle.append)
        self.bot.subscribe_inventory_changes(inventory.append)
        spawn_waiter = asyncio.create_task(self.bot.wait_for_item_drop(timeout=1))
        await self.deliver(
            b.ItemRegistryPacket(items=[b.ItemData(id=5, name="minecraft:diamond")]),
            b.AddItemActorPacket(id=109, runtime_id=9, item=blue),
            b.AddItemActorPacket(id=110, runtime_id=10, item=gold),
        )
        first, second = self.bot.observed_drops
        self.assertEqual(await spawn_waiter, first)
        self.assertEqual(self.bot.observed_entities, (first, second))
        self.assertEqual([(drop.item_id, drop.item_count, drop.item_network_id) for drop in (first, second)],
                         [("minecraft:diamond", 2, 5)] * 2)
        self.assertEqual(first.item_stack, HeldItemStack(5, 2, 7, 53, 123, blue_data))
        self.assertEqual(second.item_stack, HeldItemStack(5, 2, 7, None, 123, gold_data))
        with self.assertRaises(FrozenInstanceError):
            second.item_stack.user_data_buffer = b""

        pickup_waiter = asyncio.create_task(self.bot.wait_for_item_pickup(item_runtime_id=10, timeout=1))
        gold.net_id_variant = 71
        await self.deliver(
            b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(runtime_id=10, pos=b.Vec3(x=5, y=6, z=7))),
            self.name_update(10, "Actor label"),
            b.TakeItemActorPacket(item_id=10, actor_id=7),
            b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0, item=gold),
        )
        pickup = await pickup_waiter
        self.assertEqual((pickup.item_entity_id, pickup.collector_entity_id), (110, 17))
        self.assertEqual((pickup.item.position, pickup.item.name_tag), ((5, 6, 7), "Actor label"))
        self.assertEqual(pickup.item.item_stack, second.item_stack)
        self.assertEqual(lifecycle[-1], EntityLifecycleEvent("left", pickup.item, "pickup"))
        self.assertEqual([change.after for change in inventory], [replace(second.item_stack, net_id=71)])
        self.assertEqual(self.bot.observed_drops, (first,))

    async def test_roster_corrections_and_actual_evictions_use_final_cache(self):
        await self.join()
        b = self.b
        first, second, late, unknown = (UUID(int=value) for value in range(1, 5))
        await self.deliver(self.player(first, 8, 108), self.roster_add(second, 109), self.player(second, 9, 109))
        seen = []
        self.bot.subscribe_entity_lifecycle(
            lambda event: seen.append((event, self.bot.observed_entities, self.bot.observed_players)),
        )
        await self.deliver(self.roster_add(first, 108), self.roster_add(first, 208), self.roster_remove(unknown))
        self.assertEqual(seen, [])
        first_state, second_state = self.bot.observed_entities
        self.assertEqual((first_state.runtime_id, first_state.entity_id), (8, 208))

        await self.deliver(self.roster_remove(first, second))
        self.assertEqual(seen, [
            (EntityLifecycleEvent(kind="left", entity=state, reason="roster_removed"), (), ())
            for state in (first_state, second_state)
        ])
        await self.deliver(self.player(late, 10), b.RemoveActorPacket(entity_id=110))
        late_state, = self.bot.observed_entities
        self.assertEqual((late_state.runtime_id, late_state.entity_id), (10, 0))
        self.assertEqual(seen[-1][0], EntityLifecycleEvent(kind="entered", entity=late_state, reason="spawn_packet"))
        self.assertEqual(len(seen), 3)

        await self.deliver(self.roster_add(late, 110))
        entry, = self.bot.observed_players
        self.assertEqual((entry.uuid, entry.entity_id), (late, 110))
        self.assertEqual(seen[3:], [
            (EntityLifecycleEvent(kind="left", entity=late_state, reason="identity_invalidated"), (), (entry,)),
        ])

    async def test_remote_runtime_leaves_after_roster_projects_own_unique_id(self):
        await self.join()
        b = self.b
        uuid = UUID(int=1)
        seen = []
        self.bot.subscribe_entity_lifecycle(
            lambda event: seen.append((event, self.bot.observed_entities)),
        )
        player = self.player(uuid, 8, 108)
        player.velocity = b.Vec3(x=.5, z=-.25)
        await self.deliver(self.roster_add(uuid, 108), player, self.actor(17, 7))
        remote = EntityState(108, 8, "minecraft:player", (0, 0, 0), name="Peer", pitch=0, yaw=0, head_yaw=0,
                             reported_velocity=(.5, 0, -.25))
        entered = EntityLifecycleEvent(kind="entered", entity=remote, reason="spawn_packet")
        self.assertEqual(seen, [(entered, (remote,))])

        await self.deliver(self.roster_add(uuid, 17))
        projected = replace(remote, entity_id=17, pitch=None, yaw=None, head_yaw=None, reported_velocity=None)
        self.assertEqual([state for state in self.bot.observed_entities if state.runtime_id == 8], [projected])
        self.assertEqual(seen, [(entered, (remote,))])
        self.assertIsNone(self.bot.observed_entity_metadata(8))
        with self.assertRaises(LookupError):
            self.bot.subscribe_entity_metadata_updates(lambda _: None, runtime_id=8)

        await self.deliver(b.ChangeDimensionPacket(dimension_id=1))
        left = EntityLifecycleEvent(kind="left", entity=projected, reason="dimension_changed")
        self.assertEqual(seen, [(entered, (remote,)), (left, ())])
        self.assertEqual(self.bot.observed_entities, ())

    async def test_dimension_batch_and_observer_registration_during_reduction(self):
        await self.join()
        b = self.b
        await self.deliver(self.item(), self.actor(), b.SetActorLinkPacket(
            link=b.ActorLink(a=108, b=17, type=b.ActorLinkType.RIDING),
        ))
        before = self.bot.observed_entities
        self.assertEqual(tuple(state.runtime_id for state in before), (9, 8))
        seen, added = [], []
        self.bot.subscribe_entity_lifecycle(
            lambda event: seen.append((event, self.bot.observed_entities)),
        )

        def register_on_link_cleanup(change):
            if change.reason == "unobserved":
                self.bot.subscribe_entity_lifecycle(added.append)

        self.bot.subscribe_vehicle_links(register_on_link_cleanup)
        await self.deliver(b.ChangeDimensionPacket(dimension_id=1), self.actor(208))
        reentered = EntityState(208, 8, "minecraft:zombie", (1.5, 100, 2.5), pitch=0, yaw=0, head_yaw=0,
                                reported_velocity=(0, 0, 0))
        next_event = EntityLifecycleEvent(kind="entered", entity=reentered, reason="spawn_packet")
        self.assertEqual(seen[:-1], [
            (EntityLifecycleEvent(kind="left", entity=state, reason="dimension_changed"), ())
            for state in before
        ])
        self.assertEqual(seen[-1], (next_event, (reentered,)))
        self.assertEqual(added, [next_event])

    async def test_callback_exceptions_do_not_block_later_observers_or_raw_packets(self):
        await self.join()
        seen, raw_packets, errors = [], [], []
        loop = asyncio.get_running_loop()
        self.addCleanup(loop.set_exception_handler, loop.get_exception_handler())
        loop.set_exception_handler(lambda _, context: errors.append(context["exception"]))

        def fail(_event):
            raise ValueError("observer failed")

        def cancel(_event):
            raise asyncio.CancelledError("observer cancelled")

        stop_fail = self.bot.subscribe_entity_lifecycle(fail)
        stop_cancel = self.bot.subscribe_entity_lifecycle(cancel)
        self.bot.subscribe_entity_lifecycle(seen.append)
        self.bot.packets.subscribe_raw(raw_packets.append)
        spawned = self.actor()
        await self.deliver(spawned)
        for stop in (stop_fail, stop_cancel):
            stop()
            stop()
        removed = self.b.RemoveActorPacket(entity_id=108)
        await self.deliver(removed)
        self.assertEqual([type(error) for error in errors], [ValueError, asyncio.CancelledError])
        self.assertEqual([(event.kind, event.reason) for event in seen],
                         [("entered", "spawn_packet"), ("left", "remove_actor")])
        marker = self.b.SetTimePacket(time=23)
        self.assertEqual(raw_packets, list(map(self.protocol.encode, (spawned, marker, removed, marker))))

    async def test_subscription_has_no_startup_replay_and_ends_with_its_session(self):
        with self.assertRaisesRegex(RuntimeError, "player has not joined"):
            self.bot.subscribe_entity_lifecycle(lambda _: None)
        await self.join(self.actor())
        self.assertEqual([entity.runtime_id for entity in self.bot.observed_entities], [8])
        old_events, new_events = [], []
        stop_old = self.bot.subscribe_entity_lifecycle(old_events.append)
        self.assertEqual(old_events, [])
        await self.deliver(self.b.DisconnectPacket(), self.actor(109, 9))
        with self.assertRaises(ConnectionError):
            self.bot.subscribe_entity_lifecycle(old_events.append)
        await self.bot.close()

        await self.join()
        self.bot.subscribe_entity_lifecycle(new_events.append)
        stop_old()
        stop_old()
        await self.deliver(self.actor())
        await self.bot.close()
        self.assertEqual(old_events, [])
        self.assertEqual([(event.kind, event.reason, event.entity.runtime_id) for event in new_events],
                         [("entered", "spawn_packet", 8)])
