"""Public mining-face geometry and queued START contracts."""

import asyncio
from dataclasses import FrozenInstanceError
from math import cos, dist, radians, sin
import unittest
from unittest.mock import patch

from endpilot import Bot, MiningAborted, MiningFaceResult, MiningFaceUnavailable, SessionEnd
from endpilot.block_raycast import trace_blocks
from endpilot.blocks import Blocks, BlockUpdate, HASHED_AIR_RUNTIME_ID, HASHED_UNKNOWN_RUNTIME_ID, MiningTarget
from endpilot.creative_inventory import CreativeInventory
from endpilot.harvest import HarvestTools
from endpilot.inventory import Inventory
from endpilot.item_registry import ItemRegistrySnapshot
from endpilot.login import JoinSession, _SessionEndState
from endpilot.movement import Movement
from endpilot.player_state import PlayerState

from test_blocks import PacketStream
from test_harvest import DIAMOND_ORE
from test_subchunks import solid_sub_chunk


TARGET = (8, 100, 8)
WALL = (6, 100, 8)
HELD = (5, 100, 9)
STONE = 0x80310E21
BOTTOM_OAK_SLAB = 2747170404
EDGE_EYE = (3.679967880249023, 100.62001037597656, 9.80350399017334)
EDGE_POINT = (8, 100.25, 8.75)
EDGE_SCREEN = (5, 100, 9)
KELP = 3657091594
OLDER_KELP = 3595616771
WATER_SOURCE = 1211861802
FLOWING_WATER = 62776960
ICE = 107547877
DIRT = 2186211206
OBSIDIAN = 2781850042
DIAMOND_SWORD = 731


class MiningFaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("MiningFace", protocol=2225)
        self.stream = PacketStream(self.bot.protocol)
        self.b = self.bot.protocol.binding
        self.movement = Movement(self.stream, 7)
        self.inventory = Inventory(self.stream, 7)
        self.blocks = Blocks(self.stream, self.movement, self.inventory, hashed_runtime_ids=True)
        self.bot._movement = self.movement
        self.bot._blocks = self.blocks
        self.bot._harvest_tools = HarvestTools(self.blocks, self.inventory, None, {1201: "minecraft:iron_pickaxe"})
        self.addCleanup(self.inventory.close)
        self.addCleanup(self.blocks.close)
        self.addCleanup(self.stream.subscribe_raw(self.movement._on_packet))
        self.blocks.start()

    def emit(self, packet):
        self.stream.emit(self.bot.protocol.encode(packet))

    def block(self, position, runtime_id=DIAMOND_ORE, *, layer=0):
        x, y, z = position
        self.emit(self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id, layer=layer))

    def eye(self, x=4.5, y=100.5, z=8.5, *, on_ground=True):
        self.emit(self.b.MovePlayerPacket(player_id=7, pos=self.b.Vec3(x=x, y=y, z=z), on_ground=on_ground))

    def air(self, column=0, *, dimension=0, section=6):
        b = self.b
        self.emit(b.SubChunkPacket(
            dimension_type=dimension, center_pos=b.SubChunkPos(x=column, y=section, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))

    def scene(self, *, x=4.5, y=100.5, z=8.5):
        self.eye(x=x, y=y, z=z)
        self.air()
        self.block(TARGET)

    def provide_iron_pickaxe(self):
        b = self.b
        self.emit(b.InventorySlotPacket(
            inventory_id=b.ContainerID.INVENTORY, slot=0,
            item=b.SerializedNetworkItemStackDescriptor(id=1201, stack_size=1, net_id_variant=10),
        ))

    def confirm_break_on_start(self):
        send = self.stream.send

        async def accept(packet, **kwargs):
            await send(packet, **kwargs)
            for action in packet.player_block_actions or ():
                if action.player_action_type.name == "START_DESTROY_BLOCK":
                    self.block((action.pos.x, action.pos.y, action.pos.z), HASHED_AIR_RUNTIME_ID)

        self.stream.send = accept

    def capture_mining_starts(self):
        starts = asyncio.Queue()
        send = self.stream.send

        async def capture(packet, **kwargs):
            await send(packet, **kwargs)
            for action in packet.player_block_actions or ():
                if action.player_action_type.name == "START_DESTROY_BLOCK":
                    starts.put_nowait((action.pos.x, action.pos.y, action.pos.z))

        self.stream.send = capture
        return starts

    def publish_mining_column(self, x):
        b = self.b
        self.emit(b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=x, y=100, z=8), radius=15))

    def replace_and_restore_mining_target(self, kind):
        if kind == "unload":
            self.publish_mining_column(1000)
            self.assertIsNone(self.bot.observed_block(TARGET))
            self.publish_mining_column(8)
            self.block(TARGET, KELP)
            return

        b = self.b
        sections = [solid_sub_chunk(runtime_id) for runtime_id in (OLDER_KELP, KELP)]
        if kind == "subchunk":
            packet = b.SubChunkPacket(
                dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
                sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                    sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                    result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS, serialized_sub_chunk=data,
                ) for data in sections],
            )
        else:
            packet = b.LevelChunkPacket(
                pos=b.ChunkPos(x=0, z=0), dimension_id=0, sub_chunks_count=len(sections),
                serialized_chunk=b"".join(sections),
            )
        received = []
        remove = self.bot.subscribe_column_coverage(
            lambda _: received.append(self.bot.observed_block(TARGET).runtime_id),
        )
        try:
            self.emit(packet)
            self.assertEqual(received, [OLDER_KELP])
        finally:
            remove()

    def enable_preflight(self, *, on_game_mode=None):
        b = self.b
        self.bot._session_end_state = _SessionEndState()
        self.bot._creative = CreativeInventory(self.stream, self.inventory, None, 9, {}, (
            b.StartGamePacket(entity_game_type=b.GameType.SURVIVAL),
        ), on_game_mode=on_game_mode)
        self.addCleanup(self.bot._creative.close)

    def enable_creative_preflight(self):
        self.bot._inventory = self.inventory
        self.bot._player_state = PlayerState(self.stream, 7, unique_id=9)
        self.addCleanup(self.bot._player_state.close)
        self.enable_preflight(on_game_mode=self.bot._player_state._observe_game_mode)
        self.bot._session = JoinSession(self.stream, None, "127.0.0.1")
        self.bot._session.item_registry = ItemRegistrySnapshot({DIAMOND_SWORD: "minecraft:diamond_sword"})
        self.emit(self.b.SetPlayerGameTypePacket(player_game_type=self.b.GameType.CREATIVE))

    def mining_abilities(self, *layers, player=9):
        data = self.b.SerializedAbilitiesData
        self.emit(self.b.UpdateAbilitiesPacket(data=data(target_player=player, layers=[data.SerializedLayer(
            serialized_layer=getattr(data.SerializedAbilitiesLayer, layer), abilities_set=defined, ability_values=values,
        ) for layer, defined, values in layers])))

    def creative_hand_slot(self, item_id=0):
        b = self.b
        stack = b.SerializedNetworkItemStackDescriptor(
            id=item_id, stack_size=1 if item_id else 0, net_id_variant=10 if item_id else None,
            user_data_buffer=bytes(10) if item_id else b"",
        )
        self.emit(b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=0, item=stack))

    def creative_player_pose(self, *, low_flags=0, size=(.6, 1.8), player=7):
        b = self.b
        width, height = size
        self.emit(b.SetActorDataPacket(id=player, packed_items=b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=low_flags)),
            b.DataItemEntry(id=92, payload=b.DataItemInt64Payload(value=0)),
            b.DataItemEntry(id=b.ActorDataIDs.COLLISION_BOX,
                            payload=b.DataItemVec3Payload(value=b.Vec3(x=width, y=height))),
        ])))

    async def prepare_creative_dirt(self, *, x=4.5):
        self.enable_creative_preflight()
        self.scene(x=x)
        self.block(TARGET, DIRT)
        self.creative_hand_slot()
        await self.bot.select_hotbar(0)
        mine = 1 << int(self.b.AbilitiesIndex.MINE)
        flying = 1 << int(self.b.AbilitiesIndex.FLYING)
        self.mining_abilities(("BASE", mine | flying, mine))

    async def test_automatic_mining_after_a_sprint_jump_uses_the_settled_input_origin(self):
        self.enable_preflight()
        self.scene()
        await self.bot.set_sprinting(True)
        await self.bot.jump_forward(1)
        for _ in range(12):
            await self.movement._send_input(False)
        self.assertNotEqual(self.stream.sent[-2].pos.z, self.stream.sent[-1].pos.z)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        with self.assertRaisesRegex(MiningFaceUnavailable, "unknown"):
            await self.bot.mine_block(TARGET, face=None)
        for _ in range(32):
            await self.movement._send_input(False)
        self.assertEqual(self.stream.sent[-2].pos, self.stream.sent[-1].pos)
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.confirm_break_on_start()
        update = await self.bot.mine_block(TARGET, face=None)
        self.assertEqual(update, BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))

    async def test_read_only_geometry_and_auto_start_with_empty_hand_and_iron_pickaxe(self):
        self.enable_preflight()
        self.scene()
        self.confirm_break_on_start()
        expected = MiningFaceResult("hit", 0, TARGET, 4, (0.0, 0.5, 0.5), 3.5)
        for with_iron in (False, True):
            with self.subTest(iron_pickaxe=with_iron):
                self.block(TARGET)
                if with_iron:
                    self.provide_iron_pickaxe()
                tool = self.bot.best_harvest_tool(TARGET)
                self.assertEqual(tool.item_name if tool else None, "minecraft:iron_pickaxe" if with_iron else None)
                await self.bot.set_rotation(13, 28)
                sent = len(self.stream.sent)
                face = self.bot.mining_face(TARGET)
                self.assertEqual(face, expected)
                self.assertIs(self.bot.can_mine_block(TARGET), True)
                self.assertIsNone(self.bot.mining_target)
                self.assertEqual((self.bot.rotation, len(self.stream.sent)), ((13, 28), sent))
                with self.assertRaises(FrozenInstanceError):
                    face.face = 5

                self.assertEqual(await self.bot.mine_block(TARGET, face=None),
                                 BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
                start, stop = self.stream.sent[sent:]
                action, = start.player_block_actions
                self.assertEqual((action.player_action_type.name, action.facing), ("START_DESTROY_BLOCK", 4))
                self.assertEqual((action.pos.x, action.pos.y, action.pos.z), TARGET)
                self.assertEqual((start.pos.x, start.pos.y, start.pos.z), (4.5, 100.5, 8.5))
                self.assertEqual((start.move.x, start.move.y, start.rot.y), (0, 0, -90))
                abort, release = stop.player_block_actions
                self.assertEqual((abort.player_action_type.name, release.player_action_type.name),
                                 ("ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"))
                self.assertEqual((abort.pos.x, abort.pos.y, abort.pos.z), TARGET)

    async def test_replacement_samples_a_face_without_aiming_before_the_old_release(self):
        self.scene()
        self.block(HELD, STONE)
        await self.bot.set_rotation(13, 28)
        started, released, finish_release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_send = self.stream.send

        async def send(packet, **kwargs):
            await original_send(packet, **kwargs)
            if len(self.stream.sent) == 1:
                started.set()
            elif len(self.stream.sent) == 2:
                released.set()
                await finish_release.wait()
            elif len(self.stream.sent) == 3:
                self.block(TARGET, HASHED_AIR_RUNTIME_ID)

        self.stream.send = send
        first = asyncio.create_task(self.bot.mine_block(HELD, face=4))
        replacing = None
        async with asyncio.timeout(3):
            try:
                await started.wait()
                self.block(WALL, STONE)
                with self.assertRaises(MiningFaceUnavailable):
                    await self.bot.mine_block(TARGET, face=None, replace_current=True)
                self.assertEqual(self.bot.mining_target, MiningTarget(HELD, 4))
                self.assertEqual((len(self.stream.sent), self.bot.rotation), (1, (13, 28)))
                self.block(WALL, HASHED_AIR_RUNTIME_ID)
                replacing = asyncio.create_task(self.bot.mine_block(TARGET, face=None, replace_current=True))
                await released.wait()
                self.assertEqual((len(self.stream.sent), self.bot.rotation), (2, (13, 28)))
                finish_release.set()
                with self.assertRaises(MiningAborted):
                    await first
                self.assertEqual(await replacing, BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
                start = self.stream.sent[2]
                action, = start.player_block_actions
                self.assertEqual((action.player_action_type.name, action.facing), ("START_DESTROY_BLOCK", 4))
                self.assertEqual((action.pos.x, action.pos.y, action.pos.z), TARGET)
                self.assertEqual((start.rot.x, start.rot.y), (0, -90))
            finally:
                finish_release.set()
                tasks = (first,) if replacing is None else (first, replacing)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_half_slab_covers_five_samples_but_leaves_an_unsampled_gap(self):
        self.enable_preflight()
        self.scene(y=100.15)
        self.block(WALL, BOTTOM_OAK_SLAB)
        sample = self.bot.mining_face(TARGET)
        self.assertEqual(sample, MiningFaceResult("no_sample", 0, TARGET))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        actual = self.bot.raycast_block_towards((8, 100.99, 8.5), max_distance=4.5)
        self.assertEqual((actual.status, actual.position, actual.face), ("hit", TARGET, 4))
        with self.assertRaises(MiningFaceUnavailable) as rejected:
            await self.bot.mine_block(TARGET, face=None)
        self.assertEqual(rejected.exception.status, "no_sample")
        self.assertEqual(self.stream.sent, [])

        self.block(WALL, STONE)
        self.assertEqual(self.bot.mining_face(TARGET), MiningFaceResult("excluded", 0, TARGET))
        self.assertIs(self.bot.can_mine_block(TARGET), False)

    async def test_preflight_cannot_confirm_a_coarse_hit_that_rounds_out_of_reach(self):
        self.enable_preflight()
        self.scene(x=4.0, y=99.75, z=6.25)
        await self.bot.set_rotation(13, 28)
        self.assertEqual(self.bot.mining_face(TARGET), MiningFaceResult("hit", 0, TARGET, 4, (0, .25, .25), 4.5))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        with self.assertRaises(MiningFaceUnavailable) as rejected:
            await self.bot.mine_block(TARGET, face=None)
        self.assertEqual(rejected.exception.status, "no_sample")
        self.assertEqual((self.stream.sent, self.bot.rotation, self.bot.mining_target), ([], (13, 28), None))

    async def test_preflight_classifies_vanilla_targets_under_both_numberings(self):
        self.enable_preflight()
        targets = (
            (10489, DIAMOND_ORE, True),     # Diamond ore is still mineable by hand.
            (3317, STONE, True),
            (6797, 0x67D16E2E, True),     # Cobblestone and glass were broken on stock BDS.
            (17896, 0x374B17D2, True),
            (20924, 0x8F7D447A, True),    # The camera was broken in the calibration survey.
            (11829, 0x36373C80, True),    # Stock survival broke age=0 frosted ice into water.
            (11830, 0x328D3479, None),    # The age=1 permutation has no break receipt.
            (19770, 0xF5AC7CFB, False),    # Bedrock has negative hardness and a visible outline.
            (18894, HASHED_AIR_RUNTIME_ID, False),
            (14122, 0x483B8B2A, False),    # Water and lava have positive palette hardness.
            (11899, 0x0013DE79, False),
            (8773, 0xA4D5CCB6, False),
            (20727, 0x0D7E230B, False),
            (11244, HASHED_UNKNOWN_RUNTIME_ID, None),
            (20096, 0x326E2EBD, None),    # The bounded stock sessions left allow and deny intact.
            (14827, 0xA56CB017, None),
            (12763, 0x361DD750, None),     # Border block has a speed bonus and an outline.
            (0x12345678, 0x12345678, None),
        )
        self.eye()
        for hashed in (True, False):
            self.blocks.hashed_runtime_ids = hashed
            self.air()
            empty = (7, 100, 8)
            self.assertIs(self.bot.can_mine_block(empty), False)
            for palette_id, hash_id, expected in targets:
                with self.subTest(hashed=hashed, palette_id=palette_id):
                    self.block(TARGET, hash_id if hashed else palette_id)
                    self.assertIs(self.bot.can_mine_block(TARGET), expected)
        self.assertEqual(self.stream.sent, [])

    async def test_preflight_requires_an_observed_permutation_within_the_same_block_name(self):
        self.enable_preflight()
        self.air()
        self.block(TARGET, 0xF253CAD8)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        for hashed, vertical, horizontal, screen, air in (
            (True, 0x313A7E23, 0xF253CAD8, STONE, HASHED_AIR_RUNTIME_ID),
            (False, 1899, 1900, 3317, 18894),
        ):
            with self.subTest(hashed=hashed):
                self.blocks.hashed_runtime_ids = hashed
                self.eye()
                self.air()
                self.block(TARGET, vertical)
                self.assertEqual(self.bot.observed_block_state(TARGET).properties, {"pillar_axis": "y"})
                self.assertIs(self.bot.can_mine_block(TARGET), True)
                self.block(TARGET, horizontal)
                self.assertEqual(self.bot.observed_block_state(TARGET).properties, {"pillar_axis": "x"})
                self.assertEqual(self.bot.mining_face(TARGET).status, "hit")
                self.assertIsNone(self.bot.can_mine_block(TARGET))

                self.block(WALL, screen)
                self.assertEqual(self.bot.mining_face(TARGET).status, "excluded")
                self.assertIs(self.bot.can_mine_block(TARGET), False)
                self.block(WALL, air)

                self.eye(x=3.25)
                self.assertEqual(self.bot.mining_face(TARGET).status, "excluded")
                self.assertIs(self.bot.can_mine_block(TARGET), False)
                self.eye()
                self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.assertEqual(self.stream.sent, [])

    async def test_preflight_uses_current_primary_observations_and_exact_exclusion(self):
        self.enable_preflight()
        self.eye()
        self.block(TARGET, layer=1)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.air()
        self.block(TARGET, layer=1)
        self.assertIs(self.bot.can_mine_block(TARGET), False)
        self.block(TARGET)
        self.eye(x=3.25)
        self.assertIs(self.bot.can_mine_block(TARGET), False)
        self.eye()
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.emit(self.b.ChangeDimensionPacket(dimension_id=1))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.eye()
        self.air(dimension=1)
        self.block(TARGET)
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.assertEqual(self.stream.sent, [])

    async def test_preflight_requires_live_survival_and_a_verified_protocol_palette(self):
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.assertIsNone(Bot("Unjoined", protocol=2225).can_mine_block(TARGET))
        self.enable_preflight()
        self.scene()
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        for mode in (self.b.GameType.CREATIVE, self.b.GameType.ADVENTURE, self.b.GameType.UNDEFINED):
            self.emit(self.b.SetPlayerGameTypePacket(player_game_type=mode))
            self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.emit(self.b.SetPlayerGameTypePacket(player_game_type=self.b.GameType.SURVIVAL))
        for hashed, runtime_id in ((True, DIAMOND_ORE), (True, HASHED_AIR_RUNTIME_ID), (False, 10489), (False, 18894)):
            with patch.object(self.blocks, "_custom_blocks", True), patch.object(self.blocks, "hashed_runtime_ids", hashed):
                self.block(TARGET, runtime_id)
                self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.block(TARGET)
        with patch.object(self.blocks, "_protocol", 944):
            self.assertIsNone(self.bot.can_mine_block(TARGET))
        with patch.object(self.stream, "_reader_end_result", return_value=(True, None)):
            self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.bot._session_end_state.finish(SessionEnd("local_close"))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.assertEqual(self.stream.sent, [])

    async def test_creative_preflight_uses_only_supported_primary_states_and_encodable_faces(self):
        self.enable_creative_preflight()
        mine = 1 << int(self.b.AbilitiesIndex.MINE)
        flying = 1 << int(self.b.AbilitiesIndex.FLYING)
        self.mining_abilities(("BASE", mine | flying, mine))
        self.creative_hand_slot()
        await self.bot.select_hotbar(0)
        await self.bot.set_rotation(13, 28)
        sent = len(self.stream.sent)
        for hashed, dirt, obsidian, bedrock in (
            (True, DIRT, OBSIDIAN, 0xF5AC7CFB),
            (False, 14825, 2587, 19770),
        ):
            with self.subTest(hashed=hashed):
                self.blocks.hashed_runtime_ids = hashed
                self.eye(x=3.6)
                self.creative_player_pose()
                self.block(TARGET, dirt, layer=1)
                self.assertIsNone(self.bot.can_mine_block(TARGET))
                self.air()
                self.assertIs(self.bot.can_mine_block(TARGET), False)
                self.block(TARGET, dirt)
                self.assertIs(self.bot.can_mine_block(TARGET), True)
                self.block(TARGET, obsidian)
                self.assertIs(self.bot.can_mine_block(TARGET), True)
                self.block(TARGET, bedrock)
                self.assertIsNone(self.bot.can_mine_block(TARGET))
                self.block(TARGET, dirt)
                self.eye(x=3.25)
                self.assertIsNone(self.bot.can_mine_block(TARGET))
                self.eye(x=3.6)
                self.block(WALL, dirt)
                self.assertIsNone(self.bot.can_mine_block(TARGET))
                self.emit(self.b.ChangeDimensionPacket(dimension_id=0))
        self.assertEqual((len(self.stream.sent), self.bot.rotation, self.bot.mining_target), (sent, (13, 28), None))

    async def test_creative_preflight_requires_own_effective_mine_permission_and_a_confirmed_hand(self):
        self.enable_creative_preflight()
        self.scene()
        self.creative_player_pose()
        self.block(TARGET, DIRT)
        mine = 1 << int(self.b.AbilitiesIndex.MINE)
        flying = 1 << int(self.b.AbilitiesIndex.FLYING)
        self.mining_abilities(("BASE", mine | flying, mine), player=20)
        self.creative_hand_slot()
        await self.bot.select_hotbar(0)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.mining_abilities(("BASE", flying, mine))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.mining_abilities(("COMMANDS", mine, 0), ("BASE", mine | flying, mine))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.mining_abilities(("COMMANDS", mine, mine), ("BASE", mine | flying, 0))
        self.assertIs(self.bot.can_mine_block(TARGET), True)

        self.creative_hand_slot(DIAMOND_SWORD)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        await self.bot.select_hotbar(0)
        sent = len(self.stream.sent)
        self.assertIs(self.bot.can_mine_block(TARGET), False)
        self.eye(x=3.25)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.eye()
        self.block(TARGET, OBSIDIAN)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.block(TARGET, DIRT)
        self.creative_hand_slot()
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.assertEqual(len(self.stream.sent), sent)
        await self.bot.select_hotbar(0)
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.creative_hand_slot(318)  # The session registry does not identify this item.
        await self.bot.select_hotbar(0)
        self.assertIsNone(self.bot.can_mine_block(TARGET))

    async def test_creative_preflight_requires_dry_grounded_stance(self):
        await self.prepare_creative_dirt()
        mine = 1 << int(self.b.AbilitiesIndex.MINE)
        flying = 1 << int(self.b.AbilitiesIndex.FLYING)
        sent = len(self.stream.sent)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.creative_player_pose()
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        for unresolved in (WATER_SOURCE, 0xA4D5CCB6, HASHED_UNKNOWN_RUNTIME_ID):
            self.block((4, 100, 8), unresolved, layer=1)
            self.assertEqual(self.bot.mining_face(TARGET).status, "hit")
            self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.block((4, 100, 8), HASHED_AIR_RUNTIME_ID, layer=1)
        b = self.b
        for flags in (1 << int(b.ActorFlags.SWIMMING), 0):
            self.creative_player_pose(low_flags=flags)
            self.assertIs(self.bot.can_mine_block(TARGET), None if flags else True)
        self.eye(on_ground=False)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.eye()
        self.mining_abilities(("BASE", mine | flying, mine | flying))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.mining_abilities(("BASE", mine, mine))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.mining_abilities(("BASE", mine | flying, mine))
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        player = self.bot._player_state
        _, revision = player.flight_target(require_permission=False)
        player.flight_submitted(True, revision)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.mining_abilities(("BASE", mine | flying, mine))
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.emit(b.SetPlayerGameTypePacket(player_game_type=b.GameType.SURVIVAL))
        self.emit(b.SetPlayerGameTypePacket(player_game_type=b.GameType.CREATIVE))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.mining_abilities(("BASE", mine | flying, mine))
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.assertEqual(len(self.stream.sent), sent)

    async def test_creative_preflight_waits_for_own_standing_after_sneak_release(self):
        await self.prepare_creative_dirt()
        self.creative_player_pose()
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        await self.bot.set_sneaking(True)
        self.creative_player_pose(low_flags=1 << int(self.b.ActorFlags.SNEAKING))
        await self.bot.set_sneaking(False)
        self.assertFalse(self.bot.movement_state.sneaking)
        self.assertEqual(self.bot.mining_face(TARGET).status, "hit")
        sent = len(self.stream.sent)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.creative_player_pose(player=20)
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.creative_player_pose()
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.assertEqual(len(self.stream.sent), sent)

    async def test_creative_preflight_checks_both_layers_of_the_observed_body_footprint(self):
        await self.prepare_creative_dirt(x=4.9)
        self.creative_player_pose()
        sent = len(self.stream.sent)
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        neighbor = (5, 99, 8)
        for layer in (0, 1):
            with self.subTest(layer=layer):
                self.block(neighbor, WATER_SOURCE, layer=layer)
                self.assertEqual(self.bot.mining_face(TARGET).status, "hit")
                self.assertIsNone(self.bot.can_mine_block(TARGET))
                self.block(neighbor, HASHED_UNKNOWN_RUNTIME_ID, layer=layer)
                self.assertIsNone(self.bot.can_mine_block(TARGET))
                self.block(neighbor, HASHED_AIR_RUNTIME_ID, layer=layer)
                self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.creative_player_pose(size=(0, 1.8))
        self.assertIsNone(self.bot.can_mine_block(TARGET))
        self.creative_player_pose()
        self.assertIs(self.bot.can_mine_block(TARGET), True)
        self.assertEqual(len(self.stream.sent), sent)

    async def test_creative_preflight_accepts_the_encoded_standing_floor_plane(self):
        await self.prepare_creative_dirt(x=4.9)
        self.creative_player_pose()
        sent = len(self.stream.sent)
        for level, eye_y in ((220, 221.62001037597656), (260, 261.62)):
            with self.subTest(level=level):
                target = (8, level + 1, 8)
                self.air(section=(level - 1) >> 4)
                self.block((4, level - 1, 8), STONE)
                self.block((5, level - 1, 8), STONE)
                self.block(target, DIRT)
                self.eye(x=4.9, y=eye_y)
                self.assertEqual(self.bot.mining_face(target).status, "hit")
                self.assertIs(self.bot.can_mine_block(target), True)
        self.assertEqual(self.bot.position[1], 261.6199951171875)

        self.block((4, 259, 8), HASHED_AIR_RUNTIME_ID)
        self.block((5, 259, 8), HASHED_AIR_RUNTIME_ID)
        self.block((5, 259, 8), WATER_SOURCE, layer=1)
        self.assertIs(self.bot.can_mine_block(target), True)
        # This position is distinct on the wire and overlaps the lower cell.
        self.eye(x=4.9, y=261.62 - .00006)
        self.assertEqual(self.bot.mining_face(target).status, "hit")
        self.assertIsNone(self.bot.can_mine_block(target))
        self.block((5, 259, 8), HASHED_AIR_RUNTIME_ID, layer=1)
        self.assertIs(self.bot.can_mine_block(target), True)
        self.assertEqual(len(self.stream.sent), sent)

    async def test_preflight_validates_coordinates_and_keeps_a_held_mining_target(self):
        self.enable_preflight()
        self.scene()
        self.block(HELD, STONE)
        await self.bot.start_mining(HELD, face=4)
        await self.bot.set_rotation(13, 28)
        before = len(self.stream.sent)
        self.assertIs(self.bot.can_mine_block(iter(TARGET)), True)
        for position in ((8, 100), (8, 100, 8, 8), (8, 100, 8.0), (True, 100, 8)):
            with self.assertRaisesRegex(ValueError, "three integer coordinates"):
                self.bot.can_mine_block(position)
        self.assertEqual((len(self.stream.sent), self.bot.rotation, self.bot.mining_target),
                         (before, (13, 28), MiningTarget(HELD, 4)))

    async def test_unknown_air_and_whole_box_distance(self):
        self.enable_preflight()
        self.eye()
        self.assertEqual(self.bot.mining_face(TARGET), MiningFaceResult("unknown", 0, TARGET))
        self.scene(x=3.5)
        self.assertEqual(self.bot.mining_face(TARGET).distance, 4.5)
        self.eye(x=3.25)
        self.assertEqual(self.bot.mining_face(TARGET), MiningFaceResult("excluded", 0, TARGET))
        self.block(TARGET, HASHED_AIR_RUNTIME_ID)
        self.assertEqual(self.bot.mining_face(TARGET), MiningFaceResult("excluded", 0, TARGET))
        self.eye(x=14.5)
        other = (17, 100, 8)
        self.block(other)
        self.assertEqual(self.bot.mining_face(other), MiningFaceResult("unknown", 0, other))
        self.assertIsNone(self.bot.can_mine_block(other))
        self.assertEqual(self.stream.sent, [])

    async def test_replacement_while_queued_does_not_release_another_target(self):
        self.scene()
        self.block(HELD, STONE)
        held = MiningTarget(HELD, 4)
        await self.bot.start_mining(HELD, face=4)
        for lock in (self.blocks._mining_lock, self.movement._action_lock):
            with self.subTest(lock=lock):
                self.block(TARGET)
                frames = len(self.stream.sent)
                async with lock:
                    waiting = asyncio.create_task(self.bot.mine_block(TARGET, face=None))
                    await asyncio.sleep(0)
                    self.assertFalse(waiting.done())
                    self.block(TARGET, STONE)
                with self.assertRaises(MiningFaceUnavailable) as rejected:
                    await waiting
                self.assertEqual(rejected.exception.status, "target_changed")
                self.assertEqual((self.bot.mining_target, len(self.stream.sent)), (held, frames))

    async def test_occlusion_before_start_and_cancellation_preserve_aim_and_holder(self):
        self.scene()
        self.block(HELD, STONE)
        await self.bot.start_mining(HELD, face=4)
        held = self.bot.mining_target
        await self.bot.set_rotation(13, 28)
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.block(WALL, HASHED_AIR_RUNTIME_ID)
                frames = len(self.stream.sent)
                async with self.movement._action_lock:
                    waiting = asyncio.create_task(self.bot.mine_block(TARGET, face=None))
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    self.assertFalse(waiting.done())
                    if cancel:
                        waiting.cancel()
                    else:
                        self.block(WALL, STONE)
                if cancel:
                    with self.assertRaises(asyncio.CancelledError):
                        await waiting
                else:
                    with self.assertRaises(MiningFaceUnavailable) as rejected:
                        await waiting
                    self.assertEqual(rejected.exception.status, "no_sample")
                self.assertEqual((self.bot.rotation, len(self.stream.sent), self.bot.mining_target),
                                 ((13, 28), frames, held))

    async def test_default_and_explicit_mining_faces_do_not_aim_automatically(self):
        self.scene()
        self.confirm_break_on_start()
        await self.bot.set_rotation(10, 15)
        for options, facing in (({}, 1), ({"face": 3}, 3)):
            self.block(TARGET)
            sent = len(self.stream.sent)
            await self.bot.mine_block(TARGET, **options)
            action, = self.stream.sent[sent].player_block_actions
            self.assertEqual((action.facing, self.bot.rotation), (facing, (10, 15)))

    async def test_source_water_receipt_ignores_other_position_and_extra_layer(self):
        self.scene()
        self.block(TARGET, ICE)
        starts = self.capture_mining_starts()
        events = []
        self.addCleanup(self.bot.subscribe_mining_events(events.append))
        mining = asyncio.create_task(self.bot.mine_block(TARGET, face=None, allow_source_water=True))
        self.assertEqual(await asyncio.wait_for(starts.get(), 1), TARGET)
        self.block(WALL, WATER_SOURCE)
        self.block(TARGET, WATER_SOURCE, layer=1)
        self.assertEqual((await asyncio.wait((mining,), timeout=0.01))[0], set())
        self.block(TARGET, WATER_SOURCE)
        self.assertEqual(await mining, BlockUpdate(TARGET, WATER_SOURCE, 0))
        self.assertEqual(events, [])
        self.assertEqual([[action.player_action_type.name for action in packet.player_block_actions]
                          for packet in self.stream.sent],
                         [["START_DESTROY_BLOCK"], ["ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"]])

    async def test_source_water_intermediate_replacement_keeps_air_completion(self):
        self.scene()
        starts = self.capture_mining_starts()
        events = []
        self.addCleanup(self.bot.subscribe_mining_events(events.append))
        b = self.b
        pos = b.BlockPos(x=TARGET[0], y=TARGET[1], z=TARGET[2])
        def sparse_batch(*runtime_ids):
            self.emit(b.UpdateSubChunkBlocksPacket(
                sub_chunk_block_position=pos, blocks_changed=b.UpdateSubChunkBlocksChangedInfo(standards=[
                    b.UpdateSubChunkNetworkBlockInfo(pos=pos, runtime_id=runtime_id)
                    for runtime_id in runtime_ids
                ]),
            ))
        for original, change in (
            (OLDER_KELP, lambda: None),  # An initially ineligible state.
            (KELP, lambda: self.block(TARGET, OLDER_KELP)),
            (KELP, lambda: self.block(TARGET, FLOWING_WATER)),
            (KELP, lambda: sparse_batch(OLDER_KELP, KELP)),
            (KELP, lambda: sparse_batch(WATER_SOURCE)),  # Batch water cannot become a direct receipt.
            (KELP, self.air),  # A newly observed complete section replaces the target.
        ):
            with self.subTest(original=original, change=change):
                self.block(TARGET, original)
                mining = asyncio.create_task(self.bot.mine_block(TARGET, face=4, allow_source_water=True))
                self.assertEqual(await asyncio.wait_for(starts.get(), 1), TARGET)
                change()
                self.block(TARGET, WATER_SOURCE)
                self.block(TARGET, HASHED_AIR_RUNTIME_ID)
                self.assertEqual(await mining, BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
        self.assertEqual([event.kind for event in events], ["completed"] * 6)

    async def test_source_water_queue_cannot_reuse_a_receipt_after_replant(self):
        self.scene()
        self.block(TARGET, KELP)
        starts = self.capture_mining_starts()

        def mine():
            return asyncio.create_task(self.bot.mine_block(TARGET, face=4, allow_source_water=True))

        first = mine()
        self.assertEqual(await asyncio.wait_for(starts.get(), 1), TARGET)
        queued = mine()
        await asyncio.sleep(0)
        self.block(TARGET, WATER_SOURCE)
        self.block(TARGET, KELP)
        self.assertEqual(await first, BlockUpdate(TARGET, WATER_SOURCE, 0))
        with self.assertRaisesRegex(ValueError, "target changed before START"):
            await queued
        self.assertTrue(starts.empty())

        replanted = mine()
        self.assertEqual(await asyncio.wait_for(starts.get(), 1), TARGET)
        self.block(TARGET, WATER_SOURCE)
        self.assertEqual(await replanted, BlockUpdate(TARGET, WATER_SOURCE, 0))

    async def test_source_water_queue_rejects_complete_replacement_restored_before_start(self):
        self.eye()
        for kind in ("subchunk", "inline_column", "unload"):
            with self.subTest(kind=kind):
                frames = len(self.stream.sent)
                self.publish_mining_column(1000)
                self.publish_mining_column(8)
                self.block(TARGET, KELP)
                async with self.blocks._mining_lock:
                    queued = asyncio.create_task(self.bot.mine_block(
                        TARGET, face=4, timeout=2, allow_source_water=True,
                    ))
                    await asyncio.sleep(0)
                    self.replace_and_restore_mining_target(kind)
                    self.assertEqual(self.bot.observed_block(TARGET).runtime_id, KELP)
                with self.assertRaisesRegex(ValueError, "target changed before START"):
                    await queued
                self.assertEqual(len(self.stream.sent), frames)

    async def test_source_water_after_complete_replacement_restored_only_accepts_air(self):
        self.eye()
        starts = self.capture_mining_starts()
        for kind in ("subchunk", "inline_column", "unload"):
            with self.subTest(kind=kind):
                self.publish_mining_column(1000)
                self.publish_mining_column(8)
                self.block(TARGET, KELP)
                mining = asyncio.create_task(self.bot.mine_block(TARGET, face=4, allow_source_water=True))
                self.assertEqual(await asyncio.wait_for(starts.get(), 1), TARGET)
                self.replace_and_restore_mining_target(kind)
                self.assertEqual(self.bot.observed_block(TARGET).runtime_id, KELP)
                self.block(TARGET, WATER_SOURCE)
                self.block(TARGET, HASHED_AIR_RUNTIME_ID)
                self.assertEqual(await mining, BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))

    async def test_source_water_target_rechecked_at_start_write(self):
        self.scene()
        send_input = self.movement._send_input

        async def replace_before_commit(*args, **kwargs):
            self.block(TARGET, WATER_SOURCE)
            return await send_input(*args, **kwargs)

        for face, error, message in ((4, ValueError, "target changed before START"),
                                     (None, MiningFaceUnavailable, "target_changed")):
            with self.subTest(face=face):
                self.block(TARGET, ICE)
                await self.bot.set_rotation(13, 28)
                with patch.object(self.movement, "_send_input", side_effect=replace_before_commit):
                    with self.assertRaisesRegex(error, message):
                        await self.bot.mine_block(TARGET, face=face, allow_source_water=True)
                self.assertEqual(self.stream.sent, [])
                self.assertIsNone(self.bot.mining_target)

    async def test_source_water_requires_verified_hashed_world_before_input(self):
        self.scene()
        self.block(TARGET, ICE)
        for field, unsupported in (("_protocol", 2193), ("_custom_blocks", True), ("hashed_runtime_ids", False)):
            with self.subTest(field=field), patch.object(self.blocks, field, unsupported):
                with self.assertRaisesRegex(ValueError, "verified protocol 2225 hashed"):
                    await self.bot.mine_block(TARGET, allow_source_water=True)
        self.assertEqual(self.stream.sent, [])

    async def test_source_water_cannot_complete_across_dimension_epoch(self):
        self.scene()
        self.block(TARGET, KELP)
        starts = self.capture_mining_starts()
        mining = asyncio.create_task(self.bot.mine_block(TARGET, face=4, allow_source_water=True))
        self.assertEqual(await asyncio.wait_for(starts.get(), 1), TARGET)
        self.emit(self.b.ChangeDimensionPacket(dimension_id=1))
        self.emit(self.b.ChangeDimensionPacket(dimension_id=0))
        self.block(TARGET, WATER_SOURCE)
        with self.assertRaisesRegex(RuntimeError, "world changed"):
            await mining
        self.assertEqual(len(self.stream.sent), 1)

    async def test_source_water_release_failure_surfaces_without_false_abort_event(self):
        self.scene()
        self.block(TARGET, KELP)
        starts = self.capture_mining_starts()
        send = self.stream.send

        async def fail_on_release(packet, **kwargs):
            if any(action.player_action_type.name == "STOP_DESTROY_BLOCK"
                   for action in packet.player_block_actions or ()):
                if mark := kwargs.get("_before_send"):
                    mark()
                raise OSError("release failed")
            await send(packet, **kwargs)

        self.stream.send = fail_on_release
        events = []
        self.addCleanup(self.bot.subscribe_mining_events(events.append))
        mining = asyncio.create_task(self.bot.mine_block(TARGET, face=4, allow_source_water=True))
        self.assertEqual(await asyncio.wait_for(starts.get(), 1), TARGET)
        self.block(TARGET, WATER_SOURCE)
        with self.assertRaisesRegex(OSError, "release failed"):
            await mining
        self.assertEqual(events, [])
        self.assertEqual(len(self.stream.sent), 1)

    async def test_phased_mining_sends_a_reachable_edge_with_the_callers_aim(self):
        x, y, z = EDGE_EYE
        self.scene(x=x, y=y, z=z)
        self.assertGreater(dist(EDGE_EYE, (8, 100.5, 8.5)), 4.5)
        self.assertLess(dist(EDGE_EYE, EDGE_POINT), 4.5)
        aim = await self.bot.look_at(EDGE_POINT)
        codec = self.bot.protocol

        for begin in (self.bot.start_mining, self.bot.continue_mining):
            with self.subTest(begin=begin.__name__):
                sent = len(self.stream.sent)
                start_tick = await begin(TARGET, face=4)
                continue_tick = await self.bot.continue_mining(TARGET, face=4)
                start, continued = self.stream.sent[sent:]
                for packet, expected_action, tick in ((start, "START_DESTROY_BLOCK", start_tick),
                                                      (continued, "CONTINUE_DESTROY_BLOCK", continue_tick)):
                    frame = codec.decode(codec.encode(packet))
                    action, = frame.player_block_actions
                    self.assertEqual((frame.client_tick, action.player_action_type.name, action.facing),
                                     (tick, expected_action, 4))
                    self.assertEqual((action.pos.x, action.pos.y, action.pos.z), TARGET)
                    self.assertEqual((frame.move.x, frame.move.y), (0, 0))
                    hit = trace_blocks((frame.pos.x, frame.pos.y, frame.pos.z), (frame.rot.x, frame.rot.y),
                                       dimension_id=0, max_distance=4.5, outline_at=self.blocks._outline_at)
                    self.assertEqual((hit.status, hit.position, hit.face), ("hit", TARGET, 4))
                    for actual, expected in zip(hit.click_pos, (0, 0.25, 0.75), strict=True):
                        self.assertAlmostEqual(actual, expected, places=6)
                self.assertEqual((self.bot.rotation, self.bot.mining_target), (aim, MiningTarget(TARGET, 4)))
                await self.bot.stop_mining()

    async def test_phased_mining_rejects_unproven_edges(self):
        _, y, z = EDGE_EYE
        for label, x, face, screen, target, expected in (
            ("far", 3.5, 4, HASHED_AIR_RUNTIME_ID, DIAMOND_ORE, "miss"),
            ("other face", EDGE_EYE[0], 2, HASHED_AIR_RUNTIME_ID, DIAMOND_ORE, "hit"),
            ("blocked", EDGE_EYE[0], 4, STONE, DIAMOND_ORE, "hit"),
            ("unknown sightline", EDGE_EYE[0], 4, HASHED_UNKNOWN_RUNTIME_ID, DIAMOND_ORE, "unknown"),
            ("unknown target", EDGE_EYE[0], 4, HASHED_AIR_RUNTIME_ID, HASHED_UNKNOWN_RUNTIME_ID, "unknown"),
            ("removed target", EDGE_EYE[0], 4, HASHED_AIR_RUNTIME_ID, HASHED_AIR_RUNTIME_ID, "miss"),
        ):
            with self.subTest(case=label):
                self.scene(x=x, y=y, z=z)
                self.block(EDGE_SCREEN, screen)
                self.block(TARGET, target)
                aim = await self.bot.look_at(EDGE_POINT)
                hit = self.bot.raycast_block(max_distance=4.5)
                self.assertEqual(hit.status, expected)
                self.assertNotEqual((hit.position, hit.face), (TARGET, face))
                reason = "outside ordinary reach" if target == DIAMOND_ORE else "observed non-air"
                for action in (self.bot.start_mining, self.bot.continue_mining):
                    with self.assertRaisesRegex(ValueError, reason):
                        await action(TARGET, face=face)
                self.assertEqual((self.bot.rotation, self.bot.mining_target, self.stream.sent), (aim, None, []))

    async def test_phased_mining_rechecks_a_held_edge_after_waiting_for_movement(self):
        x, y, z = EDGE_EYE
        self.scene(x=x, y=y, z=z)
        # Establish a holder using the existing center-distance path.
        self.eye(x=4, y=y, z=z)
        await self.bot.start_mining(TARGET, face=4)
        self.eye(x=x, y=y, z=z)
        held = MiningTarget(TARGET, 4)
        frames = len(self.stream.sent)
        aim = await self.bot.look_at(EDGE_POINT)

        for action in (self.bot.start_mining, self.bot.continue_mining):
            with self.subTest(action=action.__name__):
                self.block(EDGE_SCREEN, HASHED_AIR_RUNTIME_ID)
                self.assertEqual(self.bot.raycast_block(max_distance=4.5).position, TARGET)
                async with self.movement._action_lock:
                    waiting = asyncio.create_task(action(TARGET, face=4))
                    await asyncio.sleep(0)
                    self.assertFalse(waiting.done())
                    self.block(EDGE_SCREEN, STONE)
                with self.assertRaisesRegex(ValueError, "mining target is outside ordinary reach"):
                    await waiting
                self.assertEqual((self.bot.rotation, self.bot.mining_target, len(self.stream.sent)),
                                 (aim, held, frames))

    async def test_auto_start_uses_an_alternate_sample_when_center_rounds_out_of_reach(self):
        self.scene(x=10.5, y=103.5, z=11.5)
        self.confirm_break_on_start()
        center = self.bot.mining_face(TARGET)
        self.assertEqual((center.face, center.click_pos, center.distance), (5, (1, 0.5, 0.5), 4.5))
        self.assertEqual(await self.bot.mine_block(TARGET, face=None), BlockUpdate(TARGET, HASHED_AIR_RUNTIME_ID, 0))
        codec = self.bot.protocol
        start = codec.decode(codec.encode(self.stream.sent[0]))
        action, = start.player_block_actions
        self.block(TARGET)
        self.assertEqual((start.pos.x, start.pos.y, start.pos.z), (10.5, 103.5, 11.5))
        self.assertEqual((start.move.x, start.move.y), (0, 0))
        wire_hit = trace_blocks(
            (start.pos.x, start.pos.y, start.pos.z), (start.rot.x, start.rot.y),
            dimension_id=0, max_distance=4.5, outline_at=self.blocks._outline_at,
        )
        self.assertEqual((wire_hit.status, wire_hit.position, wire_hit.face), ("hit", TARGET, action.facing))
        self.assertNotEqual(wire_hit.click_pos, center.click_pos)
        eye = (start.pos.x, start.pos.y, start.pos.z)
        pitch, yaw = radians(start.rot.x), radians(start.rot.y)
        direction = (-sin(yaw) * cos(pitch), -sin(pitch), cos(yaw) * cos(pitch))
        axis = (1, 2, 0)[action.facing // 2]
        distance = (TARGET[axis] + action.facing % 2 - eye[axis]) / direction[axis]
        self.assertTrue(0 < distance <= 4.5)
        for cell, origin, slope in zip(TARGET, eye, direction, strict=True):
            self.assertLessEqual(cell, origin + slope * distance)
            self.assertLessEqual(origin + slope * distance, cell + 1)

    async def test_queued_eye_shift_rejects_an_uncodable_sample_before_aim_or_release(self):
        self.scene(x=10.5, y=103.4, z=11.5)
        held = (12, 100, 11)
        self.block(held, STONE)
        await self.bot.start_mining(held)
        before = len(self.stream.sent)
        await self.bot.set_rotation(13, 28)
        async with self.movement._action_lock:
            waiting = asyncio.create_task(self.bot.mine_block(TARGET, face=None, timeout=2))
            await asyncio.sleep(0)
            self.assertFalse(waiting.done())
            self.eye(x=10.5, y=103.5, z=11.5)
        with self.assertRaises(MiningFaceUnavailable) as rejected:
            await waiting
        self.assertEqual(rejected.exception.status, "no_sample")
        self.assertEqual((len(self.stream.sent), self.bot.rotation, self.bot.mining_target),
                         (before, (13, 28), MiningTarget(held, 1)))

    async def test_column_unload_while_queued_reports_unknown_and_preserves_a_holder(self):
        self.scene(x=14.5)
        hidden, held = (17, 100, 8), (13, 100, 9)
        self.air(1)
        self.block(hidden)
        self.block(held, STONE)
        await self.bot.start_mining(held, face=5)
        before = len(self.stream.sent)
        await self.bot.set_rotation(13, 28)
        for unload in (False, True):
            with self.subTest(unload=unload):
                self.block(hidden)
                async with self.movement._action_lock:
                    waiting = asyncio.create_task(self.bot.mine_block(hidden, face=None, timeout=2))
                    await asyncio.sleep(0)
                    self.assertFalse(waiting.done())
                    if unload:
                        b = self.b
                        self.emit(b.NetworkChunkPublisherUpdatePacket(
                            position=b.BlockPos(x=0, y=100, z=0), radius=15,
                        ))
                        self.assertIsNone(self.blocks.observed_block(hidden))
                    else:
                        self.block(hidden, HASHED_UNKNOWN_RUNTIME_ID)
                        self.assertIsNone(self.blocks.observed_block(hidden).is_air)
                    self.assertIsNotNone(self.blocks.observed_block(held))
                with self.assertRaises(MiningFaceUnavailable) as rejected:
                    await waiting
                self.assertEqual(rejected.exception.status, "unknown")
                self.assertEqual((len(self.stream.sent), self.bot.rotation, self.bot.mining_target),
                                 (before, (13, 28), MiningTarget(held, 5)))
