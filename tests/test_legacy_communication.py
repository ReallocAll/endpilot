"""Membership, chat, and command wire formats across packet families."""

from unittest import IsolatedAsyncioTestCase
from uuid import uuid4

from bedrock_protocol import v465

from endpilot.chat import IncomingChat, _ChatSender
from endpilot.commands import Commands
from endpilot.player_roster import player_changes
from test_ordinary_protocol_actions import Wire


class LegacyCommunicationTest(IsolatedAsyncioTestCase):
    def test_modern_text_reads_fields_from_its_decoded_variant(self):
        wire = Wire(2259)
        protocol = wire.protocol
        b = protocol.binding
        text = b.TextPacket
        chat = IncomingChat(wire)
        bodies = (
            (text.MessageOnly(type=b.TextPacketType.CHAT, message="hello"), None),
            (text.AuthorAndMessage(type=b.TextPacketType.TRANSLATE, author="Alex", message="hello"), "Alex"),
        )
        for body, expected_author in bodies:
            with self.subTest(body=type(body).__name__):
                event = chat.project_text(protocol.encode(text(body=body)))
                self.assertEqual((event.kind, event.message), (body.type, "hello"))
                self.assertEqual(event.author, expected_author)
                self.assertIsNone(event.params)

    async def test_old_chat_and_command_packets_use_active_codec(self):
        wire = Wire(554)
        protocol = wire.protocol
        b = protocol.binding
        player_uuid = uuid4()
        chat = _ChatSender(wire, "Alex")
        await chat.send("Hello")
        sent, = wire.sent
        event = IncomingChat(wire).project_text(protocol.encode(sent))
        self.assertEqual((event.kind, event.author, event.message), (b.TextPacketType.CHAT, "Alex", "Hello"))
        self.assertIsNone(event.filtered_message)

        available = b.AvailableCommandsPacket(commands=[b.AvailableCommandsPacket.CommandData(
            name="say", alias_enum=-1, overloads=[b.AvailableCommandsPacket.OverloadData()],
        )])
        commands = Commands(wire, player_uuid, 5, initial_catalog_packets=[protocol.encode(available)])
        self.assertEqual(commands.complete_command_with_span("/sa", ()).tokens, ("say",))
        await commands.send("say Hello")
        self.assertEqual(wire.sent[-1].command, "/say Hello")
        self.assertEqual(wire.sent[-1].origin.uuid, player_uuid)
        self.assertFalse(hasattr(wire.sent[-1], "version"))

    def test_legacy_player_list_uses_packet_action(self):
        protocol = Wire(554).protocol
        b = protocol.binding
        player_uuid = uuid4()
        add = b.PlayerListPacket(
            action=b.PlayerListPacketType.ADD,
            entries=[v465.PlayerListEntry(uuid=player_uuid, id=5, name="Alex")],
            trusted_skins=[False],
        )
        change, = player_changes(protocol.decode(protocol.encode(add)))
        self.assertEqual((change.action, change.player.name, change.player.entity_id), ("add", "Alex", 5))
        remove = b.PlayerListPacket(action=b.PlayerListPacketType.REMOVE, removed_entries=[player_uuid])
        change, = player_changes(protocol.decode(protocol.encode(remove)))
        self.assertEqual((change.action, change.uuid, change.player), ("remove", player_uuid, None))
