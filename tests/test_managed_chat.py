"""Exercise chat mode negotiation and observations through a local native-codec peer."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from endpilot import Bot, ManagedChatUnavailable, TextPacketType
from endpilot.mcp_server import MCPPlayer

from test_core_contracts import Wire


class ManagedChatContracts(IsolatedAsyncioTestCase):
    async def join(self, *, protocol=2259, enabled=None, **options):
        bot = Bot("ChatBot", protocol=protocol, **options)
        self.addAsyncCleanup(bot.close)
        wire = Wire(bot.protocol)
        b = bot.protocol.binding
        extra = {} if enabled is None else {
            "server_configuration_join_info": b.ServerConfigurationJoinInfo(
                managed_chat=b.ManagedChatJoinInfo(enabled=enabled),
            ),
        }
        wire.emit(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        wire.emit(
            b.StartGamePacket(runtime_id=7, entity_id=7, block_network_ids_are_hashes=True, **extra),
            b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
        )
        self.assertIsNone(bot.managed_chat_enabled)
        await bot.join_transport(wire, server_address="127.0.0.1:19132", timeout=1)
        return bot, wire

    async def test_legacy_and_2259_unmanaged_still_use_text_packet(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                bot, wire = await self.join(protocol=protocol, enabled=False if protocol == 2259 else None)
                self.assertIs(bot.managed_chat_enabled, False)
                mcp = MCPPlayer()
                mcp.bot = bot
                self.assertEqual(await mcp.send_chat("hello"), {"submitted": True})
                b = bot.protocol.binding
                sent = await wire.writing(lambda packet: isinstance(packet, b.TextPacket))
                self.assertEqual(sent.body.message, "hello")
                observed = asyncio.create_task(mcp.wait_for_chat(author="ChatBot", timeout=1))
                await asyncio.sleep(0)
                wire.emit(sent)
                self.assertIsNone((await observed)["managed_chat"])
                await bot.close()
                self.assertIsNone(bot.managed_chat_enabled)

    async def test_managed_chat_stays_off_wire_without_authorized_session(self):
        signer = AsyncMock()
        bot, wire = await self.join(enabled=True, managed_chat_signer=signer)
        self.assertIs(bot.managed_chat_enabled, True)
        b = bot.protocol.binding
        with self.assertRaisesRegex(ManagedChatUnavailable, "Xbox login"):
            await bot.send_chat("hello")
        with self.assertRaisesRegex(ManagedChatUnavailable, "private chat"):
            await bot.send_whisper("Friend", "hello")
        signer.assert_not_awaited()
        self.assertFalse(any(isinstance(packet, (b.ChatPacket, b.TextPacket, b.CommandRequestPacket))
                             for packet in wire.sent))

    async def test_managed_chat_is_projected_into_waits_patterns_display_and_mcp(self):
        bot, wire = await self.join(enabled=True)
        b = bot.protocol.binding
        entries = []
        bot.subscribe_chat(entries.append)
        pattern = bot.add_chat_pattern("test", "visible")
        tasks = (
            asyncio.create_task(bot.wait_for_text(kind=TextPacketType.CHAT, message="[visible]", timeout=1)),
            asyncio.create_task(bot.wait_for_chat_match(pattern, timeout=1)),
            asyncio.create_task(bot.wait_for_message("(*) [visible]!", timeout=1)),
        )
        mcp = MCPPlayer()
        mcp.bot = bot
        observation = asyncio.create_task(mcp.wait_for_chat(timeout=1))
        await asyncio.sleep(0)
        # This synthetic, unsigned packet is a codec/projection fixture, not a service result.
        wire.emit(b.ChatPacket(
            signed_chat=b.ChatPacket.SignedChat(sender_id="service-player", scan_text="original",
                                                redacted_text="[visible]"),
            room_id="room-2",
            formatting=b.ChatPacket.ChatFormatting(message_prefix="(*) ", message_postfix="!"),
        ))
        event, _match, display = await asyncio.gather(*tasks)
        self.assertEqual(display, "(*) [visible]!")
        self.assertEqual(event.message, "[visible]")
        self.assertIsNone(event.author)
        self.assertEqual(event.xuid, "")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].managed_chat, event.managed_chat)
        result = await observation
        self.assertEqual(result["message"], "[visible]")
        self.assertEqual(result["managed_chat"]["sender_id"], "service-player")
        self.assertEqual(result["managed_chat"]["room_id"], "room-2")
        self.assertEqual(result["managed_chat"]["signature_status"], "unsigned")

    async def test_packet_signature_field_alone_does_not_validate_the_sender(self):
        for verifier in (None, lambda _signed: False):
            with self.subTest(verifier_configured=verifier is not None):
                bot, wire = await self.join(enabled=True, managed_chat_verifier=verifier)
                b = bot.protocol.binding
                observations = []
                bot.subscribe_chat(observations.append)
                marker = asyncio.create_task(bot.wait_for_message("marker", timeout=1))
                await asyncio.sleep(0)
                # Deliberately invalid data used only to exercise the receiving policy.
                wire.emit(
                    b.ChatPacket(
                        signed_chat=b.ChatPacket.SignedChat(
                            key_id="fixture-key", sender_id="service-player", message_id="fixture-message",
                            scan_text="test", author_name="Player", signature="intentionally-invalid",
                        ),
                        formatting=b.ChatPacket.ChatFormatting(name_prefix="[Team] "),
                    ),
                    b.TextPacket(body=b.TextPacket.MessageOnly(type=TextPacketType.RAW, message="marker")),
                )
                await marker
                public = [entry for entry in observations if entry.kind == "chat"]
                if verifier is not None:
                    self.assertEqual(public, [])
                else:
                    self.assertEqual(len(public), 1)
                    entry = public[0]
                    self.assertEqual(entry.author, "Player")
                    self.assertEqual(entry.managed_chat.name_prefix, "[Team] ")
                    self.assertEqual(entry.managed_chat.signature_status, "unverified")
                await bot.close()
