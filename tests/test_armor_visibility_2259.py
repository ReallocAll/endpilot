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
                                     "invisible_armor_enabled": None})
        player.bot = _CaptureBot(2225)
        with self.assertRaises(NotImplementedError):
            await player.set_armor_hidden(True)
        self.assertEqual(player.bot.sent, [])
