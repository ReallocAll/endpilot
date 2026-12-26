"""The armor request is not an observed visibility change."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from endpilot.bot import Bot
from endpilot.protocol import Protocol
from endpilot.world_environment import WorldEnvironment


class _CaptureBot(Bot):
    def __init__(self, number):
        self.protocol = Protocol(number)
        self.sent = []
        self._environment = object.__new__(WorldEnvironment)
        self._environment._rules = {}
        self._player_state = None
        self.ended = None

    @property
    def session_end(self):
        return self.ended

    @property
    def packets(self):
        return self

    async def send(self, packet):
        self.sent.append(self.protocol.encode(packet))


class ArmorVisibilityRequests(IsolatedAsyncioTestCase):
    async def test_protocol_2259_request_uses_native_packet_and_does_not_mutate_rule(self):
        bot = _CaptureBot(2259)
        self.assertTrue(bot.protocol.supports_feature("armor_visibility_request"))
        self.assertIsNone(bot.invisible_armor_enabled)
        for enabled in (True, False):
            bot._environment._apply_rules([SimpleNamespace(
                name="invisibleArmor", value=enabled, can_be_modified_by_player=False)])
            for hidden in (True, True, False):
                self.assertIsNone(await bot.set_armor_hidden(hidden))
                raw = bot.sent[-1]
                self.assertEqual(raw.packet_id, 364)
                self.assertEqual(raw.body, bytes([int(hidden)]))
                self.assertEqual(bot.protocol.decode(raw).hide_armor, hidden)
                self.assertIs(bot.invisible_armor_enabled, enabled)
        self.assertEqual(len(bot.sent), 6)
        bot.ended = object()
        self.assertIsNone(bot.invisible_armor_enabled)

    async def test_unsupported_and_invalid_never_send(self):
        for number in (2193, 2225):
            bot = _CaptureBot(number)
            self.assertFalse(bot.protocol.supports_feature("armor_visibility_request"))
            self.assertIsNone(bot.invisible_armor_enabled)
            with self.assertRaises(NotImplementedError):
                await bot.set_armor_hidden(True)
            self.assertEqual(bot.sent, [])
        bot = _CaptureBot(2259)
        with self.assertRaises(TypeError):
            await bot.set_armor_hidden(1)
        self.assertEqual(bot.sent, [])

    async def test_mcp_reports_submission_not_acceptance(self):
        from endpilot.mcp_server import MCPPlayer
        player = MCPPlayer()
        player.bot = _CaptureBot(2259)
        submitted = await player.set_armor_hidden(True)
        self.assertEqual(submitted, {"submitted": True, "requested_hidden": True,
                                     "invisible_armor_enabled": None, "observed_armor_hidden": None})
        player.bot = _CaptureBot(2225)
        with self.assertRaises(NotImplementedError):
            await player.set_armor_hidden(True)
        self.assertEqual(player.bot.sent, [])


class ArmorVisibilityObservation(IsolatedAsyncioTestCase):
    async def test_actual_wire_local_remote_and_version_contracts(self):
        from endpilot.entities import Entities
        from endpilot.player_state import PlayerState
        from endpilot.protocol import RawPacket
        from test_ordinary_protocol_actions import Wire
        for number in (2259, 2225):
            protocol = Protocol(number)
            b = protocol.binding
            wire = Wire(number)
            player = PlayerState(wire, 1)
            entities = Entities(wire, own_runtime_id=9)
            # Ordinary remote spawn; then replay exact BDS 2259 SetActorData bodies.
            spawn = b.AddPlayerPacket(runtime_id=1, name="ArmorProbe")
            entities._on_packet(protocol.encode(spawn))
            def observed(): return entities.snapshot()[0].armor_hidden
            self.assertIsNone(player.armor_hidden)
            self.assertIsNone(observed())
            for raw_hex, expected in (("01018b01070720000073",True),("01010007078080c08080828003000000",True),("01018b0107070000008701",False)):
                raw = RawPacket(b.SetActorDataPacket.ID, bytes.fromhex(raw_hex))
                player._on_packet(raw)
                entities._on_packet(raw)
                self.assertIs(player.armor_hidden,expected if number==2259 else None)
                self.assertIs(observed(),expected if number==2259 else None)
