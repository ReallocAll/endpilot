"""Observe protocol 2225 packets through the public explosion estimate."""

import asyncio
from dataclasses import FrozenInstanceError
import unittest
from unittest.mock import patch
from uuid import UUID

from endpilot import Bot, TntDamageEstimate
from endpilot.protocol import RawPacket, read_batch, write_batch

from test_harvest import enchantment_data
from test_join import FakeTransport


_CENTER = (9.5, 220.5, 8.5)
_RADIUS = 2.25
# Windows vanilla 1.26.66.1, archived range/equipment and range-equality runs.
_FAR_MOVE = "0100004641b99e5d43000014410000000000000000000000000201000103000000010000000a"
_EQUAL_MOVE = "0100005441b99e5d4300000841000000000000000000000000020100010300000001000000ac01"
_COVER_MOVE = "0100003841b99e5d430000084100000000000000000000000002010001030000000100000046"


class GameHealthEstimateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("GameHealthEstimate", protocol=2225)
        self.b = self.bot.protocol.binding
        self.addAsyncCleanup(self.bot.close)

    def attributes(self, actor=1, **values):
        return self.b.UpdateAttributesPacket(runtime_id=actor, attribute_data=[
            self.b.AttributeData(name=f"minecraft:{name}", current_value=value)
            for name, value in values.items()
        ])

    def metadata(self, *, low=0, high=0, size=True, remote=False):
        b = self.b
        fields = [(0, b.DataItemInt64Payload, low), (92, b.DataItemInt64Payload, high)]
        if size:
            if remote:
                fields.extend([(53, b.DataItemFloatPayload, 0.6), (54, b.DataItemFloatPayload, 1.8)])
            else:
                fields.append((b.ActorDataIDs.COLLISION_BOX, b.DataItemVec3Payload, b.Vec3(x=0.6, y=1.8)))
        return b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=index, payload=payload(value=value))
            for index, payload, value in fields if value is not None
        ])

    def armor(self, *slots):
        empty = self.b.SerializedNetworkItemStackDescriptor()
        return self.b.InventoryContentPacket(inventory_id=self.b.ContainerID.ARMOR, slots=slots or [empty] * 4)

    def stack(self, item_id, user_data=bytes(10)):
        return self.b.SerializedNetworkItemStackDescriptor(
            id=item_id, stack_size=1, net_id_variant=item_id, user_data_buffer=user_data,
        )

    def terrain(self, dimension=0, *, sub_chunk_y=13):
        b = self.b
        return b.SubChunkPacket(
            dimension_type=dimension, center_pos=b.SubChunkPos(x=0, y=sub_chunk_y, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        )

    def move(self, x=12.375, z=9.25):
        return self.b.MovePlayerPacket(
            player_id=1, pos=self.b.Vec3(x=x, y=221.62001037597656, z=z), on_ground=True,
        )

    def batch(self, *packets):
        return write_batch(
            packet if isinstance(packet, RawPacket) else self.bot.protocol.encode(packet) for packet in packets
        )

    async def join(self, *initial, difficulty=2, size=True, feet=True, server_version="", dimension=0):
        b = self.b
        self.transport = FakeTransport()
        self.transport.received.put_nowait(self.batch(
            b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
        ))
        self.transport.received.put_nowait(self.batch(
            b.StartGamePacket(runtime_id=1, entity_id=1, entity_game_type=b.GameType.SURVIVAL,
                              block_network_ids_are_hashes=True, server_version=server_version,
                              settings=b.LevelSettings(game_difficulty=b.Difficulty(difficulty),
                                                       spawn_settings=b.SpawnSettings(dimension=dimension))),
            b.SetActorDataPacket(id=1, packed_items=self.metadata(size=size)),
            *initial,
            b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
        ))
        with patch("endpilot.transport.nethernet.connect", return_value=self.transport):
            await self.bot.join_nethernet("http://127.0.0.1:19132", load_announced_terrain=False)
        if feet:
            await self.apply(self.move())

    async def apply(self, *packets):
        marker = self.b.SetTimePacket(time=31)
        observed = asyncio.create_task(self.bot.packets.wait_for_packet(type(marker).ID, timeout=1))
        await asyncio.sleep(0)
        self.transport.received.put_nowait(self.batch(*packets, marker))
        await observed

    def estimate(self, center=_CENTER, radius=_RADIUS, **options):
        count = len(self.transport.sent)
        result = self.bot.estimate_sourceless_explosion_damage(center, radius, **options)
        self.assertEqual(len(self.transport.sent), count)
        return result

    def tnt(self, center=(7.375, 220, 9.25), *, actor_type="minecraft:tnt", unique_id=102, runtime_id=2):
        b = self.b
        return b.AddActorPacket(entity_id=unique_id, runtime_id=runtime_id, actor_type=actor_type,
                                pos=b.Vec3(x=center[0], y=center[1], z=center[2]))

    def estimate_tnt(self, runtime_id=2, **options):
        count = len(self.transport.sent)
        result = self.bot.estimate_tnt_base_damage(runtime_id, **options)
        self.assertEqual(len(self.transport.sent), count)
        return result

    def estimate_tnt_damage(self, runtime_id=2):
        count = len(self.transport.sent)
        result = self.bot.estimate_tnt_damage(runtime_id)
        self.assertEqual(len(self.transport.sent), count)
        return result

    def equipment(self):
        b = self.b
        empty = b.SerializedNetworkItemStackDescriptor()
        return (
            b.ItemRegistryPacket(items=[b.ItemData(id=50, name="minecraft:iron_chestplate"),
                                        b.ItemData(id=51, name="minecraft:shield")]),
            self.armor(),
            b.InventoryContentPacket(inventory_id=b.ContainerID.OFFHAND, slots=[empty]),
            b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY, slots=[empty] * 36),
        )

    async def open_personal_inventory(self):
        b = self.b
        await self.apply(b.ContainerOpenPacket(
            container_id=2, type=b.ContainerType.INVENTORY, entity_unique_id=-1,
        ))

    async def submit_chestplate(self):
        return await self.submit_item_stack(self.bot.equip_armor(9, 1, timeout=2))

    async def submit_item_stack(self, operation):
        b = self.b
        sent = asyncio.Event()
        first = len(self.transport.sent)
        unsubscribe = self.bot.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == b.ItemStackRequestPacket.ID else None
        )
        try:
            task = asyncio.create_task(operation)
            await asyncio.wait_for(sent.wait(), timeout=1)
        finally:
            unsubscribe()
        raw_request = next(raw for batch in self.transport.sent[first:] for raw in read_batch(batch)
                           if raw.packet_id == b.ItemStackRequestPacket.ID)
        request = self.bot.protocol.decode(raw_request).requests[0]
        return task, request.client_request_id

    def correction(self, container, slot, amount, net_id):
        b = self.b
        return b.ItemStackResponseContainerInfo(
            full_container_name=b.FullContainerName(name=b.ContainerEnumName[container]),
            slots=[b.ItemStackResponseSlotInfo(
                requested_slot=slot, slot=slot, amount=amount,
                item_stack_net_id=None if net_id is None else b.ItemStackNetId(raw_id=net_id),
                custom_name=b.RedactableString(unredacted_string=""),
            )],
        )

    async def test_archived_packet_values_and_complete_equipment(self):
        await self.join(*self.equipment(), self.attributes(absorption=0), self.attributes(health=20))
        await self.apply(self.terrain(), RawPacket(self.b.MovePlayerPacket.ID, bytes.fromhex(_FAR_MOVE)))
        self.assertAlmostEqual(self.estimate(raw=True), 7.92434024810791, delta=0.00002)
        self.assertAlmostEqual(self.estimate(), 7.92434024810791, delta=0.00002)
        self.assertEqual(self.estimate(target_runtime_id=1), self.estimate())
        b = self.b
        await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=self.stack(50)))
        for difficulty in (b.Difficulty.PEACEFUL, b.Difficulty.EASY, b.Difficulty.NORMAL, b.Difficulty.HARD):
            with self.subTest(difficulty=difficulty):
                await self.apply(b.SetDifficultyPacket(difficulty=difficulty))
                self.assertEqual(self.bot.world_difficulty, int(difficulty))
                self.assertAlmostEqual(self.estimate(), 7.278402328491211, delta=0.00002)
                self.assertAlmostEqual(self.estimate(raw=True), 7.92434024810791, delta=0.00002)
        for difficulty in (b.Difficulty.COUNT, b.Difficulty.UNKNOWN):
            with self.subTest(difficulty=difficulty):
                await self.apply(b.SetDifficultyPacket(difficulty=difficulty))
                self.assertEqual(self.bot.world_difficulty, int(difficulty))
                self.assertIsNone(self.estimate())
                self.assertAlmostEqual(self.estimate(raw=True), 7.92434024810791, delta=0.00002)

    async def test_archived_equality_and_outside_do_not_require_equipment(self):
        await self.join()
        await self.apply(RawPacket(self.b.MovePlayerPacket.ID, bytes.fromhex(_EQUAL_MOVE)))
        self.assertEqual(self.estimate((9.5, 220, 8.5), 1.875, raw=True), 1.0)
        self.assertIsNone(self.estimate((9.5, 220, 8.5), 1.875))
        await self.apply(self.move(x=13.28125, z=8.5))
        self.assertEqual(self.estimate((9.5, 220, 8.5), 1.875), 0.0)
        self.assertIsNone(self.estimate(raw=True))

    async def test_optional_arguments_reject_wrong_types(self):
        with self.assertRaisesRegex(TypeError, "target_runtime_id"):
            self.bot.estimate_sourceless_explosion_damage(_CENTER, _RADIUS, target_runtime_id=True)
        with self.assertRaisesRegex(TypeError, "raw"):
            self.bot.estimate_sourceless_explosion_damage(_CENTER, _RADIUS, raw="false")

    def actor_properties(self, **reported):
        b = self.b
        return b.PropertySyncData(int_entries=[
            b.PropertySyncData.PropertySyncIntEntry(property_index=index, data=reported[name])
            for index, name in enumerate(("climate", "sound")) if reported.get(name) is not None
        ])

    def adult_mob(self, kind, *, entity_id=102, flags=0, scale=1.0, width=None, height=None,
                  health=None, max_health=None, visible_effects=0, climate=0, sound=0, absorption=0):
        b = self.b
        ordinary_width, ordinary_height, ordinary_health = {
            "cow": (0.9, 1.3, 10), "pig": (0.9, 0.9, 10), "sheep": (0.9, 1.3, 8),
            "mooshroom": (0.9, 1.3, 10), "iron_golem": (1.4, 2.9, 100),
        }[kind]
        metadata = (
            (0, b.DataItemInt64Payload, flags),
            (92, b.DataItemInt64Payload, 0),
            (38, b.DataItemFloatPayload, scale),
            (53, b.DataItemFloatPayload, ordinary_width if width is None else width),
            (54, b.DataItemFloatPayload, ordinary_height if height is None else height),
            (b.ActorDataIDs.VISIBLE_MOB_EFFECTS, b.DataItemInt64Payload, visible_effects),
        )
        attributes = [b.SyncedAttribute(name="minecraft:health",
                                        current_value=ordinary_health if health is None else health,
                                        max_value=ordinary_health if max_health is None else max_health)]
        if kind == "iron_golem" and absorption is not None:
            attributes.append(b.SyncedAttribute(name="minecraft:absorption", current_value=absorption, max_value=16))
        return b.AddActorPacket(
            entity_id=entity_id, runtime_id=2, actor_type=f"minecraft:{kind}",
            pos=b.Vec3(x=11.5, y=220, z=8.5),
            attributes=attributes,
            data=b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=field, payload=payload(value=value))
                for field, payload, value in metadata
            ]),
            synched_properties=self.actor_properties(climate=climate, sound=sound)
            if kind in ("cow", "pig") else b.PropertySyncData(),
        )

    def mob_stage(self, dimension=0):
        b = self.b
        return (self.terrain(dimension), *(b.UpdateBlockPacket(
            pos=b.BlockPos(x=x, y=219, z=z), runtime_id=0x80310E21, layer=0,
        ) for x in range(6, 14) for z in range(6, 11)))

    async def test_adult_mob_raw_range_uses_half_the_observed_width(self):
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(self.adult_mob("sheep"))
        near, inside, outside = (11.1875, 220.25, 8.5), (8.0625, 220, 8.5), (8.03125, 220, 8.5)

        def raw(center, radius):
            return self.estimate(center, radius, target_runtime_id=2, raw=True)

        self.assertIsNone(raw(near, 0.25))
        await self.apply(*self.mob_stage())
        for kind in ("sheep", "cow", "pig"):
            with self.subTest(kind=kind):
                await self.apply(self.adult_mob(kind))
                self.assertEqual(raw(near, 0.25), 4.5)
                self.assertAlmostEqual(raw(inside, 1.5), 1.043931961, delta=0.00002)
                self.assertEqual(raw(outside, 1.5), 0.0)
                self.assertIsNone(raw(near, 0.125))
                self.assertIsNone(raw(inside, 2.25))
                self.assertIsNone(self.estimate(inside, 1.5, target_runtime_id=2))
                self.assertIsNone(self.estimate(outside, 1.5, target_runtime_id=2))
        await self.apply(self.adult_mob("mooshroom"))
        self.assertIsNone(raw(near, 0.25))

    async def test_iron_golem_raw_uses_its_own_width_and_exposure(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(self.adult_mob("iron_golem"))
        oblique, between_gates, outside = (10.8125, 220.5, 8.5), (7.9375, 220, 8.5), (7.78125, 220, 8.5)
        center = (8.375, 220.875, 9)

        def raw(center, radius):
            return self.estimate(center, radius, target_runtime_id=2, raw=True)

        self.assertIsNone(raw(oblique, 0.75))
        await self.apply(*self.mob_stage())
        self.assertAlmostEqual(raw(oblique, 0.75), 9.976600647, delta=0.00002)
        self.assertAlmostEqual(raw(between_gates, 1.5), 1.503311157, delta=0.00002)
        self.assertEqual(raw(outside, 1.5), 0.0)
        self.assertIsNone(self.estimate(outside, 1.5, target_runtime_id=2))
        self.assertIsNone(raw(oblique, 0.5))
        self.assertIsNone(raw(center, 2.25))
        self.assertAlmostEqual(raw(center, 2), 7.713523865, delta=0.00002)
        await self.apply(*(b.UpdateBlockPacket(pos=b.BlockPos(x=9, y=221, z=z), runtime_id=0x80310E21, layer=0)
                           for z in range(6, 11)))
        self.assertAlmostEqual(raw(center, 2), 3.447257996, delta=0.00002)

    async def test_iron_golem_raw_requires_its_observed_health_and_absorption(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(*self.mob_stage())

        def raw():
            return self.estimate((10.8125, 220.5, 8.5), 0.75, target_runtime_id=2, raw=True)

        for absorption in (None, 1):
            with self.subTest(absorption=absorption):
                await self.apply(self.adult_mob("iron_golem", absorption=absorption))
                self.assertIsNone(raw())
        await self.apply(self.attributes(actor=2, absorption=0))
        self.assertAlmostEqual(raw(), 9.976600647, delta=0.00002)
        await self.apply(self.adult_mob("iron_golem", entity_id=103, health=1))
        self.assertAlmostEqual(raw(), 9.976600647, delta=0.00002)
        await self.apply(self.adult_mob("iron_golem", entity_id=104, absorption=None))
        self.assertIsNone(raw())

    async def test_adult_cow_and_pig_track_temperate_climate_on_the_current_instance(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(*self.mob_stage())

        def raw():
            return self.estimate((11.1875, 220.25, 8.5), 0.25, target_runtime_id=2, raw=True)

        def properties(**reported):
            return b.SetActorDataPacket(id=2, synched_properties=self.actor_properties(**reported))

        for kind in ("cow", "pig"):
            with self.subTest(kind=kind):
                for climate in (1, 2, None):
                    with self.subTest(climate=climate):
                        await self.apply(self.adult_mob(kind, climate=climate, sound=2))
                        self.assertIsNone(raw())
                await self.apply(properties(sound=0))
                self.assertIsNone(raw())
                await self.apply(properties(climate=0))
                self.assertEqual(raw(), 4.5)
                await self.apply(properties(sound=2))
                self.assertEqual(raw(), 4.5)
                await self.apply(b.SetActorDataPacket(id=2, packed_items=b.SynchedActorData.CopyableDataList(data=[
                    b.DataItemEntry(id=b.ActorDataIDs.VARIANT, payload=b.DataItemIntPayload(value=1)),
                    b.DataItemEntry(id=b.ActorDataIDs.MARK_VARIANT, payload=b.DataItemIntPayload(value=2)),
                ])))
                self.assertEqual(raw(), 4.5)
                await self.apply(properties(climate=1), properties(sound=1))
                self.assertIsNone(raw())
                await self.apply(properties(climate=0))
                self.assertEqual(raw(), 4.5)
                await self.apply(self.adult_mob(kind, entity_id=103, climate=None))
                self.assertIsNone(raw())
                await self.apply(properties(sound=1))
                self.assertIsNone(raw())
                await self.apply(properties(climate=0))
                self.assertEqual(raw(), 4.5)
                await self.apply(b.RemoveActorPacket(entity_id=103), self.adult_mob(kind, entity_id=104, climate=None))
                self.assertIsNone(raw())

    async def test_adult_cow_and_pig_use_latest_reported_velocity_after_a_horizontal_delta(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(*self.mob_stage())

        def raw():
            return self.estimate((11.1875, 220.25, 8.5), 0.25, target_runtime_id=2, raw=True)

        for kind in ("cow", "pig"):
            with self.subTest(kind=kind):
                await self.apply(self.adult_mob(kind))
                self.assertEqual(raw(), 4.5)
                await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                    runtime_id=2, new_position_x=12.0, is_on_ground=True,
                )))
                self.assertGreater(raw(), 1.0)
                self.assertLess(raw(), 4.5)
                await self.apply(b.SetActorMotionPacket(runtime_id=2, motion=b.Vec3(x=0.125)))
                self.assertIsNone(raw())

    async def test_adult_mob_requires_current_standing_instance(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(*self.mob_stage())

        def raw():
            return self.estimate((8.5, 220.375, 8.5), 2, target_runtime_id=2, raw=True)

        for kind in ("sheep", "cow", "pig", "iron_golem"):
            with self.subTest(kind=kind):
                await self.apply(self.adult_mob(kind))
                self.assertGreater(raw(), 0)
                await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                    runtime_id=2, new_position_x=11.5, is_on_ground=True, force_move=True,
                )))
                self.assertIsNone(raw())
                for variant in (
                    {"flags": 1 << int(b.ActorFlags.BABY)}, {"flags": 1 << int(b.ActorFlags.SITTING)},
                    {"scale": 0.5}, {"width": 1.0}, {"height": 1.0}, {"health": 0.0},
                    {"max_health": 20}, {"visible_effects": 1},
                ):
                    with self.subTest(variant=variant):
                        await self.apply(self.adult_mob(kind, **variant))
                        self.assertIsNone(raw())
                await self.apply(self.adult_mob(kind))
                self.assertGreater(raw(), 0)
                await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=2, is_on_ground=False)))
                self.assertIsNone(raw())
                await self.apply(self.adult_mob(kind))
                await self.apply(b.MobEffectPacket(
                    runtime_id=2, event_id=b.MobEffectPacket.Event.ADD, effect_id=11, effect_duration_ticks=60,
                ))
                self.assertIsNone(raw())
                await self.apply(b.RemoveActorPacket(entity_id=102))
                self.assertIsNone(raw())

    async def test_adult_mob_dismount_needs_fresh_feet(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(*self.mob_stage())

        def raw():
            return self.estimate((8.5, 220.375, 8.5), 2, target_runtime_id=2, raw=True)

        def move(*, forced):
            return b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                runtime_id=2, new_position_x=11.5, new_position_y=220, new_position_z=8.5,
                is_on_ground=True, force_move=forced,
            ))

        block = b.PassengerOfBlockArguments(block_pos=b.BlockPos(x=11, y=219, z=8))
        block_ride = b.SetPassengerOfBlockPacket(passenger=102, passenger_of_block_data=block)
        block_dismount = b.SetPassengerOfBlockPacket(passenger=102)
        actor_ride = b.SetActorLinkPacket(link=b.ActorLink(a=110, b=102, type=b.ActorLinkType.PASSENGER))
        actor_dismount = b.SetActorLinkPacket(link=b.ActorLink(a=110, b=102, type=b.ActorLinkType.NONE))
        for kind in ("sheep", "cow", "pig", "iron_golem"):
            with self.subTest(kind=kind):
                await self.apply(self.adult_mob(kind))
                standing = raw()
                self.assertGreater(standing, 0)
                for ride, dismount in ((block_ride, block_dismount), (actor_ride, actor_dismount)):
                    with self.subTest(ride=type(ride).__name__):
                        await self.apply(ride, move(forced=True))
                        self.assertIsNone(raw())
                        await self.apply(dismount, move(forced=False))
                        self.assertIsNone(raw())
                        await self.apply(move(forced=True))
                        self.assertEqual(raw(), standing)

    async def test_adult_mob_cannot_reuse_the_local_players_unique_id(self):
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(*self.mob_stage())

        def raw():
            return self.estimate((8.5, 220.375, 8.5), 2, target_runtime_id=2, raw=True)

        for kind in ("sheep", "cow", "pig", "iron_golem"):
            with self.subTest(kind=kind):
                await self.apply(self.adult_mob(kind, entity_id=1))
                self.assertIsNone(raw())
                await self.apply(self.adult_mob(kind))
                self.assertGreater(raw(), 0)

    async def test_adult_mob_requires_verified_vanilla_overworld_context(self):
        for version, palette, dimension, difficulty in (
            ("1.26.65", True, 0, 2), ("1.26.66", False, 0, 2),
            ("1.26.66", True, 2, 2), ("1.26.66", True, 0, 3),
        ):
            with self.subTest(version=version, palette=palette, dimension=dimension, difficulty=difficulty):
                with patch("endpilot.login.matches_vanilla_palette", return_value=palette):
                    await self.join(server_version=version, dimension=dimension, difficulty=difficulty, feet=False)
                await self.apply(*self.mob_stage(dimension), self.tnt(runtime_id=3, unique_id=103))
                for kind in ("sheep", "cow", "pig", "iron_golem"):
                    with self.subTest(kind=kind):
                        await self.apply(self.adult_mob(kind))
                        self.assertIsNone(self.estimate((8.5, 220.375, 8.5), 2, target_runtime_id=2, raw=True))
                        if kind == "pig":
                            self.assertIsNone(self.estimate_tnt(3, target_runtime_id=2))
                await self.bot.close()

    async def test_tnt_snapshots_follow_raw_actor_positions_and_removal(self):
        self.assertIsNone(self.bot.estimate_tnt_base_damage(2))
        b = self.b
        await self.join(self.tnt(actor_type="minecraft:creeper"))
        await self.apply(self.terrain())
        self.assertIsNone(self.estimate_tnt())
        await self.apply(self.tnt())
        first = self.estimate_tnt()
        self.assertEqual(first, TntDamageEstimate((7.375, 220, 9.25), 15.4375))
        self.assertEqual(self.estimate_tnt(target_runtime_id=self.bot.player_id), first)
        self.assertIsNone(self.estimate_tnt(target_runtime_id=True))
        self.assertIsNone(self.estimate_tnt(target_runtime_id=1.0))
        self.assertIsNone(self.estimate_tnt(True))
        self.assertIsNone(self.estimate_tnt(2.0))
        self.assertIsNone(self.estimate_tnt(1))
        with self.assertRaises(FrozenInstanceError):
            first.base_damage = 0

        await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=2, new_position_x=8.375)))
        second = self.estimate_tnt()
        self.assertEqual(second, TntDamageEstimate((8.375, 220, 9.25), 22.0))
        self.assertEqual(first.center, (7.375, 220, 9.25))
        await self.apply(b.MoveActorAbsolutePacket(move_data=b.MoveActorAbsoluteData(
            runtime_id=2, pos=b.Vec3(x=4.375, y=220, z=9.25),
        )))
        self.assertEqual(self.estimate_tnt(), TntDamageEstimate((4.375, 220, 9.25), 1.0))
        await self.apply(b.RemoveActorPacket(entity_id=102))
        self.assertIsNone(self.estimate_tnt())

    async def test_tnt_pig_uses_width_at_observed_source_and_requires_current_feet(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        center = (3.25, 220.5, 8.5)
        source = self.tnt(center, runtime_id=3, unique_id=103)

        def estimate():
            return self.estimate_tnt(3, target_runtime_id=2)

        await self.apply(*self.mob_stage(), source)
        self.assertIsNone(estimate())
        await self.apply(self.adult_mob("pig"))
        near = estimate()
        self.assertEqual(near.center, center)
        self.assertLess(1, near.base_damage)
        self.assertLess(near.base_damage, 2)
        self.assertIsNone(self.estimate_tnt(3))
        self.assertIsNone(self.estimate(center, 4, target_runtime_id=2, raw=True))

        await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=3, new_position_x=3)))
        self.assertEqual(estimate(), TntDamageEstimate((3.0, 220.5, 8.5), 0.0))
        await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=3, new_position_x=3.25)))
        self.assertEqual(estimate(), near)
        await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=2, new_position_x=11.5, is_on_ground=True, force_move=True,
        )))
        self.assertIsNone(estimate())
        await self.apply(self.adult_mob("pig"), b.UpdateBlockPacket(
            pos=b.BlockPos(x=8, y=220, z=8), runtime_id=2781850042, layer=0,
        ))
        self.assertIsNone(estimate())
        await self.apply(*self.mob_stage())
        self.assertEqual(estimate(), near)
        await self.apply(b.RemoveActorPacket(entity_id=102), self.adult_mob("cow", entity_id=202))
        self.assertIsNone(estimate())
        await self.apply(self.adult_mob("pig", entity_id=302, climate=None))
        self.assertIsNone(estimate())
        await self.apply(self.adult_mob("pig", entity_id=402))
        self.assertEqual(estimate(), near)
        await self.apply(b.RemoveActorPacket(entity_id=103))
        self.assertIsNone(estimate())

    async def test_tnt_iron_golem_requires_its_own_current_geometry_and_source(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        center = (2.95, 220.5, 8.5)
        source = self.tnt(center, runtime_id=3, unique_id=103)
        golem = self.adult_mob("iron_golem")
        center = tuple(getattr(source.pos, axis) for axis in "xyz")

        def estimate():
            return self.estimate_tnt(3, target_runtime_id=2)

        await self.apply(*self.mob_stage(), source)
        self.assertIsNone(estimate())
        await self.apply(self.adult_mob("sheep"))
        self.assertIsNone(estimate())
        await self.apply(self.adult_mob("iron_golem", width=0.9))
        self.assertIsNone(estimate())
        await self.apply(self.adult_mob("iron_golem", absorption=None))
        self.assertIsNone(estimate())
        await self.apply(golem)

        near = estimate()
        self.assertEqual(near.center, center)
        self.assertLess(1.0, near.base_damage)
        self.assertLess(near.base_damage, 2.0)
        self.assertIsNone(self.estimate(center, 4, target_runtime_id=2, raw=True))

        await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=3, new_position_x=2.75)))
        self.assertEqual(estimate(), TntDamageEstimate((2.75, 220.5, 8.5), 0.0))
        await self.apply(source)
        self.assertEqual(estimate(), near)

        await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=2, new_position_x=11.5, is_on_ground=True, force_move=True,
        )))
        self.assertIsNone(estimate())
        await self.apply(golem, b.UpdateBlockPacket(pos=b.BlockPos(x=8, y=220, z=8), runtime_id=2781850042, layer=0))
        self.assertIsNone(estimate())
        await self.apply(*self.mob_stage())
        self.assertEqual(estimate(), near)

        await self.apply(b.RemoveActorPacket(entity_id=102))
        self.assertIsNone(estimate())
        await self.apply(self.adult_mob("iron_golem", entity_id=202, absorption=None))
        self.assertIsNone(estimate())
        await self.apply(self.attributes(actor=2, absorption=0))
        self.assertEqual(estimate(), near)
        await self.apply(b.RemoveActorPacket(entity_id=103))
        self.assertIsNone(estimate())

    def remote_player(self, *, entity_id=102):
        b = self.b
        player = UUID(int=entity_id)
        body = b.SynchedActorData.CopyableDataList(data=[
            *self.metadata(remote=True).data, b.DataItemEntry(id=38, payload=b.DataItemFloatPayload(value=1.0)),
        ])
        return (
            b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                action=b.PlayerListPacketType.ADD, uuid=player, id=entity_id, name="Target",
            )]),
            b.AddPlayerPacket(runtime_id=2, uuid=player, name="Target", player_game_type=b.GameType.SURVIVAL,
                              pos=b.Vec3(x=12.375, y=220, z=9.25), unpack=body,
                              abilities_data=b.SerializedAbilitiesData(target_player=entity_id)),
        )

    async def test_tnt_remote_player_requires_current_grounded_player_and_terrain(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        center = (7.375, 220, 9.25)
        source = self.tnt(center, runtime_id=3, unique_id=103)
        listed, player = self.remote_player()
        move = self.move()
        move.player_id = 2

        def estimate():
            return self.estimate_tnt(3, target_runtime_id=2)

        await self.apply(*self.mob_stage(), source, listed, move)
        self.assertIsNone(estimate())
        await self.apply(player)
        self.assertIsNone(estimate())
        self.assertEqual(self.estimate(center, 4, target_runtime_id=2, raw=True), 15.4375)
        await self.apply(move)
        expected = TntDamageEstimate(center, 15.4375)
        self.assertEqual(estimate(), expected)

        await self.apply(*self.equipment(), b.MobArmorEquipmentPacket(runtime_id=2, torso=self.stack(50)),
                         self.attributes(actor=2, health=4, absorption=1))
        self.assertEqual(estimate(), expected)
        self.assertIsNone(self.estimate(center, 4, target_runtime_id=2))

        move.on_ground = False
        await self.apply(move)
        self.assertIsNone(estimate())
        move.on_ground = True
        await self.apply(move)
        self.assertEqual(estimate(), expected)
        await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=2, new_position_x=12.375, is_on_ground=True, force_move=True,
        )))
        self.assertIsNone(estimate())
        await self.apply(move)
        self.assertEqual(estimate(), expected)

        await self.apply(self.terrain())
        self.assertEqual(self.estimate(center, 4, target_runtime_id=2, raw=True), expected.base_damage)
        self.assertIsNone(estimate())
        await self.apply(*self.mob_stage())
        self.assertEqual(estimate(), expected)
        await self.apply(b.RemoveActorPacket(entity_id=102), move)
        self.assertIsNone(estimate())
        listed, player = self.remote_player(entity_id=202)
        await self.apply(player)
        self.assertIsNone(estimate())
        await self.apply(b.UpdatePlayerGameTypePacket(target_player=202, player_game_type=b.GameType.CREATIVE),
                         listed, move)
        self.assertIsNone(estimate())
        await self.apply(b.UpdatePlayerGameTypePacket(target_player=202, player_game_type=b.GameType.SURVIVAL))
        self.assertEqual(estimate(), expected)
        await self.apply(b.RemoveActorPacket(entity_id=103))
        self.assertIsNone(estimate())

    async def test_tnt_remote_player_accepts_only_encoded_integral_support_heights(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        await self.apply(*self.remote_player())

        def support(y, runtime_id):
            return b.UpdateBlockPacket(pos=b.BlockPos(x=12, y=y, z=9), runtime_id=runtime_id, layer=0)

        def move(y, *, grounded=True):
            return b.MovePlayerPacket(
                player_id=2, pos=b.Vec3(x=12.375, y=y, z=9.25), on_ground=grounded,
            )

        def estimate():
            return self.estimate_tnt(3, target_runtime_id=2)

        for feet_y in (1, -1, 220, 0):
            with self.subTest(feet_y=feet_y):
                center = (7.375, feet_y, 9.25)
                chunks = range((feet_y - 2) // 16, (feet_y + 3) // 16 + 1)
                await self.apply(*(self.terrain(sub_chunk_y=y) for y in chunks),
                                 support(feet_y - 1, 0x80310E21),
                                 self.tnt(center, runtime_id=3, unique_id=103), move(feet_y + 1.62001))
                self.assertEqual(estimate(), TntDamageEstimate(center, 15.4375))

        # Stock protocol 2225 reports this height for feet at Y=0.
        wire_y = 1.6200100183486938
        await self.apply(move(wire_y, grounded=False))
        self.assertIsNone(estimate())
        await self.apply(move(wire_y))
        self.assertEqual(estimate(), TntDamageEstimate((7.375, 0, 9.25), 15.4375))

        # Adjacent binary32 heights are distinguishable even when the same stone is observed.
        for non_integral_wire in (1.6200098991394043, 1.6200101375579834):
            with self.subTest(wire_y=non_integral_wire):
                await self.apply(move(non_integral_wire))
                self.assertIsNone(estimate())

        await self.apply(support(0, 2747170404), move(0.5 + 1.62001))  # Bottom smooth stone slab.
        self.assertEqual(self.bot.observed_block_collision_boxes((12, 0, 9)), ((0, 0, 0, 1, 0.5, 1),))
        self.assertIsNone(estimate())

    async def test_tnt_remote_player_requires_verified_vanilla_survival_context(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(server_version="1.26.66", feet=False)
        center = (7.375, 220, 9.25)
        source = self.tnt(center, runtime_id=3, unique_id=103)
        move = self.move()
        move.player_id = 2
        listed, player = self.remote_player()
        player.player_game_type = b.GameType.DEFAULT

        def estimate():
            return self.estimate_tnt(3, target_runtime_id=2)

        await self.apply(*self.mob_stage(), listed, player, move, source)
        self.assertIsNotNone(estimate())
        await self.apply(b.SetDefaultGameTypePacket(default_game_type=b.GameType.CREATIVE))
        self.assertIsNone(estimate())
        await self.apply(b.UpdatePlayerGameTypePacket(target_player=102, player_game_type=b.GameType.SURVIVAL))
        self.assertIsNotNone(estimate())
        await self.apply(b.UpdatePlayerGameTypePacket(target_player=102, player_game_type=b.GameType.DEFAULT))
        self.assertIsNone(estimate())
        await self.apply(b.SetDefaultGameTypePacket(default_game_type=b.GameType.SURVIVAL))
        self.assertIsNotNone(estimate())
        await self.apply(b.UpdatePlayerGameTypePacket(target_player=102, player_game_type=b.GameType.UNDEFINED))
        self.assertIsNone(estimate())

        await self.apply(b.UpdatePlayerGameTypePacket(target_player=102, player_game_type=b.GameType.CREATIVE))
        self.assertIsNone(estimate())
        self.assertEqual(self.estimate(center, 4, target_runtime_id=2, raw=True), 15.4375)
        await self.apply(b.UpdatePlayerGameTypePacket(target_player=102, player_game_type=b.GameType.SURVIVAL),
                         move, b.SetDifficultyPacket(difficulty=b.Difficulty.HARD))
        self.assertIsNone(estimate())
        await self.apply(b.SetDifficultyPacket(difficulty=b.Difficulty.NORMAL))
        self.assertIsNotNone(estimate())

        await self.apply(b.ChangeDimensionPacket(dimension_id=1))
        self.assertIsNone(estimate())
        await self.apply(b.PlayerActionPacket(runtime_id=1, action=b.PlayerActionType.CHANGE_DIMENSION_ACK),
                         *self.mob_stage(1), *self.remote_player(), move, source)
        self.assertIsNone(estimate())

    async def test_tnt_requires_current_standing_geometry_and_relevant_terrain(self):
        b = self.b
        await self.join()
        await self.apply(self.tnt())
        self.assertIsNone(self.estimate_tnt())
        self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(self.tnt((4, 220, 9.25)))
        self.assertEqual(self.estimate_tnt(), TntDamageEstimate((4, 220, 9.25), 0.0))
        self.assertEqual(self.estimate_tnt_damage(), 0.0)
        flag = 1 << int(b.ActorFlags.SNEAKING)
        await self.apply(self.terrain(), self.tnt(),
                         b.SetActorDataPacket(id=1, packed_items=self.metadata(low=flag, size=False)))
        self.assertIsNone(self.estimate_tnt())
        self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(b.SetActorDataPacket(id=1, packed_items=self.metadata(size=False)))
        self.assertEqual(self.estimate_tnt().base_damage, 15.4375)
        self.assertIsNone(self.estimate_tnt_damage())

    async def test_tnt_damage_applies_ordinary_armor_on_each_known_difficulty(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        await self.apply(self.terrain(), self.tnt())
        before = self.estimate_tnt()
        for difficulty in (b.Difficulty.PEACEFUL, b.Difficulty.EASY, b.Difficulty.NORMAL, b.Difficulty.HARD):
            with self.subTest(difficulty=difficulty):
                await self.apply(b.SetDifficultyPacket(difficulty=difficulty), self.armor())
                self.assertEqual(self.bot.world_difficulty, int(difficulty))
                self.assertEqual(self.estimate_tnt_damage(), before.base_damage)
                await self.apply(b.InventorySlotPacket(
                    inventory_id=b.ContainerID.ARMOR, slot=1, item=self.stack(50, b""),
                ))
                self.assertIsNone(self.estimate_tnt_damage())
                await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=self.stack(50)))
                self.assertAlmostEqual(self.estimate_tnt_damage(), 14.6965)
                self.assertEqual(self.estimate_tnt(), before)

        for difficulty in (b.Difficulty.COUNT, b.Difficulty.UNKNOWN):
            with self.subTest(difficulty=difficulty):
                await self.apply(b.SetDifficultyPacket(difficulty=difficulty))
                self.assertIsNone(self.estimate_tnt_damage())
                self.assertEqual(self.estimate_tnt(), before)

        await self.apply(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=2, new_position_x=4.0)))
        self.assertEqual(self.estimate_tnt_damage(), 0.0)
        await self.apply(b.RemoveActorPacket(entity_id=102))
        self.assertIsNone(self.estimate_tnt_damage())
        self.assertIsNone(self.estimate_tnt_damage(2.0))
        self.assertIsNone(self.estimate_tnt_damage(True))

    async def test_tnt_damage_requires_supported_vitals_and_equipment(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20))
        await self.apply(self.terrain(), self.tnt())
        self.assertIsNone(self.estimate_tnt_damage())
        for attributes in (self.attributes(health=0, absorption=0), self.attributes(health=20, absorption=2)):
            await self.apply(attributes)
            self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(self.attributes(absorption=0), b.MobEffectPacket(
            runtime_id=1, event_id=b.MobEffectPacket.Event.ADD, effect_id=11, effect_duration_ticks=60,
        ))
        self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(b.MobEffectPacket(runtime_id=1, event_id=b.MobEffectPacket.Event.REMOVE, effect_id=11))
        self.assertEqual(self.estimate_tnt_damage(), 15.4375)

        enchanted = self.stack(50, enchantment_data(b, 4, enchantment=b.Enchant.Type.BLAST_PROTECTION))
        for item in (self.stack(50, b""), enchanted):
            await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=item))
            self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(self.armor(), b.InventorySlotPacket(inventory_id=b.ContainerID.OFFHAND, slot=0, item=self.stack(51)))
        self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.OFFHAND, slot=0),
                         b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE))
        self.assertIsNone(self.estimate_tnt_damage())
        self.assertEqual(self.estimate_tnt().base_damage, 15.4375)

    async def test_tnt_requires_a_fresh_actor_in_each_dimension_and_session(self):
        b = self.b
        self.assertIsNone(self.bot.estimate_tnt_damage(2))
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        await self.apply(self.terrain(), self.tnt())
        first = self.estimate_tnt()
        self.assertIsNotNone(first)
        self.assertEqual(self.estimate_tnt_damage(), first.base_damage)
        await self.apply(b.ChangeDimensionPacket(dimension_id=1))
        self.assertIsNone(self.estimate_tnt())
        self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(b.PlayerActionPacket(runtime_id=1, action=b.PlayerActionType.CHANGE_DIMENSION_ACK),
                         self.move(), b.SetActorDataPacket(id=1, packed_items=self.metadata()), self.terrain(1))
        self.assertIsNone(self.estimate_tnt())
        await self.apply(self.tnt((8.375, 220, 9.25), unique_id=202))
        self.assertEqual(self.estimate_tnt().center, (8.375, 220, 9.25))
        await self.apply(b.DisconnectPacket())
        self.assertIsNone(self.estimate_tnt())
        self.assertIsNone(self.estimate_tnt_damage())
        await self.bot.close()
        await self.join()
        await self.apply(self.terrain())
        self.assertIsNone(self.estimate_tnt())
        self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(self.tnt((4.375, 220, 9.25), unique_id=302))
        self.assertEqual(self.estimate_tnt().center, (4.375, 220, 9.25))
        self.assertEqual(first.center, (7.375, 220, 9.25))

    async def test_archived_stone_row_uses_collision_exposure(self):
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0), difficulty=2)
        b = self.b
        floor = [(x, 219, z) for x in range(5, 16) for z in range(4, 14)]
        row = [(10, 221, z) for z in range(6, 11)]

        def stone(positions):
            return [b.UpdateBlockPacket(
                pos=b.BlockPos(x=x, y=y, z=z), runtime_id=0x80310E21, layer=0,
            ) for x, y, z in positions]

        center = (9.5, 220.1875, 8.5)
        await self.apply(self.terrain(), *stone(floor), RawPacket(b.MovePlayerPacket.ID, bytes.fromhex(_COVER_MOVE)))
        self.assertAlmostEqual(self.estimate(center, raw=True), 14.546372413635254, delta=0.00002)
        await self.apply(*stone(row))
        self.assertAlmostEqual(self.estimate(center, raw=True), 9.990047454833984, delta=0.00002)
        self.assertAlmostEqual(self.estimate(center), 9.990047454833984, delta=0.00002)

    async def test_absorption_effects_and_incomplete_or_shield_equipment_are_unknown(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20), difficulty=1)
        await self.apply(self.terrain())
        self.assertIsNone(self.estimate())
        await self.apply(self.attributes(actor=2, absorption=0))
        self.assertIsNone(self.estimate())
        await self.apply(self.attributes(absorption=2))
        self.assertIsNone(self.estimate())
        await self.apply(self.attributes(absorption=0), b.MobEffectPacket(
            runtime_id=1, event_id=b.MobEffectPacket.Event.ADD, effect_id=11, effect_duration_ticks=60,
        ))
        self.assertIsNone(self.estimate())
        await self.apply(b.MobEffectPacket(runtime_id=1, event_id=b.MobEffectPacket.Event.REMOVE, effect_id=11))
        self.assertAlmostEqual(self.estimate(), 7.92434024810791, delta=0.00002)

        # BDS item-stack verdicts can transfer a known type and net ID with no item data.
        await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=self.stack(50, b"")))
        self.assertIsNone(self.estimate())
        enchanted = self.stack(50, enchantment_data(b, 4, enchantment=b.Enchant.Type.PROTECTION))
        await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=enchanted))
        self.assertIsNone(self.estimate())
        await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=self.stack(50)),
                         b.InventorySlotPacket(inventory_id=b.ContainerID.OFFHAND, slot=0, item=self.stack(51)))
        self.assertIsNone(self.estimate())
        self.assertAlmostEqual(self.estimate(raw=True), 7.92434024810791, delta=0.00002)

    async def test_verified_iron_chestplate_protection_applies_after_ordinary_armor(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(*self.equipment(), self.attributes(health=20, absorption=0), server_version="1.26.66")
        await self.apply(self.terrain(), self.tnt())
        center, radius = (9.5, 220.375, 9.25), 2.0
        raw = self.estimate(center, radius, raw=True)

        def chest(stack):
            return b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=stack)

        await self.apply(chest(self.stack(50)))
        plain = self.estimate(center, radius)
        self.assertLess(plain, raw)
        for kind, multiplier in ((b.Enchant.Type.PROTECTION, 0.88), (b.Enchant.Type.BLAST_PROTECTION, 0.76)):
            with self.subTest(enchantment=kind):
                await self.apply(chest(self.stack(50, enchantment_data(b, 3, enchantment=kind) + bytes(8))))
                self.assertEqual(self.estimate(center, radius, raw=True), raw)
                self.assertEqual(self.estimate(center, radius), plain * multiplier)
                self.assertEqual(self.estimate(center, radius, target_runtime_id=1), plain * multiplier)
                self.assertIsNone(self.estimate_tnt_damage())
                self.assertIsNotNone(self.estimate_tnt())

    async def test_enchanted_armor_requires_identified_unmixed_equipment(self):
        b = self.b
        protection, blast = b.Enchant.Type.PROTECTION, b.Enchant.Type.BLAST_PROTECTION
        data = enchantment_data(b, 3, enchantment=protection) + bytes(8)
        stored = b"\x09\x12\x00StoredEnchantments\x00\x00\x00\x00\x00"
        empty = b.SerializedNetworkItemStackDescriptor()
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(*self.equipment(), self.attributes(health=20, absorption=0), server_version="1.26.66")
        await self.apply(self.terrain(), b.ItemRegistryPacket(items=[
            b.ItemData(id=50, name="minecraft:iron_chestplate"),
            b.ItemData(id=51, name="minecraft:diamond_chestplate"),
            b.ItemData(id=52, name="minecraft:iron_helmet"),
            b.ItemData(id=53, name="minecraft:stick"),
        ]))
        raw = self.estimate(raw=True)
        for name, helmet, chest, offhand in (
            ("other chestplate", empty, self.stack(51, data), empty),
            ("other armor", self.stack(52), self.stack(50, data), empty),
            ("occupied hand", empty, self.stack(50, data), self.stack(53)),
            ("unknown registry entry", empty, self.stack(54, data), empty),
            ("other level", empty, self.stack(50, enchantment_data(b, 4, enchantment=protection) + bytes(8)), empty),
            ("mixed enchantments", empty, self.stack(50, enchantment_data(
                b, 3, enchantment=protection, additional=((blast, 3),),
            ) + bytes(8)), empty),
            ("extra enchantment metadata", empty, self.stack(50, data[:-9] + stored + data[-9:]), empty),
            ("truncated item data", empty, self.stack(50, data[:24]), empty),
        ):
            with self.subTest(loadout=name):
                await self.apply(self.armor(helmet, chest, empty, empty),
                                 b.InventorySlotPacket(inventory_id=b.ContainerID.OFFHAND, slot=0, item=offhand))
                self.assertIsNone(self.estimate())
                self.assertEqual(self.estimate(raw=True), raw)

    async def test_enchanted_armor_requires_verified_normal_overworld_context(self):
        b = self.b
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.join(*self.equipment(), self.attributes(health=20, absorption=0), server_version="1.26.66")
        enchanted = self.stack(50, enchantment_data(b, 3, enchantment=b.Enchant.Type.PROTECTION) + bytes(8))
        await self.apply(self.terrain(), b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=enchanted))
        original = self.estimate()
        self.assertIsNotNone(original)
        raw = self.estimate(raw=True)
        await self.apply(b.SetDifficultyPacket(difficulty=b.Difficulty.HARD))
        self.assertIsNone(self.estimate())
        self.assertEqual(self.estimate(raw=True), raw)
        await self.apply(b.SetDifficultyPacket(difficulty=b.Difficulty.NORMAL))
        for field, value in (("reported_server_version", "1.26.60"), ("has_custom_blocks", True)):
            with self.subTest(field=field), patch.object(self.bot._session, field, value):
                self.assertIsNone(self.estimate())
                self.assertEqual(self.estimate(raw=True), raw)
        self.assertEqual(self.estimate(), original)

    async def test_armor_verdict_cannot_supply_destination_item_data(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        await self.open_personal_inventory()
        await self.apply(self.terrain(), b.InventorySlotPacket(
            inventory_id=b.ContainerID.INVENTORY, slot=9, item=self.stack(50),
        ))
        original = self.estimate()
        self.assertAlmostEqual(original, 7.92434024810791, delta=0.00002)

        equip, request_id = await self.submit_chestplate()
        await self.apply(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request_id, result=b.ItemStackNetResult.SUCCESS,
            containers=[self.correction("ARMOR_CONTAINER", 1, 1, 90),
                        self.correction("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 9, 0, None)],
        )]))
        self.assertEqual((await equip).result, b.ItemStackNetResult.SUCCESS)
        self.assertEqual(self.bot.armor_slots[1].user_data_buffer, bytes(10))
        self.assertIsNone(self.estimate())
        self.assertEqual(self.estimate(raw=True), original)
        chest = self.stack(50)
        chest.net_id_variant = 90
        await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=chest))
        self.assertAlmostEqual(self.estimate(), 7.278402328491211, delta=0.00002)

    async def test_success_missing_armor_slot_requires_observation_after_submission(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        await self.open_personal_inventory()
        await self.apply(self.terrain())
        raw_damage = self.estimate(raw=True)
        self.assertAlmostEqual(raw_damage, 7.92434024810791, delta=0.00002)
        chest = b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=self.stack(50))
        source = b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=9, item=self.stack(50))
        source_only = [self.correction("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 9, 0, None)]
        unrelated = b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=0)
        empty = b.SerializedNetworkItemStackDescriptor()
        new_armor = self.armor(empty, chest.item, empty, empty)

        for name, result, corrections, newer, expected in (
            ("success without corrections", b.ItemStackNetResult.SUCCESS, [], (), None),
            ("success with source correction", b.ItemStackNetResult.SUCCESS, source_only, (unrelated,), None),
            ("success after destination slot packet", b.ItemStackNetResult.SUCCESS, [], (chest,), 7.278402328491211),
            ("success after repeated empty armor content", b.ItemStackNetResult.SUCCESS, source_only,
             (self.armor(),), None),
            ("success after changed armor content", b.ItemStackNetResult.SUCCESS, source_only,
             (new_armor,), 7.278402328491211),
            ("failure", b.ItemStackNetResult.ERROR, None, (), raw_damage),
        ):
            with self.subTest(name=name):
                await self.apply(self.armor(), source)
                self.assertEqual(self.estimate(), raw_damage)
                equip, request_id = await self.submit_chestplate()
                await self.apply(*newer, b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                    client_request_id=request_id, result=result, containers=corrections,
                )]))
                self.assertEqual((await equip).result, result)
                self.assertEqual(self.estimate(raw=True), raw_damage)
                if expected is None:
                    self.assertEqual(self.bot.armor_slots[1].id, 0)
                    self.assertIsNone(self.estimate())
                    await self.apply(chest)
                    expected = 7.278402328491211
                self.assertAlmostEqual(self.estimate(), expected, delta=0.00002)
                self.assertEqual(self.estimate(raw=True), raw_damage)

    async def test_repeated_armor_report_cannot_supply_damage_after_opposite_endpoint_success(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        window = b.ContainerOpenPacket(container_id=2, type=b.ContainerType.INVENTORY, entity_unique_id=-1)
        chest = b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=self.stack(50))
        empty = b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1)
        main_chest = b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=9, item=self.stack(50))
        raw = TntDamageEstimate((7.375, 220, 9.25), 15.4375)
        await self.apply(window, self.terrain(), self.tnt(), chest)
        self.assertAlmostEqual(self.estimate_tnt_damage(), 14.6965)
        self.assertAlmostEqual(self.estimate(), 7.278402328491211, delta=0.00002)

        for taking in (True, False):
            with self.subTest(taking=taking):
                operation = (self.bot.unequip_armor(1, 9, timeout=2) if taking
                             else self.bot.equip_armor(9, 1, timeout=2))
                task, request_id = await self.submit_item_stack(operation)
                previous, fresh = (chest, empty) if taking else (empty, chest)
                fields = (1, 50) if taking else (0, None)
                await self.apply(previous)
                await self.apply(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                    client_request_id=request_id, result=b.ItemStackNetResult.SUCCESS,
                    containers=[self.correction("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", 9, *fields)],
                )]))
                self.assertEqual((await task).result, b.ItemStackNetResult.SUCCESS)
                self.assertEqual(self.bot.armor_slots[1].id, previous.item.id)
                self.assertEqual(self.estimate_tnt(), raw)
                unconfirmed_tnt, unconfirmed_sourceless = self.estimate_tnt_damage(), self.estimate()
                self.assertAlmostEqual(self.estimate(raw=True), 7.92434024810791, delta=0.00002)

                await self.apply(fresh)
                if taking:
                    await self.apply(main_chest)
                self.assertIsNone(unconfirmed_tnt)
                self.assertIsNone(unconfirmed_sourceless)
                self.assertAlmostEqual(self.estimate_tnt_damage(), 15.4375 if taking else 14.6965)
                self.assertAlmostEqual(
                    self.estimate(), 7.92434024810791 if taking else 7.278402328491211, delta=0.00002,
                )

    async def test_tnt_damage_waits_for_armor_observation_after_cursor_submission(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        window = b.ContainerOpenPacket(container_id=2, type=b.ContainerType.INVENTORY, entity_unique_id=-1)
        cursor = b.InventorySlotPacket(inventory_id=b.ContainerID.PLAYER_ONLY_UI, slot=0)
        chest = b.InventorySlotPacket(inventory_id=b.ContainerID.ARMOR, slot=1, item=self.stack(50))
        await self.apply(window, cursor, self.terrain(), self.tnt(), chest)
        self.assertAlmostEqual(self.estimate_tnt_damage(), 14.6965)
        task, request_id = await self.submit_item_stack(self.bot.click_window_slot(1, area="armor", timeout=2))
        self.assertEqual(self.bot.armor_slots[1].id, 50)
        self.assertIsNone(self.estimate_tnt_damage())
        self.assertEqual(self.estimate_tnt().base_damage, 15.4375)

        await self.apply(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request_id, result=b.ItemStackNetResult.ERROR,
        )]))
        self.assertEqual((await task).result, b.ItemStackNetResult.ERROR)
        self.assertIsNone(self.estimate_tnt_damage())
        await self.apply(chest)
        self.assertAlmostEqual(self.estimate_tnt_damage(), 14.6965)

    async def test_main_hand_equipment_packet_overrides_older_empty_slot(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        await self.apply(self.terrain())
        original = self.estimate()
        self.assertAlmostEqual(original, 7.92434024810791, delta=0.00002)
        shield = b.MobEquipmentPacket(
            runtime_id=2, container_id=b.ContainerID.INVENTORY, slot=0, selected_slot=0, item=self.stack(51),
        )
        await self.apply(shield)
        self.assertEqual(self.estimate(), original)
        shield.runtime_id = 1
        await self.apply(shield)
        self.assertEqual(self.bot.inventory_slots[0].id, 0)
        self.assertIsNone(self.estimate())
        self.assertEqual(self.estimate(raw=True), original)
        await self.apply(b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0))
        self.assertEqual(self.estimate(), original)

    async def test_remote_requires_standing_body_and_current_instance(self):
        b = self.b
        await self.join(feet=False)
        target = UUID(int=2)
        listed = b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
            action=b.PlayerListPacketType.ADD, uuid=target, id=102, name="Target",
        )])

        def player(*, size):
            return b.AddPlayerPacket(runtime_id=2, uuid=target, name="Target",
                                     pos=b.Vec3(x=12.375, y=220, z=9.25),
                                     unpack=self.metadata(size=size, remote=True),
                                     abilities_data=b.SerializedAbilitiesData(target_player=102))

        await self.apply(listed, player(size=False))
        self.assertIsNone(self.estimate(target_runtime_id=2, raw=True))
        await self.apply(b.SetActorDataPacket(id=2, packed_items=self.metadata(remote=True)))
        self.assertEqual(self.estimate(radius=1, target_runtime_id=2), 0.0)
        await self.apply(self.terrain())
        self.assertAlmostEqual(self.estimate(target_runtime_id=2, raw=True), 7.92434024810791, delta=0.00002)
        self.assertIsNone(self.estimate(target_runtime_id=2))
        self.assertIsNone(self.estimate(raw=True))
        flag = 1 << int(b.ActorFlags.SNEAKING)
        await self.apply(b.SetActorDataPacket(id=2, packed_items=self.metadata(low=flag, high=None, size=False)))
        self.assertIsNone(self.estimate(target_runtime_id=2, raw=True))
        sleep_bit = 1 << (int(b.ActorFlags.SLEEPING) - 64)
        remote_move = self.move()
        remote_move.player_id = 2
        await self.apply(b.SetActorDataPacket(id=2, packed_items=self.metadata(high=sleep_bit, size=False)),
                         remote_move)
        self.assertIsNone(self.estimate(target_runtime_id=2, raw=True))
        await self.apply(b.SetActorDataPacket(id=2, packed_items=self.metadata(size=False)))
        self.assertIsNone(self.estimate(target_runtime_id=2, raw=True))
        await self.apply(remote_move)
        self.assertAlmostEqual(self.estimate(target_runtime_id=2, raw=True), 7.92434024810791, delta=0.00002)
        await self.apply(b.RemoveActorPacket(entity_id=102), player(size=False))
        self.assertIsNone(self.estimate(target_runtime_id=2, raw=True))

    async def test_same_dimension_respawn_accepts_sparse_width_and_height(self):
        b = self.b
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        await self.apply(self.terrain())
        original = self.estimate(raw=True)
        self.assertAlmostEqual(original, 7.92434024810791, delta=0.00002)
        await self.apply(b.RespawnPacket(runtime_id=1, state=b.PlayerRespawnState.SEARCHING_FOR_SPAWN))
        self.assertIsNone(self.estimate(raw=True))
        await self.apply(b.RespawnPacket(runtime_id=1, state=b.PlayerRespawnState.READY_TO_SPAWN),
                         self.move(), b.SetActorDataPacket(id=1, packed_items=self.metadata(size=False)))
        self.assertIsNone(self.estimate(raw=True))

        def dimension(index, value):
            metadata = b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=index, payload=b.DataItemFloatPayload(value=value)),
            ])
            return b.SetActorDataPacket(id=1, packed_items=metadata)

        await self.apply(dimension(53, 0.6))
        self.assertIsNone(self.estimate(raw=True))
        await self.apply(dimension(54, 1.8))
        self.assertEqual(self.estimate(raw=True), original)

    async def test_dimension_disconnect_close_and_rejoin_require_fresh_state(self):
        b = self.b
        self.assertIsNone(self.bot.estimate_sourceless_explosion_damage(_CENTER, _RADIUS))
        await self.join(*self.equipment(), self.attributes(health=20, absorption=0))
        await self.apply(self.terrain())
        self.assertIsNotNone(self.estimate())
        await self.apply(b.ChangeDimensionPacket(dimension_id=1))
        self.assertIsNone(self.estimate(raw=True))
        await self.apply(b.PlayerActionPacket(runtime_id=1, action=b.PlayerActionType.CHANGE_DIMENSION_ACK))
        self.assertIsNone(self.estimate(raw=True))
        await self.apply(self.move(), b.SetActorDataPacket(id=1, packed_items=self.metadata()), self.terrain(1))
        self.assertIsNotNone(self.estimate(raw=True))
        await self.apply(b.DisconnectPacket())
        self.assertIsNone(self.estimate(raw=True))
        await self.bot.close()
        self.assertIsNone(self.estimate())
        await self.join()
        await self.apply(self.terrain())
        self.assertIsNone(self.estimate())
        self.assertIsNotNone(self.estimate(raw=True))
