"""Exercise the complete offline join on both sides of wire format changes."""

import base64
import json
import unittest
import zlib

from bedrock_protocol import ProtocolVersion, v407

from endpilot import Client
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
                peer.emit(
                    binding.ResourcePacksInfoPacket(), binding.ResourcePackStackPacket(),
                    binding.StartGamePacket(runtime_id=7, entity_id=7),
                    *((binding.RespawnPacket(pos=binding.Vec3(x=2, y=70, z=3)),) if number < 388 else ()),
                    *initial_inventory,
                    binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN),
                )
                try:
                    await client.join_transport(peer, server_address="localhost:19132", timeout=3)
                    self.assertEqual(client.player_id, 7)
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
