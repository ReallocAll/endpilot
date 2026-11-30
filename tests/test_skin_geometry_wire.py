import base64
import hashlib
import json
import unittest

from endpilot import Bot, Skin
from test_scheduled_input import Wire
from test_skin import _login_claims


GEOMETRY_NAME = "geometry.endpilot.wire_fixture"
RGBA = bytes((7, 53, 89, 127, 11, 72, 104, 255)) * (64 * 32)


def _geometry(offset):
    return {
        "format_version": "1.12.0",
        "minecraft:geometry": [{
            "description": {"identifier": GEOMETRY_NAME, "texture_width": 64, "texture_height": 64},
            "bones": [{"name": "head", "pivot": [0, 24, 0], "cubes": [
                {"origin": [offset, 24, -4], "size": [8, 8, 8], "uv": [0, 0]},
            ]}],
        }],
    }


async def _join(bot):
    wire = Wire(bot.protocol)
    binding = bot.protocol.binding
    wire.push(binding.NetworkSettingsPacket(compression_algorithm=binding.PacketCompressionAlgorithm.NONE))
    wire.push(binding.StartGamePacket(runtime_id=42, entity_id=25))
    wire.push(binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN))
    await bot.join_transport(wire, server_address="127.0.0.1:19132", load_screen=False)
    return wire


class SkinGeometryWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_geometry_reaches_login_and_packet_93(self):
        first, updated = (_geometry(offset) for offset in (-4, -6))
        skin, replacement = (
            Skin(RGBA, model="slim", geometry_name=GEOMETRY_NAME, geometry_data=json.dumps(geometry))
            for geometry in (first, updated)
        )
        classic = Skin(RGBA, model="slim")
        expected_patch = {"geometry": {"default": GEOMETRY_NAME}}
        for version in (2225, 2193):
            with self.subTest(protocol=version):
                bot = Bot("GeometryWire", protocol=version, skin=skin)
                self.addAsyncCleanup(bot.close)
                wire = await _join(bot)
                binding = bot.protocol.binding
                player_uuid, login = _login_claims(wire)
                login_patch = base64.b64decode(login["SkinResourcePatch"], validate=True).decode("utf-8")
                self.assertEqual(json.loads(login_patch), expected_patch)
                login_geometry = base64.b64decode(login["SkinGeometryData"], validate=True).decode("utf-8")
                self.assertEqual(login_geometry, skin.geometry_data)
                self.assertEqual(json.loads(login_geometry), first)
                self.assertEqual(base64.b64decode(login["SkinData"], validate=True), RGBA)
                self.assertEqual(login["ArmSize"], "slim")
                self.assertEqual((login["SkinImageWidth"], login["SkinImageHeight"]), (64, 64))
                for flag in ("TrustedSkin", "PremiumSkin", "PersonaSkin"):
                    self.assertIs(login[flag], False)

                skin_updates = []
                for selection in (replacement, skin, classic):
                    await bot.change_skin(selection)
                    packet = wire.sent[-1]
                    self.assertIsInstance(packet, binding.PlayerSkinPacket)
                    self.assertEqual(packet.ID, 93)
                    self.assertEqual(packet.uuid, player_uuid)
                    serialized = packet.skin
                    self.assertEqual(serialized.id, serialized.full_id)
                    self.assertEqual(serialized.arm_size_type, binding.ArmSizeType.SLIM)
                    image = serialized.skin_image
                    self.assertEqual((image.width, image.height, image.image_bytes), (64, 64, RGBA))
                    self.assertEqual(serialized.is_trusted_skin, binding.TrustedSkinFlag.UNSET)
                    self.assertFalse(serialized.is_premium)
                    self.assertFalse(serialized.is_persona)
                    skin_updates.append(serialized)

                changed, restored, plain = skin_updates
                self.assertEqual(restored.id, login["SkinId"])
                self.assertEqual(restored.geometry_data, login_geometry)
                self.assertEqual(restored.resource_patch, login_patch)
                self.assertEqual(changed.geometry_data, replacement.geometry_data)
                self.assertEqual(json.loads(changed.geometry_data), updated)
                self.assertEqual(json.loads(changed.resource_patch), expected_patch)
                self.assertEqual(len({changed.id, restored.id, plain.id}), 3)
                self.assertEqual(plain.geometry_data, "null")
                self.assertEqual(json.loads(plain.resource_patch)["geometry"]["default"], "geometry.humanoid.customSlim")
                legacy_digest = hashlib.sha256(b"slim:64x64:" + RGBA).hexdigest()
                self.assertEqual(plain.id, f"endpilot.{player_uuid}.{legacy_digest}")
                await bot.close()

    async def test_classic_login_keeps_empty_geometry_data(self):
        skin = Skin(RGBA)
        bot = Bot("ClassicWire", skin=skin)
        self.addAsyncCleanup(bot.close)
        wire = await _join(bot)
        player_uuid, login = _login_claims(wire)
        legacy_digest = hashlib.sha256(b"wide:64x64:" + RGBA).hexdigest()
        self.assertEqual(login["SkinId"], f"endpilot.{player_uuid}.{legacy_digest}")
        self.assertEqual(login["SkinGeometryData"], "")
        self.assertEqual(base64.b64decode(login["SkinResourcePatch"], validate=True),
                         b'{"geometry":{"default":"geometry.humanoid.custom"}}')
