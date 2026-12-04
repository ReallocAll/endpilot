import asyncio
import struct
import unittest
from unittest.mock import patch

from endpilot import Bot
from endpilot.blocks import HASHED_AIR_RUNTIME_ID, HASHED_UNKNOWN_RUNTIME_ID
from endpilot.compression import PacketConnection
from endpilot.harvest import HarvestTool
from endpilot.login import JoinSession

from test_blocks import PacketStream
from test_scheduled_input import Wire


POSITION = (4, 99, -9)
DIAMOND_ORE = 0x54A1D0FD
DEEPSLATE_DIAMOND_ORE = 0x3057FA73
IRON_ORE = 0x79275ADE
DEEPSLATE_IRON_ORE = 0x3E6F3450
DIRT = 0x824EEF86
NETHERRACK = 0x803389C0
CRIMSON_NYLIUM = 0x0E516AB9
STONE = 0x80310E21
WATER = 0x483B8B2A
OAK_LOG = 0xF253CAD8
NETHER_WART_BLOCK = 0x22A97687
HAY_BLOCK = 0x5A4A90AB
WHITE_WOOL = 0x9096F28E
OAK_LEAVES = 0x3EE83EB2
WEB = 0x38FA6D0A
RAW_IRON_ITEM, IRON_ORE_ITEM, DEEPSLATE_IRON_ORE_ITEM = 1300, 1301, 1302
DIAMOND_ITEM, DIAMOND_ORE_ITEM, DEEPSLATE_DIAMOND_ORE_ITEM = 1303, 1304, 1305
STRING_ITEM, WEB_ITEM = 1306, 1307
COBBLESTONE_ITEM = 1308
IRON_HELMET = 1309
EMPTY_USER_DATA = bytes(10)  # No NBT and two empty restriction lists.
AQUA_HELMET_DATA = bytes.fromhex("ffff010a0000090400656e63680a01000000020200696408000203006c766c010000000000000000000000")


def enchantment_data(binding, level, *, enchantment=None, additional=()):
    enchantment = binding.Enchant.Type.EFFICIENCY if enchantment is None else enchantment
    entries = ((enchantment, level), *additional)
    payload = b"".join(
        b"\x02\x02\x00id" + struct.pack("<h", int(enchant_id))
        + b"\x02\x03\x00lvl" + struct.pack("<h", enchant_level) + b"\x00"
        for enchant_id, enchant_level in entries
    )
    return b"\xff\xff\x01\x0a\x00\x00\x09\x04\x00ench\x0a" + struct.pack("<i", len(entries)) + payload + b"\x00"


class HarvestTests(unittest.IsolatedAsyncioTestCase):
    async def connect(self, *, protocol=2225, hashed=True, custom=False, native_writes=False,
                      initial_entity_packets=(), initial_player_state_packets=(), bot=None):
        if bot is None:
            bot = Bot("HarvestTest", protocol=protocol)
        self.stream = PacketStream(bot.protocol)
        self.stream._reader_task = None
        self.binding = bot.protocol.binding
        if native_writes:
            wire = Wire(bot.protocol)
            settings = self.binding.NetworkSettingsPacket(compression_algorithm=self.binding.PacketCompressionAlgorithm.NONE)
            self.stream.sent = wire.sent
            self.stream.send = PacketConnection(wire, bot.protocol, settings).send
        session = JoinSession(self.stream, bot.identity, "127.0.0.1")
        session.player_id = session.player_unique_id = 1
        session.entity_packets.extend(initial_entity_packets)
        session.player_state_packets.extend(initial_player_state_packets)
        session.block_network_ids_are_hashes = hashed
        session.has_custom_blocks = custom
        # Use different session IDs and give the catalog's iron ID to an add-on.
        session.item_names = {
            1200: "minecraft:golden_pickaxe",
            1201: "minecraft:iron_pickaxe",
            1202: "minecraft:golden_shovel",
            1203: "minecraft:shears",
            1204: "minecraft:iron_axe",
            1205: "minecraft:diamond_pickaxe",
            1206: "minecraft:iron_shovel",
            1207: "minecraft:diamond_axe",
            1208: "minecraft:diamond_shovel",
            1209: "minecraft:iron_hoe",
            1210: "minecraft:diamond_hoe",
            1211: "minecraft:iron_sword",
            1212: "minecraft:copper_pickaxe",
            RAW_IRON_ITEM: "minecraft:raw_iron",
            IRON_ORE_ITEM: "minecraft:iron_ore",
            DEEPSLATE_IRON_ORE_ITEM: "minecraft:deepslate_iron_ore",
            DIAMOND_ITEM: "minecraft:diamond",
            DIAMOND_ORE_ITEM: "minecraft:diamond_ore",
            DEEPSLATE_DIAMOND_ORE_ITEM: "minecraft:deepslate_diamond_ore",
            STRING_ITEM: "minecraft:string",
            WEB_ITEM: "minecraft:web",
            COBBLESTONE_ITEM: "minecraft:cobblestone",
            IRON_HELMET: "minecraft:iron_helmet",
            299: "test:iron_pickaxe",
        }
        self.stream.close = self.close_stream
        with patch.object(JoinSession, "connect_raknet", return_value=session):
            await bot.join_raknet("127.0.0.1")
        self.addAsyncCleanup(bot.close)
        return bot

    async def close_stream(self):
        pass

    def emit(self, packet):
        self.stream.emit(self.stream.protocol.encode(packet))

    def block(self, runtime_id):
        self.world_block(POSITION, runtime_id)

    def world_block(self, position, runtime_id, *, layer=0):
        x, y, z = position
        self.emit(self.binding.UpdateBlockPacket(
            pos=self.binding.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id,
            update_flags=0, layer=layer,
        ))

    def ordinary_pose(self, *, on_ground=True, size=True):
        b = self.binding
        abilities = b.SerializedAbilitiesData
        self.emit(b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL))
        self.emit(b.UpdateAbilitiesPacket(data=abilities(target_player=1, layers=[abilities.SerializedLayer(
            serialized_layer=abilities.SerializedAbilitiesLayer.BASE, abilities_set=1 << int(b.AbilitiesIndex.FLYING),
        )])))
        entries = [b.DataItemEntry(id=key, payload=b.DataItemInt64Payload(value=0)) for key in (0, 92)]
        if size:
            entries.append(b.DataItemEntry(id=b.ActorDataIDs.COLLISION_BOX,
                                          payload=b.DataItemVec3Payload(value=b.Vec3(x=0.6, y=1.8))))
        self.emit(b.SetActorDataPacket(id=1, packed_items=b.SynchedActorData.CopyableDataList(data=entries)))
        self.emit(b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=.5, y=101.62, z=.5), on_ground=on_ground))
        self.emit(b.SubChunkPacket(dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
                                   sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                                       result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
                                   )]))
        self.world_block((0, 99, 0), STONE)

    def effect(self, amplifier=0, *, effect_id=3, runtime_id=1, remove=False, duration=200):
        b = self.binding
        event = b.MobEffectPacket.Event.REMOVE if remove else b.MobEffectPacket.Event.ADD
        self.emit(b.MobEffectPacket(runtime_id=runtime_id, effect_id=effect_id, effect_amplifier=amplifier,
                                    effect_duration_ticks=duration, event_id=event))

    def inventory_slot(self, slot, item_id, count=1, *, user_data=b"", net_id=None, container_id=None):
        b = self.binding
        item = b.SerializedNetworkItemStackDescriptor(
            id=item_id, stack_size=count if item_id else 0, aux_value=0,
            net_id_variant=(slot + 100 if net_id is None else net_id) if item_id else None, block_runtime_id=0,
            user_data_buffer=user_data,
        )
        self.emit(b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY if container_id is None else container_id, slot=slot,
                                        full_container_name=None, storage_item=None, item=item))

    def source_pool(self):
        for x in (-1, 0, 1):
            for y in (100, 101, 102):
                for z in (-1, 0, 1):
                    self.world_block((x, y, z), WATER)
                    self.world_block((x, y, z), HASHED_AIR_RUNTIME_ID, layer=1)

    def equipment(self, slot, item=None, *, player=1):
        b = self.binding
        if item is None:
            item = b.SerializedNetworkItemStackDescriptor(id=0, stack_size=0)
        self.emit(b.MobEquipmentPacket(runtime_id=player, item=item, slot=slot, selected_slot=slot,
                                       container_id=b.ContainerID.INVENTORY))

    def open_window(self, container_type, container_id):
        b = self.binding
        self.emit(b.ContainerOpenPacket(
            container_id=container_id, type=container_type,
            pos=b.BlockPos(x=0, y=0, z=0), entity_unique_id=-1,
        ))

    def reply_to_transfers(self, bot, result_name, *, corrections=True, answer_open=True):
        b = self.binding
        original_send = self.stream.send

        async def send(packet, *, _before_send=None):
            await original_send(packet, _before_send=_before_send)
            if isinstance(packet, b.InteractPacket):
                self.assertEqual(packet.action, b.InteractPacket.Action.OPEN_INVENTORY)
                if answer_open:
                    self.open_window(b.ContainerType.INVENTORY, 2)
                return
            if isinstance(packet, b.ContainerClosePacket):
                self.assertEqual(int(packet.container_id), 2)
                self.emit(packet)
                return
            if not isinstance(packet, b.ItemStackRequestPacket):
                return
            request = packet.requests[0]
            action = request.actions[0]
            slots = bot.inventory_slots
            source, destination = int(action.source.slot), int(action.destination.slot)
            self.assertIsNotNone(bot.open_window)
            if slots[destination].id == 0:
                self.assertIsInstance(action, b.ItemStackRequestCereal.PlaceActionData)
                self.assertEqual(int(action.amount), int(slots[source].stack_size))
            else:
                self.assertIsInstance(action, b.ItemStackRequestCereal.SwapActionData)
            response_slots = []
            for index, previous in ((source, destination), (destination, source)):
                item = slots[previous]
                self.assertEqual(int(item.net_id_variant or 0),
                                 int((action.destination if index == source else action.source).net_id_variant))
                response_slots.append(b.ItemStackResponseSlotInfo(
                    requested_slot=index, slot=index, amount=int(item.stack_size),
                    item_stack_net_id=b.ItemStackNetId(raw_id=index + 500) if item.id else None,
                    custom_name=b.RedactableString(unredacted_string="", redacted_string=None),
                    durability_correction=0,
                ))
            containers = [b.ItemStackResponseContainerInfo(
                full_container_name=action.source.full_container_name, slots=response_slots,
            )] if result_name == "SUCCESS" and corrections else None
            self.emit(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                result=getattr(b.ItemStackNetResult, result_name), client_request_id=request.client_request_id,
                containers=containers,
            )]))

        self.stream.send = send

    async def test_eligibility_precedes_speed_and_uses_session_item_names(self):
        bot = await self.connect()
        self.inventory_slot(0, 1200)
        self.inventory_slot(1, 299)
        self.block(DIAMOND_ORE)
        self.assertIsNone(bot.best_harvest_tool(POSITION))
        self.assertIsNone(await bot.equip_harvest_tool(POSITION))
        self.assertEqual(self.stream.sent, [])
        self.inventory_slot(12, 1201)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(12, "minecraft:iron_pickaxe", 6))
        self.block(0x80310E21)  # Stone admits the faster gold tool.
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(0, "minecraft:golden_pickaxe", 12))

    async def test_nominal_mining_ticks_use_unquantized_progress_and_confirmed_hand(self):
        bot = await self.connect()
        self.ordinary_pose()
        await bot.look_at((2.5, 100.5, 1.5))
        before = bot.position, bot._movement.rotation, bot.mining_target
        cases = (
            (825916963, 1204, 0, 10, 7),  # Vertical oak, iron axe; floor-quantized progress would give 11 without Haste.
            (825916963, 1204, 2, 6, 4),
            (825916963, 1201, 2, 60, 42),  # Wrong tool for wood, even with Efficiency.
            (DIRT, 1206, 0, 3, 2),
            (DIRT, 1206, 2, 2, 1),
            (1514836139, 1209, 2, 2, 1),  # Vertical hay, iron hoe.
            (IRON_ORE, 1212, 0, 18, 13),  # Copper qualifies for iron ore.
            (IRON_ORE, 1200, 0, 25, 18),  # Faster gold pickaxe uses the nonqualifying divisor.
            (IRON_ORE, 1200, 2, 18, 13),
            (DIAMOND_ORE, 0, 0, 300, 209),
            (DIAMOND_ORE, 1201, 5, 3, 2),
            (0x49781D9B, 0, 0, 180, 125),  # Concrete slab, an exact Haste I tick boundary.
            (NETHERRACK, 1205, 2, 1, 1),
            (1452174040, 0, 0, 1, 1),  # Verified zero-hardness torch state.
        )
        for block, tool, level, expected, expected_haste in cases:
            with self.subTest(block=block, tool=tool, level=level):
                self.block(block)
                data = EMPTY_USER_DATA if not level else enchantment_data(self.binding, level)
                self.inventory_slot(0, tool, user_data=data)
                self.equipment(0, bot.inventory_slots[0])
                self.assertEqual(bot.estimate_mining_ticks(POSITION), expected)
                self.effect()
                self.assertEqual(bot.estimate_mining_ticks(POSITION), expected_haste)
                self.effect(remove=True)
                self.assertEqual((bot.position, bot._movement.rotation, bot.mining_target), before)
        self.assertEqual(self.stream.sent, [])

    async def test_dry_mining_ticks_treat_unbreaking_as_durability_only(self):
        bot = await self.connect()
        self.ordinary_pose()
        b = self.binding
        unbreaking = b.Enchant.Type.UNBREAKING
        oak_log = 825916963  # Verified vertical oak log.
        for haste, cases in ((False, ((STONE, 1205, 4), (oak_log, 1204, 6))),
                             (True, ((STONE, 1205, 3), (oak_log, 1204, 4)))):
            if haste:
                self.effect()
            for block, tool, ticks in cases:
                self.block(block)
                for additional, expected in (
                    ((), ticks),
                    (((unbreaking, 1),), ticks),
                    (((unbreaking, 3),), ticks),
                    (((unbreaking, 0),), None),
                    (((unbreaking, 4),), None),
                    (((unbreaking, 1), (unbreaking, 3)), None),
                ):
                    with self.subTest(haste=haste, block=block, tool=tool, additional=additional):
                        self.inventory_slot(0, tool, user_data=enchantment_data(b, 2, additional=additional))
                        self.equipment(0, bot.inventory_slots[0])
                        self.assertEqual(bot.estimate_mining_ticks(POSITION), expected)
        self.assertEqual(self.stream.sent, [])

    async def test_nominal_mining_ticks_tracks_own_haste_and_the_current_hand(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(825916963)  # Verified vertical oak log.
        self.inventory_slot(0, 1204, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        estimate = bot.estimate_mining_ticks
        self.effect(runtime_id=2)
        self.assertEqual(estimate(POSITION), 10)
        self.effect()
        self.assertEqual(estimate(POSITION), 7)

        b = self.binding
        for amplifier, duration, expected in ((0, 600, 7), (1, 600, 5), (0, 0, None), (0, 60, 7)):
            self.emit(b.MobEffectPacket(runtime_id=1, effect_id=3, effect_amplifier=amplifier,
                                        effect_duration_ticks=duration, event_id=b.MobEffectPacket.Event.UPDATE))
            self.assertEqual(estimate(POSITION), expected)
        self.effect(effect_id=4)
        self.assertEqual(estimate(POSITION), 34)
        self.effect(effect_id=4, remove=True)
        self.assertEqual(estimate(POSITION), 7)

        unenchanted = bot.inventory_slots[0]
        self.inventory_slot(0, 1204, user_data=enchantment_data(b, 1), net_id=105)
        self.equipment(0, unenchanted)
        self.equipment(0, bot.inventory_slots[0], player=2)
        self.assertIsNone(estimate(POSITION))
        self.equipment(0, bot.inventory_slots[0])
        self.assertEqual(estimate(POSITION), 6)
        self.effect(remove=True)
        self.assertEqual(estimate(POSITION), 8)
        self.assertEqual(self.stream.sent, [])

    async def test_dry_mining_estimate_requires_fresh_local_effect_reports(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(STONE)
        self.inventory_slot(0, 1205, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        estimate = bot.estimate_mining_ticks
        b = self.binding

        with patch("endpilot.harvest.monotonic", return_value=50) as now:
            self.effect(2, runtime_id=2)
            self.assertEqual(estimate(POSITION), 6)
            self.effect(1, effect_id=4, duration=40)
            self.assertEqual(estimate(POSITION), 128)
            self.effect(duration=20)
            self.assertEqual(estimate(POSITION), 89)
            now.return_value = 51
            self.effect(runtime_id=2)
            self.assertIsNone(estimate(POSITION))
            self.assertEqual([(effect.id, effect.amplifier) for effect in bot.status_effects], [(3, 0), (4, 1)])

            self.emit(b.MobEffectPacket(runtime_id=1, effect_id=3, effect_amplifier=0,
                                        effect_duration_ticks=40, event_id=b.MobEffectPacket.Event.UPDATE))
            self.assertEqual(estimate(POSITION), 89)
            now.return_value = 52
            self.assertIsNone(estimate(POSITION))
            self.effect(effect_id=4, runtime_id=2, remove=True)
            self.assertIsNone(estimate(POSITION))
            self.effect(effect_id=4, remove=True)
            self.assertEqual(estimate(POSITION), 4)
            self.effect(2, duration=0)
            self.assertIsNone(estimate(POSITION))
            self.effect(remove=True)
            self.assertEqual(estimate(POSITION), 6)
        self.assertEqual(self.stream.sent, [])

    async def test_dry_mining_estimate_requires_new_receipts_after_rejoining(self):
        bot = await self.connect()
        b = self.binding
        raw = bot.protocol.encode(b.MobEffectPacket(runtime_id=1, effect_id=4, effect_amplifier=2,
                                                      effect_duration_ticks=200, event_id=b.MobEffectPacket.Event.ADD))
        for rejoined in (False, True):
            if rejoined:
                await bot.close()
                self.assertIsNone(bot.estimate_mining_ticks(POSITION))
                await self.connect(bot=bot, initial_player_state_packets=(raw,))
            self.ordinary_pose()
            self.block(NETHERRACK)
            self.inventory_slot(0, 1205, user_data=EMPTY_USER_DATA)
            self.equipment(0, bot.inventory_slots[0])
            if rejoined:
                self.assertEqual([(effect.id, effect.amplifier) for effect in bot.status_effects], [(4, 2)])
                self.assertIsNone(bot.estimate_mining_ticks(POSITION))
            self.stream.emit(raw)
            self.assertEqual(bot.estimate_mining_ticks(POSITION), 162)
            self.assertEqual(self.stream.sent, [])

    async def test_nominal_mining_ticks_require_target_stack_pose_and_effect_evidence(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(DIAMOND_ORE)
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))  # No hand was described.
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))  # The inventory alone cannot confirm selection.
        self.equipment(0, bot.inventory_slots[0])
        self.assertEqual(bot.estimate_mining_ticks(POSITION), 15)
        self.inventory_slot(0, 1201, user_data=enchantment_data(self.binding, 2), net_id=105)
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        self.equipment(0, bot.inventory_slots[0])
        self.assertEqual(bot.estimate_mining_ticks(POSITION), 9)
        self.assertIsNone(bot.estimate_mining_ticks((4, 99, -8)))
        for state in (HASHED_AIR_RUNTIME_ID, WATER, 4121722107, HASHED_UNKNOWN_RUNTIME_ID, OAK_LOG, 2389724268):
            with self.subTest(state=state):
                self.block(state)
                self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        self.block(DIAMOND_ORE)
        for item, data in ((1201, b""), (1201, b"\xff" * 10),
                           (1201, enchantment_data(self.binding, 6)), (299, EMPTY_USER_DATA),
                           (COBBLESTONE_ITEM, EMPTY_USER_DATA), (655, EMPTY_USER_DATA)):
            with self.subTest(item=item, data=data):
                self.inventory_slot(0, item, user_data=data)
                self.equipment(0, bot.inventory_slots[0])
                self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        for effect, amplifier in ((3, -1), (3, 3), (4, -1), (4, 3), (5, 0)):
            self.effect(amplifier, effect_id=effect)
            self.assertIsNone(bot.estimate_mining_ticks(POSITION))
            self.effect(effect_id=effect, remove=True)
        self.ordinary_pose(on_ground=False)
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        self.ordinary_pose()
        for wet_cell in ((0, 99, 0), (0, 100, 0), (0, 101, 0)):
            self.world_block(wet_cell, WATER, layer=1)
            self.assertIsNone(bot.estimate_mining_ticks(POSITION))
            self.world_block(wet_cell, HASHED_AIR_RUNTIME_ID, layer=1)
        self.assertEqual(bot.estimate_mining_ticks(POSITION), 15)
        self.emit(self.binding.SetPlayerGameTypePacket(player_game_type=self.binding.GameType.CREATIVE))
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        self.assertEqual(self.stream.sent, [])
        await bot.close()
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))

    async def test_dry_mining_effects_require_current_harvesting_stack_and_survival_pose(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        estimate = bot.estimate_mining_ticks
        b = self.binding

        self.effect(1)
        self.assertEqual(estimate(POSITION), 8)
        self.effect(effect_id=5)
        self.assertIsNone(estimate(POSITION))
        self.effect(effect_id=5, remove=True)
        for tool, data in ((0, b""), (1200, EMPTY_USER_DATA), (1201, enchantment_data(b, 1))):
            with self.subTest(tool=tool, data=data):
                self.inventory_slot(0, tool, user_data=data)
                self.equipment(0, bot.inventory_slots[0])
                self.assertIsNone(estimate(POSITION))

        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        self.assertIsNone(estimate(POSITION))
        self.equipment(0, bot.inventory_slots[0])
        self.assertEqual(estimate(POSITION), 8)
        self.ordinary_pose(on_ground=False)
        self.assertIsNone(estimate(POSITION))
        self.ordinary_pose()
        self.emit(b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE))
        self.assertIsNone(estimate(POSITION))
        self.emit(b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL))
        self.assertEqual(estimate(POSITION), 8)
        self.assertEqual(self.stream.sent, [])

    async def test_nominal_mining_ticks_respect_the_palette_and_coordinate_contract(self):
        self.assertIsNone(Bot("Unjoined").estimate_mining_ticks(POSITION))
        bot = await self.connect(custom=True)
        self.ordinary_pose()
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 0)
        self.equipment(0, bot.inventory_slots[0])
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        for position in ((0, 1), (0, False, 0), (0., 1, 0)):
            with self.assertRaisesRegex(ValueError, "three integer coordinates"):
                bot.estimate_mining_ticks(position)
        sequential = await self.connect(hashed=False)
        self.ordinary_pose()
        self.world_block((0, 99, 0), 3317)  # Stone.
        self.block(10489)  # Diamond ore.
        self.inventory_slot(0, 0)
        self.equipment(0, sequential.inventory_slots[0])
        self.assertEqual(sequential.estimate_mining_ticks(POSITION), 300)
        self.assertEqual(self.stream.sent, [])
        old = await self.connect(protocol=2193)
        self.effect(2)
        self.effect(2, effect_id=4)
        self.assertIsNone(old.estimate_mining_ticks(POSITION))
        self.assertEqual(self.stream.sent, [])

    async def test_submerged_mining_estimate_scales_speed_before_rounding(self):
        for block, tool, dry_ticks, wet_ticks in ((IRON_ORE, 1201, 15, 75), (DIRT, 1206, 3, 13)):
            with self.subTest(block=block, tool=tool):
                bot = await self.connect()
                self.ordinary_pose()
                self.block(block)
                self.inventory_slot(0, tool, user_data=EMPTY_USER_DATA)
                self.equipment(0, bot.inventory_slots[0])
                self.assertEqual(bot.estimate_mining_ticks(POSITION), dry_ticks)
                self.source_pool()
                self.assertIsNone(bot.estimate_mining_ticks(POSITION))
                armor = self.binding.ContainerID.ARMOR
                self.inventory_slot(0, IRON_HELMET, user_data=EMPTY_USER_DATA, container_id=armor)
                self.assertEqual(bot.estimate_mining_ticks(POSITION), wet_ticks)
                self.inventory_slot(0, IRON_HELMET, user_data=AQUA_HELMET_DATA, container_id=armor)
                self.assertEqual(bot.estimate_mining_ticks(POSITION), dry_ticks)
                self.assertEqual(self.stream.sent, [])

    async def test_submerged_mining_estimate_requires_current_pool_head_and_hand_observations(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(IRON_ORE)
        self.source_pool()
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        b = self.binding
        armor = b.ContainerID.ARMOR
        estimate = bot.estimate_mining_ticks

        self.assertIsNone(estimate(POSITION))
        self.inventory_slot(0, IRON_HELMET, user_data=AQUA_HELMET_DATA, container_id=armor)
        self.assertEqual(estimate(POSITION), 15)
        self.effect(1)
        self.assertEqual(estimate(POSITION), 8)
        changed = b.SerializedNetworkItemStackDescriptor(id=IRON_HELMET, stack_size=1, net_id_variant=200,
                                                         user_data_buffer=EMPTY_USER_DATA)
        bot._inventory._set_armor_slot(0, changed)  # A reconstructed verdict supplies no fresh NBT observation.
        self.assertIsNone(estimate(POSITION))
        bot._inventory._set_armor_slot(0, b.SerializedNetworkItemStackDescriptor(id=0, stack_size=0))
        self.assertIsNone(estimate(POSITION))
        self.inventory_slot(0, 0, container_id=armor)
        self.assertEqual(estimate(POSITION), 38)
        self.emit(b.InventoryContentPacket(inventory_id=armor, slots=[]))
        self.assertIsNone(estimate(POSITION))
        for item, data in ((299, EMPTY_USER_DATA), (IRON_HELMET, b""),
                           (IRON_HELMET, enchantment_data(b, 2, enchantment=b.Enchant.Type.AQUA_AFFINITY)),
                           (IRON_HELMET, enchantment_data(b, 1, enchantment=b.Enchant.Type.RESPIRATION))):
            with self.subTest(item=item, data=data):
                self.inventory_slot(0, item, user_data=data, container_id=armor)
                self.assertIsNone(estimate(POSITION))
        self.inventory_slot(0, IRON_HELMET, user_data=EMPTY_USER_DATA, container_id=armor)
        self.assertEqual(estimate(POSITION), 38)

        for cell, layer, runtime_id, restored in (
            ((0, 101, 0), 0, HASHED_AIR_RUNTIME_ID, WATER),
            ((1, 101, 0), 0, 1150386979, WATER),  # Observed non-source water.
            ((0, 102, 0), 1, HASHED_UNKNOWN_RUNTIME_ID, HASHED_AIR_RUNTIME_ID),
            ((0, 99, 0), 1, WATER, HASHED_AIR_RUNTIME_ID),
        ):
            with self.subTest(cell=cell, layer=layer):
                self.world_block(cell, runtime_id, layer=layer)
                self.assertIsNone(estimate(POSITION))
                self.world_block(cell, restored, layer=layer)
        self.effect(remove=True)

        for effect, amplifier, expected in ((3, 0, 53), (3, 1, 38), (4, 0, 358),
                                            (3, 3, None), (4, 3, None), (5, 0, None)):
            self.effect(amplifier, effect_id=effect)
            self.assertEqual(estimate(POSITION), expected)
            self.effect(effect_id=effect, remove=True)
        self.effect(2)
        self.effect(2, effect_id=4)
        self.assertEqual(estimate(POSITION), 2930)
        self.effect(remove=True)
        self.effect(effect_id=4, remove=True)
        with patch("endpilot.harvest.monotonic", return_value=50) as now:
            self.effect(duration=20)
            self.assertEqual(estimate(POSITION), 53)
            now.return_value = 51
            self.assertIsNone(estimate(POSITION))
            self.assertEqual(bot.status_effects[0].id, 3)
            self.effect(remove=True)
            self.assertEqual(estimate(POSITION), 75)
        self.emit(b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=.5, y=101.62, z=.5), on_ground=False))
        self.assertIsNone(estimate(POSITION))
        self.emit(b.MovePlayerPacket(player_id=1, pos=b.Vec3(x=.5, y=101.62, z=.5), on_ground=True))
        self.assertEqual(estimate(POSITION), 75)

        damage = bytes.fromhex("ffff010a000003060044616d61676501000000000000000000000000")
        self.inventory_slot(0, 1201, user_data=damage)
        self.assertIsNone(estimate(POSITION))  # Same network stack ID, newer durability.
        self.equipment(0, bot.inventory_slots[0])
        self.assertEqual(estimate(POSITION), 75)
        self.effect()
        for tool, data in ((0, b""), (1200, EMPTY_USER_DATA), (1201, enchantment_data(b, 1))):
            with self.subTest(tool=tool, data=data):
                self.inventory_slot(0, tool, user_data=data)
                self.equipment(0, bot.inventory_slots[0])
                self.assertIsNone(estimate(POSITION))
        self.assertEqual(self.stream.sent, [])

    async def test_submerged_mining_estimate_waits_for_head_swap(self):
        bot = await self.connect()
        ticker = bot._movement._ticker
        ticker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await ticker
        self.ordinary_pose()
        self.block(DIRT)
        self.source_pool()
        self.inventory_slot(0, 1206, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        self.inventory_slot(2, IRON_HELMET, user_data=EMPTY_USER_DATA)
        b = self.binding
        armor = b.ContainerID.ARMOR
        self.inventory_slot(0, IRON_HELMET, user_data=AQUA_HELMET_DATA, net_id=200, container_id=armor)
        self.assertEqual(bot.estimate_mining_ticks(POSITION), 3)
        self.effect(1)
        self.assertEqual(bot.estimate_mining_ticks(POSITION), 2)
        self.assertEqual(self.stream.sent, [])

        self.open_window(b.ContainerType.INVENTORY, 2)
        swap = asyncio.create_task(bot.equip_armor(2, 0))
        try:
            async with asyncio.timeout(2):
                while not self.stream.sent:
                    await asyncio.sleep(0)
            request, = self.stream.sent
            self.assertIsInstance(request, b.ItemStackRequestPacket)
            self.assertIsNone(bot.estimate_mining_ticks(POSITION))
            self.inventory_slot(0, 0, container_id=armor)
            self.assertIsNone(bot.estimate_mining_ticks(POSITION))
            self.assertEqual(self.stream.sent, [request])
            self.emit(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                client_request_id=request.requests[0].client_request_id, result=b.ItemStackNetResult.ERROR,
            )]))
            self.assertEqual((await swap).result, b.ItemStackNetResult.ERROR)
            self.inventory_slot(0, IRON_HELMET, user_data=AQUA_HELMET_DATA, net_id=200, container_id=armor)
            self.assertEqual(bot.estimate_mining_ticks(POSITION), 2)
            self.assertEqual(self.stream.sent, [request])
        finally:
            if not swap.done():
                swap.cancel()
                await asyncio.gather(swap, return_exceptions=True)

    async def test_submerged_mining_effect_estimate_requires_nonzero_encoded_progress(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.source_pool()
        self.block(0xAD9AF48C)  # Verified vanilla netherite block.
        self.inventory_slot(0, 1205, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        armor = self.binding.ContainerID.ARMOR
        self.inventory_slot(0, IRON_HELMET, user_data=EMPTY_USER_DATA, container_id=armor)
        estimate = bot.estimate_mining_ticks
        self.assertEqual(estimate(POSITION), 938)

        self.effect(1, effect_id=4)
        self.assertEqual(estimate(POSITION), 21259)
        self.effect(2, effect_id=4)
        self.assertIsNone(estimate(POSITION))
        self.inventory_slot(0, IRON_HELMET, user_data=AQUA_HELMET_DATA, container_id=armor)
        self.assertEqual(estimate(POSITION), 20247)
        self.assertEqual(self.stream.sent, [])

    async def test_submerged_estimate_uses_current_head_observation_after_equip_verdict(self):
        for window in (None, "INVENTORY", "WORKBENCH", "CONTAINER"):
            for order in ("head_after_reply", "head_before_reply", "head_before_late_reply", "window_changed",
                          "window_changed_with_old_head"):
                with self.subTest(window=window, order=order):
                    bot = await self.connect()
                    ticker = bot._movement._ticker
                    ticker.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await ticker
                    self.ordinary_pose()
                    self.source_pool()
                    self.block(DIRT)
                    self.inventory_slot(0, 1206, user_data=EMPTY_USER_DATA)
                    self.equipment(0, bot.inventory_slots[0])
                    b = self.binding
                    armor = b.ContainerID.ARMOR
                    if window is not None:
                        if window == "CONTAINER":
                            self.world_block((0, 0, 0), 3162850062)  # North-facing vanilla chest.
                        self.open_window(b.ContainerType[window], 2)
                        self.assertEqual(bot.open_window.container_type, window)
                        self.assertIs(bot._inventory._cursor_window, bot.open_window)
                    else:
                        # Armor changes require an open personal inventory window.
                        self.open_window(b.ContainerType.INVENTORY, 2)
                        self.assertEqual(bot.open_window.container_type, "INVENTORY")
                        self.assertIs(bot._inventory._cursor_window, bot.open_window)
                    self.inventory_slot(0, 0, container_id=armor)
                    self.inventory_slot(2, IRON_HELMET, user_data=AQUA_HELMET_DATA)
                    estimate = bot.estimate_mining_ticks
                    self.assertEqual(estimate(POSITION), 13)
                    self.assertEqual(self.stream.sent, [])

                    equip = asyncio.create_task(bot.equip_armor(2, 0))
                    try:
                        async with asyncio.timeout(2):
                            while not self.stream.sent:
                                await asyncio.sleep(0)
                        request, = self.stream.sent
                        self.assertIsInstance(request, b.ItemStackRequestPacket)
                        action, = request.requests[0].actions
                        self.assertIsInstance(action, b.ItemStackRequestCereal.PlaceActionData)
                        self.inventory_slot(0, 0, container_id=armor)
                        self.assertIsNone(estimate(POSITION))

                        def receipt(container, slot):
                            return b.ItemStackResponseContainerInfo(full_container_name=container, slots=[
                                b.ItemStackResponseSlotInfo(slot=slot, requested_slot=slot, amount=0,
                                                            item_stack_net_id=None),
                            ])

                        containers = [receipt(action.source.full_container_name, 2)]
                        head_after_reply = order in ("head_after_reply", "window_changed_with_old_head")
                        if not head_after_reply:
                            self.inventory_slot(0, IRON_HELMET, user_data=AQUA_HELMET_DATA,
                                                net_id=102, container_id=armor)
                            self.assertIsNone(estimate(POSITION))
                        if order in ("head_before_late_reply", "window_changed"):
                            equip.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await equip
                            containers.append(receipt(action.destination.full_container_name, 0))
                        if order in ("window_changed", "window_changed_with_old_head"):
                            self.open_window(b.ContainerType.INVENTORY, 3)
                            self.assertEqual(bot.open_window.container_id, 3)
                        if order == "window_changed_with_old_head":
                            self.inventory_slot(0, 0, container_id=armor)
                        self.emit(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                            client_request_id=request.requests[0].client_request_id, result=b.ItemStackNetResult.SUCCESS,
                            containers=containers,
                        )]))
                        if head_after_reply or order == "head_before_reply":
                            self.assertEqual((await equip).result.name, "SUCCESS")
                        if head_after_reply:
                            self.assertIsNone(estimate(POSITION))
                            self.inventory_slot(0, IRON_HELMET, user_data=AQUA_HELMET_DATA,
                                                net_id=102, container_id=armor)
                        self.assertEqual(estimate(POSITION), 3)
                        self.assertEqual(bot.inventory_slots[2].id, 0)
                        self.assertEqual(self.stream.sent, [request])
                    finally:
                        if not equip.done():
                            equip.cancel()
                            await asyncio.gather(equip, return_exceptions=True)
                        await bot.close()

    async def test_nominal_mining_ticks_wait_for_fresh_stationary_correction_after_own_motion(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        b, movement = self.binding, bot._movement
        eye = b.Vec3(x=.5, y=101.62, z=.5)
        estimate = bot.estimate_mining_ticks

        def impulse(*, runtime_id=1, motion=b.Vec3(y=.4, z=-.4)):
            # Server actor-motion ticks are independent of the client input numbers below.
            self.emit(b.SetActorMotionPacket(runtime_id=runtime_id, motion=motion, tick=5000))

        def correct(tick, *, grounded=True, velocity=b.Vec3()):
            self.emit(b.CorrectPlayerMovePredictionPacket(tick=tick, pos=eye, pos_delta=velocity, on_ground=grounded))

        movement._tick = 10
        impulse(runtime_id=2)
        self.assertEqual(estimate(POSITION), 15)
        impulse()
        self.assertIsNone(estimate(POSITION))
        movement._tick = 100
        self.emit(b.MovePlayerPacket(player_id=1, pos=eye, on_ground=True))
        impulse(motion=b.Vec3())
        self.assertIsNone(estimate(POSITION))
        correct(9)
        self.assertEqual(movement._server_grounding[0], 9)
        self.assertIsNone(estimate(POSITION))
        correct(10, grounded=False)
        self.assertIsNone(estimate(POSITION))
        correct(11, velocity=b.Vec3(z=-.0136))
        self.assertIsNone(estimate(POSITION))
        correct(100)
        self.assertIsNone(estimate(POSITION))  # Movement rejected the future input number.
        impulse(runtime_id=2)
        correct(12)
        self.assertEqual(estimate(POSITION), 15)  # The remote impulse did not refresh our lower bound.

        movement._tick = 101
        impulse()
        movement._tick = 102
        impulse()
        movement._tick = 103
        correct(101)
        self.assertIsNone(estimate(POSITION))
        correct(102)
        self.assertEqual(estimate(POSITION), 15)
        self.emit(b.MovePlayerPacket(player_id=1, pos=eye, on_ground=True))
        self.assertEqual(estimate(POSITION), 15)
        self.effect()
        self.assertEqual(estimate(POSITION), 11)
        movement._tick = 104
        impulse()
        self.assertIsNone(estimate(POSITION))
        movement._tick = 105
        correct(104)
        self.assertEqual(estimate(POSITION), 11)
        self.assertEqual(self.stream.sent, [])

    async def test_nominal_mining_ticks_tracks_motion_replayed_before_spawn(self):
        protocol = Bot("StartupMotion", protocol=2225).protocol
        b = protocol.binding
        impulse = protocol.encode(b.SetActorMotionPacket(runtime_id=1, motion=b.Vec3(y=.4)))
        bot = await self.connect(initial_entity_packets=(impulse,))
        self.ordinary_pose()
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        self.equipment(0, bot.inventory_slots[0])
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        tick = bot._movement._tick
        bot._movement._tick += 1
        self.emit(b.CorrectPlayerMovePredictionPacket(tick=tick, pos=b.Vec3(x=.5, y=101.62, z=.5), on_ground=True))
        self.assertEqual(bot.estimate_mining_ticks(POSITION), 15)
        tools = bot._harvest_tools
        await bot.close()
        self.assertNotIn(tools._observe_mining_packet, self.stream.observers)
        self.assertEqual(self.stream.sent, [])

    async def test_no_effect_netherrack_retains_a_first_tick_pickaxe_and_replaces_a_slower_one(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(NETHERRACK)
        efficient = enchantment_data(self.binding, 2)
        self.inventory_slot(3, 1205, user_data=efficient)
        self.inventory_slot(7, 1200, user_data=enchantment_data(self.binding, 1))
        self.inventory_slot(8, 1201, user_data=efficient)
        await bot.select_hotbar(3)
        self.stream.sent.clear()
        diamond = HarvestTool(3, "minecraft:diamond_pickaxe", 8)
        gold = HarvestTool(7, "minecraft:golden_pickaxe", 12)

        self.assertEqual(bot.best_harvest_tool(POSITION), diamond)
        self.assertEqual(self.stream.sent, [])
        self.assertEqual(await bot.equip_harvest_tool(POSITION), diamond)
        self.assertEqual(self.stream.sent, [])

        self.emit(self.binding.SetActorMotionPacket(runtime_id=1, motion=self.binding.Vec3(z=-.4)))
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        self.assertEqual(bot.best_harvest_tool(POSITION), diamond)

        await bot.select_hotbar(8)
        self.stream.sent.clear()
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.assertEqual(self.stream.sent, [])
        self.assertEqual(await bot.equip_harvest_tool(POSITION), gold)
        packet, = self.stream.sent
        self.assertIsInstance(packet, self.binding.MobEquipmentPacket)
        self.assertEqual((packet.selected_slot, packet.item.id), (7, 1200))

    async def test_no_effect_netherrack_tie_requires_the_observed_block_and_ordinary_stance(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(NETHERRACK)
        self.inventory_slot(0, 1205, user_data=enchantment_data(self.binding, 2))
        self.inventory_slot(1, 1200, user_data=enchantment_data(self.binding, 1))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        diamond = HarvestTool(0, "minecraft:diamond_pickaxe", 8)
        gold = HarvestTool(1, "minecraft:golden_pickaxe", 12)
        self.assertEqual(bot.best_harvest_tool(POSITION), diamond)

        self.block(CRIMSON_NYLIUM)  # Same hardness as netherrack.
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.block(NETHERRACK)
        self.effect(effect_id=4)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.effect(effect_id=4, remove=True)
        self.ordinary_pose(on_ground=False)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.ordinary_pose()
        self.world_block((0, 101, 0), WATER, layer=1)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.world_block((0, 101, 0), HASHED_AIR_RUNTIME_ID, layer=1)
        self.assertEqual(bot.best_harvest_tool(POSITION), diamond)
        self.assertEqual(self.stream.sent, [])

    async def test_prefer_held_on_tie_keeps_an_ordinary_first_tick_dirt_shovel(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(DIRT)
        held, faster = HarvestTool(0, "minecraft:iron_shovel", 6), HarvestTool(1, "minecraft:iron_shovel", 6)
        best, equip = bot.best_harvest_tool, bot.equip_harvest_tool
        self.inventory_slot(0, 1206, user_data=enchantment_data(self.binding, 3))
        self.inventory_slot(1, 1206, user_data=enchantment_data(self.binding, 4))
        await bot.select_hotbar(0)
        self.stream.sent.clear()

        self.assertEqual(bot.estimate_mining_ticks(POSITION), 1)
        self.assertEqual(best(POSITION, prefer_held_on_tie=True), held)
        self.assertEqual(await equip(POSITION, prefer_held_on_tie=True), held)
        self.assertEqual(self.stream.sent, [])
        self.assertEqual(best(POSITION, prefer_held_on_tie=False), faster)
        self.assertEqual(await equip(POSITION, prefer_held_on_tie=False), faster)
        self.assertEqual([packet.selected_slot for packet in self.stream.sent], [1])

        self.inventory_slot(0, 1206, user_data=enchantment_data(self.binding, 2))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        self.assertEqual(bot.estimate_mining_ticks(POSITION), 2)
        self.assertEqual(best(POSITION, prefer_held_on_tie=True), faster)
        self.assertEqual(await equip(POSITION, prefer_held_on_tie=True), faster)
        packet, = self.stream.sent
        self.assertIsInstance(packet, self.binding.MobEquipmentPacket)
        self.assertEqual((packet.selected_slot, packet.item.net_id_variant), (1, 101))

    async def test_dirt_shovel_first_tick_tie_requires_known_ordinary_inputs(self):
        bot = await self.connect()
        self.block(DIRT)
        self.inventory_slot(0, 1206, user_data=enchantment_data(self.binding, 3))
        self.inventory_slot(1, 1206, user_data=enchantment_data(self.binding, 4))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        held, faster = HarvestTool(0, "minecraft:iron_shovel", 6), HarvestTool(1, "minecraft:iron_shovel", 6)

        def choice():
            return bot.best_harvest_tool(POSITION, prefer_held_on_tie=True)

        self.ordinary_pose(size=False)
        self.assertEqual(choice(), faster)
        self.ordinary_pose()
        self.assertEqual(choice(), held)
        self.effect(effect_id=4)
        self.assertEqual(choice(), faster)
        self.effect(effect_id=4, remove=True)
        self.world_block((0, 99, 0), WATER, layer=1)
        self.assertEqual(choice(), faster)
        self.world_block((0, 99, 0), HASHED_AIR_RUNTIME_ID, layer=1)
        self.assertEqual(choice(), held)
        self.inventory_slot(1, 1208, user_data=enchantment_data(self.binding, 4))
        self.assertEqual(choice(), HarvestTool(1, "minecraft:diamond_shovel", 8))
        self.inventory_slot(1, 1206, user_data=enchantment_data(self.binding, 4))
        self.emit(self.binding.SetActorMotionPacket(runtime_id=1, motion=self.binding.Vec3(y=.4)))
        self.assertEqual(choice(), faster)
        self.assertEqual(self.stream.sent, [])

    async def test_haste_retains_the_confirmed_eligible_current_first_tick_tool(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(NETHERRACK)
        self.inventory_slot(0, 1201, user_data=enchantment_data(self.binding, 2))
        self.inventory_slot(1, 1200, user_data=enchantment_data(self.binding, 1))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        iron = HarvestTool(0, "minecraft:iron_pickaxe", 6)
        gold = HarvestTool(1, "minecraft:golden_pickaxe", 12)

        self.effect(runtime_id=2)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), gold)
        self.assertEqual([packet.selected_slot for packet in self.stream.sent], [1])
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        self.effect()
        self.assertEqual(bot.best_harvest_tool(POSITION), iron)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), iron)
        self.assertEqual(self.stream.sent, [])
        self.effect(remove=True)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)

    async def test_haste_keeps_legacy_ranking_across_the_first_tick_threshold(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(DIRT)
        self.inventory_slot(0, 1208, user_data=EMPTY_USER_DATA)
        self.inventory_slot(1, 1206, user_data=enchantment_data(self.binding, 2))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        self.effect()
        iron = HarvestTool(1, "minecraft:iron_shovel", 6)
        self.assertEqual(bot.best_harvest_tool(POSITION), iron)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), iron)
        packet, = self.stream.sent
        self.assertEqual((packet.selected_slot, packet.item.id), (1, 1206))

    async def test_haste_retains_efficiency_and_unbreaking_pickaxe_on_netherrack(self):
        bot = await self.connect(native_writes=True)
        self.ordinary_pose()
        self.block(NETHERRACK)
        # Stock 1.26.66.1 item user data including Damage and the restriction lists.
        iron_data = bytes.fromhex(
            "ffff010a000003060044616d61676500000000090400656e63680a02000000020200696411000203006c766c030000"
            "02020069640f000203006c766c020000000000000000000000"
        )
        gold_data = bytes.fromhex(
            "ffff010a000003060044616d61676502000000090400656e63680a0100000002020069640f000203006c766c010000"
            "0000000000000000"
        )
        self.inventory_slot(0, 1201, user_data=iron_data)
        self.inventory_slot(1, 1200, user_data=gold_data)
        iron = HarvestTool(0, "minecraft:iron_pickaxe", 6)
        gold = HarvestTool(1, "minecraft:golden_pickaxe", 12)

        for effect, expected, ticks in (("absent", gold, 2), ("haste_ii", gold, None),
                                        ("haste", iron, 1), ("removed", gold, 2)):
            with self.subTest(effect=effect):
                if effect == "haste":
                    self.effect()
                elif effect == "haste_ii":
                    self.effect(amplifier=1)
                elif effect == "removed":
                    self.effect(remove=True)
                self.equipment(0, bot.inventory_slots[0])
                self.stream.sent.clear()
                self.assertEqual(bot.estimate_mining_ticks(POSITION), ticks)
                self.assertEqual(bot.best_harvest_tool(POSITION), expected)
                self.assertEqual(self.stream.sent, [])
                self.assertEqual(await bot.equip_harvest_tool(POSITION), expected)
                if expected == iron:
                    self.assertEqual(self.stream.sent, [])
                else:
                    packet, = self.stream.sent
                    self.assertIsInstance(packet, self.binding.MobEquipmentPacket)
                    self.assertEqual((packet.selected_slot, packet.item.id, packet.item.net_id_variant,
                                      packet.item.user_data_buffer), (1, 1200, 101, gold_data))

    async def test_haste_unbreaking_tie_requires_known_enchantments_and_first_tick_speed(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(NETHERRACK)
        self.effect()
        b = self.binding
        enchant = b.Enchant.Type
        self.inventory_slot(1, 1200, user_data=enchantment_data(b, 1))
        iron = HarvestTool(0, "minecraft:iron_pickaxe", 6)
        gold = HarvestTool(1, "minecraft:golden_pickaxe", 12)
        for level, additional, expected, ticks in (
            (2, ((enchant.UNBREAKING, 3),), iron, 1),
            (1, ((enchant.UNBREAKING, 3),), gold, 2),
            (2, ((enchant.UNBREAKING, 4),), gold, None),
            (2, ((enchant.UNBREAKING, 3), (enchant.UNBREAKING, 1)), gold, None),
            (2, ((enchant.EFFICIENCY, 2),), gold, None),
            (2, ((enchant.MENDING, 1),), gold, None),
            (2, ((enchant.UNBREAKING, 3), (enchant.MENDING, 1)), gold, None),
        ):
            with self.subTest(level=level, additional=additional):
                self.inventory_slot(0, 1201, user_data=enchantment_data(b, level, additional=additional))
                self.equipment(0, bot.inventory_slots[0])
                self.assertEqual(bot.estimate_mining_ticks(POSITION), ticks)
                self.assertEqual(bot.best_harvest_tool(POSITION), expected)

        self.inventory_slot(0, 1201, user_data=enchantment_data(b, 2, additional=((enchant.UNBREAKING, 3),)))
        self.equipment(0, bot.inventory_slots[0])
        self.block(CRIMSON_NYLIUM)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.block(NETHERRACK)
        self.inventory_slot(1, 1200, user_data=enchantment_data(b, 1, additional=((enchant.FORTUNE, 1),)))
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.source_pool()
        self.inventory_slot(0, 0, container_id=b.ContainerID.ARMOR)
        self.assertIsNone(bot.estimate_mining_ticks(POSITION))
        self.assertEqual(self.stream.sent, [])

    async def test_haste_uses_legacy_ranking_when_context_or_stack_is_uncertain(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(NETHERRACK)
        self.inventory_slot(0, 1201, user_data=enchantment_data(self.binding, 2))
        self.inventory_slot(1, 1200, user_data=enchantment_data(self.binding, 1))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        self.effect()
        gold = HarvestTool(1, "minecraft:golden_pickaxe", 12)
        self.assertEqual(bot.best_harvest_tool(POSITION).slot, 0)

        for layer, state in ((0, WATER), (1, HASHED_UNKNOWN_RUNTIME_ID)):
            with self.subTest(layer=layer, state=state):
                self.world_block((0, 101, 0), state, layer=layer)
                self.assertEqual(bot.best_harvest_tool(POSITION), gold)
                self.world_block((0, 101, 0), HASHED_AIR_RUNTIME_ID, layer=layer)
        self.effect(effect_id=4)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.effect(effect_id=4, remove=True)
        self.effect(amplifier=1)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.effect()
        self.ordinary_pose(on_ground=False)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.ordinary_pose()
        self.assertEqual(bot.best_harvest_tool(POSITION).slot, 0)
        self.inventory_slot(0, 1201, user_data=enchantment_data(self.binding, 2), net_id=200)
        self.assertEqual(bot.best_harvest_tool(POSITION), gold)
        self.assertEqual(self.stream.sent, [])

    async def test_haste_uses_legacy_ranking_on_an_unverified_hashed_registry(self):
        bot = await self.connect(custom=True)
        self.ordinary_pose()
        self.block(NETHERRACK)
        self.inventory_slot(0, 1201, user_data=enchantment_data(self.binding, 2))
        self.inventory_slot(1, 1200, user_data=enchantment_data(self.binding, 1))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        self.effect()
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(1, "minecraft:golden_pickaxe", 12))
        self.assertEqual(self.stream.sent, [])

    async def test_plain_shears_stay_held_for_oak_leaves_and_change_for_wool(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.inventory_slot(0, 1203, user_data=EMPTY_USER_DATA)
        efficient = enchantment_data(self.binding, 2)
        self.inventory_slot(1, 1203, user_data=efficient)
        await bot.select_hotbar(0)
        self.stream.sent.clear()

        self.block(OAK_LEAVES)
        current = HarvestTool(0, "minecraft:shears", 15)
        self.assertEqual(bot.best_harvest_tool(POSITION), current)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), current)
        self.assertEqual(self.stream.sent, [])

        self.block(WHITE_WOOL)
        faster = HarvestTool(1, "minecraft:shears", 5)
        self.assertEqual(bot.best_harvest_tool(POSITION), faster)
        self.assertEqual(self.stream.sent, [])
        self.assertEqual(await bot.equip_harvest_tool(POSITION), faster)
        packet, = self.stream.sent
        self.assertEqual((packet.selected_slot, packet.item.net_id_variant, packet.item.user_data_buffer),
                         (1, 101, efficient))

    async def test_shears_use_ordinary_ranking_with_effects_or_unverified_stance_or_hand(self):
        bot = await self.connect()
        self.ordinary_pose()
        self.block(OAK_LEAVES)
        self.inventory_slot(0, 1203, user_data=EMPTY_USER_DATA)
        self.inventory_slot(1, 1203, user_data=enchantment_data(self.binding, 2))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        current = HarvestTool(0, "minecraft:shears", 15)
        faster = HarvestTool(1, "minecraft:shears", 15)
        self.assertEqual(bot.best_harvest_tool(POSITION), current)

        for effect in (3, 4):
            with self.subTest(effect=effect):
                self.effect(effect_id=effect)
                self.assertEqual(bot.best_harvest_tool(POSITION), faster)
                self.effect(effect_id=effect, remove=True)
        self.ordinary_pose(on_ground=False)
        self.assertEqual(bot.best_harvest_tool(POSITION), faster)
        self.ordinary_pose()
        self.world_block((0, 101, 0), WATER, layer=1)
        self.assertEqual(bot.best_harvest_tool(POSITION), faster)
        self.world_block((0, 101, 0), HASHED_AIR_RUNTIME_ID, layer=1)
        self.assertEqual(bot.best_harvest_tool(POSITION), current)
        self.inventory_slot(0, 1203, user_data=EMPTY_USER_DATA, net_id=200)
        self.assertEqual(bot.best_harvest_tool(POSITION), faster)
        self.assertEqual(self.stream.sent, [])

    async def test_shears_wait_for_confirmed_standing_after_crawl_requests(self):
        bot = await self.connect(native_writes=True)
        self.ordinary_pose()
        self.block(OAK_LEAVES)
        self.inventory_slot(0, 1203, user_data=EMPTY_USER_DATA)
        self.inventory_slot(1, 1203, user_data=enchantment_data(self.binding, 2))
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        current = HarvestTool(0, "minecraft:shears", 15)
        faster = HarvestTool(1, "minecraft:shears", 15)
        self.assertEqual(bot.best_harvest_tool(POSITION), current)

        b = self.binding
        flags = b.PlayerAuthInputPacket.InputData
        head = (0, 101, 0)

        def report_crawling(crawling):
            entry = b.DataItemEntry(id=92, payload=b.DataItemInt64Payload(
                value=int(crawling) << (int(b.ActorFlags.CRAWLING) % 64),
            ))
            self.emit(b.SetActorDataPacket(id=1, packed_items=b.SynchedActorData.CopyableDataList(data=[entry])))

        self.world_block(head, STONE)
        start_tick = await bot.set_crawling(True)
        self.assertEqual(self.stream.sent[-1].client_tick, start_tick)
        self.assertIn(flags.START_CRAWLING, self.stream.sent[-1].input_data)
        self.world_block(head, HASHED_AIR_RUNTIME_ID)
        report_crawling(False)
        self.assertIs(bot.movement_state.crawling, False)
        self.assertEqual(bot.best_harvest_tool(POSITION), faster)

        stop_tick = await bot.set_crawling(False)
        self.assertEqual(self.stream.sent[-1].client_tick, stop_tick)
        self.assertIn(flags.STOP_CRAWLING, self.stream.sent[-1].input_data)
        report_crawling(False)
        self.assertEqual(bot.best_harvest_tool(POSITION), faster)
        report_crawling(True)
        self.assertEqual(bot.best_harvest_tool(POSITION), faster)
        report_crawling(False)
        self.assertEqual(bot.best_harvest_tool(POSITION), current)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), current)
        self.assertEqual(len(self.stream.sent), 2)

        self.world_block(head, STONE)
        send = self.stream.send

        async def remove_roof_during_send(packet):
            self.world_block(head, HASHED_AIR_RUNTIME_ID)
            self.assertIs(bot.movement_state.crawling, False)
            self.assertEqual(bot.best_harvest_tool(POSITION), faster)
            await send(packet)

        with patch.object(self.stream, "send", remove_roof_during_send):
            self.assertIsNotNone(await bot.set_crawling(True))
        self.assertEqual(await bot.equip_harvest_tool(POSITION), faster)
        self.assertEqual(len(self.stream.sent), 4)
        packet = self.stream.sent[-1]
        self.assertIsInstance(packet, b.MobEquipmentPacket)
        self.assertEqual((packet.selected_slot, packet.item.net_id_variant), (1, 101))

    async def test_ordinary_equipping_resends_when_selected_stack_identity_changes(self):
        bot = await self.connect()
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        expected = HarvestTool(0, "minecraft:iron_pickaxe", 6)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), expected)
        self.assertEqual(self.stream.sent, [])
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA, net_id=200)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), expected)
        packet, = self.stream.sent
        self.assertEqual((packet.selected_slot, packet.item.net_id_variant), (0, 200))

    async def test_ordinary_equipping_sends_while_another_selection_is_in_flight(self):
        bot = await self.connect()
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 1201, user_data=EMPTY_USER_DATA)
        self.inventory_slot(1, 1200, user_data=EMPTY_USER_DATA)
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        send, entered, finish = self.stream.send, asyncio.Event(), asyncio.Event()

        async def pending(packet, *, _before_send=None):
            await send(packet, _before_send=_before_send)
            if packet.selected_slot == 1:
                entered.set()
                await finish.wait()

        with patch.object(self.stream, "send", pending):
            changing = asyncio.create_task(bot.select_hotbar(1))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(0, "minecraft:iron_pickaxe", 6))
                self.assertEqual([packet.selected_slot for packet in self.stream.sent], [1, 0])
            finally:
                finish.set()
                await changing
        self.assertEqual(bot.held_item.slot, 0)

    async def test_requested_ore_drop_constrains_both_tool_query_and_equip(self):
        bot = await self.connect()
        b = self.binding
        silk_data = enchantment_data(b, 1, enchantment=b.Enchant.Type.SILK_TOUCH)
        self.inventory_slot(1, 1205, user_data=EMPTY_USER_DATA)
        self.inventory_slot(2, 1205, user_data=silk_data)
        for runtime_id, ordinary_drop, ore_item in (
            (IRON_ORE, RAW_IRON_ITEM, IRON_ORE_ITEM),
            (DEEPSLATE_IRON_ORE, RAW_IRON_ITEM, DEEPSLATE_IRON_ORE_ITEM),
            (DIAMOND_ORE, DIAMOND_ITEM, DIAMOND_ORE_ITEM),
            (DEEPSLATE_DIAMOND_ORE, DIAMOND_ITEM, DEEPSLATE_DIAMOND_ORE_ITEM),
        ):
            self.block(runtime_id)
            for drop_id, slot, metadata in ((ordinary_drop, 1, EMPTY_USER_DATA), (ore_item, 2, silk_data)):
                with self.subTest(block=runtime_id, drop_id=drop_id):
                    expected = HarvestTool(slot, "minecraft:diamond_pickaxe", 8)
                    self.assertEqual(bot.best_harvest_tool(POSITION, requested_drop_id=drop_id), expected)
                    self.assertEqual(self.stream.sent, [])
                    self.assertEqual(await bot.equip_harvest_tool(POSITION, requested_drop_id=drop_id), expected)
                    packet, = self.stream.sent
                    self.assertIsInstance(packet, b.MobEquipmentPacket)
                    self.assertEqual((packet.selected_slot, packet.item.user_data_buffer), (slot, metadata))
                    self.stream.sent.clear()

    async def test_requested_web_drop_chooses_a_sword_or_shears(self):
        bot = await self.connect()
        self.block(WEB)
        self.inventory_slot(1, 1211)
        self.inventory_slot(2, 1203, user_data=enchantment_data(self.binding, 2))
        for drop_id, slot, name, item_id in (
            (STRING_ITEM, 1, "minecraft:iron_sword", 1211),
            (WEB_ITEM, 2, "minecraft:shears", 1203),
        ):
            with self.subTest(drop_id=drop_id):
                choice = bot.best_harvest_tool(POSITION, requested_drop_id=drop_id)
                self.assertEqual((choice.slot, choice.item_name), (slot, name))
                self.assertEqual(self.stream.sent, [])
                self.assertEqual(await bot.equip_harvest_tool(POSITION, requested_drop_id=drop_id), choice)
                packet, = self.stream.sent
                self.assertIsInstance(packet, self.binding.MobEquipmentPacket)
                self.assertEqual((packet.selected_slot, packet.item.id), (slot, item_id))
                self.stream.sent.clear()

    async def test_requested_drop_rejects_unknown_inputs_and_ineligible_tools_without_sending(self):
        bot = await self.connect()
        self.inventory_slot(1, 1201, user_data=EMPTY_USER_DATA)
        for runtime_id, drop_id in (
            (None, RAW_IRON_ITEM), (0xDEADBEEF, RAW_IRON_ITEM), (DIRT, RAW_IRON_ITEM),
            (IRON_ORE, 9000), (IRON_ORE, DIAMOND_ITEM), (IRON_ORE, IRON_ORE_ITEM),
        ):
            with self.subTest(block=runtime_id, drop_id=drop_id):
                if runtime_id is not None:
                    self.block(runtime_id)
                self.assertIsNone(bot.best_harvest_tool(POSITION, requested_drop_id=drop_id))
                self.assertIsNone(await bot.equip_harvest_tool(POSITION, requested_drop_id=drop_id))
                self.assertEqual(self.stream.sent, [])
        self.inventory_slot(1, 1201)
        self.assertIsNone(bot.best_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM))
        self.assertIsNone(await bot.equip_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM))
        self.assertEqual(bot.best_harvest_tool(POSITION, requested_drop_id=None),
                         HarvestTool(1, "minecraft:iron_pickaxe", 6))
        self.assertEqual(self.stream.sent, [])

    async def test_requested_drop_conflicts_with_breaking_without_a_drop(self):
        bot = await self.connect()
        with self.assertRaisesRegex(ValueError, "requires require_harvest=True"):
            bot.best_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM, require_harvest=False)
        with self.assertRaisesRegex(ValueError, "requires require_harvest=True"):
            await bot.equip_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM, require_harvest=False)
        self.assertEqual(self.stream.sent, [])

    async def test_requested_drop_rechecks_target_across_inventory_open(self):
        for before_write in (True, False):
            with self.subTest(before_open_write=before_write):
                bot = await self.connect(native_writes=True)
                b = self.binding
                self.block(IRON_ORE)
                self.inventory_slot(2, 0)
                self.inventory_slot(12, 1201, user_data=EMPTY_USER_DATA)
                original_send = self.stream.send

                async def send(packet, *, _before_send=None):
                    if before_write and isinstance(packet, b.InteractPacket):
                        self.block(DIRT)
                    await original_send(packet, _before_send=_before_send)
                    if not before_write and isinstance(packet, b.InteractPacket):
                        self.block(DIRT)

                self.stream.send = send
                self.reply_to_transfers(bot, "SUCCESS")
                self.assertIsNone(await bot.equip_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM))
                self.assertIsNone(bot.best_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM))
                expected = [] if before_write else [b.InteractPacket, b.ContainerClosePacket]
                self.assertEqual([type(packet) for packet in self.stream.sent], expected)
                self.assertEqual((bot.inventory_slots[12].id, bot.inventory_slots[2].id), (1201, 0))
                self.assertIsNone(bot.open_window)

    async def test_requested_drop_rechecks_source_nbt_at_transfer_write(self):
        for hotbar_item in (0, 1211):
            with self.subTest(hotbar_item=hotbar_item):
                bot = await self.connect(native_writes=True)
                b = self.binding
                self.block(IRON_ORE)
                self.inventory_slot(2, hotbar_item)
                self.inventory_slot(12, 1201, user_data=EMPTY_USER_DATA)
                silk_data = enchantment_data(b, 1, enchantment=b.Enchant.Type.SILK_TOUCH)
                self.reply_to_transfers(bot, "SUCCESS")
                original_send = self.stream.send

                async def send(packet, *, _before_send=None):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        self.inventory_slot(12, 1201, user_data=silk_data)
                    await original_send(packet, _before_send=_before_send)

                self.stream.send = send
                self.assertIsNone(await bot.equip_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM))
                self.assertEqual([type(packet) for packet in self.stream.sent], [b.InteractPacket, b.ContainerClosePacket])
                tool = bot.inventory_slots[12]
                self.assertEqual((tool.id, tool.net_id_variant, tool.user_data_buffer), (1201, 112, silk_data))
                self.assertEqual(bot.inventory_slots[2].id, hotbar_item)
                self.assertIsNone(bot.open_window)

    async def test_requested_drop_keeps_confirmed_transfer_when_selection_becomes_stale(self):
        for stale in (False, True):
            with self.subTest(stale_selection=stale):
                bot = await self.connect(native_writes=True)
                b = self.binding
                self.block(IRON_ORE)
                self.inventory_slot(2, 0)
                self.inventory_slot(12, 1201, user_data=EMPTY_USER_DATA)
                silk_data = enchantment_data(b, 1, enchantment=b.Enchant.Type.SILK_TOUCH)
                self.reply_to_transfers(bot, "SUCCESS")
                original_send = self.stream.send

                async def send(packet, *, _before_send=None):
                    if isinstance(packet, b.MobEquipmentPacket):
                        confirmed = bot.inventory_slots[2]
                        self.assertEqual((confirmed.net_id_variant, confirmed.user_data_buffer), (502, EMPTY_USER_DATA))
                        if stale:
                            self.inventory_slot(2, 1201, user_data=silk_data, net_id=502)
                    await original_send(packet, _before_send=_before_send)

                self.stream.send = send
                result = await bot.equip_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM)
                expected = [b.InteractPacket, b.ItemStackRequestPacket, b.ContainerClosePacket]
                if stale:
                    self.assertIsNone(result)
                    self.assertEqual(bot.held_item.slot, 0)
                else:
                    expected.append(b.MobEquipmentPacket)
                    self.assertEqual(result, HarvestTool(2, "minecraft:iron_pickaxe", 6))
                    self.assertEqual(bot.held_item.slot, 2)
                self.assertEqual([type(packet) for packet in self.stream.sent], expected)
                self.assertEqual(bot.inventory_slots[12].id, 0)
                tool = bot.inventory_slots[2]
                self.assertEqual((tool.id, tool.net_id_variant), (1201, 502))
                self.assertEqual(tool.user_data_buffer, silk_data if stale else EMPTY_USER_DATA)
                self.assertIsNone(bot.open_window)

    async def test_clear_tool_compares_progress_with_and_without_a_drop(self):
        bot = await self.connect()
        self.block(IRON_ORE)
        gold = HarvestTool(1, "minecraft:golden_pickaxe", 12)
        copper = HarvestTool(2, "minecraft:copper_pickaxe", 5)
        self.inventory_slot(1, 1200)
        self.assertIsNone(bot.best_harvest_tool(POSITION))
        self.assertIsNone(await bot.equip_harvest_tool(POSITION, require_harvest=True))
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=False), gold)

        self.inventory_slot(2, 1212)
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=False), copper)
        self.inventory_slot(1, 1200, user_data=enchantment_data(self.binding, 2))
        self.assertEqual(bot.best_harvest_tool(POSITION), copper)
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=True), copper)
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=False), gold)
        self.assertEqual(self.stream.sent, [])

    async def test_clear_tool_ties_favor_empty_hands_then_selected_slot_then_index(self):
        bot = await self.connect()
        self.block(IRON_ORE)
        self.inventory_slot(0, 1206, user_data=enchantment_data(self.binding, 5))
        self.inventory_slot(1, 0)
        self.assertIsNone(bot.best_harvest_tool(POSITION))
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=False), HarvestTool(None, None, 1))
        self.assertEqual(await bot.equip_harvest_tool(POSITION, require_harvest=False), HarvestTool(1, None, 1))
        self.assertEqual(bot.held_item.slot, 1)
        self.assertEqual(bot.inventory_slots[1].id, 0)

        self.inventory_slot(4, 1200)
        self.inventory_slot(2, 1200)
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=False),
                         HarvestTool(2, "minecraft:golden_pickaxe", 12))
        await bot.select_hotbar(4)
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=False),
                         HarvestTool(4, "minecraft:golden_pickaxe", 12))

    async def test_clear_tool_with_a_full_inventory_can_keep_held_item_or_swap(self):
        bot = await self.connect()
        self.block(IRON_ORE)
        for slot in range(36):
            self.inventory_slot(slot, 299, user_data=EMPTY_USER_DATA)
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        held = HarvestTool(0, "test:iron_pickaxe", 1)
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=False), held)
        self.assertEqual(await bot.equip_harvest_tool(POSITION, require_harvest=False), held)
        self.assertIsNone(bot.best_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM))
        self.assertIsNone(await bot.equip_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM))
        self.assertEqual(self.stream.sent, [])

        self.inventory_slot(0, 1212)
        enchanted = enchantment_data(self.binding, 2)
        self.inventory_slot(12, 1200, user_data=enchanted)
        self.reply_to_transfers(bot, "SUCCESS")
        self.assertEqual(await bot.equip_harvest_tool(POSITION, require_harvest=False),
                         HarvestTool(0, "minecraft:golden_pickaxe", 12))
        self.assertEqual([type(packet) for packet in self.stream.sent], [
            self.binding.InteractPacket, self.binding.ItemStackRequestPacket,
            self.binding.ContainerClosePacket, self.binding.MobEquipmentPacket,
        ])
        self.assertEqual(bot.inventory_slots[0].id, 1200)
        self.assertEqual(bot.inventory_slots[0].user_data_buffer, enchanted)
        self.assertEqual(bot.inventory_slots[12].id, 1212)
        self.assertTrue(all(bot.inventory_slots[slot].id == 299 for slot in range(36) if slot not in (0, 12)))
        self.assertIsNone(bot.open_window)

    async def test_full_inventory_prefers_the_held_equivalent_item_until_an_axe_is_available(self):
        bot = await self.connect()
        self.block(OAK_LOG)
        for slot in range(36):
            self.inventory_slot(slot, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        await bot.select_hotbar(4)
        self.stream.sent.clear()

        cobblestone = HarvestTool(4, "minecraft:cobblestone", 1)
        self.assertEqual(bot.best_harvest_tool(POSITION), cobblestone)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), cobblestone)
        self.assertEqual(self.stream.sent, [])

        self.inventory_slot(1, 1204, user_data=EMPTY_USER_DATA)
        axe = HarvestTool(1, "minecraft:iron_axe", 6)
        self.assertEqual(bot.best_harvest_tool(POSITION), axe)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), axe)
        packet, = self.stream.sent
        self.assertIsInstance(packet, self.binding.MobEquipmentPacket)
        self.assertEqual((packet.selected_slot, packet.item.id), (1, 1204))

    async def test_prefer_held_on_tie_keeps_cobblestone_with_an_empty_slot(self):
        bot = await self.connect(native_writes=True)
        self.block(OAK_LOG)
        self.inventory_slot(4, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.inventory_slot(7, 0)
        self.equipment(4, bot.inventory_slots[4])

        held = HarvestTool(4, "minecraft:cobblestone", 1)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(None, None, 1))
        self.assertEqual(bot.best_harvest_tool(POSITION, prefer_held_on_tie=True), held)
        self.assertEqual(await bot.equip_harvest_tool(POSITION, prefer_held_on_tie=True), held)
        self.assertEqual(self.stream.sent, [])

        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(7, None, 1))
        notice, = self.stream.sent
        self.assertEqual((notice.selected_slot, notice.item.id), (7, 0))
        self.equipment(4, bot.inventory_slots[4])
        self.stream.sent.clear()

        self.inventory_slot(1, 1204, user_data=EMPTY_USER_DATA)
        axe = HarvestTool(1, "minecraft:iron_axe", 6)
        self.assertEqual(bot.best_harvest_tool(POSITION, prefer_held_on_tie=True), axe)
        self.assertEqual(await bot.equip_harvest_tool(POSITION, prefer_held_on_tie=True), axe)
        notice, = self.stream.sent
        self.assertEqual((notice.selected_slot, notice.item.id), (1, 1204))

    async def test_prefer_held_on_tie_uses_current_confirmed_equipment(self):
        bot = await self.connect()
        self.block(OAK_LOG)
        self.inventory_slot(0, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.inventory_slot(7, 0)
        hands = HarvestTool(None, None, 1)
        cobble = HarvestTool(0, "minecraft:cobblestone", 1)
        self.assertEqual(bot.best_harvest_tool(POSITION, prefer_held_on_tie=True), hands)

        self.equipment(0, bot.inventory_slots[0])
        self.assertEqual(bot.best_harvest_tool(POSITION, prefer_held_on_tie=True), cobble)
        self.inventory_slot(0, COBBLESTONE_ITEM, 63, user_data=EMPTY_USER_DATA)
        self.assertEqual(bot.best_harvest_tool(POSITION, prefer_held_on_tie=True), hands)
        self.equipment(0, bot.inventory_slots[0])
        self.assertEqual(await bot.equip_harvest_tool(POSITION, prefer_held_on_tie=True), cobble)
        self.assertEqual(self.stream.sent, [])

        async with bot._harvest_tools._equip_lock:
            task = asyncio.create_task(bot.equip_harvest_tool(POSITION, prefer_held_on_tie=True))
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            self.equipment(7)
            self.equipment(0)
        self.assertEqual(await task, HarvestTool(7, None, 1))
        notice, = self.stream.sent
        self.assertEqual((notice.selected_slot, notice.item.id), (7, 0))

    async def test_prefer_held_on_tie_preserves_breaking_eligibility_and_requested_drop(self):
        bot = await self.connect()
        self.block(IRON_ORE)
        self.inventory_slot(4, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.inventory_slot(7, 0)
        self.equipment(4, bot.inventory_slots[4])
        self.assertIsNone(bot.best_harvest_tool(POSITION, prefer_held_on_tie=True))
        self.assertIsNone(await bot.equip_harvest_tool(POSITION, prefer_held_on_tie=True))

        held = HarvestTool(4, "minecraft:cobblestone", 1)
        self.assertEqual(bot.best_harvest_tool(POSITION, require_harvest=False, prefer_held_on_tie=True), held)
        self.assertEqual(await bot.equip_harvest_tool(POSITION, require_harvest=False, prefer_held_on_tie=True), held)
        with self.assertRaisesRegex(ValueError, "prefer_held_on_tie requires requested_drop_id=None"):
            bot.best_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM, prefer_held_on_tie=True)
        with self.assertRaisesRegex(ValueError, "prefer_held_on_tie requires requested_drop_id=None"):
            await bot.equip_harvest_tool(POSITION, requested_drop_id=RAW_IRON_ITEM, prefer_held_on_tie=True)
        self.assertEqual(self.stream.sent, [])

    async def test_prefer_held_on_tie_compares_effective_speed_including_efficiency(self):
        bot = await self.connect()
        self.block(DIAMOND_ORE)
        efficient = enchantment_data(self.binding, 1)
        self.inventory_slot(1, 1205, user_data=EMPTY_USER_DATA)
        self.inventory_slot(4, 1201, user_data=efficient)
        self.equipment(4, bot.inventory_slots[4])

        iron = HarvestTool(4, "minecraft:iron_pickaxe", 6)
        self.assertEqual(bot.best_harvest_tool(POSITION, prefer_held_on_tie=True), iron)
        self.assertEqual(await bot.equip_harvest_tool(POSITION, prefer_held_on_tie=True), iron)
        self.assertEqual(self.stream.sent, [])

        self.inventory_slot(1, 1205, user_data=efficient)
        diamond = HarvestTool(1, "minecraft:diamond_pickaxe", 8)
        self.assertEqual(bot.best_harvest_tool(POSITION, prefer_held_on_tie=True), diamond)
        self.assertEqual(await bot.equip_harvest_tool(POSITION, prefer_held_on_tie=True), diamond)
        notice, = self.stream.sent
        self.assertEqual((notice.selected_slot, notice.item.id), (1, 1205))

    async def test_ordinary_axe_selection_does_not_require_unrelated_slots_to_be_trusted(self):
        bot = await self.connect(native_writes=True)
        self.block(OAK_LOG)
        for slot in range(36):
            self.inventory_slot(slot, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.inventory_slot(1, 1204, user_data=EMPTY_USER_DATA)
        self.inventory_slot(35, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA, net_id=-1)

        expected = HarvestTool(1, "minecraft:iron_axe", 6)
        self.assertEqual(bot.best_harvest_tool(POSITION), expected)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), expected)
        notice, = self.stream.sent
        self.assertEqual((notice.selected_slot, notice.item.id), (1, 1204))

    async def test_ordinary_axe_write_checks_only_the_candidate_slot(self):
        for report in ("other slot", "candidate equipment", "candidate inventory"):
            with self.subTest(report=report):
                bot = await self.connect(native_writes=True)
                self.block(OAK_LOG)
                self.inventory_slot(1, 1204, user_data=EMPTY_USER_DATA)
                self.inventory_slot(4, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
                axe = HarvestTool(1, "minecraft:iron_axe", 6)
                self.assertEqual(bot.best_harvest_tool(POSITION), axe)
                send = self.stream.send

                async def observe_at_transport(packet, **kwargs):
                    if report == "candidate inventory":
                        self.inventory_slot(1, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
                    else:
                        self.equipment(4 if report == "other slot" else 1)
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", observe_at_transport):
                    if report != "other slot":
                        with self.assertRaisesRegex(RuntimeError, "harvest equipment in slot 1 changed before selection"):
                            await bot.equip_harvest_tool(POSITION)
                        self.assertEqual(self.stream.sent, [])
                    else:
                        self.assertEqual(await bot.equip_harvest_tool(POSITION), axe)
                        notice, = self.stream.sent
                        self.assertEqual((notice.selected_slot, notice.item.id), (1, 1204))
                await bot.close()

    async def test_full_inventory_fallback_requires_every_slot_to_be_confirmed_current(self):
        bot = await self.connect()
        self.block(OAK_LOG)
        b = self.binding
        bare_hands = HarvestTool(None, None, 1)
        held = HarvestTool(0, "minecraft:cobblestone", 1)
        for slot in range(35):
            self.inventory_slot(slot, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.assertEqual(bot.best_harvest_tool(POSITION), bare_hands)
        self.assertIsNone(await bot.equip_harvest_tool(POSITION))
        self.assertEqual(self.stream.sent, [])

        for item, net_id in ((0, None), (COBBLESTONE_ITEM, -1), (2999, None)):
            with self.subTest(item=item, net_id=net_id):
                self.inventory_slot(35, item, 64, user_data=EMPTY_USER_DATA, net_id=net_id)
                self.assertEqual(bot.best_harvest_tool(POSITION), bare_hands)
        self.inventory_slot(35, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.assertEqual(bot.best_harvest_tool(POSITION), held)

        await bot.drop_selected_item(whole_stack=True)
        self.assertEqual(bot.held_item.predicted_count, 0)
        self.assertEqual(bot.inventory_slots[0].stack_size, 64)
        self.assertEqual(bot.best_harvest_tool(POSITION), bare_hands)
        self.inventory_slot(0, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.assertEqual(bot.best_harvest_tool(POSITION), held)

        sent = asyncio.Event()
        send = self.stream.send

        async def record(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, b.ItemStackRequestPacket):
                sent.set()

        with patch.object(self.stream, "send", record):
            swap = asyncio.create_task(bot.swap_inventory_items(12, 35))
            try:
                await asyncio.sleep(0)
                self.assertFalse(sent.is_set())
                self.assertEqual(bot.best_harvest_tool(POSITION), bare_hands)
                await asyncio.wait_for(sent.wait(), 1)
                self.assertEqual(bot.best_harvest_tool(POSITION), bare_hands)
                request, = self.stream.sent[-1].requests
                self.emit(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                    client_request_id=request.client_request_id, result=b.ItemStackNetResult.ERROR,
                )]))
                self.assertEqual((await swap).result.name, "ERROR")
            finally:
                swap.cancel()
                await asyncio.gather(swap, return_exceptions=True)
        self.assertEqual(bot.best_harvest_tool(POSITION), held)

    async def test_full_inventory_uses_newest_same_slot_equipment_and_inventory_reports(self):
        bot = await self.connect()
        self.block(OAK_LOG)
        for slot in range(36):
            self.inventory_slot(slot, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        await bot.select_hotbar(0)
        self.stream.sent.clear()
        cobble = HarvestTool(0, "minecraft:cobblestone", 1)
        hands = HarvestTool(None, None, 1)

        self.equipment(0, player=2)
        self.assertEqual(bot.best_harvest_tool(POSITION), cobble)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), cobble)
        self.assertEqual(self.stream.sent, [])
        for _ in range(2):
            self.equipment(0)
            self.assertEqual(bot.inventory_slots[0].id, COBBLESTONE_ITEM)
            self.assertEqual(bot.best_harvest_tool(POSITION), hands)
            self.assertIsNone(await bot.equip_harvest_tool(POSITION))
            self.assertEqual(self.stream.sent, [])

        self.inventory_slot(0, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.assertEqual(bot.best_harvest_tool(POSITION), cobble)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), cobble)
        notice, = self.stream.sent
        self.assertEqual((notice.selected_slot, notice.item.id, notice.item.net_id_variant), (0, COBBLESTONE_ITEM, 100))
        self.stream.sent.clear()

        self.equipment(0)
        b = self.binding
        self.emit(b.InventoryContentPacket(inventory_id=b.ContainerID.INVENTORY,
                                           slots=[bot.inventory_slots[slot] for slot in range(36)]))
        self.assertEqual(bot.best_harvest_tool(POSITION), cobble)
        self.equipment(0, bot.inventory_slots[0])
        self.assertEqual(bot.best_harvest_tool(POSITION), cobble)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), cobble)
        self.assertEqual(self.stream.sent, [])

        self.inventory_slot(0, 1204, user_data=EMPTY_USER_DATA)
        self.equipment(0)
        self.assertEqual(bot.best_harvest_tool(POSITION), hands)
        self.assertIsNone(await bot.equip_harvest_tool(POSITION))
        self.assertEqual(self.stream.sent, [])
        self.inventory_slot(0, 0)
        self.assertEqual(bot.best_harvest_tool(POSITION), hands)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(0, None, 1))
        self.assertEqual(self.stream.sent, [])

    async def test_full_inventory_equipment_rechecks_target_and_latest_selected_stack_at_write(self):
        for change in ("own empty", "other empty", "own same", "slot corrected", "opened space", "target", "selection"):
            with self.subTest(change=change):
                bot = await self.connect(native_writes=True)
                b = self.binding
                self.block(OAK_LOG)
                for slot in range(36):
                    self.inventory_slot(slot, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
                cobble = HarvestTool(0, "minecraft:cobblestone", 1)
                self.assertEqual(bot.best_harvest_tool(POSITION), cobble)
                send = self.stream.send

                async def observe_at_transport(packet, **kwargs):
                    if isinstance(packet, b.MobEquipmentPacket):
                        if change == "own empty":
                            self.equipment(0)
                        if change == "other empty":
                            self.equipment(0, player=2)
                        if change == "own same":
                            self.equipment(0, bot.inventory_slots[0])
                        if change == "slot corrected":
                            self.equipment(0)
                            self.inventory_slot(0, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
                        if change == "opened space":
                            self.inventory_slot(35, 0)
                        if change == "target":
                            self.block(DIRT)
                        if change == "selection":
                            self.equipment(1, bot.inventory_slots[1])
                            self.equipment(0, bot.inventory_slots[0])
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", observe_at_transport):
                    actual = await bot.equip_harvest_tool(POSITION)
                if change in ("own empty", "opened space", "target", "selection"):
                    self.assertIsNone(actual)
                    self.assertEqual(self.stream.sent, [])
                else:
                    self.assertEqual(actual, cobble)
                    notice, = self.stream.sent
                    self.assertEqual((notice.selected_slot, notice.item.id, notice.item.net_id_variant), (0, COBBLESTONE_ITEM, 100))
                await bot.close()

    async def test_efficiency_preserves_eligibility_ties_and_base_speed(self):
        bot = await self.connect()
        b = self.binding
        self.block(DIAMOND_ORE)
        self.inventory_slot(1, 1200, user_data=enchantment_data(b, 5))
        self.assertIsNone(bot.best_harvest_tool(POSITION))
        self.inventory_slot(0, 1205)
        self.inventory_slot(12, 1201, user_data=enchantment_data(b, 1))
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(0, "minecraft:diamond_pickaxe", 8))
        for level in range(2, 6):
            with self.subTest(level=level):
                self.inventory_slot(0, 1205, user_data=enchantment_data(b, level - 1))
                self.inventory_slot(12, 1201, user_data=enchantment_data(b, level))
                self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(12, "minecraft:iron_pickaxe", 6))

        self.block(0x80310E21)  # Compare a speed-12 gold tool on stone.
        self.inventory_slot(0, 1205)
        self.inventory_slot(1, 1200)
        self.inventory_slot(12, 1201, user_data=enchantment_data(b, 2))
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(1, "minecraft:golden_pickaxe", 12))
        self.inventory_slot(12, 1201, user_data=enchantment_data(b, 3))
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(12, "minecraft:iron_pickaxe", 6))
        self.assertEqual(self.stream.sent, [])

    async def test_efficiency_is_limited_to_matching_tool_categories(self):
        bot = await self.connect()
        b = self.binding
        self.inventory_slot(0, 1201, user_data=enchantment_data(b, 5))
        self.inventory_slot(1, 1206, user_data=enchantment_data(b, 2))
        self.block(OAK_LOG)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(None, None, 1))
        self.inventory_slot(2, 1207)
        self.inventory_slot(12, 1204, user_data=enchantment_data(b, 2))
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(12, "minecraft:iron_axe", 6))
        self.block(DIRT)
        self.inventory_slot(3, 1208)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(1, "minecraft:iron_shovel", 6))

        self.block(0x3EE83EB2)  # Oak leaves.
        self.inventory_slot(0, 1203)
        self.inventory_slot(4, 1203, user_data=enchantment_data(b, 5))
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(4, "minecraft:shears", 15))
        self.assertEqual(self.stream.sent, [])

    async def test_efficiency_shears_rank_only_where_they_have_a_base_speed_bonus(self):
        bot = await self.connect()
        self.inventory_slot(0, 1211)
        self.inventory_slot(4, 1203)
        self.inventory_slot(12, 1203)
        self.block(WHITE_WOOL)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(4, "minecraft:shears", 5))
        self.block(WEB)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(0, "minecraft:iron_sword", 15))

        self.inventory_slot(12, 1203, user_data=enchantment_data(self.binding, 2))
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(12, "minecraft:shears", 15))
        self.block(WHITE_WOOL)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(12, "minecraft:shears", 5))
        self.block(OAK_LOG)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(None, None, 1))
        self.assertEqual(self.stream.sent, [])

    async def test_efficiency_hoe_ranks_only_for_its_material(self):
        bot = await self.connect()
        self.inventory_slot(0, 1210)
        self.inventory_slot(12, 1209)
        for block in (NETHER_WART_BLOCK, HAY_BLOCK):
            self.block(block)
            self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(0, "minecraft:diamond_hoe", 8))

        self.inventory_slot(12, 1209, user_data=enchantment_data(self.binding, 2))
        for block in (NETHER_WART_BLOCK, HAY_BLOCK):
            with self.subTest(block=block):
                self.block(block)
                self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(12, "minecraft:iron_hoe", 6))

        self.block(OAK_LOG)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(None, None, 1))
        self.assertEqual(self.stream.sent, [])

    async def test_non_efficiency_and_out_of_range_or_invalid_metadata_keep_base_speed(self):
        bot = await self.connect()
        b = self.binding
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 1205)
        for data in (enchantment_data(b, 6), enchantment_data(b, 3, enchantment=b.Enchant.Type.UNBREAKING),
                     b"invalid NBT"):
            with self.subTest(data=data):
                self.inventory_slot(12, 1201, user_data=data)
                self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(0, "minecraft:diamond_pickaxe", 8))

    async def test_equips_enchanted_variant_when_swap_changes_the_network_stack_id(self):
        bot = await self.connect()
        b = self.binding
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 1201)
        enchanted = enchantment_data(b, 2)
        self.inventory_slot(12, 1201, user_data=enchanted)
        self.reply_to_transfers(bot, "SUCCESS")

        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(0, "minecraft:iron_pickaxe", 6))
        self.assertEqual(bot.inventory_slots[0].net_id_variant, 500)
        self.assertEqual(bot.inventory_slots[0].user_data_buffer, enchanted)
        self.assertEqual(self.stream.sent[-1].item.user_data_buffer, enchanted)
        self.assertEqual(bot.inventory_slots[12].user_data_buffer, b"")

    async def test_equip_rejects_predicted_empty_hand_before_sending_equipment(self):
        bot = await self.connect()
        b = self.binding
        self.block(DIAMOND_ORE)
        self.inventory_slot(0, 1201, user_data=enchantment_data(b, 2))
        await bot.drop_selected_item()
        drop, = self.stream.sent
        self.assertIsInstance(drop, b.InventoryTransactionPacket)
        self.assertEqual(drop.variant_transaction.transaction.actions[1].to_item_descriptor.id, 0)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(0, "minecraft:iron_pickaxe", 6))

        with self.assertRaisesRegex(RuntimeError, "changed before selecting"):
            await bot.equip_harvest_tool(POSITION)
        self.assertEqual(self.stream.sent, [drop])

    async def test_equip_rejects_a_replacement_network_id_after_transfer_confirmation(self):
        for packet_type_name, expected_error in (("ItemStackRequestPacket", "changed before selecting"),
                                                 ("ContainerClosePacket", "changed before selecting"),
                                                 ("MobEquipmentPacket", "changed while equipping")):
            with self.subTest(replaced_after=packet_type_name):
                bot = await self.connect()
                b = self.binding
                self.block(DIAMOND_ORE)
                enchanted = enchantment_data(b, 2)
                self.inventory_slot(0, 0)
                self.inventory_slot(12, 1201, user_data=enchanted)
                self.reply_to_transfers(bot, "SUCCESS")
                original_send = self.stream.send

                async def send(packet, *, _before_send=None):
                    await original_send(packet, _before_send=_before_send)
                    if isinstance(packet, getattr(b, packet_type_name)):
                        self.assertEqual(bot.inventory_slots[0].net_id_variant, 500)
                        self.inventory_slot(0, 1201, user_data=enchanted)

                self.stream.send = send
                with self.assertRaisesRegex(RuntimeError, expected_error):
                    await bot.equip_harvest_tool(POSITION)
                self.assertEqual(bot.inventory_slots[0].net_id_variant, 100)
                self.assertEqual(bot.inventory_slots[0].user_data_buffer, enchanted)
                self.assertIsNone(bot.open_window)
                expected_packets = [b.InteractPacket, b.ItemStackRequestPacket, b.ContainerClosePacket]
                if packet_type_name == "MobEquipmentPacket":
                    expected_packets.append(b.MobEquipmentPacket)
                    self.assertEqual(self.stream.sent[-1].item.net_id_variant, 500)
                self.assertEqual([type(packet) for packet in self.stream.sent], expected_packets)

    async def test_equipping_different_enchantment_with_same_item_id_is_rejected(self):
        for when, expected_error in (("opening", "changed before"), ("closing", "changed before selecting"),
                                     ("selecting", "changed while")):
            with self.subTest(when=when):
                bot = await self.connect()
                b = self.binding
                self.block(DIAMOND_ORE)
                source = 0 if when == "selecting" else 12
                self.inventory_slot(0, 0)
                self.inventory_slot(source, 1201, user_data=enchantment_data(b, 2))
                self.reply_to_transfers(bot, "SUCCESS")
                original_send = self.stream.send

                async def send(packet, *, _before_send=None):
                    await original_send(packet, _before_send=_before_send)
                    if when == "opening" and isinstance(packet, b.InteractPacket):
                        self.inventory_slot(source, 1201, user_data=enchantment_data(b, 1))
                    if (when == "closing" and isinstance(packet, b.ContainerClosePacket)
                            or when == "selecting" and isinstance(packet, b.MobEquipmentPacket)):
                        self.inventory_slot(0, 1201, user_data=enchantment_data(b, 1))

                self.stream.send = send
                with self.assertRaisesRegex(RuntimeError, expected_error):
                    await bot.equip_harvest_tool(POSITION)
                self.assertIsNone(bot.open_window)
                sent = [type(packet) for packet in self.stream.sent]
                if when == "opening":
                    self.assertNotIn(b.ItemStackRequestPacket, sent)
                if when != "selecting":
                    self.assertNotIn(b.MobEquipmentPacket, sent)

    async def test_equips_from_inventory_after_successful_swap_and_preserves_stacks(self):
        bot = await self.connect()
        self.inventory_slot(0, 1200)
        self.inventory_slot(2, 1203, 2)
        self.inventory_slot(12, 1201)
        self.block(DIAMOND_ORE)
        self.open_window(self.binding.ContainerType.CONTAINER, 5)
        existing_window = bot.open_window
        self.reply_to_transfers(bot, "SUCCESS")

        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(0, "minecraft:iron_pickaxe", 6))
        swap, select = self.stream.sent
        self.assertEqual(int(swap.requests[0].actions[0].source.slot), 12)
        self.assertIsInstance(select, self.binding.MobEquipmentPacket)
        self.assertEqual(int(select.selected_slot), 0)
        self.assertEqual((select.item.id, select.item.net_id_variant), (1201, 500))
        self.assertEqual([(item.id, item.stack_size, item.net_id_variant)
                          for item in (bot.inventory_slots[s] for s in (0, 2, 12))],
                         [(1201, 1, 500), (1203, 2, 102), (1200, 1, 512)])
        self.assertIs(bot.open_window, existing_window)

    async def test_equips_into_an_empty_hotbar_slot_and_closes_its_own_inventory(self):
        bot = await self.connect()
        self.inventory_slot(0, 1200)
        self.inventory_slot(2, 0)
        self.inventory_slot(12, 1201)
        self.block(DIAMOND_ORE)
        self.reply_to_transfers(bot, "SUCCESS")
        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(2, "minecraft:iron_pickaxe", 6))
        self.assertEqual([type(packet) for packet in self.stream.sent], [
            self.binding.InteractPacket, self.binding.ItemStackRequestPacket,
            self.binding.ContainerClosePacket, self.binding.MobEquipmentPacket,
        ])
        self.assertEqual((bot.inventory_slots[0].id, bot.inventory_slots[2].id, bot.inventory_slots[12].id),
                         (1200, 1201, 0))
        self.assertIsNone(bot.open_window)

    async def test_cancellation_after_open_packet_closes_only_its_own_window(self):
        for replace_at in (None, "cancellation", "close_waiter"):
            with self.subTest(replace_at=replace_at):
                bot = await self.connect()
                b = self.binding
                self.inventory_slot(2, 0)
                self.inventory_slot(12, 1201)
                self.block(DIAMOND_ORE)
                original_send = self.stream.send
                original_wait = self.stream.wait_for_packet
                replacement = None

                def replace_inventory_window():
                    nonlocal replacement
                    initial = bot.open_window
                    self.open_window(b.ContainerType.INVENTORY, 2)
                    replacement = bot.open_window
                    self.assertEqual(replacement, initial)
                    self.assertIsNot(replacement, initial)

                async def wait(packet_id, *, timeout, match=None):
                    packet_ids = (packet_id,) if isinstance(packet_id, int) else packet_id
                    if replace_at == "close_waiter" and b.ContainerClosePacket.ID in packet_ids:
                        replace_inventory_window()
                    return await original_wait(packet_id, timeout=timeout, match=match)

                async def send(packet, *, _before_send=None):
                    await original_send(packet, _before_send=_before_send)
                    if isinstance(packet, b.InteractPacket):
                        self.open_window(b.ContainerType.INVENTORY, 2)
                        self.assertIsNotNone(bot.open_window)
                        if replace_at == "cancellation":
                            replace_inventory_window()
                        task.cancel()
                    elif isinstance(packet, b.ContainerClosePacket):
                        self.assertEqual(int(packet.container_id), 2)
                        self.emit(packet)

                self.stream.send = send
                self.stream.wait_for_packet = wait
                task = asyncio.create_task(bot.equip_harvest_tool(POSITION))
                with self.assertRaises(asyncio.CancelledError):
                    await task
                sent = [type(packet) for packet in self.stream.sent]
                if replace_at is not None:
                    self.assertEqual(sent, [b.InteractPacket])
                    self.assertIsNotNone(replacement)
                    self.assertIs(bot.open_window, replacement)
                else:
                    self.assertEqual(sent, [b.InteractPacket, b.ContainerClosePacket])
                    self.assertIsNone(bot.open_window)

    async def test_cancellation_does_not_close_an_existing_window(self):
        bot = await self.connect()
        b = self.binding
        self.inventory_slot(2, 0)
        self.inventory_slot(12, 1201)
        self.block(DIAMOND_ORE)
        self.open_window(b.ContainerType.CONTAINER, 5)
        existing = bot.open_window
        original_send = self.stream.send

        async def send(packet, *, _before_send=None):
            await original_send(packet, _before_send=_before_send)
            if isinstance(packet, b.ItemStackRequestPacket):
                task.cancel()

        self.stream.send = send
        task = asyncio.create_task(bot.equip_harvest_tool(POSITION))
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual([type(packet) for packet in self.stream.sent], [b.ItemStackRequestPacket])
        self.assertIs(bot.open_window, existing)

    async def test_equip_borrows_a_pending_public_inventory_open(self):
        for cancel_at in (None, "open_wait", "transfer"):
            with self.subTest(cancel_at=cancel_at):
                bot = await self.connect()
                b = self.binding
                self.inventory_slot(2, 0)
                self.inventory_slot(12, 1201)
                self.block(DIAMOND_ORE)
                self.reply_to_transfers(bot, "SUCCESS", answer_open=False)
                original_send = self.stream.send
                submitted = asyncio.Event()

                async def send(packet, *, _before_send=None):
                    if cancel_at == "transfer" and isinstance(packet, b.ItemStackRequestPacket):
                        self.stream.sent.append(packet)
                        equip.cancel()
                        return
                    await original_send(packet, _before_send=_before_send)
                    if isinstance(packet, b.InteractPacket):
                        submitted.set()

                self.stream.send = send
                opening = asyncio.create_task(bot.open_inventory_screen(timeout=1))
                await asyncio.wait_for(submitted.wait(), 1)
                equip = asyncio.create_task(bot.equip_harvest_tool(POSITION, timeout=1))
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                expected = [b.InteractPacket]
                if cancel_at == "open_wait":
                    equip.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await equip
                    self.assertFalse(opening.done())
                self.open_window(b.ContainerType.INVENTORY, 2)
                caller_window = bot.open_window
                self.assertEqual(await opening, caller_window)
                if cancel_at == "transfer":
                    with self.assertRaises(asyncio.CancelledError):
                        await equip
                    expected.append(b.ItemStackRequestPacket)
                elif cancel_at is None:
                    self.assertEqual(await equip, HarvestTool(2, "minecraft:iron_pickaxe", 6))
                    expected.extend((b.ItemStackRequestPacket, b.MobEquipmentPacket))
                self.assertEqual([type(packet) for packet in self.stream.sent], expected)
                self.assertIs(bot.open_window, caller_window)

    async def test_public_inventory_open_is_rejected_while_equip_owns_the_pending_open(self):
        bot = await self.connect()
        b = self.binding
        self.inventory_slot(2, 0)
        self.inventory_slot(12, 1201)
        self.block(DIAMOND_ORE)
        self.reply_to_transfers(bot, "SUCCESS", answer_open=False)
        original_send = self.stream.send
        submitted = asyncio.Event()

        async def send(packet, *, _before_send=None):
            await original_send(packet, _before_send=_before_send)
            if isinstance(packet, b.InteractPacket):
                submitted.set()

        self.stream.send = send
        equip = asyncio.create_task(bot.equip_harvest_tool(POSITION, timeout=1))
        await asyncio.wait_for(submitted.wait(), 1)
        try:
            with self.assertRaisesRegex(RuntimeError, "open already in progress"):
                await bot.open_inventory_screen(timeout=0.05)
        finally:
            self.open_window(b.ContainerType.INVENTORY, 2)
            self.assertEqual(await equip, HarvestTool(2, "minecraft:iron_pickaxe", 6))
        self.assertEqual([type(packet) for packet in self.stream.sent], [
            b.InteractPacket, b.ItemStackRequestPacket, b.ContainerClosePacket, b.MobEquipmentPacket,
        ])
        self.assertIsNone(bot.open_window)

    async def test_cancellation_waits_for_an_inflight_inventory_open_within_deadline(self):
        for reply in (True, False):
            with self.subTest(reply=reply):
                bot = await self.connect()
                b = self.binding
                self.inventory_slot(2, 0)
                self.inventory_slot(12, 1201)
                self.block(DIAMOND_ORE)
                submitted = asyncio.Event()
                original_send = self.stream.send

                async def send(packet, *, _before_send=None):
                    await original_send(packet, _before_send=_before_send)
                    if isinstance(packet, b.InteractPacket):
                        self.open_window(b.ContainerType.CONTAINER, 5)
                        submitted.set()
                    elif isinstance(packet, b.ContainerClosePacket):
                        self.assertEqual(int(packet.container_id), 2)
                        self.emit(packet)

                self.stream.send = send
                timeout = 1 if reply else 0.05
                task = asyncio.create_task(bot.equip_harvest_tool(POSITION, timeout=timeout))
                await asyncio.wait_for(submitted.wait(), 1)
                existing = bot.open_window
                task.cancel("stop equipping")
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                if reply:
                    self.open_window(b.ContainerType.INVENTORY, 2)
                with self.assertRaisesRegex(asyncio.CancelledError, "stop equipping") as cancelled:
                    await task
                sent = [type(packet) for packet in self.stream.sent]
                if reply:
                    self.assertEqual(sent, [b.InteractPacket, b.ContainerClosePacket])
                    self.assertIsNone(bot.open_window)
                else:
                    self.assertEqual(sent, [b.InteractPacket])
                    self.assertIs(bot.open_window, existing)
                    self.assertIn("player inventory open unconfirmed", " ".join(cancelled.exception.__notes__))

    async def test_transfer_rejection_or_missing_corrections_never_selects_hotbar(self):
        for result, corrections, error in (("ERROR", True, "rejected"), ("SUCCESS", False, "confirm")):
            with self.subTest(result=result):
                bot = await self.connect()
                self.inventory_slot(2, 0)
                self.inventory_slot(12, 1201)
                self.block(DIAMOND_ORE)
                self.reply_to_transfers(bot, result, corrections=corrections)
                with self.assertRaisesRegex(RuntimeError, error):
                    await bot.equip_harvest_tool(POSITION)
                self.assertEqual([type(packet) for packet in self.stream.sent], [
                    self.binding.InteractPacket, self.binding.ItemStackRequestPacket, self.binding.ContainerClosePacket,
                ])
                self.assertIsNone(bot.open_window)
                self.assertEqual((bot.inventory_slots[2].id, bot.inventory_slots[12].id), (0, 1201))

    async def test_hands_use_a_known_empty_slot(self):
        bot = await self.connect()
        self.inventory_slot(0, 1200)
        self.block(DIRT)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(None, None, 1))
        self.assertIsNone(await bot.equip_harvest_tool(POSITION))
        self.assertEqual(self.stream.sent, [])
        self.inventory_slot(3, 0)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(3, None, 1))
        self.assertEqual([int(packet.selected_slot) for packet in self.stream.sent], [3])
        self.assertEqual(bot.inventory_slots[0].id, 1200)

    async def test_hands_skip_an_empty_slot_disproved_by_own_equipment(self):
        bot = await self.connect()
        self.block(OAK_LOG)
        for slot in range(36):
            self.inventory_slot(slot, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.inventory_slot(7, 0)
        self.equipment(7, bot.inventory_slots[0])

        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(None, None, 1))
        self.assertIsNone(await bot.equip_harvest_tool(POSITION))
        self.assertEqual(self.stream.sent, [])

        self.inventory_slot(8, 0)
        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(8, None, 1))
        notice, = self.stream.sent
        self.assertEqual((notice.selected_slot, notice.item.id), (8, 0))

        self.inventory_slot(8, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
        self.inventory_slot(7, 0)
        self.stream.sent.clear()
        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(7, None, 1))
        notice, = self.stream.sent
        self.assertEqual((notice.selected_slot, notice.item.id), (7, 0))

    async def test_empty_hotbar_slot_must_still_agree_with_equipment_at_write(self):
        for operation in ("select bare hands", "move axe"):
            with self.subTest(operation=operation):
                bot = await self.connect(native_writes=True)
                self.block(OAK_LOG)
                for slot in range(9):
                    self.inventory_slot(slot, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
                self.inventory_slot(7, 0)
                if operation == "move axe":
                    self.inventory_slot(12, 1204, user_data=EMPTY_USER_DATA)
                    self.open_window(self.binding.ContainerType.INVENTORY, 2)
                    expected_packet = self.binding.ItemStackRequestPacket
                    error = "inventory slot 7 changed before harvest tool transfer"
                else:
                    expected_packet = self.binding.MobEquipmentPacket
                    error = "harvest equipment in slot 7 changed before selection"
                send = self.stream.send

                async def observe_at_transport(packet, **kwargs):
                    self.assertIsInstance(packet, expected_packet)
                    self.equipment(7, bot.inventory_slots[0])
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", observe_at_transport):
                    with self.assertRaisesRegex(RuntimeError, error):
                        await bot.equip_harvest_tool(POSITION)
                self.assertEqual(self.stream.sent, [])
                self.assertEqual(bot.inventory_slots[7].id, 0)
                if operation == "move axe":
                    self.inventory_slot(8, 0)
                    self.reply_to_transfers(bot, "SUCCESS")
                    self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(8, "minecraft:iron_axe", 6))
                    transfer, notice = self.stream.sent
                    action, = transfer.requests[0].actions
                    self.assertEqual((action.source.slot, action.destination.slot, notice.selected_slot), (12, 8, 8))
                await bot.close()

    async def test_harvest_swap_rechecks_only_its_endpoints_at_write(self):
        for change in ("destination equipment", "source inventory", "unrelated inventory"):
            with self.subTest(change=change):
                bot = await self.connect(native_writes=True)
                b = self.binding
                self.block(OAK_LOG)
                for slot in range(36):
                    self.inventory_slot(slot, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA)
                self.inventory_slot(12, 1204, user_data=EMPTY_USER_DATA)
                self.equipment(4, bot.inventory_slots[4])
                self.open_window(b.ContainerType.INVENTORY, 2)
                self.reply_to_transfers(bot, "SUCCESS")
                send = self.stream.send

                async def observe_at_transport(packet, **kwargs):
                    if isinstance(packet, b.ItemStackRequestPacket):
                        if change == "destination equipment":
                            self.equipment(4)
                        elif change == "source inventory":
                            self.inventory_slot(12, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA, net_id=555)
                        else:
                            self.inventory_slot(35, COBBLESTONE_ITEM, 64, user_data=EMPTY_USER_DATA, net_id=-1)
                    await send(packet, **kwargs)

                with patch.object(self.stream, "send", observe_at_transport):
                    if change == "unrelated inventory":
                        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(4, "minecraft:iron_axe", 6))
                        transfer, notice = self.stream.sent
                        action, = transfer.requests[0].actions
                        self.assertIsInstance(action, b.ItemStackRequestCereal.SwapActionData)
                        self.assertEqual((action.source.slot, action.source.net_id_variant,
                                          action.destination.slot, action.destination.net_id_variant), (12, 112, 4, 104))
                        self.assertEqual((notice.selected_slot, notice.item.id), (4, 1204))
                    else:
                        with self.assertRaises(RuntimeError) as failure:
                            await bot.equip_harvest_tool(POSITION)
                        self.assertEqual([type(packet).__name__ for packet in self.stream.sent], [])
                        slot = 4 if change == "destination equipment" else 12
                        self.assertIn(f"inventory slot {slot} changed before harvest tool transfer", str(failure.exception))
                await bot.close()

    async def test_hands_can_stow_the_selected_stack(self):
        bot = await self.connect()
        self.inventory_slot(0, 1200)
        self.inventory_slot(12, 0)
        self.block(DIRT)
        self.reply_to_transfers(bot, "SUCCESS")
        self.assertEqual(await bot.equip_harvest_tool(POSITION), HarvestTool(0, None, 1))
        self.assertEqual((bot.inventory_slots[0].id, bot.inventory_slots[12].id), (0, 1200))

    async def test_uses_speed_data_for_other_tool_types_and_state_kinds(self):
        bot = await self.connect()
        for slot, item_id in enumerate((1202, 1203, 1204)):
            self.inventory_slot(slot, item_id)
        for runtime_id, expected in (
            (DIRT, HarvestTool(0, "minecraft:golden_shovel", 12)),
            (0x3EE83EB2, HarvestTool(1, "minecraft:shears", 15)),  # Oak leaves with byte states.
            (0xF253CAD8, HarvestTool(2, "minecraft:iron_axe", 6)),  # Oak log with string state.
            (WEB, HarvestTool(1, "minecraft:shears", 15)),  # Web requires a tool.
        ):
            self.block(runtime_id)
            self.assertEqual(bot.best_harvest_tool(POSITION), expected)

    async def test_unknown_and_unbreakable_blocks_have_no_candidate(self):
        bot = await self.connect()
        self.inventory_slot(0, 1201)
        self.assertIsNone(bot.best_harvest_tool(POSITION))
        for runtime_id in (10, 0xFFFFFFFE, 0xF5AC7CFB, 0xDBF44120):
            with self.subTest(runtime_id=runtime_id):
                self.block(runtime_id)
                self.assertIsNone(bot.best_harvest_tool(POSITION))
                self.assertIsNone(await bot.equip_harvest_tool(POSITION))
                self.assertIsNone(bot.best_harvest_tool(POSITION, require_harvest=False))
                self.assertIsNone(await bot.equip_harvest_tool(POSITION, require_harvest=False))
        self.assertEqual(self.stream.sent, [])

    async def test_vanilla_palette_rejects_unknown_and_custom_registries(self):
        bot = await self.connect(hashed=False)
        self.inventory_slot(0, 1201)
        self.block(10489)
        self.assertEqual(bot.best_harvest_tool(POSITION), HarvestTool(0, "minecraft:iron_pickaxe", 6))
        self.block(11244)  # The vanilla unknown block placeholder.
        self.assertIsNone(bot.best_harvest_tool(POSITION))
        bot = await self.connect(hashed=False, custom=True)
        self.inventory_slot(0, 1201)
        self.block(10489)
        self.assertIsNone(bot.best_harvest_tool(POSITION))

    async def test_other_protocols_have_no_harvest_catalog(self):
        bot = await self.connect(protocol=2193)
        self.inventory_slot(0, 1201)
        self.block(DIAMOND_ORE)
        self.assertIsNone(bot.best_harvest_tool(POSITION))
        self.assertIsNone(await bot.equip_harvest_tool(POSITION))
        self.assertEqual(self.stream.sent, [])
