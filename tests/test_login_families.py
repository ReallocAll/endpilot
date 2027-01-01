"""Exercise the complete offline join on both sides of wire format changes."""

import base64
import json
import unittest
import zlib

from bedrock_protocol import ProtocolVersion, v361, v407, v419, v776

from endpilot import Client, ManagedChatUnavailable
from endpilot.inventory import HeldItemStack
from endpilot.protocol import write_batch
from test_public_wire_receipts import Wire


class LegacyPeer(Wire):
    def emit(self, *packets):
        batch = write_batch(map(self.protocol.encode, packets))
        if self.protocol.number < 649 and not hasattr(packets[0], "compression_algorithm"):
            batch = zlib.compress(batch, wbits=15 if self.protocol.number < 407 else -15)
        self.incoming.put_nowait(batch)

    async def send(self, batch):
        if self.protocol.number < 649 and (self.sent or self.protocol.number < 554):
            batch = zlib.decompress(batch, wbits=15 if self.protocol.number < 407 else -15)
        await super().send(batch)


def claims(token):
    return json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))


class LoginFamiliesTest(unittest.IsolatedAsyncioTestCase):
    async def test_managed_chat_cannot_fall_back_to_plain_text(self):
        client = Client("ContractBot", protocol=2259)
        self.addAsyncCleanup(client.close)
        peer = Wire(client.protocol)
        b = client.protocol.binding
        peer.emit(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        config = b.ServerConfigurationJoinInfo(managed_chat_configuration=b.ManagedChatJoinInfo(enabled=True))
        peer.emit(b.StartGamePacket(runtime_id=7, entity_id=7, server_configuration_join_info=config),
                  b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        await client.join_transport(peer, server_address="localhost:19132", timeout=3)
        self.assertTrue(client.managed_chat_enabled)
        with self.assertRaises(ManagedChatUnavailable):
            await client.send_chat("hello")
        peer.emit(b.ChatPacket(signed_=b.ChatPacket.SignedChat(author_name="Tester", scan_text="hello")))
        event = await client.wait_for_text(message="hello", timeout=2)
        self.assertEqual(event.author, "Tester")
        self.assertEqual(event.managed_chat.signature_status, "unsigned")

    async def test_offline_join(self):
        for release in ProtocolVersion.SUPPORTED_VERSIONS:
            number = release.protocol
            with self.subTest(protocol=number):
                client = Client("ContractBot", protocol=number)
                peer = LegacyPeer(client.protocol)
                binding = client.protocol.binding
                if number >= 554:
                    algorithms = binding.PacketCompressionAlgorithm
                    peer.emit(binding.NetworkSettingsPacket(
                        compression_algorithm=algorithms.ZLIB if number < 649 else algorithms.NONE,
                    ))
                initial_inventory = ()
                if number < 431:
                    instance = type(binding.InventorySlotPacket().item)
                    empty, stack = instance(), instance(id=5, aux_value=258)
                    if number >= 407:
                        empty = v407.InventoryContentItem()
                        stack = v407.InventoryContentItem(net_id=binding.ItemStackNetId(raw_id=19), item=stack)
                    initial_inventory = (
                        binding.InventoryContentPacket(
                            inventory_id=binding.ContainerID.ARMOR,
                            slots=[empty],
                        ),
                        binding.InventoryContentPacket(
                            inventory_id=binding.ContainerID.INVENTORY, slots=[stack],
                        ),
                    )
                start = binding.StartGamePacket(runtime_id=7, entity_id=7)
                registry = ()
                if 361 <= number < 776:
                    item_type = v361.ItemData if number < 419 else v419.ItemData
                    start.item_data = [item_type(id=5, name="minecraft:planks")]
                elif number >= 776:
                    items = [binding.ItemData(id=5, name="minecraft:planks")]
                    entry_type = v776.CreativeItemEntryPayload if number < 2168 else binding.CreativeItemEntryPayload
                    descriptor = type(entry_type().item_descriptor)
                    entry = entry_type(creative_item_net_id=1, item_descriptor=descriptor(id=5, stack_size=1))
                    registry = (binding.ItemRegistryPacket(items=items), binding.CreativeContentPacket(entries=[entry]))
                latency = binding.NetworkStackLatencyPacket
                request = {"from_server": True} if number >= 332 else {}
                peer.emit(
                    latency(create_time=101, **request),
                    binding.ResourcePacksInfoPacket(), binding.ResourcePackStackPacket(),
                    start, *registry,
                    *((binding.RespawnPacket(pos=binding.Vec3(x=2, y=70, z=3)),) if number < 388 else ()),
                    *initial_inventory,
                    binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN),
                )
                try:
                    await client.join_transport(peer, server_address="localhost:19132", timeout=3)
                    self.assertEqual(client.player_id, 7)
                    if number >= 361:
                        self.assertEqual(client.item_registry.by_id[5], "minecraft:planks")
                    else:
                        self.assertIsNone(client.item_registry)
                    if number >= 776:
                        self.assertEqual(client.creative_catalog.entries[0].item.name, "minecraft:planks")
                    if number < 431:
                        self.assertEqual(client.held_item.observed_item, HeldItemStack(5, 2, 1, 19 if number >= 407 else None, 0, b""))
                        peer.emit(binding.InventorySlotPacket(
                            inventory_id=binding.ContainerID.INVENTORY, slot=0,
                            item=instance(id=5, aux_value=259),
                            **({"net_id": binding.ItemStackNetId(raw_id=20)} if number >= 407 else {}),
                        ))
                        self.assertEqual(await client.wait_for_inventory_item_count(5, 3, timeout=2), 3)
                        self.assertEqual(client.held_item.observed_item, HeldItemStack(5, 3, 1, 20 if number >= 407 else None, 0, b""))
                    if number < 388:
                        self.assertAlmostEqual(client.feet_position[1], 68.38)
                    if number >= 407:
                        await client.send_chat("hello")
                        await client.send_command("/say hello")
                        self.assertEqual(getattr(peer.sent[-2], "body", peer.sent[-2]).message, "hello")
                    observed = []
                    client.packets.subscribe_raw(lambda raw: observed.append(raw.packet_id))
                    if number >= 332:
                        peer.emit(latency(create_time=102, from_server=False))
                    peer.emit(latency(create_time=103, **request))
                    await peer.writing(lambda p: isinstance(p, latency) and p.create_time == 103)
                    replies = [p for p in peer.sent if isinstance(p, latency)]
                    self.assertEqual([p.create_time for p in replies], [101, 103])
                    self.assertFalse(any(getattr(p, "from_server", False) for p in replies))
                    self.assertIn(latency.ID, observed)
                    login = peer.sent[int(number >= 554)]
                    self.assertEqual(login.client_network_version, number)
                    data = login.connection_request
                    end = 4 + int.from_bytes(data[:4], "little")
                    auth = json.loads(data[4:end])
                    self.assertEqual(claims(data[end + 4:].decode())["GameVersion"],
                                     "1.26.66" if number == 2225 else release.name)
                    if number >= 944:
                        identity = claims(auth["Token"])
                        self.assertEqual(identity["xname"], "ContractBot")
                    else:
                        chain = auth if number < 818 else json.loads(auth["Certificate"])
                        identity = claims(chain["chain"][0])["extraData"]
                        self.assertEqual(identity["displayName"], "ContractBot")
                    self.assertNotIn("xuid", {key.lower() for key in identity})
                finally:
                    await client.close()
