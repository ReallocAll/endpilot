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
            batch = zlib.compress(batch, wbits=-15)
        self.incoming.put_nowait(batch)

    async def send(self, batch):
        if self.protocol.number < 649 and (self.sent or self.protocol.number < 554):
            batch = zlib.decompress(batch, wbits=-15)
        await super().send(batch)


def claims(token):
    return json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))


class LoginFamiliesTest(unittest.IsolatedAsyncioTestCase):
    async def test_offline_join(self):
        for number in (422, 428, 545, 554, 630, 649, 800, 818, 924, 944, 2169):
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
                    initial_inventory = (
                        binding.InventoryContentPacket(
                            inventory_id=binding.ContainerID.ARMOR, slots=[v407.InventoryContentItem()],
                        ),
                        binding.InventoryContentPacket(inventory_id=binding.ContainerID.INVENTORY, slots=[
                            v407.InventoryContentItem(
                                net_id=binding.ItemStackNetId(raw_id=19), item=v407.ItemInstance(id=5, aux_value=258),
                            ),
                        ]),
                    )
                peer.emit(
                    binding.ResourcePacksInfoPacket(), binding.ResourcePackStackPacket(),
                    binding.StartGamePacket(runtime_id=7, entity_id=7),
                    *initial_inventory,
                    binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN),
                )
                try:
                    await client.join_transport(peer, server_address="localhost:19132", timeout=3)
                    self.assertEqual(client.player_id, 7)
                    if number < 431:
                        self.assertEqual(client.held_item.observed_item, HeldItemStack(5, 2, 1, 19, 0, b""))
                        peer.emit(binding.InventorySlotPacket(
                            inventory_id=binding.ContainerID.INVENTORY, slot=0,
                            net_id=binding.ItemStackNetId(raw_id=20), item=v407.ItemInstance(id=5, aux_value=259),
                        ))
                        self.assertEqual(await client.wait_for_inventory_item_count(5, 3, timeout=2), 3)
                        self.assertEqual(client.held_item.observed_item, HeldItemStack(5, 3, 1, 20, 0, b""))
                    login = peer.sent[int(number >= 554)]
                    self.assertEqual(login.client_network_version, number)
                    data = login.connection_request
                    end = 4 + int.from_bytes(data[:4], "little")
                    auth = json.loads(data[4:end])
                    self.assertEqual(claims(data[end + 4:].decode())["GameVersion"], ProtocolVersion.get(number).name)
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
