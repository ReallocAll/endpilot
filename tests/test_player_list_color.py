"""Keep the public signed packed player-list color across native codec revisions."""
from types import SimpleNamespace
from unittest import TestCase
from uuid import UUID

from endpilot.entities import Entities, _player_list_change
from endpilot.protocol import Protocol


class PlayerListColor(TestCase):
    def test_native_wire_and_roster_preserve_signed_packed_color(self):
        for version in (2193, 2225, 2259):
            protocol = Protocol(version)
            b = protocol.binding
            entry_type = b.PlayerListPacket.AddEntry
            identifier = UUID(int=42)
            actors = Entities(SimpleNamespace(protocol=protocol))
            for rgba, tail in (
                ((17/255, 34/255, 51/255, 68/255), "33221144"),
                ((1., .5, .25, .75), "3f7fffbf"),
                ((1., 1., 1., 1.), "ffffffff"),
                ((0., 0., 0., 0.), "00000000"),
            ):
                with self.subTest(version=version, rgba=rgba):
                    packed = int.from_bytes(bytes.fromhex(tail), "little", signed=True)
                    default = entry_type().color
                    color = packed if isinstance(default, int) else type(default)(
                        **dict(zip(("r", "g", "b", "a"), rgba, strict=True)))
                    raw = protocol.encode(b.PlayerListPacket(entries=[entry_type(
                        action=b.PlayerListPacketType.ADD, uuid=identifier,
                        id=7, name="fixture", color=color,
                    )]))
                    self.assertEqual(raw.body[-4:].hex(), tail)
                    decoded, = protocol.decode(raw).entries
                    change = _player_list_change(decoded)
                    self.assertEqual(change.player.color, packed)
                    actors._on_packet(raw)
                    roster, = actors.player_list()
                    self.assertEqual((roster.uuid, roster.color), (identifier, packed))
