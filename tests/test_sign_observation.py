"""Read signs from section snapshots without opening an editor."""
from types import SimpleNamespace
from unittest import TestCase

from bedrock_protocol import ProtocolVersion, nbt

from endpilot import Client
from endpilot.blocks import Blocks
from endpilot.protocol import Protocol
from endpilot.signs import Signs


def sign_root(binding, x, kind, front, back):
    packet = binding.BlockActorDataPacket()
    tag = nbt.CompoundTag()
    for axis, value in zip("xyz", (x, 67, -3)):
        tag[axis] = nbt.IntTag(value)
    tag["id"] = nbt.StringTag(kind)
    tag["IsWaxed"] = nbt.ByteTag(1)
    for side, text in (("FrontText", front), ("BackText", back)):
        face = nbt.CompoundTag()
        face["Text"] = nbt.StringTag(text)
        tag[side] = face
    packet.data = tag
    return binding.encode(packet)[3:]  # Skip the three zero position varints.


class SignObservationTest(TestCase):
    def test_multiple_signs_in_one_section_and_replacement(self):
        for protocol in (version.protocol for version in ProtocolVersion.SUPPORTED_VERSIONS):
            with self.subTest(protocol=protocol):
                packets = SimpleNamespace(protocol=Protocol(protocol))
                blocks = Blocks(packets, None, None)
                bot = Client("Reader", protocol=protocol)
                bot._live.signs = Signs(packets, blocks, None, None, 1)
                binding = blocks.packets.protocol.binding
                key = (0, 4, -1)
                data = (sign_root(binding, 1, "Sign", "免费拿取\n鱼竿", "")
                        + sign_root(binding, 2, "HangingSign", "", "背面"))
                roots = blocks._read_section_block_entities(key, data, 0)
                blocks._set_section_block_entities(key, roots)
                first = bot.observed_sign((1, 67, -3))
                self.assertIsNotNone(first)
                self.assertEqual((first.front_text, first.back_text, first.waxed), ("免费拿取\n鱼竿", "", True))
                self.assertEqual(bot.observed_sign((2, 67, -3)).back_text, "背面")
                blocks._set_sub_chunk(key, None)
                self.assertIsNone(bot.observed_sign((1, 67, -3)))
