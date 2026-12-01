import asyncio
from dataclasses import FrozenInstanceError
from hashlib import sha256
from itertools import product
from pathlib import Path
from types import MappingProxyType
import unittest
from unittest.mock import patch
import zlib

from bedrock_protocol import nbt

from endpilot import (
    BlockEntityUpdate, BlockObservation, BlockState, BlockStateObservation, Bot, ColumnCoverageInvalidated,
    DimensionBounds, RecoverableError,
)
from endpilot.block_data import _catalog, _state_lookup
from endpilot.compression import PacketConnection
from endpilot.login import JoinSession
from endpilot.protocol import RawPacket, read_batch, write_batch
from test_subchunks import solid_sub_chunk


class Transport:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []

    async def recv(self):
        frame = await self.incoming.get()
        if isinstance(frame, Exception):
            raise frame
        return frame

    async def send(self, frame):
        self.sent.append(frame)

    async def close(self):
        pass


class WorldObservationTests(unittest.IsolatedAsyncioTestCase):
    async def connect(self, *, auto=False, hashed_runtime_ids=False, protocol=2225, raw_observer=None,
                      custom_blocks=False):
        self.bot = Bot("Coverage", protocol=protocol)
        self.addAsyncCleanup(self.bot.close)
        self.b = self.bot.protocol.binding
        self.transport = Transport()
        settings = self.b.NetworkSettingsPacket(
            compression_algorithm=self.b.PacketCompressionAlgorithm.ZLIB, compression_threshold=0,
        )
        packets = PacketConnection(self.transport, self.bot.protocol, settings)
        if raw_observer is not None:
            packets.subscribe_raw(raw_observer)
        session = JoinSession(packets, self.bot.identity, "http://127.0.0.1:19132")
        session.player_id, session.player_unique_id = 42, 7
        session.block_network_ids_are_hashes = hashed_runtime_ids
        session.has_custom_blocks = custom_blocks
        with patch.object(JoinSession, "connect_nethernet", return_value=session) as join:
            await self.bot.join_nethernet("http://127.0.0.1:19132", load_announced_terrain=auto)
            self.assertFalse(join.await_args.kwargs["retain_initial_chunks"])

    async def deliver(self, *packets):
        self.transport.incoming.put_nowait(b"\xff" + write_batch(map(self.bot.protocol.encode, packets)))
        await asyncio.sleep(0)

    def published(self, x):
        return self.b.NetworkChunkPublisherUpdatePacket(position=self.b.BlockPos(x=x, y=0, z=0), radius=32)

    def air(self, *sections, column=(0, 0), dimension=0):
        b = self.b
        return b.SubChunkPacket(
            dimension_type=dimension, center_pos=b.SubChunkPos(x=column[0], y=0, z=column[1]),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=y, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            ) for y in sections],
        )

    def inline_column(self):
        return self.b.LevelChunkPacket(
            pos=self.b.ChunkPos(x=0, z=0), dimension_id=0, sub_chunks_count=2,
            serialized_chunk=b"\x08\x01\x01\x54\x09\x01\x00\x01\x56",
        )

    def dimension_data(self, dimension=0, minimum=-32, height=64):
        return self.b.DimensionDataPacket(dimension_definitions={
            "test:bounds": self.b.DimensionDataPacket.DimensionDefinition(
                dimension_type=dimension, min_y=minimum, height_range=height,
            ),
        })

    async def join_dimension_session(self, dimension, *terrain, retain=False, hashed_runtime_ids=False,
                                     registry_checksum=0, block_properties=()):
        b = self.b
        self.transport = Transport()
        for packet in (
            b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
            b.ResourcePacksInfoPacket(), b.ResourcePackStackPacket(),
            b.StartGamePacket(runtime_id=4, entity_id=17,
                              block_network_ids_are_hashes=hashed_runtime_ids,
                              server_block_type_registry_checksum=registry_checksum,
                              block_properties=list(block_properties),
                              settings=b.LevelSettings(spawn_settings=b.SpawnSettings(dimension=dimension))),
            *terrain, b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
        ):
            self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(packet),)))
        with patch("endpilot.transport.nethernet.connect", return_value=self.transport):
            await self.bot.join_nethernet("http://127.0.0.1:19132", retain_initial_chunks=retain)

    async def observe_bounds_during_vehicle_teardown(self):
        b = self.b
        await self.deliver(b.SetActorLinkPacket(link=b.ActorLink(a=9, b=7, type=b.ActorLinkType.RIDING)))
        self.assertIsNotNone(self.bot.vehicle)
        seen = []

        def observe(change):
            end = self.bot.session_end
            seen.append((change.reason, None if end is None else end.kind, self.bot.dimension_bounds))

        self.bot.subscribe_vehicle_links(observe)
        return seen

    def entity(self, x, name=None):
        tag = nbt.CompoundTag()
        if name is not None:
            tag = nbt.CompoundTag({
                "id": nbt.StringTag("Chest"), "x": nbt.IntTag(x), "y": nbt.IntTag(20), "z": nbt.IntTag(9),
                "BlockEntityVersion": nbt.IntTag(0), "CustomName": nbt.StringTag(name),
                "Items": nbt.ListTag([nbt.CompoundTag({"Slot": nbt.ByteTag(0), "Count": nbt.ByteTag(2)})]),
                "Extra": nbt.CompoundTag({"Long": nbt.Int64Tag(1 << 40), "Array": nbt.IntArrayTag([0, 3])}),
            })
        return self.b.BlockActorDataPacket(pos=self.b.BlockPos(x=x, y=20, z=9), data=tag)

    def entity_section(self, *packets, prefix=bytes((9, 1, 1, 1, 2)), tail=b""):
        b = self.b
        roots = b"".join(self.bot.protocol.encode(b.BlockActorDataPacket(
            pos=b.BlockPos(x=0, y=0, z=0), data=packet.data,
        )).body[3:] for packet in packets)
        data = prefix + roots + tail
        return b.SubChunkPacket(center_pos=b.SubChunkPos(x=0, y=1, z=0), dimension_type=0, sub_chunk_data=[
            b.SubChunkPacket.SubChunkPacketData(result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
                                               serialized_sub_chunk=data),
        ])

    async def test_observed_block_state_decodes_each_layer_and_retains_its_properties(self):
        position = (3, 64, 7)
        properties = {"minecraft:corner": "outer_left", "upside_down_bit": 1, "weirdo_direction": 2}
        for hashed, stairs_id, replacement_id, water_id in (
            (True, 3671572261, 3688141530, 1334811448),
            (False, 1888, 1870, 14124),
        ):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                b = self.b
                pos = b.BlockPos(x=3, y=64, z=7)
                await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=stairs_id),
                                   b.UpdateBlockPacket(pos=pos, runtime_id=water_id, layer=1))

                snapshot = self.bot.observed_block_state(position)
                self.assertEqual(snapshot, BlockStateObservation(
                    position, stairs_id, 0, "minecraft:oak_stairs", properties,
                ))
                for key, value in properties.items():
                    self.assertIs(type(snapshot.properties[key]), type(value))
                extra = self.bot.observed_block_state(position, layer=1)
                self.assertEqual(extra, BlockStateObservation(position, water_id, 1, "minecraft:water",
                                                              {"liquid_depth": 2}))
                self.assertEqual((snapshot.light_filter, extra.light_filter), (0, 1))
                with self.assertRaises(TypeError):
                    snapshot.properties["weirdo_direction"] = 0
                with self.assertRaises(FrozenInstanceError):
                    snapshot.name = "minecraft:air"

                await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=replacement_id))
                current = self.bot.observed_block_state(position)
                self.assertEqual(current, BlockStateObservation(position, replacement_id, 0, "minecraft:oak_stairs", {
                    "minecraft:corner": "inner_left", "upside_down_bit": 1, "weirdo_direction": 0,
                }))
                self.assertEqual(snapshot.properties, properties)
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()

    async def test_block_state_by_id_resolves_saved_button_ids_after_release(self):
        position = (-2, 220, 4)
        for hashed, released_id, pressed_id in ((True, 700331717, 4252161312), (False, 2791, 2797)):
            with self.subTest(hashed=hashed):
                _catalog.cache_clear()
                _state_lookup.cache_clear()
                await self.connect(hashed_runtime_ids=hashed)
                b = self.b
                pos = b.BlockPos(x=position[0], y=position[1], z=position[2])
                self.assertIsNone(self.bot.observed_block(position))
                # Both lookup tables are available on the first query after a cold join.
                with patch("endpilot.block_data.files", side_effect=AssertionError("unexpected palette I/O")):
                    initial = self.bot.block_state_by_id(released_id)
                expected_released = {"facing_direction": 1, "button_pressed_bit": 0}
                expected_pressed = {"facing_direction": 1, "button_pressed_bit": 1}
                self.assertEqual(initial, BlockState(released_id, "minecraft:stone_button", expected_released))

                await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=pressed_id))
                saved_pressed = self.bot.observed_block(position).runtime_id
                pressed = self.bot.block_state_by_id(saved_pressed)
                await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=released_id))
                saved_released = self.bot.observed_block(position).runtime_id
                self.assertEqual(self.bot.block_state_by_id(saved_pressed), pressed)
                self.assertEqual(pressed, BlockState(pressed_id, "minecraft:stone_button", expected_pressed))
                self.assertEqual(self.bot.block_state_by_id(saved_released), initial)
                self.assertIs(type(pressed.properties["button_pressed_bit"]), int)
                if hashed:
                    self.assertEqual(self.bot.block_state_by_id(pressed_id - (1 << 32)), pressed)
                    self.assertIsNone(self.bot.block_state_by_id(pressed_id + (1 << 32)))
                for invalid in (-2147483649, -2, False, "2797", 0xFFFFFFFF, 0xFFFFFFFE):
                    self.assertIsNone(self.bot.block_state_by_id(invalid))
                with self.assertRaises(FrozenInstanceError):
                    pressed.runtime_id = saved_released
                with self.assertRaises(TypeError):
                    pressed.properties["button_pressed_bit"] = 0
                self.assertEqual(self.transport.sent, [])
                await self.deliver(b.DisconnectPacket())
                self.assertEqual(self.bot.session_end.kind, "server_disconnect")
                self.assertIsNone(self.bot.block_state_by_id(saved_pressed))
                await self.bot.close()
                self.assertIsNone(self.bot.block_state_by_id(saved_pressed))
                self.assertEqual(pressed.properties, expected_pressed)

    def test_block_state_by_id_before_join_and_snapshot_owns_properties(self):
        self.assertIsNone(Bot().block_state_by_id(700331717))
        properties = {"facing_direction": 2}
        state = BlockState(1838280610, "minecraft:piston", properties)
        properties["facing_direction"] = 4
        self.assertEqual(state.properties, {"facing_direction": 2})

    def test_block_state_observation_copies_input_properties(self):
        properties = {"facing_direction": 2}
        snapshot = BlockStateObservation((3, 64, 7), 1838280610, 0, "minecraft:piston", properties)
        properties["facing_direction"] = 4
        self.assertEqual(snapshot.properties, {"facing_direction": 2})

    async def test_2193_block_state_uses_the_verified_session_registry(self):
        stock_checksum = 0xE21C8F23F7AC6CD2
        declaration_digest = sha256(b"\x0dminecraft:air\x0a\x00\x00").hexdigest()
        states = (
            (3317, 2150698529, "minecraft:stone", {}),
            (1900, 4065577688, "minecraft:oak_log", {"pillar_axis": "x"}),
            (1901, 1881223534, "minecraft:oak_log", {"pillar_axis": "z"}),
            (7453, 3994633841, "minecraft:redstone_wire", {"redstone_signal": 0}),
            (17025, 3690217760, "minecraft:air", {}),
        )
        position = (3, 64, 7)
        for hashed in (False, True):
            for checksum, declaration_name in ((stock_checksum, "minecraft:air"),
                                               (0x449B4D8291A8C9A2, "minecraft:air"),
                                               (stock_checksum, "custom:air")):
                with self.subTest(hashed=hashed, checksum=checksum, declaration=declaration_name):
                    self.bot = Bot(protocol=2193)
                    self.addAsyncCleanup(self.bot.close)
                    self.b = self.bot.protocol.binding
                    declaration = self.b.ServerBlockProperty(name=declaration_name, tag=nbt.CompoundTag())
                    with patch("endpilot.block_data._VANILLA_BLOCK_PROPERTIES_SHA256", declaration_digest):
                        await self.join_dimension_session(0, hashed_runtime_ids=hashed, registry_checksum=checksum,
                                                          block_properties=(declaration,))
                    verified = checksum == stock_checksum and declaration_name == "minecraft:air"
                    pos = self.b.BlockPos(x=3, y=64, z=7)
                    for sequential_id, network_hash, name, properties in states:
                        runtime_id = network_hash if hashed else sequential_id
                        update = self.b.UpdateBlockPacket(pos=pos, runtime_id=runtime_id)
                        self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(update),)))
                        await asyncio.sleep(0)
                        observed = self.bot.observed_block_state(position)
                        direct = self.bot.block_state_by_id(runtime_id)
                        if verified:
                            self.assertEqual(observed, BlockStateObservation(position, runtime_id, 0, name, properties))
                            self.assertEqual(direct, BlockState(runtime_id, name, properties))
                            self.assertIsNone(direct.light_emission)
                            self.assertIsNone(direct.light_filter)
                        else:
                            self.assertIsNone(observed)
                            self.assertIsNone(direct)
                    self.assertIsNone(self.bot.block_state_by_id(0xFFFFFFFE if hashed else 9938))
                    self.assertIsNone(self.bot.block_state_by_id(3445030839 if hashed else 22091))
                    await self.bot.close()

    async def test_block_read_requires_2193_registry_verification_in_the_session(self):
        position = (3, 64, 7)
        runtime_id = 2150698529
        for protocol in (2193, 2225):
            with self.subTest(protocol=protocol):
                await self.connect(hashed_runtime_ids=True, protocol=protocol)
                pos = self.b.BlockPos(x=3, y=64, z=7)
                await self.deliver(self.b.UpdateBlockPacket(pos=pos, runtime_id=runtime_id))
                if protocol == 2225:
                    self.assertEqual(self.bot.observed_block_state(position).name, "minecraft:stone")
                    self.assertEqual(self.bot.block_state_by_id(runtime_id).name, "minecraft:stone")
                    self.bot._blocks._protocol = 2193

                self.assertIsNone(self.bot.observed_block_state(position))
                self.assertIsNone(self.bot.block_state_by_id(runtime_id))
                await self.bot.close()

    async def test_verified_2193_water_state_does_not_admit_boat_placement(self):
        self.bot = Bot(protocol=2193)
        self.addAsyncCleanup(self.bot.close)
        b = self.b = self.bot.protocol.binding
        position = (0, 64, 0)
        item_id = 378
        water = 0x483B8B2A
        declaration = b.ServerBlockProperty(name="minecraft:air", tag=nbt.CompoundTag())
        declaration_digest = sha256(b"\x0dminecraft:air\x0a\x00\x00").hexdigest()
        with patch("endpilot.block_data._VANILLA_BLOCK_PROPERTIES_SHA256", declaration_digest):
            await self.join_dimension_session(
                0, b.ItemRegistryPacket(items=[b.ItemData(id=item_id, name="minecraft:oak_boat")]),
                b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0,
                                      item=b.SerializedNetworkItemStackDescriptor(id=item_id, stack_size=1,
                                                                                 net_id_variant=7)),
                hashed_runtime_ids=True, registry_checksum=0xE21C8F23F7AC6CD2, block_properties=(declaration,),
            )
        pos = b.BlockPos(x=0, y=64, z=0)
        packets = (b.UpdateBlockPacket(pos=pos, runtime_id=water),
                   b.MovePlayerPacket(player_id=4, pos=b.Vec3(x=0.5, y=66.0, z=0.5)))
        self.transport.incoming.put_nowait(write_batch(map(self.bot.protocol.encode, packets)))
        await asyncio.sleep(0)
        expected = BlockStateObservation(position, water, 0, "minecraft:water", {"liquid_depth": 0})
        self.assertEqual(self.bot.observed_block_state(position), expected)
        self.assertEqual(self.bot._blocks.observed_block_state(position), expected)
        self.assertEqual(self.bot._creative.game_mode, b.GameType.SURVIVAL)
        self.assertEqual(self.bot._inventory.held_item.observed_item.item_id, item_id)
        self.assertEqual(self.bot.item_registry.name_for_id(item_id), "minecraft:oak_boat")
        self.assertEqual(self.bot._movement.input_position, (0.5, 66.0, 0.5))

        self.transport.sent.clear()
        result = await self.bot.place_oak_boat(position, timeout=0.1)
        self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
        sent_ids = [raw.packet_id for frame in self.transport.sent for raw in read_batch(frame)]
        self.assertNotIn(b.InventoryTransactionPacket.ID, sent_ids)

    async def test_block_state_light_uses_prewarmed_vanilla_state_in_both_id_modes(self):
        cases = (
            (4, -74933263, "blue_candle", 0, 0), (8, -1130239834, "blue_candle", 9, 0),
            (10521, 40859174, "copper_bulb", 0, 15), (10522, 1229100855, "copper_bulb", 15, 15),
            (10523, 1096165745, "copper_bulb", 0, 15), (10524, 173794284, "copper_bulb", 15, 15),
            (15559, 845428104, "sea_pickle", 6, 0), (15561, 570293998, "sea_pickle", 12, 0),
            (15565, 1625600569, "sea_pickle", 0, 0),
            (17896, 927668178, "glass", 0, 0), (16408, 2136584036, "tinted_glass", 0, 15),
            (21769, 1215540999, "cauldron", 0, 3), (21776, -428171865, "cauldron", 15, 14),
        )
        position = (3, 64, 7)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                _catalog.cache_clear()
                _state_lookup.cache_clear()
                await self.connect(hashed_runtime_ids=hashed)
                pos = self.b.BlockPos(x=3, y=64, z=7)
                received = []
                with patch("endpilot.block_data.files", side_effect=AssertionError("unexpected palette I/O")):
                    for sequential, network_hash, name, emission, light_filter in cases:
                        runtime_id = network_hash & 0xffffffff if hashed else sequential
                        await self.deliver(self.b.UpdateBlockPacket(pos=pos, runtime_id=runtime_id))
                        observed = self.bot.observed_block_state(position)
                        direct = self.bot.block_state_by_id(network_hash if hashed else sequential)
                        self.assertEqual((observed.runtime_id, observed.name), (runtime_id, f"minecraft:{name}"))
                        self.assertEqual((observed.light_emission, observed.light_filter), (emission, light_filter))
                        self.assertEqual((direct.runtime_id, direct.name), (runtime_id, observed.name))
                        self.assertEqual((direct.light_emission, direct.light_filter), (emission, light_filter))
                        self.assertEqual(observed.properties, direct.properties)
                        received.append(observed)
                    if hashed:
                        signed = self.bot.block_state_by_id(-1130239834)
                        self.assertEqual(signed.runtime_id, 3164727462)
                        unsigned = self.bot.block_state_by_id(3164727462)
                        self.assertEqual((signed.light_emission, signed.light_filter), (9, 0))
                        self.assertEqual((unsigned.light_emission, unsigned.light_filter), (9, 0))
                    self.assertEqual([(state.light_emission, state.light_filter) for state in received],
                                     [(emission, light_filter) for _, _, _, emission, light_filter in cases])
                    self.assertEqual(received[0].properties, {"candles": 2, "lit": 0})
                    self.assertEqual(received[1].properties, {"candles": 2, "lit": 1})
                    self.assertEqual(received[-2].properties, {"cauldron_liquid": "water", "fill_level": 1})
                    self.assertEqual(received[-1].properties, {"cauldron_liquid": "lava", "fill_level": 1})
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()

    async def test_observed_block_state_rejects_negative_layers_on_a_single_layer_section(self):
        await self.connect()
        b = self.b
        position = (3, 64, 7)
        section = bytes((9, 1, 4)) + solid_sub_chunk(8)[3:]
        await self.deliver(b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=4, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS, serialized_sub_chunk=section,
            )],
        ))
        primary = self.bot.observed_block_state(position, layer=0)
        extra = self.bot.observed_block_state(position, layer=1)
        self.assertEqual((primary.name, primary.runtime_id, primary.light_emission), ("minecraft:blue_candle", 8, 9))
        self.assertEqual((extra.name, extra.runtime_id, extra.light_emission), ("minecraft:air", None, 0))
        self.assertEqual((primary.light_filter, extra.light_filter), (0, 0))
        for layer in (-1, -2):
            with self.subTest(layer=layer):
                self.assertIsNone(self.bot.observed_block_state(position, layer=layer))
        self.assertEqual(self.transport.sent, [])

    def test_light_values_preserve_existing_state_snapshot_construction_and_equality(self):
        for kind, args, match_args in (
            (BlockState, (3164727462, "minecraft:blue_candle", {"lit": 1}),
             ("runtime_id", "name", "properties")),
            (BlockStateObservation, ((3, 64, 7), 3164727462, 0, "minecraft:blue_candle", {"lit": 1}),
             ("position", "runtime_id", "layer", "name", "properties")),
        ):
            with self.subTest(snapshot=kind.__name__):
                legacy = kind(*args)
                lit = kind(*args, light_emission=9)
                filtered = kind(*args, light_filter=15)
                self.assertEqual((legacy.light_emission, legacy.light_filter), (None, None))
                self.assertIsNone(lit.light_filter)
                self.assertIsNone(filtered.light_emission)
                self.assertEqual(legacy, lit)
                self.assertEqual(legacy, filtered)
                self.assertEqual(kind.__match_args__, match_args)
                with self.assertRaises(TypeError):
                    kind(*args, 9)
                with self.assertRaises(FrozenInstanceError):
                    lit.light_emission = 7
                with self.assertRaises(FrozenInstanceError):
                    filtered.light_filter = 7

    async def test_light_values_reject_unverified_hashes_including_explicit_air(self):
        self.bot = Bot("Coverage")
        self.addAsyncCleanup(self.bot.close)
        self.b = self.bot.protocol.binding
        await self.join_dimension_session(0, hashed_runtime_ids=True)
        sent_at_join = len(self.transport.sent)
        position = (3, 64, 7)
        pos = self.b.BlockPos(x=3, y=64, z=7)

        def state(layer=0):
            return self.bot.observed_block_state(position, layer=layer)

        async def receive(*packets):
            self.transport.incoming.put_nowait(write_batch(map(self.bot.protocol.encode, packets)))
            await asyncio.sleep(0)

        self.assertIsNone(state())
        await receive(self.air(4))
        for layer in (0, 1):
            self.assertEqual((state(layer).light_emission, state(layer).light_filter), (0, 0))
        self.assertEqual(state().runtime_id, 0xDBF44120)
        await receive(self.b.UpdateBlockPacket(pos=pos, runtime_id=0xDBF44120),
                      self.b.UpdateBlockPacket(pos=pos, runtime_id=0xDBF44120, layer=1))
        for layer in (0, 1):
            self.assertEqual(state(layer).name, "minecraft:air")
            self.assertEqual((state(layer).light_emission, state(layer).light_filter), (None, None))
        air = self.bot.block_state_by_id(0xDBF44120)
        self.assertEqual((air.light_emission, air.light_filter), (None, None))
        await receive(self.b.UpdateBlockPacket(pos=pos, runtime_id=3164727462))
        self.assertEqual(state().properties, {"candles": 2, "lit": 1})
        self.assertEqual((state().light_emission, state().light_filter), (None, None))
        candle = self.bot.block_state_by_id(-1130239834)
        self.assertEqual((candle.light_emission, candle.light_filter), (None, None))
        self.assertEqual(len(self.transport.sent), sent_at_join)

    async def test_observed_block_state_distinguishes_known_air_from_unknown_cells_and_ids(self):
        position = (3, 64, 7)
        for hashed, air_id, unknown_id in ((True, 0xDBF44120, 0xFFFFFFFE), (False, 18894, 11244)):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                self.assertIsNone(self.bot.observed_block_state(position))
                self.assertIsNone(self.bot.observed_block_state(position, layer=1))
                await self.deliver(self.air(4))
                self.assertEqual(self.bot.observed_block_state(position), BlockStateObservation(
                    position, air_id if hashed else None, 0, "minecraft:air", {},
                ))
                self.assertEqual(self.bot.observed_block_state(position, layer=1),
                                 BlockStateObservation(position, None, 1, "minecraft:air", {}))
                self.assertEqual(self.bot.observed_block_state(position).light_emission, 0)
                self.assertEqual(self.bot.observed_block_state(position, layer=1).light_emission, 0)
                self.assertEqual(self.bot.observed_block_state(position).light_filter, 0)
                self.assertEqual(self.bot.observed_block_state(position, layer=1).light_filter, 0)

                b = self.b
                pos = b.BlockPos(x=3, y=64, z=7)
                await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=air_id))
                self.assertEqual(self.bot.observed_block_state(position),
                                 BlockStateObservation(position, air_id, 0, "minecraft:air", {}))
                self.assertEqual(self.bot.observed_block_state(position).light_emission, 0)
                self.assertEqual(self.bot.observed_block_state(position).light_filter, 0)
                for runtime_id in (unknown_id, 0xFFFFFFFF):
                    await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=runtime_id))
                    self.assertEqual(self.bot.observed_block(position).runtime_id, runtime_id)
                    self.assertIsNone(self.bot.observed_block_state(position))
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()

    async def test_observed_block_state_rejects_unverified_sequential_ids(self):
        self.bot = Bot("Coverage")
        self.addAsyncCleanup(self.bot.close)
        b = self.b = self.bot.protocol.binding
        await self.join_dimension_session(0)
        sent_at_join = len(self.transport.sent)
        position = (3, 64, 7)
        pos = b.BlockPos(x=3, y=64, z=7)
        incoming = self.air(4), b.UpdateBlockPacket(pos=pos, runtime_id=1888)
        self.transport.incoming.put_nowait(write_batch(map(self.bot.protocol.encode, incoming)))
        await asyncio.sleep(0)
        self.assertEqual(self.bot.observed_block(position), BlockObservation(position, 1888, 0, None))
        self.assertIsNone(self.bot.observed_block_state(position))
        self.assertIsNone(self.bot.block_state_by_id(1888))
        self.assertEqual(self.bot.observed_block_state(position, layer=1),
                         BlockStateObservation(position, None, 1, "minecraft:air", {}))
        self.assertEqual(self.bot.observed_block_state(position, layer=1).light_emission, 0)
        self.assertEqual(self.bot.observed_block_state(position, layer=1).light_filter, 0)
        self.assertIsNone(self.bot.observed_block_collision_boxes(position))
        self.assertEqual(self.bot.observed_block_collision_boxes(position, layer=1), ())
        self.assertEqual(len(self.transport.sent), sent_at_join)

    async def test_observed_block_state_requires_verified_2193_registry_even_for_known_air(self):
        await self.connect(hashed_runtime_ids=True, protocol=2193, custom_blocks=True)
        b = self.b
        position = (3, 64, 7)
        pos = b.BlockPos(x=3, y=64, z=7)
        await self.deliver(self.air(4), b.UpdateBlockPacket(pos=pos, runtime_id=3671572261))
        self.assertEqual(self.bot.observed_block(position).runtime_id, 3671572261)
        self.assertTrue(self.bot.observed_block(position, layer=1).is_air)
        self.assertIsNone(self.bot.observed_block_state(position))
        self.assertIsNone(self.bot.observed_block_state(position, layer=1))
        self.assertIsNone(self.bot.block_state_by_id(3671572261))
        self.assertIsNone(self.bot.observed_block_collision_boxes(position))
        self.assertIsNone(self.bot.observed_block_collision_boxes(position, layer=1))
        self.assertEqual(self.transport.sent, [])

    async def test_block_collision_boxes_preserve_local_geometry_and_order_in_both_id_modes(self):
        # Runtime IDs and ordered collision arrays from the pinned 2225 block palette.
        cube = ((0, 0, 0, 1, 1, 1),)
        bottom = ((0, 0, 0, 1, 0.5, 1),)
        top = ((0, 0.5, 0, 1, 1, 1),)
        post = ((0.375, 0, 0.375, 0.625, 1.5, 0.625),)
        north = ((0.375, 0, 0, 0.625, 1.5, 0.625),)
        east = ((0.375, 0, 0.375, 1, 1.5, 0.625),)
        connected = ((0.375, 0, 0, 0.625, 1.5, 1), (0, 0, 0.375, 1, 1.5, 0.625))
        bed = ((0, 0, 0, 1, 0.5625, 1),)
        straw_bed = ((0, 0, 0, 1, 0.25, 1),)
        carpet = ((0, 0, 0, 1, 0.0625, 1),)
        north_anvil = ((0.125, 0, 0, 0.875, 1, 1),)
        east_anvil = ((0, 0, 0.125, 1, 1, 0.875),)
        brewing_stand = ((0.4375, 0, 0.4375, 0.5625, 0.875, 0.5625), (0, 0, 0, 1, 0.125, 1))
        cases = (
            (18894, 0xDBF44120, ()),  # Air
            (3317, 2150698529, cube),  # Stone
            (2793, 577382071, ()),  # Stone button, released
            (2799, 4129211666, ()),  # Stone button, pressed
            (21903, 98367658, bottom),
            (21904, 3884087355, top),
            (14806, 425458381, post),
            (14807, 2198062720, north),
            (14808, 3720363220, east),
            (14809, 1049392737, north + east),
            (14821, 1313577375, connected),
            (303, 2421924416, ((0, 0, 0.375, 1, 1.5, 0.625),)),  # Closed gate
            (307, 3477230987, ()),  # Open gate
            (5277, 2977869888, ((0.25, 0, 0.25, 0.75, 1.5, 0.75),)),  # Wall
            (1858, 4172483059, (*bottom, (0.5, 0.5, 0, 1, 1, 1))),  # Stairs
            (18895, 313457523, bed),  # Ordinary bed foot
            (18903, 2268230312, bed),  # Ordinary bed head
            (18866, 1601900097, straw_bed),  # Straw bed foot
            (18868, 1033695406, straw_bed),  # Straw bed head
            (1207, 0x3DDD8B02, carpet),  # Blue wool carpet
            (1554, 0x5B783111, carpet),  # Gray
            (1652, 0x18ACDAFA, carpet),  # Magenta
            (4133, 0xEA16E373, carpet),  # Brown
            (6844, 0x2E695A29, carpet),  # Cyan
            (7397, 0xF0023018, carpet),  # Green
            (12077, 0x8B8CD78D, carpet),  # Light blue
            (16235, 0x84AF9EFC, carpet),  # Yellow
            (16912, 0xD25EE658, carpet),  # Black
            (18987, 0xE3D2E04F, carpet),  # Lime
            (19976, 0x4E5F29B2, carpet),  # Orange
            (20865, 0x570CA146, carpet),  # White
            (21364, 0xCA8F842E, carpet),  # Red
            (22176, 0x0F5870AE, carpet),  # Pink
            (22271, 0x63A826EA, carpet),  # Purple
            (23889, 0x501E8042, carpet),  # Light gray
            (15558, 1752181952, cube),  # Crafting table
            (7255, 3439420253, cube),  # Smithing table
            (22613, 1875646683, cube),  # Furnace
            (20802, 1899400230, cube),  # Lit furnace
            (3311, 2950269998, cube),  # Smoker
            (22172, 4033512929, cube),  # Lit smoker
            (21939, 184718330, cube),  # Blast furnace
            (20061, 1464259042, cube),  # Lit blast furnace
            (10779, 1071581843, cube),  # Closed barrel
            (10785, 16275272, cube),  # Open barrel, same facing
            (18843, 1509232843, north_anvil),
            (18844, 484875168, east_anvil),
            (11836, 242656704, east_anvil),  # Chipped anvil
            (23088, 2712994899, north_anvil),  # Damaged anvil
            (13339, 3502816351, east_anvil),  # Deprecated palette anvil
            (21907, 1742101107, brewing_stand),  # Empty
            (21911, 686794536, brewing_stand),  # One bottle
            (21914, 2590463528, brewing_stand),  # Full, same ordered boxes
            (19456, 3354404216, None),  # Lectern
            (21768, 1277015822, None),  # Cauldron
            (21944, 1686062691, None),  # Stonecutter
            (22843, 1003295416, None),  # Grindstone
            (1936, 0x43B76168, None),  # Moss carpet
            (17500, 0xBF63BBB0, None),  # Pale moss carpet
            (17501, 0xFE4A6EFB, None),  # Pale moss carpet, upper
            (7400, 650702320, None),  # Door
            (4127, 1899755433, None),  # Piston
            (14586, 3651099133, None),  # Moving block
            (7059, 2647010207, None),  # Shulker box
            (351, 196630051, None),  # Powder snow
            (1179, 3699616834, ()),  # Thinnest snow layer
            (6617, 2498125071, None),  # Scaffolding
            (21354, 604419874, None),  # Pointed dripstone
            (14122, 1211861802, None),  # Water
            (11244, 0xFFFFFFFE, None),  # Unknown placeholder
            (0xFFFFFFFF, 0xFFFFFFFF, None),  # Undeclared ID
        )
        position = (-13, -4, -9)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                b = self.b
                pos = b.BlockPos(x=-13, y=-4, z=-9)
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                snapshots = {}
                for sequential, network_hash, expected in cases:
                    runtime_id = network_hash if hashed else sequential
                    await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=runtime_id))
                    with self.subTest(runtime_id=runtime_id):
                        current = self.bot.observed_block_collision_boxes(position)
                        self.assertEqual(current, expected)
                        snapshots[sequential] = current
                saved = snapshots[14821]
                self.assertEqual(saved, connected)
                with self.assertRaises(TypeError):
                    saved[0] = top[0]
                with self.assertRaises(TypeError):
                    saved[0][4] = 1
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))

    async def test_declared_collision_boxes_require_verified_dry_primary_state(self):
        position = (-13, 64, -9)
        shrub = (13340, 1319997426)
        small_north = (14854, 1593583661)
        large_south = (14856, 1620645878)
        water, air = (14122, 1211861802), (18894, 3690217760)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                b = self.b
                pos = b.BlockPos(x=-13, y=64, z=-9)

                def update(ids, layer=0):
                    return b.UpdateBlockPacket(pos=pos, runtime_id=ids[hashed], layer=layer)

                await self.deliver(update(shrub))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                await self.deliver(update(air, layer=1))
                self.assertEqual(self.bot.observed_block_collision_boxes(position), ())
                await self.deliver(update(water, layer=1))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                await self.deliver(update(small_north))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                await self.deliver(update(air, layer=1))
                small_box = ((0.1875, 0.25, 0.5625, 0.8125, 0.6875, 1),)
                self.assertEqual(self.bot.observed_block_collision_boxes(position), small_box)
                await self.deliver(update(large_south, layer=1))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position, layer=1))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                await self.deliver(update(large_south), update(air, layer=1))
                self.assertEqual(self.bot.observed_block_collision_boxes(position),
                                 ((0.0625, 0.25, 0, 0.9375, 0.6875, 0.625),))
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()

        await self.connect(hashed_runtime_ids=True, custom_blocks=True)
        pos = self.b.BlockPos(x=-13, y=64, z=-9)
        await self.deliver(self.air(4, column=(-1, -1)),
                           self.b.UpdateBlockPacket(pos=pos, runtime_id=shrub[True]))
        self.assertEqual(self.bot.observed_block_state(position).name, "minecraft:red_shrub")
        self.assertIsNone(self.bot.observed_block_collision_boxes(position))
        self.assertEqual(self.transport.sent, [])

    async def test_builtin_dry_shapes_require_the_current_stock_primary_and_air_extra(self):
        position = (-13, 64, -9)
        shapes = (
            (18720, 2827903781, ()),
            (20935, 3830269682, ((.40625, 0, .40625, .59375, 1, .59375),)),
            (20936, 590608957, ((0, .40625, .40625, 1, .59375, .59375),)),
            (20937, 2774963111, ((.40625, .40625, 0, .59375, .59375, 1),)),
        )
        for hashed, custom in ((False, False), (True, False), (True, True)):
            with self.subTest(hashed=hashed, custom=custom):
                await self.connect(hashed_runtime_ids=hashed, custom_blocks=custom)
                pos = self.b.BlockPos(x=-13, y=64, z=-9)

                def update(ids, layer=0):
                    return self.b.UpdateBlockPacket(pos=pos, runtime_id=ids[hashed], layer=layer)

                await self.deliver(update(shapes[0]))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                await self.deliver(update((18894, 3690217760), layer=1))
                for sequential, network_hash, expected in shapes:
                    await self.deliver(update((sequential, network_hash)))
                    self.assertEqual(self.bot.observed_block_collision_boxes(position), None if custom else expected)
                await self.deliver(update((14122, 1211861802), layer=1))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                await self.deliver(update((20935, 3830269682), layer=1))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position, layer=1))
                await self.deliver(update((18894, 3690217760), layer=1), update((17492, 3148548874)))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()

    async def test_glass_pane_collision_follows_dry_observed_connections(self):
        position = (8, 221, 8)
        isolated, east, northeast = (13146, 1582595964), (13148, 723880213), (13149, 242943528)
        all_four = (13161, 4268983066)
        water, air = (14122, 1211861802), (18894, 3690217760)
        post = ((0.4375, 0, 0.4375, 0.5625, 1, 0.5625),)
        east_arm = ((0.5, 0, 0.4375, 1, 1, 0.5625),)
        corner = (*east_arm, (0.4375, 0, 0, 0.5625, 1, 0.5))
        cross = ((0, 0, 0.4375, 1, 1, 0.5625), (0.4375, 0, 0, 0.5625, 1, 1))
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                b = self.b
                target = b.BlockPos(x=8, y=221, z=8)
                neighbour = b.BlockPos(x=9, y=221, z=8)

                def update(ids, layer=0, *, pos=target):
                    return b.UpdateBlockPacket(pos=pos, runtime_id=ids[hashed], layer=layer)

                def boxes(layer=0):
                    return self.bot.observed_block_collision_boxes(position, layer=layer)

                await self.deliver(update(isolated))
                self.assertIsNone(boxes())
                await self.deliver(update(air, layer=1), update(isolated, pos=neighbour))
                self.assertEqual(boxes(), post)
                await self.deliver(update(east))
                self.assertEqual(boxes(), east_arm)
                await self.deliver(update(northeast))
                self.assertEqual(boxes(), corner)
                await self.deliver(update(all_four))
                self.assertEqual(boxes(), cross)
                await self.deliver(update(water, layer=1))
                self.assertIsNone(boxes())
                await self.deliver(update(isolated, layer=1))
                self.assertIsNone(boxes(1))
                await self.deliver(update(air, pos=neighbour), update(isolated), update(air, layer=1))
                self.assertEqual(boxes(), post)
                self.assertEqual(boxes(1), ())
                for other in ((12057, 513174327), (10800, 2934867107)):  # Iron bars and white stained glass pane
                    await self.deliver(update(other))
                    self.assertIsNone(boxes())
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()

        await self.connect(hashed_runtime_ids=True, custom_blocks=True)
        target = self.b.BlockPos(x=8, y=221, z=8)
        await self.deliver(self.air(13), self.b.UpdateBlockPacket(pos=target, runtime_id=isolated[True]))
        self.assertEqual(self.bot.observed_block_state(position).name, "minecraft:glass_pane")
        self.assertIs(self.bot.observed_block(position, layer=1).is_air, True)
        self.assertIsNone(self.bot.observed_block_collision_boxes(position))
        self.assertEqual(self.transport.sent, [])

    async def test_acacia_door_collision_requires_current_dry_paired_halves(self):
        lower, upper = (8, 223, 8), (8, 224, 8)
        closed, opened = (10620, 1832207010), (10624, 2660215111)
        right_hinge, left_hinge = (10628, 2887513581), (10644, 2168506192)
        opposite, stone = (10626, 749571807), (3317, 2150698529)
        water, air = (14122, 1211861802), (18894, 3690217760)
        closed_box = ((0.8175, 0, 0, 1, 1, 1),)
        right_box = ((0, 0, 0.8175, 1, 1, 1),)
        left_box = ((0, 0, 0, 1, 1, 0.1825),)
        for hashed in (False, True):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                b = self.b

                def update(cell, ids, layer=0):
                    x, y, z = cell
                    return b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=y, z=z), runtime_id=ids[hashed], layer=layer)

                def boxes():
                    return tuple(self.bot.observed_block_collision_boxes(cell) for cell in (lower, upper))

                await self.deliver(self.published(0), self.air(13), update(lower, closed))
                self.assertEqual(boxes(), (None, None))
                await self.deliver(update(upper, right_hinge))
                self.assertEqual(boxes(), (None, None))
                await self.deliver(update(upper, air, layer=1))
                self.assertEqual(boxes(), (closed_box, closed_box))
                await self.deliver(update(lower, opened))
                self.assertEqual(boxes(), (right_box, right_box))
                await self.deliver(update(upper, left_hinge))
                self.assertEqual(boxes(), (left_box, left_box))
                for incomplete in (opposite, closed):
                    await self.deliver(update(upper, incomplete))
                    self.assertEqual(boxes(), (None, None))
                await self.deliver(update(upper, stone))
                self.assertIsNone(boxes()[0])
                await self.deliver(update(upper, left_hinge), update(lower, water, layer=1))
                self.assertEqual(boxes(), (None, None))
                await self.deliver(update(lower, air, layer=1), update(upper, left_hinge, layer=1))
                self.assertEqual(boxes(), (None, None))
                self.assertIsNone(self.bot.observed_block_collision_boxes(upper, layer=1))
                await self.deliver(update(upper, air, layer=1), update(lower, closed))
                self.assertEqual(boxes(), (closed_box, closed_box))
                await self.deliver(self.published(4096))
                self.assertEqual(boxes(), (None, None))
                await self.deliver(self.published(0), self.air(13), update(lower, closed))
                self.assertEqual(boxes(), (None, None))
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()

        await self.connect(hashed_runtime_ids=True, custom_blocks=True)
        await self.deliver(self.air(13, 14), *(self.b.UpdateBlockPacket(
            pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=ids[True],
        ) for (x, y, z), ids in ((lower, closed), (upper, right_hinge))))
        self.assertEqual(self.bot.observed_block_state(lower).name, "minecraft:acacia_door")
        self.assertIsNone(self.bot.observed_block_collision_boxes(lower))
        self.assertIsNone(self.bot.observed_block_collision_boxes(upper))
        self.assertEqual(self.transport.sent, [])

    async def test_block_collision_boxes_follow_layer_coverage_unload_and_dimension(self):
        position = (-13, 64, -9)
        column = (-1, -1)
        cube = ((0, 0, 0, 1, 1, 1),)
        slab = ((0, 0.5, 0, 1, 1, 1),)
        self.assertIsNone(Bot("Unjoined").observed_block_collision_boxes(position))
        for hashed, stone_id, upper_slab_id in ((False, 3317, 21904), (True, 2150698529, 3884087355)):
            with self.subTest(hashed=hashed):
                await self.connect(hashed_runtime_ids=hashed)
                b = self.b
                pos = b.BlockPos(x=-13, y=64, z=-9)

                def query():
                    return tuple(self.bot.observed_block_collision_boxes(position, layer=layer) for layer in (0, 1))

                self.assertEqual(query(), (None, None))
                await self.deliver(self.published(0), b.UpdateBlockPacket(pos=pos, runtime_id=upper_slab_id, layer=1))
                self.assertEqual(query(), (None, slab))
                await self.deliver(self.air(4, column=column), b.UpdateBlockPacket(pos=pos, runtime_id=stone_id))
                self.assertEqual(query(), (cube, ()))
                section = bytes((9, 2, 4)) + solid_sub_chunk(upper_slab_id)[3:] + solid_sub_chunk(stone_id)[3:]
                await self.deliver(b.SubChunkPacket(
                    dimension_type=0, center_pos=b.SubChunkPos(x=-1, y=4, z=-1),
                    sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                        result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS, serialized_sub_chunk=section,
                    )],
                ))
                self.assertEqual(query(), (slab, cube))
                for layer in (-1, -2, -3, 2):
                    with self.subTest(layer=layer):
                        self.assertIsNone(self.bot.observed_block_collision_boxes(position, layer=layer))
                await self.deliver(self.published(1024))
                self.assertEqual(query(), (None, None))
                await self.deliver(self.published(0), b.UpdateBlockPacket(pos=pos, runtime_id=stone_id))
                self.assertEqual(query(), (cube, None))
                await self.deliver(b.ChangeDimensionPacket(dimension_id=1), self.air(4, column=column))
                self.assertEqual(query(), (None, None))
                await self.deliver(self.air(4, column=column, dimension=1))
                self.assertEqual(query(), ((), ()))

                ended = []
                self.bot.subscribe_session_end(lambda _: ended.append(query()))
                await self.deliver(b.DisconnectPacket(), b.UpdateBlockPacket(pos=pos, runtime_id=stone_id))
                self.assertEqual(ended, [(None, None)])
                self.assertEqual(query(), (None, None))
                self.assertEqual(self.transport.sent, [])
                await self.bot.close()

    async def test_block_entity_query_distinguishes_empty_and_unknown_and_copies_native_values(self):
        await self.connect()
        first, second = (8, 20, 9), (9, 20, 9)
        await self.deliver(self.entity(8, "first"), self.entity(9))
        self.assertIsNone(self.bot.observed_block_entity((10, 20, 9)))
        empty = self.bot.observed_block_entity(second)
        self.assertIsInstance(empty, nbt.CompoundTag)
        self.assertEqual(list(empty.keys()), [])
        source = self.bot.observed_block_entity(first)
        self.assertIsInstance(source["BlockEntityVersion"], nbt.IntTag)
        self.assertEqual(source["BlockEntityVersion"].value, 0)
        self.assertIsInstance(source["Extra"]["Long"], nbt.Int64Tag)
        self.assertEqual(source["Extra"]["Long"].value, 1 << 40)
        self.assertIsInstance(source["Extra"]["Array"], nbt.IntArrayTag)
        self.assertIsInstance(source["Items"][0]["Slot"], nbt.ByteTag)

        extra, item = source["Extra"], source["Items"][0]
        extra["Long"] = nbt.Int64Tag(88)
        item["Count"] = nbt.ByteTag(4)
        source["Extra"], source["Items"] = extra, nbt.ListTag([item])
        source["CustomName"] = nbt.StringTag("local")
        fresh = self.bot.observed_block_entity(first)
        self.assertEqual(fresh["Extra"]["Long"].value, 1 << 40)
        self.assertEqual(fresh["Items"][0]["Count"].value, 2)
        self.assertEqual(fresh["CustomName"].value, "first")
        self.assertEqual(self.transport.sent, [])

    async def test_block_entity_updates_filter_copy_and_follow_cache_in_wire_order(self):
        await self.connect()
        position = (8, 20, 9)
        await self.deliver(self.entity(8, "cached"))
        seen, mutated, position_only, dimension_only = [], [], [], []

        def mutate(update):
            extra, item = update.data["Extra"], update.data["Items"][0]
            extra["Long"] = nbt.Int64Tag(88)
            item["Count"] = nbt.ByteTag(4)
            update.data["Extra"], update.data["Items"] = extra, nbt.ListTag([item])
            update.data["CustomName"] = nbt.StringTag("local")
            mutated.append(update)

        def observe(update):
            seen.append((update, self.bot.observed_block_entity(update.position)))

        self.bot.subscribe_block_entity_updates(mutate, position=position, dimension_id=0)
        self.bot.subscribe_block_entity_updates(observe)
        self.bot.subscribe_block_entity_updates(position_only.append, position=position)
        self.bot.subscribe_block_entity_updates(dimension_only.append, dimension_id=1)
        self.assertEqual(seen, [])

        same = self.entity(8, "first")
        await self.deliver(same, same, self.entity(9), self.b.ChangeDimensionPacket(dimension_id=1),
                           self.entity(8, "next dimension"), self.entity(9, "neighbor"))

        self.assertEqual([(event.dimension_id, event.position) for event, _ in seen],
                         [(0, position), (0, position), (0, (9, 20, 9)), (1, position), (1, (9, 20, 9))])
        self.assertEqual(len(mutated), 2)
        self.assertEqual(position_only, [seen[i][0] for i in (0, 1, 3)])
        self.assertEqual(dimension_only, [seen[i][0] for i in (3, 4)])
        for event in mutated:
            self.assertIsInstance(event, BlockEntityUpdate)
            self.assertIsInstance(event.data, nbt.CompoundTag)
            self.assertEqual(event.data["CustomName"].value, "local")
            self.assertEqual(event.data["Extra"]["Long"].value, 88)
            self.assertEqual(event.data["Items"][0]["Count"].value, 4)
        with self.assertRaises(FrozenInstanceError):
            mutated[0].dimension_id = 2
        self.assertIsNot(mutated[0].data, mutated[1].data)
        for event, cached in seen[:2]:
            for data in (event.data, cached):
                self.assertEqual(data["CustomName"].value, "first")
                self.assertEqual(data["Extra"]["Long"].value, 1 << 40)
                self.assertEqual(data["Items"][0]["Count"].value, 2)
        self.assertEqual(list(seen[2][0].data.keys()), [])
        self.assertEqual(list(seen[2][1].keys()), [])
        self.assertEqual(seen[3][1]["CustomName"].value, "next dimension")
        self.assertEqual(seen[4][1]["CustomName"].value, "neighbor")
        self.assertEqual(self.transport.sent, [])

    async def test_block_entity_updates_follow_sign_editor_invalidation(self):
        await self.connect()
        b = self.b
        position = (8, 20, 9)
        pos = b.BlockPos(x=8, y=20, z=9)
        sign = nbt.CompoundTag({
            "id": nbt.StringTag("Sign"), "IsWaxed": nbt.ByteTag(0),
            "FrontText": nbt.CompoundTag({"Text": nbt.StringTag("front")}),
            "BackText": nbt.CompoundTag({"Text": nbt.StringTag("back")}),
        })
        await self.deliver(b.BlockActorDataPacket(pos=pos, data=sign), b.OpenSignPacket(pos=pos, is_front_side=True))
        self.assertIsNotNone(self.bot.sign_editor)
        seen = []
        self.bot.subscribe_block_entity_updates(lambda event: seen.append((event.position, self.bot.sign_editor)))
        await self.deliver(self.entity(8, "replaced"))
        self.assertEqual(seen, [(position, None)])
        self.assertEqual(self.transport.sent, [])

    async def test_block_entity_updates_register_and_unsubscribe_during_packet_dispatch(self):
        early, late, recalled, removed = [], [], [], []
        registered_early = False

        def receive_early(raw):
            nonlocal registered_early
            if raw.packet_id == self.b.BlockActorDataPacket.ID and not registered_early:
                registered_early = True
                self.bot.subscribe_block_entity_updates(early.append)

        await self.connect(raw_observer=receive_early)
        loop = asyncio.get_running_loop()
        errors = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: errors.append(context))
        self.addCleanup(loop.set_exception_handler, previous)

        def first(event):
            recalled.append(event.data["CustomName"].value)
            if len(recalled) == 1:
                unsubscribe_removed()
                unsubscribe_removed()
                self.bot.subscribe_block_entity_updates(late.append)
                raise RuntimeError("observer failed")
            if len(recalled) == 2:
                raise asyncio.CancelledError()

        unsubscribe_first = self.bot.subscribe_block_entity_updates(first)
        unsubscribe_removed = self.bot.subscribe_block_entity_updates(removed.append)
        await self.deliver(self.entity(8, "one"), self.entity(8, "two"), self.entity(8, "three"))
        unsubscribe_first()
        unsubscribe_first()
        await self.deliver(self.entity(8, "four"))

        self.assertEqual(recalled, ["one", "two", "three"])
        self.assertEqual(removed, [])
        for events in (early, late):
            self.assertEqual([event.data["CustomName"].value for event in events], ["two", "three", "four"])
        self.assertEqual([type(context["exception"]) for context in errors], [RuntimeError, asyncio.CancelledError])
        self.assertTrue(all(context["callback"] is first for context in errors))
        self.assertEqual(self.transport.sent, [])

    async def test_block_entity_updates_stop_on_reader_failure_and_do_not_follow_rejoin(self):
        with self.assertRaises(RuntimeError):
            Bot().subscribe_block_entity_updates(lambda event: None)
        await self.connect()
        old, new = [], []
        unsubscribe = self.bot.subscribe_block_entity_updates(old.append)
        await self.deliver(self.entity(8, "before failure"))
        self.transport.incoming.put_nowait(EOFError("reader ended"))
        self.assertEqual((await self.bot.wait_for_session_end()).kind, "reader_end")
        with self.assertRaises(ConnectionError):
            self.bot.subscribe_block_entity_updates(old.append)
        unsubscribe()
        with self.assertRaisesRegex(EOFError, "reader ended"):
            await self.bot.close()
        await self.join_dimension_session(0)
        self.bot.subscribe_block_entity_updates(new.append)
        unsubscribe()
        self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(self.entity(8, "after rejoin")),)))
        await asyncio.sleep(0)
        self.assertEqual([event.data["CustomName"].value for event in old], ["before failure"])
        self.assertEqual([event.data["CustomName"].value for event in new], ["after rejoin"])
        await self.bot.close()
        with self.assertRaises(RuntimeError):
            self.bot.subscribe_block_entity_updates(new.append)

    async def test_block_entity_invalidates_on_main_layer_replacement_unload_dimension_and_disconnect(self):
        await self.connect()
        b = self.b
        one, two = (8, 20, 9), (9, 20, 9)
        pos = b.BlockPos(x=8, y=20, z=9)
        main = b.UpdateBlockPacket(pos=pos, runtime_id=83, layer=0)
        extra = b.UpdateSubChunkNetworkBlockInfo(pos=pos, runtime_id=83)

        def changes(standards=(), extras=()):
            return b.UpdateSubChunkBlocksPacket(sub_chunk_block_position=pos,
                blocks_changed=b.UpdateSubChunkBlocksChangedInfo(standards=standards, extras=extras))

        updates = []
        unsubscribe = self.bot.subscribe_block_entity_updates(updates.append)
        await self.deliver(main, self.entity(8, "before"), self.entity(9, "neighbor"))
        await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=83, layer=1), changes(extras=[extra]))
        self.assertEqual(self.bot.observed_block_entity(one)["CustomName"].value, "before")
        await self.deliver(main)
        self.assertIsNone(self.bot.observed_block_entity(one))
        self.assertEqual(self.bot.observed_block_entity(two)["CustomName"].value, "neighbor")
        await self.deliver(self.entity(8, "replacement"), changes(standards=[extra]))
        self.assertIsNone(self.bot.observed_block_entity(one))

        await self.deliver(self.published(1000), self.entity(9, "unpublished"), self.published(0))
        self.assertIsNone(self.bot.observed_block_entity(two))
        await self.deliver(self.entity(9, "current"), b.ChangeDimensionPacket(dimension_id=1))
        self.assertIsNone(self.bot.observed_block_entity(two))
        await self.deliver(self.entity(9, "new dimension"))
        self.assertEqual(self.bot.observed_block_entity(two)["CustomName"].value, "new dimension")
        await self.deliver(b.DisconnectPacket(), self.entity(9, "after disconnect"))
        self.assertIsNone(self.bot.observed_block_entity(two))
        self.assertEqual([update.data["CustomName"].value for update in updates],
                         ["before", "neighbor", "replacement", "current", "new dimension"])
        with self.assertRaises(ConnectionError):
            self.bot.subscribe_block_entity_updates(updates.append)
        unsubscribe()

    async def test_block_entity_section_without_cursor_clears_old_root_but_announcement_does_not(self):
        await self.connect()
        b = self.b
        position = (8, 20, 9)
        await self.deliver(self.entity(8, "before"), b.LevelChunkPacket(
            pos=b.ChunkPos(x=0, z=0), dimension_id=0, client_request_sub_chunk_limit=18,
        ))
        self.assertEqual(self.bot.observed_block_entity(position)["CustomName"].value, "before")
        with patch.object(self.bot._blocks, "_decode_block_entity", None):
            await self.deliver(self.entity_section(self.entity(8, "cannot decode")))
        self.assertIsNone(self.bot.observed_block_entity(position))
        self.assertEqual(self.bot.observed_block(position).runtime_id, 1)

    async def test_block_entity_section_replaces_only_after_all_roots_are_decoded(self):
        await self.connect()
        one, two = (8, 20, 9), (9, 20, 9)
        neighbor = (24, 20, 9)
        long_name = "two" * 200
        await self.deliver(self.entity(24, "neighbor"))
        seen = []
        updates = []
        errors = []
        self.bot.subscribe_block_entity_updates(updates.append)
        self.bot.subscribe_error(lambda error: errors.append((error, self.bot.observed_block_entity(one))))

        def observed(event):
            roots = (self.bot.observed_block_entity(pos) for pos in (one, two))
            seen.append(tuple(None if root is None else root["CustomName"].value for root in roots))

        unsubscribe = self.bot.subscribe_column_coverage(observed)
        try:
            await self.deliver(self.entity_section(
                self.entity(8, "one"), self.entity(24, "outside replacement"),
                self.entity(9, long_name), self.entity(25, "outside addition"),
            ))
        finally:
            unsubscribe()
        self.assertEqual(seen, [("one", long_name)])
        self.assertEqual(updates, [])
        self.assertEqual(errors, [])
        self.assertEqual(self.bot.observed_block_entity(neighbor)["CustomName"].value, "neighbor")
        self.assertIsNone(self.bot.observed_block_entity((25, 20, 9)))
        await self.deliver(self.entity_section(self.entity(8, "updated")))
        self.assertEqual(self.bot.observed_block_entity(one)["CustomName"].value, "updated")
        self.assertIsNone(self.bot.observed_block_entity(two))
        await self.deliver(self.entity_section(self.entity(8, "incomplete"), tail=b"\x0a\x00"))
        self.assertIsNone(self.bot.observed_block_entity(one))
        self.assertEqual(self.bot.observed_block_entity(neighbor)["CustomName"].value, "neighbor")
        diagnostic = RecoverableError(
            "blocks", self.b.SubChunkPacket.ID, "DecodeError", "could not decode SubChunk block entities",
        )
        self.assertEqual(errors, [(diagnostic, None)])
        await self.deliver(self.entity_section(self.entity(8, "first"), self.entity(8, "duplicate")))
        self.assertIsNone(self.bot.observed_block_entity(one))
        await self.deliver(self.entity(9, "put back"), self.air(1))
        self.assertIsNone(self.bot.observed_block_entity(two))
        self.assertEqual(errors, [(diagnostic, None)])
        self.assertIsNone(self.bot.session_end)

    async def test_sub_chunk_prefix_error_preserves_previous_blocks_and_clears_entities(self):
        await self.connect()
        position = (8, 20, 9)
        errors = []
        self.bot.subscribe_error(errors.append)
        await self.deliver(self.entity_section(self.entity(8, "before")))

        await self.deliver(self.entity_section(prefix=bytes((9, 1, 6, 1))))
        diagnostic = RecoverableError("blocks", self.b.SubChunkPacket.ID, "ValueError", "truncated sub-chunk varint")
        self.assertEqual(errors, [diagnostic])
        self.assertEqual(self.bot.observed_block(position).runtime_id, 1)
        self.assertIsNone(self.bot.observed_block_entity(position))
        await self.deliver(self.entity_section(self.entity(8, "after")))
        self.assertEqual(self.bot.observed_block_entity(position)["CustomName"].value, "after")
        self.assertEqual(errors, [diagnostic])
        self.assertIsNone(self.bot.session_end)

    async def test_block_entity_login_keeps_main_layer_and_actor_data_in_wire_order(self):
        for retain in (False, True):
            with self.subTest(retain=retain):
                self.bot = Bot("EarlyActors", protocol=2225)
                self.addAsyncCleanup(self.bot.close)
                self.b = b = self.bot.protocol.binding
                self.transport = Transport()
                pos = b.BlockPos(x=8, y=20, z=9)
                for packet in (
                    b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
                    b.ResourcePacksInfoPacket(), b.ResourcePackStackPacket(),
                    b.StartGamePacket(runtime_id=4, entity_id=17), self.published(0),
                    self.entity(8, "old"), b.UpdateBlockPacket(pos=pos, runtime_id=83, layer=0),
                    b.UpdateBlockPacket(pos=b.BlockPos(x=9, y=20, z=9), runtime_id=83, layer=0),
                    self.entity(9, "current"), b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
                ):
                    self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(packet),)))
                with patch("endpilot.transport.nethernet.connect", return_value=self.transport):
                    await self.bot.join_nethernet("http://127.0.0.1:19132", retain_initial_chunks=retain)
                updates = []
                self.bot.subscribe_block_entity_updates(updates.append)
                marker = asyncio.create_task(self.bot.packets.wait_for_packet(b.SetTimePacket.ID, timeout=1))
                await asyncio.sleep(0)
                incoming = (self.entity(10, "live"), b.SetTimePacket())
                self.transport.incoming.put_nowait(write_batch(map(self.bot.protocol.encode, incoming)))
                await marker
                self.assertEqual([update.data["CustomName"].value for update in updates], ["live"])
                self.assertIsNone(self.bot.observed_block_entity((8, 20, 9)))
                self.assertEqual(self.bot.observed_block_entity((9, 20, 9))["CustomName"].value, "current")

    async def test_stock_2225_subchunk_makes_chests_known_without_extending_coverage(self):
        # Vanilla BDS 1.26.66.1, build 53696234. Capture: double-lid-90c4752-02,
        # verification.json, before_open.LidA.raw_packets[0], timeline index 656.
        fixture = Path(__file__).with_name("fixtures") / "v2225/stock-subchunk.hex"
        body = bytes.fromhex(fixture.read_text(encoding="ascii"))
        self.assertEqual(sha256(body).hexdigest(),
                         "a6501bc0ff651f8de62b081507d9b06c261f79357d851ab81d53335d6ce6e88e")

        await self.connect(hashed_runtime_ids=True)
        chests = {(5, 220, 10): 741882976, (6, 220, 10): 741882976, (6, 220, 9): 2001328343}
        for position in chests:
            self.assertIsNone(self.bot.observed_block(position))
        stone, air = (5, 219, 10), (5, 221, 10)
        self.assertIsNone(self.bot.observed_block_collision_boxes(stone))

        # The capture retained the game packet header and body after decompression.
        # Rebuild a single-packet batch and its raw DEFLATE frame for the shared reader.
        raw = RawPacket(174, body)
        batch = write_batch((raw,))
        self.transport.incoming.put_nowait(b"\x00" + zlib.compress(batch, wbits=-15))
        await self.bot.packets.wait_for_packet(self.b.SubChunkPacket.ID, timeout=1)

        for position, runtime_id in chests.items():
            with self.subTest(position=position):
                self.assertEqual(self.bot.observed_block(position),
                                 BlockObservation(position, runtime_id, 0, False))
                self.assertIsNone(self.bot.observed_block_collision_boxes(position))
        self.assertEqual(self.bot.observed_block_collision_boxes(stone), ((0, 0, 0, 1, 1, 1),))
        self.assertEqual(self.bot.observed_block_collision_boxes(air), ())
        self.assertEqual(self.bot.observed_block_collision_boxes(stone, layer=1), ())
        self.assertIsNone(self.bot.observed_block((5, 224, 10)))
        self.assertIsNone(self.bot.observed_block((16, 220, 10)))
        self.assertIsNone(self.bot.observed_block_collision_boxes((5, 224, 10)))
        self.assertEqual(self.transport.sent, [])

    async def test_dimension_bounds_are_ready_at_join_and_keep_terrain_replay_in_wire_order(self):
        self.bot = Bot("DimensionBounds")
        self.addAsyncCleanup(self.bot.close)
        self.b = b = self.bot.protocol.binding

        def column(x):
            return b.LevelChunkPacket(pos=b.ChunkPos(x=x, z=0), dimension_id=1, sub_chunks_count=1,
                                      serialized_chunk=b"\x08\x01\x01\x54")

        for retain in (False, True):
            with self.subTest(retain=retain):
                self.assertIsNone(self.bot.dimension_bounds)
                first = self.dimension_data(1, 16, 64)
                second = self.dimension_data(1, 48, 32)
                await self.join_dimension_session(1, first, column(0), second, column(1), retain=retain)

                sent = list(self.transport.sent)
                snapshot = self.bot.dimension_bounds
                self.assertEqual(snapshot, DimensionBounds(1, 48, 80, "dimension_data"))
                with self.assertRaises(FrozenInstanceError):
                    snapshot.min_y = 0
                self.assertEqual(self.transport.sent, sent)

                replayed = []

                def observe_replayed_bounds(raw):
                    if raw.packet_id == b.DimensionDataPacket.ID:
                        replayed.append(self.bot.dimension_bounds)

                self.bot.packets.subscribe_raw(observe_replayed_bounds)
                marker = b.SetTimePacket()
                self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(marker),)))
                await self.bot.packets.wait_for_packet(type(marker).ID, timeout=1)
                self.assertEqual(replayed, [snapshot, snapshot] if retain else [])
                self.assertEqual(self.bot.observed_block((0, 16, 0)).runtime_id, 42)
                self.assertIsNone(self.bot.observed_block((0, 48, 0)))
                self.assertEqual(self.bot.observed_block((16, 48, 0)).runtime_id, 42)
                await self.bot.close()
                self.assertIsNone(self.bot.dimension_bounds)

        # The same Bot gets a fresh set of dimension definitions on rejoin.
        await self.join_dimension_session(1)
        self.assertEqual(self.bot.dimension_bounds, DimensionBounds(1, 0, 128, "vanilla_default"))

    async def test_dimension_bounds_follow_terrain_and_ignore_invalid_definitions(self):
        await self.connect()
        b = self.b
        initial = self.bot.dimension_bounds
        self.assertEqual(initial, DimensionBounds(0, -64, 320, "vanilla_default"))
        await self.deliver(self.dimension_data(0, -64, 384))
        self.assertEqual(self.bot.dimension_bounds, DimensionBounds(0, -64, 320, "dimension_data"))
        self.assertEqual(initial, DimensionBounds(0, -64, 320, "vanilla_default"))

        for dimension, upper in ((1, 128), (2, 256)):
            await self.deliver(b.ChangeDimensionPacket(dimension_id=dimension))
            self.assertEqual(self.bot.dimension_bounds, DimensionBounds(dimension, 0, upper, "vanilla_default"))

        await self.deliver(b.ChangeDimensionPacket(dimension_id=3), self.dimension_data(3, -31, 64))
        self.assertIsNone(self.bot.dimension_bounds)
        await self.deliver(self.dimension_data(3, -2048, 4096))
        custom = self.bot.dimension_bounds
        self.assertEqual(custom, DimensionBounds(3, -2048, 2048, "dimension_data"))
        for minimum, height in ((-2049, 4096), (-2064, 16), (0, 2064), (0, 0), (16, -16), (0, 17)):
            with self.subTest(minimum=minimum, height=height):
                await self.deliver(self.dimension_data(3, minimum, height))
                self.assertEqual(self.bot.dimension_bounds, custom)

        await self.deliver(b.ChangeDimensionPacket(dimension_id=0))
        self.assertEqual(self.bot.dimension_bounds, DimensionBounds(0, -64, 320, "dimension_data"))
        seen = await self.observe_bounds_during_vehicle_teardown()
        await self.deliver(b.DisconnectPacket(), self.dimension_data(0))
        self.assertEqual(seen, [("unobserved", "server_disconnect", None)])
        self.assertIsNone(self.bot.dimension_bounds)
        self.assertEqual(self.transport.sent, [])
        await self.bot.close()
        await self.join_dimension_session(0)
        self.assertIsNone(self.bot.session_end)
        self.assertEqual(self.bot.dimension_bounds, initial)

    async def test_inline_sections_are_passive_in_both_public_loading_modes(self):
        for auto in (False, True):
            with self.subTest(auto=auto):
                await self.connect(auto=auto)
                coverage, changes = [], []
                self.bot.subscribe_column_coverage(coverage.append)
                self.bot.subscribe_block_changes(changes.append)
                waiting = asyncio.create_task(self.bot.wait_for_column_coverage((0, 0), range(-2, 1)))
                await asyncio.sleep(0)
                self.addCleanup(waiting.cancel)
                b = self.b
                inline = self.inline_column()
                await self.deliver(self.dimension_data(), self.published(0), b.LevelChunkPacket(
                    pos=b.ChunkPos(x=0, z=0), dimension_id=0, client_request_sub_chunk_limit=1,
                ), inline, inline, self.air(-1))
                snapshot = await asyncio.wait_for(waiting, 1)
                self.assertEqual(self.bot.column_coverage((0, 0)), snapshot)
                self.assertTrue(snapshot.announced)
                self.assertEqual(snapshot.received_section_ys, (-2, -1, 0))
                self.assertEqual(snapshot.requested_section_ys, ())
                self.assertEqual(self.bot.observed_block((1, -32, 1)).runtime_id, 42)
                self.assertEqual(self.bot.observed_block((1, 0, 1)).runtime_id, 43)
                self.assertTrue(self.bot.observed_block((1, -16, 1)).is_air)
                self.assertEqual([e.kind for e in coverage], ["loaded", "coverage", "coverage"])
                self.assertEqual(changes, [])
                self.assertEqual(self.transport.sent, [])

    async def test_inline_login_packets_prime_both_public_loading_modes_without_raw_replay(self):
        for transport, auto in product(("nethernet", "raknet"), (False, True)):
            with self.subTest(transport=transport, auto=auto):
                self.bot = Bot("Startup", protocol=2225)
                self.addAsyncCleanup(self.bot.close)
                self.b = b = self.bot.protocol.binding
                self.transport = Transport()
                for packet in (
                    b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
                    b.ResourcePacksInfoPacket(), b.ResourcePackStackPacket(),
                    b.StartGamePacket(runtime_id=4, entity_id=17), self.dimension_data(), self.published(0),
                    self.inline_column(), self.air(-1),
                    b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=0), dimension_id=0, client_request_sub_chunk_limit=1),
                    b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
                ):
                    self.transport.incoming.put_nowait(write_batch((self.bot.protocol.encode(packet),)))
                with patch(f"endpilot.transport.{transport}.connect", return_value=self.transport):
                    if transport == "nethernet":
                        await self.bot.join_nethernet("http://127.0.0.1:19132", load_announced_terrain=auto)
                    else:
                        await self.bot.join_raknet("127.0.0.1", load_announced_terrain=auto)
                self.assertEqual(self.bot.resource_pack_index.packs, ())
                self.assertEqual(self.bot.column_coverage((0, 0)).received_section_ys, (-2, -1, 0))
                self.assertEqual(self.bot.observed_block((1, -32, 1)).runtime_id, 42)
                self.assertTrue(self.bot.observed_block((1, -16, 1)).is_air)
                seen = []
                self.bot.packets.subscribe_raw(seen.append)
                await asyncio.sleep(0)
                self.assertEqual(seen, [])
                requests = [self.bot.protocol.decode(raw) for frame in self.transport.sent for raw in read_batch(frame)
                            if raw.packet_id == b.SubChunkRequestPacket.ID]
                self.assertEqual([(request.center_pos.x, request.center_pos.z) for request in requests],
                                 [(1, 0)] if auto else [])
                self.assertEqual(self.bot.column_coverage((1, 0)).requested_section_ys, (-2,) if auto else ())
                await self.bot.close()
                self.assertIsNone(self.bot.resource_pack_index)

    async def test_subscriber_failures_preserve_reader_and_external_cancellation(self):
        await self.connect()
        errors = []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, details: errors.append(details))
        self.addCleanup(loop.set_exception_handler, previous)

        def cancel(event):
            raise asyncio.CancelledError("subscriber cancelled")

        def fail(event):
            raise ValueError("subscriber failure")

        columns, blocks = [], []
        for subscribe, records in ((self.bot.subscribe_column_coverage, columns),
                                   (self.bot.subscribe_block_changes, blocks)):
            subscribe(cancel)
            subscribe(fail)
            subscribe(records.append)
        await self.deliver(self.air(4), self.b.UpdateBlockPacket(
            pos=self.b.BlockPos(x=1, y=64, z=1), runtime_id=42,
        ))
        await self.deliver(self.air(5))
        self.assertEqual([e.kind for e in columns], ["loaded", "coverage"])
        self.assertEqual([e.after.runtime_id for e in blocks], [42])
        waiting = asyncio.create_task(self.bot.wait_for_column_coverage((0, 0), range(6, 7)))
        await asyncio.sleep(0)
        reader = self.bot.packets.start_receiving()
        reader.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await reader
        with self.assertRaisesRegex(ConnectionError, "world observation ended"):
            await asyncio.wait_for(waiting, 1)
        self.assertEqual([e.kind for e in columns], ["loaded", "coverage", "unloaded"])
        self.assertEqual([type(report["exception"]) for report in errors],
                         [asyncio.CancelledError, ValueError] * 4)
        self.assertEqual(self.bot.column_coverage((0, 0)).received_section_ys, ())
        self.assertEqual(self.transport.sent, [])
        await self.bot.close()

    async def test_column_coverage_waiters_and_unload_reentry_without_network(self):
        await self.connect()
        column = (0, 0)
        position = (1, 64, 1)
        events, unload_observations = [], []

        def observer(event):
            events.append(event)
            if event.kind == "unloaded":
                unload_observations.append((self.bot.observed_block(position),
                                            self.bot.column_coverage(column).received_section_ys))

        unsubscribe = self.bot.subscribe_column_coverage(observer)
        block_events = []
        self.bot.subscribe_block_changes(block_events.append)
        await self.deliver(
            self.published(0),
            self.b.LevelChunkPacket(pos=self.b.ChunkPos(x=0, z=0), dimension_id=0,
                                    client_request_sub_chunk_limit=-1),
            self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=1, y=64, z=1), runtime_id=42),
        )
        observed = self.bot.column_coverage(column)
        self.assertTrue(observed.announced)
        self.assertEqual((observed.requested_section_ys, observed.received_section_ys), ((), ()))
        self.assertEqual(len(block_events), 1)
        self.assertEqual(events, [])

        cancelled = asyncio.create_task(self.bot.wait_for_column_coverage(column, range(4, 6)))
        complete = asyncio.create_task(self.bot.wait_for_column_coverage(column, range(4, 6)))
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        await self.deliver(self.air(4))
        self.assertFalse(complete.done())
        self.assertTrue(self.bot.observed_block(position).is_air)
        await self.deliver(self.air(5, 5))
        snapshot = await complete
        self.assertEqual(snapshot.received_section_ys, (4, 5))
        self.assertEqual(snapshot.requested_section_ys, ())
        self.assertEqual(await self.bot.wait_for_column_coverage(column, range(4, 6), timeout=0), snapshot)
        self.assertEqual([(e.kind, e.coverage.received_section_ys) for e in events],
                         [("loaded", (4,)), ("coverage", (4, 5))])
        self.assertEqual(len(block_events), 1)

        leaving = asyncio.create_task(self.bot.wait_for_column_coverage(column, range(4, 7)))
        await asyncio.sleep(0)
        await self.deliver(self.published(1024), self.air(4))
        with self.assertRaisesRegex(ColumnCoverageInvalidated, "unloaded"):
            await leaving
        self.assertEqual(unload_observations, [(None, ())])
        self.assertIsNone(self.bot.observed_block(position))
        self.assertEqual(snapshot.received_section_ys, (4, 5))
        await self.deliver(self.published(0), self.air(4))
        self.assertEqual([e.kind for e in events], ["loaded", "coverage", "unloaded", "loaded"])
        self.assertEqual(self.bot.column_coverage(column).received_section_ys, (4,))
        self.assertEqual(self.transport.sent, [])
        unsubscribe()

    async def test_terrain_coverage_returns_ordered_fresh_snapshots(self):
        await self.connect()
        b = self.b
        first, second = (0, 0), (1, 0)
        selection = {first: range(0, 1)}
        wait = self.bot.wait_for_terrain_coverage(MappingProxyType(selection))
        selection.clear()
        expected = {second: range(4, 6), first: range(6, 7)}
        selection.update(expected)
        waiting = asyncio.create_task(wait)
        self.addCleanup(waiting.cancel)
        await asyncio.sleep(0)
        selection.clear()

        await self.deliver(
            self.published(0),
            b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=0), dimension_id=0, client_request_sub_chunk_limit=-1),
            b.UpdateBlockPacket(pos=b.BlockPos(x=17, y=80, z=1), runtime_id=42),
            self.air(5, column=second, dimension=1),
        )
        self.assertEqual(self.transport.sent, [])
        await self.bot.request_sub_chunk((17, 80, 1))
        announced = self.bot.column_coverage(second)
        self.assertTrue(announced.announced)
        self.assertEqual(announced.requested_section_ys, (5,))
        self.assertEqual(announced.received_section_ys, ())
        self.assertEqual(self.bot.observed_block((17, 80, 1)).runtime_id, 42)
        await self.deliver(self.air(6))
        await asyncio.sleep(0)
        self.assertEqual(self.bot.column_coverage(first).received_section_ys, (6,))
        self.assertFalse(waiting.done())
        await self.deliver(self.air(7), self.air(4, column=second))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())

        await self.deliver(self.air(5, column=second))
        snapshots = await asyncio.wait_for(waiting, 1)
        self.assertIsInstance(snapshots, tuple)
        self.assertEqual(tuple(snapshot.column for snapshot in snapshots), tuple(expected))
        self.assertEqual(tuple(snapshot.dimension_id for snapshot in snapshots), (0, 0))
        self.assertEqual(tuple(snapshot.received_section_ys for snapshot in snapshots), ((4, 5), (6, 7)))
        self.assertEqual(snapshots[0].requested_section_ys, (5,))
        self.assertTrue(self.bot.observed_block((17, 80, 1)).is_air)
        self.assertEqual(await self.bot.wait_for_terrain_coverage(expected, timeout=0), snapshots)
        with self.assertRaises(FrozenInstanceError):
            snapshots[1].announced = True
        await self.deliver(self.air(8))
        self.assertEqual(snapshots[1].received_section_ys, (6, 7))
        self.assertEqual(self.bot.column_coverage(first).received_section_ys, (6, 7, 8))
        self.assertEqual(len(self.transport.sent), 1)

    async def test_terrain_coverage_invalidates_when_a_ready_column_is_evicted(self):
        await self.connect()
        first, second = (-2, 0), (0, 0)
        selected = {first: range(4, 5), second: range(6, 7)}
        await self.deliver(self.published(0))
        waiting = asyncio.create_task(self.bot.wait_for_terrain_coverage(selected))
        unaffected = asyncio.create_task(self.bot.wait_for_column_coverage(second, selected[second]))
        self.addCleanup(waiting.cancel)
        self.addCleanup(unaffected.cancel)
        await asyncio.sleep(0)

        await self.deliver(self.air(4, column=first))
        await asyncio.sleep(0)
        self.assertEqual(self.bot.column_coverage(first).received_section_ys, (4,))
        self.assertFalse(waiting.done())
        await self.deliver(self.published(32), self.air(6))
        with self.assertRaises(ColumnCoverageInvalidated) as invalidated:
            await asyncio.wait_for(waiting, 1)
        self.assertEqual(invalidated.exception.reason, "unloaded")
        self.assertEqual((await asyncio.wait_for(unaffected, 1)).received_section_ys, (6,))
        self.assertEqual(self.bot.column_coverage(first).received_section_ys, ())
        with self.assertRaises(ColumnCoverageInvalidated) as outside:
            await self.bot.wait_for_terrain_coverage({second: selected[second], first: selected[first]}, timeout=0)
        self.assertEqual(outside.exception.reason, "unloaded")

        await self.deliver(self.published(0))
        with self.assertRaises(TimeoutError):
            await self.bot.wait_for_terrain_coverage(selected, timeout=0)
        await self.deliver(self.air(4, column=first))
        snapshots = await self.bot.wait_for_terrain_coverage(selected, timeout=0)
        self.assertEqual(tuple(snapshot.received_section_ys for snapshot in snapshots), ((4,), (6,)))
        self.assertEqual(self.transport.sent, [])

    async def test_terrain_coverage_rejects_invalid_selections(self):
        await self.connect()
        with self.assertRaises(TypeError):
            await self.bot.wait_for_terrain_coverage([((0, 0), range(0, 1))])
        for selected in (
            {}, {(0, 0): range(0, 1), (True, 1): range(0, 1)}, {(0,): range(0, 1)}, {"0,0": range(0, 1)},
            {(0, 0): [0]}, {(0, 0): range(0)}, {(0, 0): range(0, 3, 2)}, {(0, 0): range(1, 0, -1)},
            {(0, 0): range(-129, 1)}, {(0, 0): range(0, 129)},
        ):
            with self.subTest(selected=selected), self.assertRaises(ValueError):
                await self.bot.wait_for_terrain_coverage(selected, timeout=0)
        self.assertEqual(self.transport.sent, [])

    async def test_terrain_coverage_timeout_and_cancellation_leave_other_waits_active(self):
        await self.connect()
        selected = {(0, 0): range(4, 5), (1, 0): range(6, 7)}
        waiting = asyncio.create_task(self.bot.wait_for_terrain_coverage(selected))
        cancelled = asyncio.create_task(self.bot.wait_for_terrain_coverage(selected))
        self.addCleanup(waiting.cancel)
        self.addCleanup(cancelled.cancel)
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        with self.assertRaises(TimeoutError):
            await self.bot.wait_for_terrain_coverage(selected, timeout=0)
        await self.deliver(self.air(6, column=(1, 0)), self.air(4))
        snapshots = await asyncio.wait_for(waiting, 1)
        self.assertEqual(tuple(snapshot.column for snapshot in snapshots), tuple(selected))
        self.assertEqual(self.transport.sent, [])

    async def test_terrain_coverage_ends_on_dimension_packet_or_reader_failure(self):
        await self.connect()
        selected = {(0, 0): range(4, 5), (1, 0): range(6, 7)}
        waiting = asyncio.create_task(self.bot.wait_for_terrain_coverage(selected))
        self.addCleanup(waiting.cancel)
        await asyncio.sleep(0)
        await self.deliver(self.air(4), self.b.ChangeDimensionPacket(dimension_id=0))
        with self.assertRaises(ColumnCoverageInvalidated) as invalidated:
            await asyncio.wait_for(waiting, 1)
        self.assertEqual(invalidated.exception.reason, "dimension_changed")

        ended = asyncio.create_task(self.bot.wait_for_terrain_coverage(selected))
        self.addCleanup(ended.cancel)
        await asyncio.sleep(0)
        position = (4, 64, 2)
        pos = self.b.BlockPos(x=4, y=64, z=2)
        await self.deliver(self.b.UpdateBlockPacket(pos=pos, runtime_id=3317))
        self.assertEqual(self.bot.observed_block_collision_boxes(position), ((0, 0, 0, 1, 1, 1),))
        failure = EOFError("reader ended")
        self.transport.incoming.put_nowait(failure)
        with self.assertRaises(ConnectionError) as disconnected:
            await asyncio.wait_for(ended, 1)
        self.assertIs(disconnected.exception.__cause__, failure)
        self.assertIsNone(self.bot.observed_block_collision_boxes(position))
        with self.assertRaises(ConnectionError):
            await self.bot.wait_for_terrain_coverage(selected)
        self.assertEqual(self.transport.sent, [])
        with self.assertRaisesRegex(EOFError, "reader ended"):
            await self.bot.close()

    async def test_block_changes_capture_packet_order_and_filter_dimension_and_layer(self):
        await self.connect()
        b = self.b
        position = (1, 64, 1)
        pos = b.BlockPos(x=1, y=64, z=1)
        all_events, matching = [], []
        self.bot.subscribe_block_changes(all_events.append)
        unsubscribe = self.bot.subscribe_block_changes(matching.append, dimension_id=0, position=position, layer=0)
        await self.deliver(self.air(4))

        def change(runtime_id):
            return b.UpdateSubChunkNetworkBlockInfo(pos=pos, runtime_id=runtime_id)

        await self.deliver(b.UpdateSubChunkBlocksPacket(
            sub_chunk_block_position=pos,
            blocks_changed=b.UpdateSubChunkBlocksChangedInfo(
                standards=[change(21), change(22)], extras=[change(31), change(32)],
            ),
        ))
        self.assertEqual([e.after.runtime_id for e in all_events], [21, 22, 31, 32])
        self.assertEqual([e.after.runtime_id for e in matching], [21, 22])
        self.assertTrue(all_events[0].before.is_air)
        self.assertTrue(all_events[2].before.is_air)
        self.assertEqual((all_events[1].before.runtime_id, all_events[3].before.runtime_id), (21, 31))
        unsubscribe()
        await self.deliver(b.ChangeDimensionPacket(dimension_id=1), b.UpdateBlockPacket(pos=pos, runtime_id=33))
        self.assertEqual([e.after.runtime_id for e in matching], [21, 22])
        self.assertEqual(all_events[-1].dimension_id, 1)
        self.assertIsNone(all_events[-1].before)
        self.assertEqual(self.transport.sent, [])

    async def test_block_change_watch_ends_on_leaving_its_dimension(self):
        await self.connect()
        b = self.b
        position = (1, 64, 1)
        pos = b.BlockPos(x=1, y=64, z=1)
        original, persistent, future_dimension, reentrant, cancelled = [], [], [], [], []
        leaves, errors = [], []
        loop = asyncio.get_running_loop()
        self.addCleanup(loop.set_exception_handler, loop.get_exception_handler())
        loop.set_exception_handler(lambda _, context: errors.append(context))
        failure = RuntimeError("leave observer failed")

        def record_leave(name):
            def on_leave(old_id, new_id):
                leaves.append((name, old_id, new_id, self.bot.observed_block(position)))
            return on_leave

        def on_leave(old_id, new_id):
            leaves.append(("implicit", old_id, new_id, self.bot.observed_block(position)))
            remove_second()
            self.bot.subscribe_block_changes(
                reentrant.append, position=position, on_dimension_leave=record_leave("reentrant"),
            )
            raise failure

        remove_original = self.bot.subscribe_block_changes(
            original.append, position=position, on_dimension_leave=on_leave,
        )
        remove_second = self.bot.subscribe_block_changes(
            original.append, dimension_id=0, position=position, on_dimension_leave=record_leave("explicit"),
        )
        self.bot.subscribe_block_changes(persistent.append, dimension_id=0, position=position)
        self.bot.subscribe_block_changes(
            future_dimension.append, dimension_id=1, position=position, on_dimension_leave=record_leave("future"),
        )
        remove_cancelled = self.bot.subscribe_block_changes(
            cancelled.append, position=position, on_dimension_leave=record_leave("cancelled"),
        )
        remove_cancelled()
        remove_cancelled()

        # Vanilla portal order is ChangeDimension, destination terrain, then the server's ACK.
        # Sparse updates stand in for destination terrain, with no complete columns in this test.
        ack = b.PlayerActionPacket(runtime_id=42, action=b.PlayerActionType.CHANGE_DIMENSION_ACK)
        await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=21))
        await self.deliver(b.ChangeDimensionPacket(
            dimension_id=1, pos=b.Vec3(x=-4, y=101.62001, z=-4), loading_screen_id=0,
        ))
        self.assertTrue(self.bot.is_changing_dimension)
        self.assertEqual(leaves, [("implicit", 0, 1, None), ("explicit", 0, 1, None)])
        self.assertEqual([context["exception"] for context in errors], [failure])
        await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=31), ack)
        self.assertFalse(self.bot.is_changing_dimension)
        self.assertEqual(len(leaves), 2)

        await self.deliver(b.ChangeDimensionPacket(
            dimension_id=0, pos=b.Vec3(x=-32.5, y=100.5, z=-34.5), loading_screen_id=1,
        ))
        self.assertEqual(leaves[2:], [("future", 1, 0, None), ("reentrant", 1, 0, None)])
        await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=22), ack)
        await self.deliver(b.UpdateBlockPacket(pos=pos, runtime_id=23))
        self.assertEqual([e.after.runtime_id for e in original], [21, 21])
        self.assertEqual([e.after.runtime_id for e in persistent], [21, 22, 23])
        self.assertEqual([e.after.runtime_id for e in future_dimension], [31])
        self.assertEqual(future_dimension, reentrant)
        self.assertEqual(cancelled, [])
        self.assertIsNone(future_dimension[0].before)
        self.assertIsNone(persistent[1].before)
        self.assertEqual(persistent[2].before.runtime_id, 22)
        self.assertEqual(len(leaves), 4)
        remove_original()
        remove_original()

    async def test_block_change_watch_survives_same_dimension_and_column_unload(self):
        await self.connect()
        b = self.b
        position = (1, 64, 1)
        pos = b.BlockPos(x=1, y=64, z=1)
        changes, leaves = [], []

        def on_leave(old_id, new_id):
            leaves.append((old_id, new_id))

        with self.assertRaisesRegex(ValueError, "requires a position"):
            self.bot.subscribe_block_changes(changes.append, on_dimension_leave=on_leave)
        unsubscribe = self.bot.subscribe_block_changes(changes.append, position=position, on_dimension_leave=on_leave)
        await self.deliver(self.published(0), b.UpdateBlockPacket(pos=pos, runtime_id=21), self.published(1024))
        self.assertIsNone(self.bot.observed_block(position))
        await self.deliver(self.published(0), b.UpdateBlockPacket(pos=pos, runtime_id=22))
        await self.deliver(
            b.RespawnPacket(state=b.PlayerRespawnState.SEARCHING_FOR_SPAWN),
            b.RespawnPacket(state=b.PlayerRespawnState.READY_TO_SPAWN),
            b.ChangeDimensionPacket(dimension_id=0),
            b.PlayerActionPacket(runtime_id=42, action=b.PlayerActionType.CHANGE_DIMENSION_ACK),
            b.UpdateBlockPacket(pos=pos, runtime_id=23),
        )
        self.assertEqual([e.after.runtime_id for e in changes], [21, 22, 23])
        self.assertEqual(leaves, [])
        await self.deliver(b.DisconnectPacket())
        self.assertEqual(leaves, [])
        unsubscribe()

    async def test_dimension_and_reader_end_invalidate_independent_waits(self):
        await self.connect()
        column = (0, 0)
        wait = asyncio.create_task(self.bot.wait_for_column_coverage(column, range(4, 5)))
        await asyncio.sleep(0)
        await self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
        with self.assertRaisesRegex(ColumnCoverageInvalidated, "dimension_changed"):
            await wait
        seen = await self.observe_bounds_during_vehicle_teardown()
        ended = asyncio.create_task(self.bot.wait_for_column_coverage(column, range(4, 5)))
        await asyncio.sleep(0)
        failure = EOFError("reader ended")
        self.transport.incoming.put_nowait(failure)
        with self.assertRaises(ConnectionError) as error:
            await ended
        self.assertIs(error.exception.__cause__, failure)
        self.assertEqual(self.bot.column_coverage(column).dimension_id, 1)
        self.assertIsNone(self.bot.dimension_bounds)
        self.assertEqual(self.transport.sent, [])
        with self.assertRaisesRegex(EOFError, "reader ended"):
            await self.bot.close()
        self.assertEqual(seen, [("unobserved", "reader_end", None)])
        await self.join_dimension_session(1, self.dimension_data(1, 16, 64))
        self.assertIsNone(self.bot.session_end)
        self.assertEqual(self.bot.dimension_bounds, DimensionBounds(1, 16, 80, "dimension_data"))

    async def test_auto_loader_and_manual_request_share_real_request_accounting(self):
        await self.connect(auto=True)
        b = self.b
        await self.deliver(self.published(0), b.LevelChunkPacket(
            pos=b.ChunkPos(x=0, z=0), dimension_id=0, client_request_sub_chunk_limit=2,
        ))
        await asyncio.sleep(0)
        observed = self.bot.column_coverage((0, 0))
        self.assertTrue(observed.announced)
        self.assertEqual(observed.requested_section_ys, (-4, -3))
        self.assertEqual(observed.received_section_ys, ())
        await self.bot.request_sub_chunk((1, 64, 1))
        requests = [self.bot.protocol.decode(next(read_batch(frame[1:]))) for frame in self.transport.sent]
        self.assertTrue(all(isinstance(packet, b.SubChunkRequestPacket) for packet in requests))
        self.assertEqual([[offset.y for offset in packet.sub_chunk_pos_offsets] for packet in requests], [[-4, -3], [4]])
        self.assertEqual(self.bot.column_coverage((0, 0)).requested_section_ys, (-4, -3, 4))
