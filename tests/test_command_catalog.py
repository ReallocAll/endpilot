import asyncio
from dataclasses import FrozenInstanceError
from decimal import localcontext
import unittest
from unittest.mock import patch
from uuid import UUID

from endpilot import Bot
from endpilot.commands import CommandCatalog, CommandCatalogEntry, CommandCompletion
from endpilot.protocol import write_batch
from endpilot.qa import PacketTimeline

from test_scheduled_input import Wire


class CommandCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot("CommandCatalog", protocol=2225)
        self.b = self.bot.protocol.binding
        self.addAsyncCleanup(self.bot.close)

    def catalog(self, names=(), *, values=(), enums=()):
        packet = self.b.AvailableCommandsPacket
        return packet(
            commands=[packet.CommandData(name=name, alias_enum=index) for name, index in names],
            enum_values=values,
            enums=[packet.EnumData(name=name, values=indexes) for name, indexes in enums],
        )

    def overload(self, *symbols, optional_from=None, chaining=False):
        packet = self.b.AvailableCommandsPacket
        return packet.OverloadData(
            is_chaining=chaining,
            params=[
                packet.ParamData(parse_symbol=symbol, optional=optional_from is not None and index >= optional_from)
                for index, symbol in enumerate(symbols)
            ],
        )

    def push_batch(self, *packets):
        self.wire.incoming.put_nowait(write_batch(self.bot.protocol.encode(packet) for packet in packets))

    async def join(self, *startup, enabled=True, after_spawn=(), transport="nethernet"):
        self.wire = Wire(self.bot.protocol)
        self.timeline = PacketTimeline()
        b = self.b
        self.wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        self.push_batch(
            b.StartGamePacket(runtime_id=13, entity_id=27, settings=b.LevelSettings(commands_enabled=enabled)),
            *startup, b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN), *after_spawn,
        )
        with patch(f"endpilot.transport.{transport}.connect", return_value=self.wire):
            if transport == "nethernet":
                await self.bot.join_nethernet("http://127.0.0.1:19132", timeout=1, timeline=self.timeline)
            else:
                await self.bot.join_raknet("127.0.0.1", timeout=1, timeline=self.timeline)

    async def deliver(self, *packets):
        barrier = self.b.SetTimePacket(time=91)
        pending = asyncio.create_task(self.bot.packets.wait_for_packet(barrier.ID, timeout=1))
        await asyncio.sleep(0)
        self.push_batch(*packets, barrier)
        await pending

    async def test_startup_keeps_latest_catalog_and_completes_only_referenced_names(self):
        for transport in ("nethernet", "raknet"):
            with self.subTest(transport=transport):
                try:
                    self.assertIsNone(self.bot.command_catalog)
                    self.assertIsNone(self.bot.commands_enabled)
                    self.assertIsNone(self.bot.complete_command_name("/Tel"))
                    await self.join(
                        self.catalog((("old", -1),)),
                        self.catalog((("Tell", 1), ("t", -1)),
                                     values=("unreferenced", "t", "example:Tell", "Tell", "msg"),
                                     enums=(("otherValues", (0,)), ("TellAliases", (1, 2, 3, 2, 4)))),
                        self.b.SetCommandsEnabledPacket(commands_enabled=False),
                        transport=transport,
                    )
                    snapshot = self.bot.command_catalog
                    tell = CommandCatalogEntry("Tell", ("t", "example:Tell", "Tell", "msg"))
                    short = CommandCatalogEntry("t", ())
                    self.assertEqual(snapshot, CommandCatalog((tell, short)))
                    self.assertIs(self.bot.commands_enabled, False)
                    sent = list(self.wire.sent)
                    self.assertEqual(self.bot.complete_command_name("/Tel"), ("Tell",))
                    self.assertEqual(self.bot.complete_command_name("example:T"), ("example:Tell",))
                    self.assertEqual(self.bot.complete_command_name("m"), ("msg",))
                    self.assertEqual(self.bot.complete_command_name("/t"), ("t",))
                    for token in ("", "/"):
                        self.assertEqual(self.bot.complete_command_name(token), ("Tell", "t", "example:Tell", "msg"))
                    for token in ("//Tell", "/tell", "old", "unreferenced"):
                        self.assertEqual(self.bot.complete_command_name(token), ())
                    for token in ("Tell x", " /Tell", "Tell\t", "/Tell\nprobe"):
                        with self.assertRaisesRegex(ValueError, "whitespace"):
                            self.bot.complete_command_name(token)
                    self.assertEqual(self.wire.sent, sent)
                    with self.assertRaises(FrozenInstanceError):
                        snapshot.commands = ()
                    with self.assertRaises(FrozenInstanceError):
                        snapshot.commands[0].aliases = ()
                    self.assertEqual(self.timeline.received_count("AvailableCommandsPacket"), 2)
                finally:
                    await self.bot.close()

    async def test_live_replacement_and_empty_catalog_keep_enablement_independent(self):
        first = self.catalog((("first", 0),), values=("one",), enums=(("Aliases", (0,)),))
        second = self.catalog((("next", -1),), values=("one", "first"), enums=(("Unused", (0, 1)),))
        await self.join(first, enabled=False, after_spawn=(second,))
        before_live = self.bot.command_catalog
        self.assertEqual(before_live, CommandCatalog((CommandCatalogEntry("first", ("one",)),)))
        self.assertIs(self.bot.commands_enabled, False)

        await self.deliver(second, self.b.SetCommandsEnabledPacket(commands_enabled=True))
        replacement = self.bot.command_catalog
        self.assertEqual(replacement, CommandCatalog((CommandCatalogEntry("next", ()),)))
        self.assertEqual(self.bot.complete_command_name("/ne"), ("next",))
        self.assertEqual(self.bot.complete_command_name("one"), ())
        self.assertEqual(self.bot.complete_command_name("first"), ())
        self.assertIs(self.bot.commands_enabled, True)
        self.assertEqual(before_live.commands[0].name, "first")
        self.assertEqual(self.timeline.received_count("AvailableCommandsPacket"), 3)

        await self.deliver(self.catalog(), self.b.SetCommandsEnabledPacket(commands_enabled=False))
        self.assertEqual(self.bot.command_catalog, CommandCatalog(()))
        self.assertIs(self.bot.commands_enabled, False)
        self.assertEqual(self.bot.complete_command_name("next"), ())
        self.assertEqual(self.bot.complete_command_name(""), ())

    async def test_completes_only_matching_positional_enum_overloads(self):
        packet = self.b.AvailableCommandsPacket
        start, stop = 0x00300001, 0x00300002
        hidden = 0x00300006
        await self.join(packet(
            enum_values=("cfg", "Start", "Stop", "fast", "shared", "slow", "safe", "hidden", "unused", "confirm"),
            enums=[
                packet.EnumData(name=name, values=indexes)
                for name, indexes in (
                    ("Alias", (0,)), ("Start", (1,)), ("Stop", (2,)),
                    ("FirstMode", (3, 4, 3)), ("SecondMode", (4, 5)), ("StopMode", (6,)),
                    ("Hidden", (7,)), ("BadValue", (255,)), ("Confirm", (9,)),
                )
            ],
            postfixes=("postfix",),
            commands=[packet.CommandData(name="configure", alias_enum=0, overloads=[
                self.overload(start, 0x00300003, 0x00300008, optional_from=1),
                self.overload(start, 0x00300004),
                self.overload(stop, 0x00300005),
                self.overload(start, hidden, chaining=True),
                self.overload(0x00100001, hidden),
                self.overload(0x01000000, hidden),
                self.overload(0x00300009, hidden),
                self.overload(0x04100001, hidden),
                self.overload(start, 0x00300007),
            ])],
        ))
        sent = list(self.wire.sent)
        for text, expected in (
            ("/c", ("configure", "cfg")),
            ("configure ", ("Start", "Stop")),
            ("/cfg Start\t", ("fast", "shared", "slow")),
            ("cfg Start s", ("shared", "slow")),
            ("cfg Stop ", ("safe",)),
            ("cfg Start fast c", ("confirm",)),
            ("cfg Start c", ()),
            ("cfg Start F", ()),
            ("cfg start ", ()),
            ("cfg Star ", ()),
            ("cfg anything ", ()),
            ("cfg 5 h", ("hidden",)),
            ("cfg 0 h", ("hidden",)),
            ("cfg -0 h", ("hidden",)),
            ("cfg 0005 h", ("hidden",)),
            ("cfg " + "0" * 4500 + "5 h", ("hidden",)),
            ("cfg 2147483647 h", ("hidden",)),
            ("cfg -2147483648 h", ("hidden",)),
            ("cfg 5", ()),
            ("cfg -", ()),
            ("cfg +5 h", ()),
            ("cfg 2147483648 h", ()),
            ("cfg -2147483649 h", ()),
            ("cfg 5.0 h", ()),
            ("cfg 5e0 h", ()),
            ("cfg ５ h", ()),
            ('cfg "5" h', ()),
            ("cfg ~5 h", ()),
            ("cfg - 5 h", ()),
            ("cfg postfix ", ()),
            ("cfg confirm ", ()),
            ("cfg Start fast confirm ", ()),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.bot.complete_command(text), expected)
        self.assertEqual(self.bot.complete_command_name("/c"), ("configure", "cfg"))
        self.assertEqual(self.bot._commands.complete_command("cfg Start s"), ("shared", "slow"))
        with self.assertRaisesRegex(ValueError, "whitespace"):
            self.bot.complete_command_name("cfg Start ")
        self.assertEqual(self.wire.sent, sent)

    async def test_hard_enum_reference_can_exceed_16_bits(self):
        packet = self.b.AvailableCommandsPacket
        low = packet.EnumData(name="LowIndex", values=(0,))
        high = packet.EnumData(name="HighIndex", values=(1,))
        await self.join(packet(
            enum_values=("low-value", "high-value"),
            enums=[low] * 65_536 + [high],
            commands=[packet.CommandData(
                name="configure", alias_enum=-1, overloads=[self.overload(0x00310000)],
            )],
        ))
        self.assertEqual(self.bot.complete_command("configure "), ("high-value",))

    async def test_completes_live_literal_tell_targets_and_replacement_spans(self):
        b = self.b
        packet = b.AvailableCommandsPacket
        target, message = 0x00100008, 0x00100044

        def advertisement(*aliases):
            return packet(
                enum_values=aliases,
                enums=[packet.EnumData(name="TellAliases", values=tuple(range(len(aliases))))],
                commands=[
                    packet.CommandData(name="tell", alias_enum=0, overloads=[self.overload(target, message)]),
                    packet.CommandData(name="other", alias_enum=-1, overloads=[self.overload(target, message)]),
                ],
            )

        def roster(*names):
            return b.PlayerListPacket(entries=[
                b.PlayerListPacket.AddEntry(action=b.PlayerListPacketType.ADD, uuid=UUID(int=index), name=name)
                for index, name in enumerate(names, start=1)
            ])

        await self.join()
        self.assertIsNone(self.bot.complete_command("/tell Dm"))
        self.assertIsNone(self.bot.complete_command_with_span("/tell Dm"))
        await self.deliver(advertisement("tell", "w", "msg"))
        self.assertEqual(self.bot.complete_command_with_span("/tell Dm"), CommandCompletion(6, 8, ()))
        await self.deliver(roster("Dm Peer", "DmSender_1", "Dm Peer", 'Bad"Name', "Bad\\Name", "Bad\tName",
                                  "Bad\x00Name", "Bad\nName", "@a", "Bad[Name]", "Bad'Name", " Bad Name"))

        sent = list(self.wire.sent)
        for query, start, expected in (
            ("/tell Dm", 6, ('"Dm Peer"', "DmSender_1")),
            ('/tell "Dm P', 6, ('"Dm Peer"',)),
            ('/tell "Dm ', 6, ('"Dm Peer"',)),
            ('/tell "DmS', 6, ("DmSender_1",)),
            ("/w DmS", 3, ("DmSender_1",)),
            ("msg\tDm", 4, ('"Dm Peer"', "DmSender_1")),
            ("/other Dm", 7, ('"Dm Peer"', "DmSender_1")),
            (" \t/tell  ", 9, ('"Dm Peer"', "DmSender_1")),
            ("/tel", 1, ("tell",)),
        ):
            with self.subTest(query=query):
                result = self.bot.complete_command_with_span(query)
                self.assertEqual(result, CommandCompletion(start, len(query), expected))
                self.assertEqual(self.bot.complete_command(query), expected)

        result = self.bot.complete_command_with_span('/tell "Dm P')
        self.assertEqual('/tell "Dm P'[:result.start] + result.tokens[0] + '/tell "Dm P'[result.end:], '/tell "Dm Peer"')
        with self.assertRaises(FrozenInstanceError):
            result.start = 0

        for query in (
            "/tell dm", "/tell @", '/tell "@', "/tell Bad", '/tell "Bad',
            "/unadvertised Dm", '/tell "Dm Peer" ', '/tell "Dm Peer" Dm', "/tell DmSender_1 Dm",
            "/tell Dm P", "/tell\nDm",
        ):
            with self.subTest(query=query):
                self.assertEqual(self.bot.complete_command(query), ())
        self.assertEqual(self.wire.sent, sent)

        await self.deliver(b.PlayerListPacket(entries=[
            b.PlayerListPacket.RemoveEntry(action=b.PlayerListPacketType.REMOVE, uuid=UUID(int=index))
            for index in (1, 3)
        ]))
        self.assertEqual(self.bot.complete_command('/tell "Dm P'), ())
        self.assertEqual(self.bot.complete_command("/tell Dm"), ("DmSender_1",))

        await self.deliver(advertisement("msg"))
        self.assertEqual(self.bot.complete_command("/w Dm"), ())
        self.assertEqual(self.bot.complete_command("/msg Dm"), ("DmSender_1",))
        await self.deliver(self.catalog())
        self.assertEqual(self.bot.complete_command("/msg Dm"), ())
        await self.deliver(b.DisconnectPacket())
        self.assertIsNone(self.bot.complete_command_with_span("/msg Dm"))

    async def test_tell_requires_an_advertised_required_first_target(self):
        b = self.b
        packet = b.AvailableCommandsPacket
        await self.join(packet(commands=[packet.CommandData(name="tell", alias_enum=-1, overloads=[
            self.overload(0x0010000A),
            self.overload(0x00100008, optional_from=0),
            self.overload(0x00100008, chaining=True),
            self.overload(0x00100001, 0x00100008),
        ])]), b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
            action=b.PlayerListPacketType.ADD, uuid=UUID(int=1), name="Dm Peer",
        )]))
        self.assertEqual(self.bot.observed_players[0].name, "Dm Peer")
        self.assertEqual(self.bot.complete_command("/tell Dm"), ())

    async def test_scoreboard_completes_live_objectives_after_a_literal_player(self):
        packet = self.b.AvailableCommandsPacket
        players, set_action, reset_action = 0x00300000, 0x00300001, 0x00300002
        target, objectives, count = 0x0010000A, 0x04100000, 0x00100001
        await self.join(packet(
            enum_values=("players", "set", "add", "remove", "reset", "list"),
            enums=[
                packet.EnumData(name="ScoreboardPlayersCategory", values=(0,)),
                packet.EnumData(name="ScoreboardPlayersNumAction", values=(1, 2, 3)),
                packet.EnumData(name="ScoreboardResetAction", values=(4,)),
                packet.EnumData(name="ScoreboardListAction", values=(5,)),
            ],
            soft_enums=[packet.SoftEnumData(name="ScoreboardObjectives", values=("ep_alpha",))],
            commands=[packet.CommandData(name="scoreboard", alias_enum=-1, overloads=[
                self.overload(players, set_action, target, objectives, count),
                self.overload(players, reset_action, target, objectives, optional_from=3),
                self.overload(players, 0x00300003, target, optional_from=2),
            ])],
        ))
        sent = list(self.wire.sent)
        set_query = "/scoreboard players set Pilot_1 ep_"
        reset_query = "/scoreboard players reset Pilot_1 ep_"
        queries = (set_query, reset_query, "/scoreboard players set @s ep_", "/scoreboard players reset @s ep_")
        for query in queries:
            self.assertEqual(self.bot.complete_command(query), ("ep_alpha",))
            self.assertEqual(self.bot.complete_command_with_span(query),
                             CommandCompletion(len(query) - 3, len(query), ("ep_alpha",)))

        update = self.b.SoftEnumUpdateType
        for operation, value, expected in (
            (update.ADD, "ep_beta", ("ep_alpha", "ep_beta")),
            (update.REMOVE, "ep_alpha", ("ep_beta",)),
        ):
            await self.deliver(self.b.UpdateSoftEnumPacket(
                enum_name="ScoreboardObjectives", type=operation, values=(value,),
            ))
            for query in queries:
                self.assertEqual(self.bot.complete_command(query), expected)

        self.assertEqual(self.bot.complete_command("/scoreboard players set Pilot_1 "), ("ep_beta",))
        self.assertEqual(self.bot.complete_command("/scoreboard players reset Pilot_1 ep_a"), ())
        self.assertEqual(self.bot.complete_command("/scoreboard players reset Pilot_1 EP_"), ())
        self.assertEqual(self.bot.complete_command("/scoreboard players set "), ())
        self.assertEqual(self.bot.complete_command("/scoreboard players set ep_"), ())
        self.assertEqual(self.bot.complete_command("/scoreboard players set Pilot_1 ep_beta "), ())
        self.assertEqual(self.bot.complete_command("/scoreboard players Set Pilot_1 ep_"), ())
        self.assertEqual(self.bot.complete_command("/scoreboard players list Pilot_1 ep_"), ())
        for target_token in ("@", "@s[", "@sx", "@S", '"@s"', "@a[tag=probe]", '*', '"Pilot_1"', '"Pilot 1"',
                             "Pilot[one]"):
            with self.subTest(target=target_token):
                self.assertEqual(self.bot.complete_command(f"/scoreboard players set {target_token} ep_"), ())
        self.assertEqual(self.wire.sent, sent)

    async def test_scoreboard_completes_quoted_roster_targets_and_advertised_objectives(self):
        b = self.b
        packet = b.AvailableCommandsPacket
        players, set_action, reset_action, fixed_objectives, aliases = (0x00300000 + index for index in range(5))
        target, objectives, count = 0x0010000A, 0x04100000, 0x00100001

        def advertisement(*overloads):
            return packet(
                enum_values=("players", "set", "add", "reset", "ep_fixed", "scores"),
                enums=[
                    packet.EnumData(name=name, values=indexes)
                    for name, indexes in (
                        ("Category", (0,)), ("Actions", (1, 2)), ("Reset", (3,)),
                        ("Fixed", (4,)), ("Aliases", (5,)),
                    )
                ],
                soft_enums=[packet.SoftEnumData(name="ScoreboardObjectives", values=("ep_alpha",))],
                commands=[
                    packet.CommandData(name="scoreboard", alias_enum=aliases & 0xFFFFF, overloads=overloads),
                    packet.CommandData(name="other", alias_enum=-1, overloads=[
                        self.overload(players, set_action, target, objectives, count),
                    ]),
                ],
            )

        await self.join(advertisement(
            self.overload(players, set_action, target, objectives, count),
            self.overload(players, reset_action, target, fixed_objectives, optional_from=3),
            self.overload(players, reset_action, target, objectives, optional_from=3),
        ))

        def query(text, starts_at, tokens):
            with self.subTest(text=text):
                before = list(self.wire.sent)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(text.index(starts_at), len(text), tokens))
                self.assertEqual(self.bot.complete_command(text), tokens)
                self.assertEqual(self.wire.sent, before)

        query('/scoreboard players set "Dm P', '"', ())
        await self.deliver(b.PlayerListPacket(entries=[
            b.PlayerListPacket.AddEntry(action=b.PlayerListPacketType.ADD, uuid=UUID(int=1), name="Dm Peer"),
            b.PlayerListPacket.AddEntry(action=b.PlayerListPacketType.ADD, uuid=UUID(int=2), name="Dm Pal"),
        ]))

        partial = ' \t/scoreboard  players set\t"Dm '
        query(partial, '"', ('"Dm Peer"', '"Dm Pal"'))
        completion = self.bot.complete_command_with_span(partial)
        self.assertEqual(partial[:completion.start] + completion.tokens[0] + partial[completion.end:],
                         ' \t/scoreboard  players set\t"Dm Peer"')
        query('/scores players reset "Dm Pe', '"', ('"Dm Peer"',))
        query('/scores players set "Dm Peer" ep_', 'ep_', ("ep_alpha",))
        reset_query = '/scoreboard players reset "Dm Peer" ep_'
        set_query = '/scoreboard players set "Dm Peer" ep_'
        query(reset_query, 'ep_', ("ep_fixed", "ep_alpha"))
        for operation, value, expected in (
            (b.SoftEnumUpdateType.ADD, "ep_beta", ("ep_alpha", "ep_beta")),
            (b.SoftEnumUpdateType.REMOVE, "ep_alpha", ("ep_beta",)),
        ):
            await self.deliver(b.UpdateSoftEnumPacket(
                enum_name="ScoreboardObjectives", type=operation, values=(value,),
            ))
            query(set_query, 'ep_', expected)
            query(reset_query, 'ep_', ("ep_fixed", *expected))

        for text in (
            '/scoreboard players set "Dm Peer"', '/scoreboard players set "Dm Peer"ep_',
            '/scoreboard players set "Dm Peer" ep_beta ', '/scoreboard players set "Dm Peer" ep_ extra',
            '/scoreboard players set "Dm Peer " ep_', '/scoreboard players set "dm peer" ep_',
            '/scoreboard players set "Unknown Peer" ep_', '/scoreboard players set "@a" ep_',
            '/scoreboard players add "Dm Pe', '/scoreboard players add "Dm Peer" ep_',
            '/scoreboard players unknown "Dm Pe', '/other players set "Dm Pe',
            '/scoreboard players set Dm',
        ):
            with self.subTest(text=text):
                self.assertEqual(self.bot.complete_command(text), ())

        await self.deliver(b.PlayerListPacket(entries=[
            b.PlayerListPacket.RemoveEntry(action=b.PlayerListPacketType.REMOVE, uuid=UUID(int=1)),
        ]))
        query(partial, '"', ('"Dm Pal"',))
        query(set_query, 'ep_', ())
        await self.deliver(advertisement(
            self.overload(players, set_action, target, objectives, count, chaining=True),
            self.overload(players, reset_action, target, objectives, optional_from=2),
        ))
        self.assertEqual(self.bot.complete_command(partial), ())
        self.assertEqual(self.bot.complete_command('/scores players reset "Dm Pa'), ())

    async def test_quoted_scoreboard_numeric_actions_require_the_native_overload(self):
        b = self.b
        packet = b.AvailableCommandsPacket
        players, numeric_actions, generic_actions, fallback = (0x00300000 + i for i in range(4))
        target, objectives, other_objectives, count = 0x0010000A, 0x04100000, 0x04100001, 0x00100001
        peer_id = UUID(int=1)

        def advertisement(*overloads):
            return packet(
                enum_values=("players", "set", "add", "remove", "sq_wrong"),
                enums=[
                    packet.EnumData(name=name, values=indexes)
                    for name, indexes in (
                        ("ScoreboardPlayersCategory", (0,)), ("ScoreboardPlayersNumAction", (1, 2, 3)),
                        ("Actions", (2, 3)), ("Fallback", (4,)),
                    )
                ],
                soft_enums=[
                    packet.SoftEnumData(name="ScoreboardObjectives", values=("sq_alpha",)),
                    packet.SoftEnumData(name="OtherObjectives", values=("sq_wrong",)),
                ],
                commands=[packet.CommandData(name="scoreboard", alias_enum=-1, overloads=overloads)],
            )

        native = self.overload(players, numeric_actions, target, objectives, count)
        decoys = (
            self.overload(players, generic_actions, target, objectives, count),
            self.overload(players, numeric_actions, target, other_objectives, count),
            self.overload(players, numeric_actions, target, objectives),
            self.overload(players, numeric_actions, target, objectives, count, optional_from=4),
            self.overload(players, numeric_actions, target, objectives, 0x00100003),
            self.overload(players, numeric_actions, target, fallback, count),
        )
        await self.join(advertisement(native, *decoys), b.PlayerListPacket(entries=[
            b.PlayerListPacket.AddEntry(action=b.PlayerListPacketType.ADD, uuid=peer_id, name="Dm Peer"),
        ]))
        sent = list(self.wire.sent)

        def query(text, tokens, start=None):
            with self.subTest(text=text):
                self.assertEqual(self.bot.complete_command(text), tokens)
                result = self.bot.complete_command_with_span(text)
                self.assertEqual(result.tokens, tokens)
                if start is not None:
                    self.assertEqual(result, CommandCompletion(start, len(text), tokens))
                self.assertEqual(self.wire.sent, sent)

        for action, start in (("add", 34), ("remove", 37)):
            base = f'/scoreboard players {action} '
            query(base + '"Dm P', ('"Dm Peer"',), len(base))
            query(base + '"Dm Peer" sq_', ("sq_alpha",), start)
            for malformed in ('"Dm Peer sq_', '"Dm Peer"sq_', '"Dm Peer" sq_ 1'):
                query(base + malformed, ())

        for operation, value, tokens in (
            (b.SoftEnumUpdateType.ADD, "sq_beta", ("sq_alpha", "sq_beta")),
            (b.SoftEnumUpdateType.REMOVE, "sq_alpha", ("sq_beta",)),
        ):
            await self.deliver(b.UpdateSoftEnumPacket(
                enum_name="ScoreboardObjectives", type=operation, values=(value,),
            ))
            query('/scoreboard players add "Dm Peer" sq_', tokens, 34)
            query('/scoreboard players remove "Dm Peer" sq_', tokens, 37)

        await self.deliver(b.PlayerListPacket(entries=[
            b.PlayerListPacket.RemoveEntry(action=b.PlayerListPacketType.REMOVE, uuid=peer_id),
        ]))
        query('/scoreboard players add "Dm Peer" sq_', (), 34)
        query('/scoreboard players remove "Dm Peer" sq_', (), 37)

        await self.deliver(advertisement(*decoys), b.PlayerListPacket(entries=[
            b.PlayerListPacket.AddEntry(action=b.PlayerListPacketType.ADD, uuid=peer_id, name="Dm Peer"),
        ]))
        for action in ("add", "remove"):
            query(f'/scoreboard players {action} "Dm P', ())
            query(f'/scoreboard players {action} "Dm Peer" sq_', ())

    async def test_literal_target_keeps_overlapping_enum_overloads_independent(self):
        packet = self.b.AvailableCommandsPacket
        choose, named_target, fixed_choice, hidden_choice = (0x00300000 + i for i in range(4))
        target, objectives = 0x0010000A, 0x04100000
        await self.join(packet(
            enum_values=("choose", "Named", "shared", "fixed", "hidden"),
            enums=[
                packet.EnumData(name="Action", values=(0,)),
                packet.EnumData(name="Named", values=(1,)),
                packet.EnumData(name="Fixed", values=(2, 3)),
                packet.EnumData(name="Hidden", values=(4,)),
            ],
            soft_enums=[packet.SoftEnumData(name="Live", values=("live", "shared"))],
            commands=[
                packet.CommandData(name="configure", alias_enum=-1, overloads=[
                    self.overload(choose, named_target, fixed_choice),
                    self.overload(choose, target, objectives),
                    self.overload(choose, 0x00100001, hidden_choice),
                    self.overload(choose, target, hidden_choice, chaining=True),
                ]),
                packet.CommandData(name="origin", alias_enum=-1, overloads=[self.overload(0x00100008, fixed_choice)]),
            ],
        ))
        self.assertEqual(self.bot.complete_command("/configure choose "), ("Named",))
        self.assertEqual(self.bot.complete_command("/configure choose Named "), ("shared", "fixed", "live"))
        self.assertEqual(self.bot.complete_command("/configure choose Another "), ("live", "shared"))
        self.assertEqual(self.bot.complete_command("/configure choose @s "), ("live", "shared"))
        self.assertEqual(self.bot.complete_command("/origin @s f"), ("fixed",))
        self.assertEqual(self.bot.complete_command("/origin Another f"), ())
        self.assertEqual(self.bot.complete_command('/origin "@s" f'), ())

    async def test_ordinary_selection_uses_live_players_and_its_own_overload(self):
        packet = self.b.AvailableCommandsPacket
        players, actions = self.b.PlayerListPacket, self.b.PlayerListPacketType
        choose, item, _, independent = (0x00300000 + index for index in range(4))
        selection = 0x00100008
        spelling = r'"Dm \"星\\Peer"'

        def advertise(symbol, *, other=False):
            records = [packet.CommandData(name="select", alias_enum=2, overloads=[
                self.overload(choose, symbol, item, optional_from=2),
                self.overload(choose, symbol, item, 0x00100001, independent),
                self.overload(choose, 0x00100001, independent),
            ])]
            if other:
                records.append(packet.CommandData(name="outside", alias_enum=2))
            return packet(
                enum_values=("for", "item", "choose", "independent"),
                enums=[packet.EnumData(name=name, values=(index,)) for index, name in enumerate(
                    ("Action", "Item", "Aliases", "Other")
                )], commands=records,
            )

        await self.join(advertise(selection), players(entries=[
            players.AddEntry(action=actions.ADD, uuid=UUID(int=1), name='Dm "星\\Peer'),
            players.AddEntry(action=actions.ADD, uuid=UUID(int=2), name="DmSolo"),
        ]))
        sent = list(self.wire.sent)

        def query(text, active, *expected):
            with self.subTest(text=text):
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), expected))
                self.assertEqual(self.wire.sent, sent)

        query("/choose for Dm", "Dm", spelling, "DmSolo")
        active = r'"Dm \"星' + "\\"
        query(f"/choose for {active}", active, spelling)
        query(f"/choose for {spelling} it", "it", "item")
        query("/select for DmSolo it", "it", "item")
        query("/select for 1 i", "i", "independent")
        query("/select for DmSolo i", "i", "item")
        for target in (
            "@s", "@p", "@a", "@r", "@s[tag=Probe]", "@r[tag=!Probe]",
            "@p[tag=Probe,tag=Other]", "@a[ tag = !Probe , tag = Other ]",
            '@a[tag="Probe"]', "@s[tag=]", "@p[tag=!]", "@a[ tag =   ]",
        ):
            query(f"/select for {target} i", "i", "item")
        query("/select for @a[tag=Probe]\ti", "i", "item")
        query("/select for @p", "@p")
        query("/select for @a[tag=Probe]", "@a[tag=Probe]")
        query("/select for @a[ tag=Probe ]", "]")
        query("/select for @a[tag=Probe] ", "", "item")
        query("/select for @a[tag=Probe]i", "i", "item")
        query("/select for @a[ tag=Probe , tag=!Other ]i", "i", "item")
        query('/select for @a[tag="Probe",tag=!]i', "i", "item")
        query("/select for @r[tag=]item 3 in", "in", "independent")
        query("/select for @r[tag=Probe]item 3 in", "in", "independent")
        query("/select for @r[tag=Probe]it 3 in", "in")
        query("/select for @r[tag=Probe]item invalid in", "in")
        query("/select for @a[tag=Probe]unknown", "@a[tag=Probe]unknown")
        query("/select for @pitem", "@pitem")
        for target in (
            "*", "@e", "@e[tag=Probe]", "@p[type=cow]", "@a[tag=Probe,type=cow]",
            "@s[type=cow]", "@r[type=cow]", "@a[tag=Probe", "@p[]", "@e[tag=]", "@a[type=cow,tag=!]",
            '@a[tag="Probe]', '@p[tag="Probe Other"]', r'@s[tag="Probe\_Other"]', '@p[tag=!"Probe"]',
            "@r[tag=Probe,]", "@r[tag=Probe,,tag=Other]", "@a[tag=Probe,\ttag=Other]", '"@r"',
        ):
            query(f"/select for {target} i", "i")

        await self.deliver(advertise(selection, other=True))
        query("/choose for Dm", "Dm")
        query(f"/choose for {spelling} it", "it")
        query(f"/select for {spelling} it", "it", "item")
        query("/choose for @s it", "it", "item")
        await self.deliver(advertise(0x0010000A))
        query("/choose for Dm", "Dm")
        query(f"/choose for {spelling} it", "it")
        query("/choose for DmSolo it", "it", "item")
        query("/choose for @a it", "it")
        query("/choose for @r[tag=Probe] it", "it")
        await self.deliver(self.catalog())
        query("/select for DmSolo it", "it")

    async def test_chained_completion_uses_only_declared_groups_and_live_references(self):
        b = self.b
        packet = b.AvailableCommandsPacket
        names = ("route", "pick", "phantom", "finish", "loop", "stop", "opaque", "hidden", "speak")
        hard = {name: 0x00300000 + index for index, name in enumerate(names)}
        soft, embedded, target, integer = 0x04100000, 0x0010005A, 0x00100008, 0x00100001

        def group(name, members):
            return packet.ChainedSubcommandData(name=name, values=[
                packet.ChainedSubcommandRelationship(sub_command_first_value=names.index(value),
                                                     sub_command_second_value=names.index(enum))
                for value, enum in members
            ])

        def advertise(order, alias, initial):
            indexes = {name: order.index(name) for name in order}
            chain = {name: 0x08100000 + index for name, index in indexes.items()}
            groups = {
                "entry": group("entry", [(name, name) for name in ("pick", "stop", "opaque")] + [("phantom", "pick")]),
                "next": group("next", [("finish", "finish"), ("loop", "loop")]),
                "decoy": group("decoy", [("hidden", "hidden")]),
            }
            overloads = [
                self.overload(hard["pick"], soft, chain["next"], chaining=True),
                self.overload(hard["stop"], chain["decoy"], chaining=True),
                self.overload(hard["opaque"], target, chain["next"], chaining=True),
                self.overload(hard["opaque"], target, integer, chain["next"], chaining=True),
                self.overload(hard["phantom"], embedded, chaining=True),
                self.overload(hard["finish"], embedded, chaining=True),
                self.overload(hard["loop"], chain["next"], chaining=True),
                self.overload(hard["hidden"], embedded, chaining=True),
            ]
            return packet(
                enum_values=(*names, alias), chained_subcommand_values=names,
                enums=[packet.EnumData(name=name, values=(index,) if name != "route" else (len(names),))
                       for index, name in enumerate(names)],
                chained_subcommands=[groups[name] for name in order],
                soft_enums=[packet.SoftEnumData(name="Routes", values=initial)],
                commands=[
                    packet.CommandData(name="route", alias_enum=0, overloads=overloads,
                                       chained_subcommand_indexes=(indexes["entry"], 100, indexes["next"])),
                    packet.CommandData(name="unlinked", alias_enum=-1, overloads=overloads),
                    packet.CommandData(name="say", alias_enum=names.index("speak")),
                ],
            )

        await self.join(advertise(("decoy", "entry", "next"), "nav", ("ridge", "river")), enabled=False)

        def query(text, prefix, expected):
            with self.subTest(text=text[:125]):
                sent = list(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(prefix), len(text), expected))
                self.assertEqual(self.wire.sent, sent)

        query(" \t/nav pick ri", "ri", ("ridge", "river"))
        query("nav pick ridge ", "", ("finish", "loop"))
        query("nav pick ridge loop finish s", "s", ("say", "speak"))
        query("nav pick ridge " + "loop " * 1500 + "f", "f", ("finish",))
        query("nav opaque @s f", "f", ("finish",))
        query("nav opaque @s", "@s", ())
        query("nav opaque @s -2147483648 f", "f", ("finish",))
        query("nav opaque @s -2147483649 f", "f", ())
        query("nav opaque @s -5 finish s", "s", ("say", "speak"))
        query("nav opaque @s 5", "5", ())
        for text in ("nav ph", "nav h", "unlinked pick ri", "nav stop h", "nav opaque @a[ f",
                     "nav opaque @s[ f", "nav opaque @sx f", 'nav opaque "@s" f', "nav pick @s f",
                     "nav opaque Player f", "nav pick unknown f", "nav finish say x"):
            query(text, text.split()[-1], ())

        await self.deliver(b.UpdateSoftEnumPacket(enum_name="Routes", type=b.SoftEnumUpdateType.REMOVE,
                                                  values=("ridge",)))
        query("nav pick ridge f", "f", ())
        query("nav pick river f", "f", ("finish",))
        await self.deliver(advertise(("next", "decoy", "entry"), "way", ("harbor",)))
        query("nav pick river f", "f", ())
        query("way pick river f", "f", ())
        query("way pick harbor f", "f", ("finish",))

    async def test_selectors_require_the_advertised_native_execute_branch(self):
        packet = self.b.AvailableCommandsPacket
        values = ("at", "if", "entity", "as", "unless", "run", "score", "flow", "fixed", "minecraft:cow", "cow")
        enums = ((0,), (1, 4), (2,), (3,), (5,), (6,), (7,), (8,))
        at, condition, entity, as_, run, score, _, fixed = (0x00300000 + i for i in range(len(enums)))

        def advertise(*, index=0, target=0x00100008, as_relation=True, native_continuation=True,
                      selector_types=(9, 10), alias_collision=False):
            members = [(0, 0), (1, 1), (4, 1), (5, 4)]
            if as_relation:
                members.append((3, 3))
            execute_group = packet.ChainedSubcommandData(name="ExecuteChainedOption_0", values=[
                packet.ChainedSubcommandRelationship(sub_command_first_value=value, sub_command_second_value=enum)
                for value, enum in members
            ])
            groups = [packet.ChainedSubcommandData(name="Custom"), execute_group]
            if index == 0:
                groups.reverse()
            continuation = 0x08100000 + (index if native_continuation else 1 - index)

            def branch(symbol, name, secondary=None):
                params = [packet.ParamData(name="subcommand", parse_symbol=symbol)]
                if secondary is not None:
                    params.append(packet.ParamData(name="secondary subcommand", parse_symbol=secondary))
                params.extend((
                    packet.ParamData(name=name, parse_symbol=target),
                    packet.ParamData(name="chainedCommand", parse_symbol=continuation, optional=secondary is not None),
                ))
                return packet.OverloadData(is_chaining=True, params=params)

            overloads = [
                branch(as_, "origin"), branch(at, "origin"), branch(condition, "target", entity),
                branch(condition, "target", score), self.overload(run, 0x0010005A, chaining=True),
            ]
            return packet(
                enum_values=values, chained_subcommand_values=values,
                enums=[
                    *(packet.EnumData(name=f"Choices{number}", values=indices) for number, indices in enumerate(enums)),
                    packet.EnumData(name="EntityTypeSelector", values=selector_types),
                ],
                chained_subcommands=groups,
                commands=[
                    packet.CommandData(name="execute", alias_enum=6, chained_subcommand_indexes=(index,),
                                       overloads=overloads),
                    packet.CommandData(name="route", alias_enum=6 if alias_collision else -1,
                                       chained_subcommand_indexes=(index,),
                                       overloads=overloads),
                    packet.CommandData(name="teleport", alias_enum=-1,
                                       overloads=[self.overload(0x00100008, fixed)]),
                    packet.CommandData(name="say", alias_enum=-1, overloads=[self.overload(fixed)]),
                ],
            )

        await self.join(advertise())

        def query(text, active, expected):
            with self.subTest(text=text):
                sent = list(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), expected))
                self.assertEqual(self.wire.sent, sent)

        for branch, selector in (("as", "@p"), ("at", "@r"), ("if entity", "@e"), ("unless entity", "@a")):
            query(f"/execute {branch} {selector} r", "r", ("run",))
        query("/execute as @p", "@p", ())
        query("/flow as @r run execute at @e run say f", "f", ("fixed",))
        query("/execute as @e[type=minecraft:cow, tag=Probe] run sa", "sa", ("say",))
        query("/flow at @e[ tag = Probe , type = cow ] run execute if entity @s[tag=Probe] r", "r", ("run",))
        query("/execute unless entity @e[tag=Missing] r", "r", ("run",))
        query("/execute as @r[type=cow, tag=Probe] r", "r", ("run",))
        query("/execute as @s[type=cow] r", "r", ("run",))
        query("/execute as @p[tag=Probe] r", "r", ("run",))
        query("/execute as @a[tag=Probe] r", "r", ("run",))
        query("/execute as @e[tag=!Probe] r", "r", ("run",))
        query("/flow at @p[ tag = !Probe_1 ] run execute if entity @s[tag=!Probe] r", "r", ("run",))
        query("/execute unless entity @a[tag=!Probe] r", "r", ("run",))
        for filters in (
            "tag=Probe,tag=Other", "tag=!Probe,tag=!Other", "tag=Probe,tag=!Probe",
            "type=cow,tag=!Probe", "tag=!Probe,type=cow",
            "type=cow, tag=Probe, tag=!Other", "tag=!Other, type=cow, tag=Probe",
            'tag="Probe"', "tag=", "tag=!", "type=cow,tag=!", 'tag=, tag="Probe", type=cow',
        ):
            query(f"/execute as @e[{filters}] run sa", "sa", ("say",))
        query('/flow at @r[tag="Probe"] run execute if entity @e[tag=] r', "r", ("run",))
        query("/execute unless entity @e[type=cow,tag=!] r", "r", ("run",))
        query("/flow at @p[ tag = !Probe , tag = Other ] run execute if entity @s[tag=Probe,tag=!Other] r",
              "r", ("run",))
        query("/execute unless entity @e[type=cow,tag=!Probe,tag=!Other] r", "r", ("run",))
        query("/execute as @e[tag=!Probe]", "@e[tag=!Probe]", ())
        query("/execute as @e[type=cow, tag=Probe]", "tag=Probe]", ())
        query("/execute as @e[type=cow, tag=!Probe]", "tag=!Probe]", ())
        query("/execute as @e[type=cow, tag=Probe] ", "", ("as", "at", "if", "unless", "run"))
        for selector in ("@", "@px", "@p[", "@p[r=1]", '"@p"'):
            query(f"/execute as {selector} r", "r", ())
        for selector in (
            "@e[type=missing]", "@e[type=minecraft:]", "@e[unknown=Probe]", "@e[type=cow tag=Probe]",
            "@e[type=cow,,tag=Probe]", "@e[tag=Probe,]", "@e[type=cow, tag=Probe", '@e[tag="Probe]',
            '"@e[tag=Probe]"', "@e[tag=Probe]run", "@p[type=cow]", "@a[type=cow, tag=Probe]",
            "@e[tag=!!Probe]", "@e[tag=! Probe]", "@e[tag=!Probe", "@e[tag=!Probe]run",
            '"@e[tag=!Probe]"', '@e[tag=!"Probe"]', "@e[tag=Probe,tag=!Probe]run",
            '@e[tag=""]', '@e[tag="Probe Other"]', r'@e[tag="Probe\_Other"]', "@e[tag=,]", "@e[tag=!,]",
            "@e[]", "@e[,tag=Probe]", "@e[tag=Probe,tag=!Probe,]", "@e[tag=Probe,,tag=!Probe]",
            "@e[tag=Probe,\ttag=!Probe]", "@e[tag=Probe,tag=!Other Name]", "@e[tag=Probe,tag=!Öther]",
            "@e[type=cow,tag=Probe,type=cow]", "@e[tag=Probe,type=cow,type=minecraft:cow]",
            "@e[tag=!Probe,type=missing]", "@e[tag=Probe,type=!cow]", "@a[tag=Probe,type=cow]",
        ):
            query(f"/execute as {selector} r", "r", ())
        query("/execute if score @e r", "r", ())
        query("/execute if score @e[tag=Probe] r", "r", ())
        query("/execute if score @e[tag=Probe,tag=!Other] r", "r", ())
        query('/execute if score @s[tag="Probe"] r', "r", ())
        query("/execute if score @s r", "r", ("run",))
        query("/route as @a r", "r", ())
        query("/route as @e[tag=Probe] r", "r", ())
        query("/route as @e[tag=!Probe] r", "r", ())
        query("/route as @s r", "r", ("run",))
        query("/teleport @a f", "f", ("fixed",))
        query("/execute as @e[type=cow] run teleport @r[tag=!Probe, tag=Other] f", "f", ("fixed",))
        query("/execute as @e[type=cow] run teleport @r[tag=!Probe, tag=Other]f", "f", ("fixed",))
        query("/execute run teleport @r[tag=!Probe, tag=Other]", "tag=Other]", ())
        query("/execute as @a[tag=Probe]r", "@a[tag=Probe]r", ())
        query('/execute as @e[tag="Probe"]r', '@e[tag="Probe"]r', ())
        query("/execute as @a[tag=Probe]run say f", "f", ())
        query("/execute run teleport @a[type=cow] f", "f", ())
        query("/teleport @e[type=cow] f", "f", ())
        query("/teleport @e[type=cow,tag=!Probe] f", "f", ())
        query("/teleport @s f", "f", ("fixed",))

        players = self.b.PlayerListPacket
        action = self.b.PlayerListPacketType
        prefix = '"Dm P'
        target_token = '"Dm Peer"'
        special = 'Dm "星\\Peer'
        special_token = r'"Dm \"星\\Peer"'
        query(f"/execute as {prefix}", prefix, ())
        await self.deliver(players(entries=[
            players.AddEntry(action=action.ADD, uuid=UUID(int=index), name=name)
            for index, name in enumerate(("DmSolo", "Dm Peer", special, "Dm\nInvalid"), start=1)
        ]))
        query("/execute as ", "", ("DmSolo", target_token, special_token))
        query("/execute as Dm", "Dm", ("DmSolo", target_token, special_token))
        for branch in ("as", "at", "if entity", "unless entity"):
            query(f"/execute {branch} {prefix}", prefix, (target_token,))
            query(f"/execute {branch} {target_token} r", "r", ("run",))
            query(f"/execute run execute {branch} {target_token} run sa", "sa", ("say",))
        special_prefix = r'"Dm \"星' + "\\"
        query(f"/execute run flow at {special_prefix}", special_prefix, (special_token,))
        query(f"/flow at {special_token} run say f", "f", ("fixed",))
        query('/execute as "DmSolo" run sa', "sa", ("say",))
        query("/execute as DmSolo run sa", "sa", ("say",))
        query(f"/execute as {target_token}", 'Peer"', ())
        for target_text in ('"Dm Peer"run', '"dm Peer" run', '"Dm Peer  " run', '"Unknown Peer" run',
                            "DmSol run", "Dm Peer run", r'"Dm\ Peer" run', '"Dm\nInvalid" run'):
            query(f"/execute as {target_text} sa", "sa", ())
        query(f"/route as {prefix}", "P", ())
        query(f"/execute if score {prefix}", "P", ())
        query("/teleport Dm", "Dm", ("DmSolo", target_token, special_token))
        query("/teleport DmSolo f", "f", ("fixed",))

        await self.deliver(advertise(alias_collision=True))
        query(f"/flow as {prefix}", "P", ())
        query(f"/flow as {target_token} r", "r", ())
        query("/flow as @s r", "r", ("run",))
        query(f"/execute as {target_token} r", "r", ("run",))
        await self.deliver(players(entries=[
            players.RemoveEntry(action=action.REMOVE, uuid=UUID(int=2)),
            players.RemoveEntry(action=action.REMOVE, uuid=UUID(int=3)),
        ]))
        query(f"/execute as {prefix}", prefix, ())
        query(f"/execute as {target_token} run sa", "sa", ())
        query(f"/execute as {special_token} run sa", "sa", ())
        query("/execute as Dm", "Dm", ("DmSolo",))

        await self.deliver(advertise(index=1, selector_types=(10,)))
        query("/execute as @a r", "r", ("run",))
        query("/execute as @e[type=cow] r", "r", ("run",))
        query("/execute as @e[type=minecraft:cow] r", "r", ())
        query("/execute as @e[tag=!Probe,type=cow] r", "r", ("run",))
        query("/execute as @e[tag=Probe,type=minecraft:cow,tag=!Other] r", "r", ())
        query("/execute as @e[tag=Probe] r", "r", ("run",))
        for replacement in (advertise(target=0x0010000A), advertise(as_relation=False),
                            advertise(native_continuation=False)):
            await self.deliver(replacement)
            query("/execute as @a r", "r", ())
            query("/execute as @e[type=cow, tag=Probe, tag=!Other] r", "r", ())
            query("/execute as @e[tag=!Probe] r", "r", ())

    async def test_positioned_as_continues_after_an_online_one_word_name(self):
        packet = self.b.AvailableCommandsPacket
        positioned, as_, rotated, run = (0x00300000 + index for index in range(4))
        selection, continuation = 0x00100008, 0x08100000

        def advertise(origin_name="origin"):
            return packet(
                enum_values=("positioned", "as", "rotated", "run"),
                chained_subcommand_values=("positioned", "rotated", "run"),
                enums=[
                    packet.EnumData(name=name, values=(index,))
                    for index, name in enumerate(("Option_Positioned", "Option_As", "Option_Rotated", "Option_Run"))
                ],
                chained_subcommands=[packet.ChainedSubcommandData(name="ExecuteChainedOption_0", values=[
                    packet.ChainedSubcommandRelationship(sub_command_first_value=value, sub_command_second_value=enum)
                    for value, enum in ((0, 0), (1, 2), (2, 3))
                ])],
                commands=[
                    packet.CommandData(name="execute", alias_enum=-1, chained_subcommand_indexes=(0,), overloads=[
                        packet.OverloadData(is_chaining=True, params=[
                            packet.ParamData(name="subcommand", parse_symbol=positioned),
                            packet.ParamData(name="secondary subcommand", parse_symbol=as_),
                            packet.ParamData(name=origin_name, parse_symbol=selection),
                            packet.ParamData(name="chainedCommand", parse_symbol=continuation),
                        ]),
                        self.overload(rotated, as_, selection, continuation, chaining=True),
                        self.overload(run, 0x0010005A, chaining=True),
                    ]),
                    packet.CommandData(name="say", alias_enum=-1),
                ],
            )

        await self.join(advertise())

        def query(text, active, tokens=()):
            with self.subTest(text=text):
                sent = tuple(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), tokens)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text)-len(active), len(text), tokens))
                self.assertEqual(tuple(self.wire.sent), sent)

        command = "/execute positioned as"
        chain = ("rotated", "run")
        query(f"{command} @s r", "r", chain)
        query(f"{command} Live_Name r", "r")

        players, actions = self.b.PlayerListPacket, self.b.PlayerListPacketType
        await self.deliver(players(entries=[
            players.AddEntry(action=actions.ADD, uuid=UUID(int=1), name="Live_Name"),
            players.AddEntry(action=actions.ADD, uuid=UUID(int=2), name="Live Space"),
        ]))
        query(f"{command} Live_Name r", "r", chain)
        query(" \t/execute run execute positioned as\tLive_Name run sa", "sa", ("say",))
        query(f"{command} Live_", "Live_")
        query(f"{command} Live_Name", "Live_Name")
        query(f"{command} Live_Namer", "Live_Namer")
        for target in ('"Live_Name"', '"Live_Name', '"Live Space"', "Live Space", "live_name", "@p"):
            query(f"{command} {target} r", "r")
        query("/execute rotated as Live_Name r", "r")
        query("/execute rotated as @s r", "r", chain)

        await self.deliver(advertise(origin_name="target"))
        query(f"{command} Live_Name r", "r")
        query(f"{command} @s r", "r", chain)
        await self.deliver(advertise(), players(entries=[
            players.RemoveEntry(action=actions.REMOVE, uuid=UUID(int=1)),
        ]))
        query(f"{command} Live_Name r", "r")
        query(f"{command} @s r", "r", chain)

    async def test_block_states_continue_advertised_ordinary_overloads(self):
        packet = self.b.AvailableCommandsPacket
        position, block_states, unsupported = 0x00100040, 0x00100054, 0x0010004A
        block, mode = 0x00300000, 0x00300001
        state_free = self.overload(position, block, mode, optional_from=2)
        await self.join(packet(
            enum_values=("minecraft:rail", "replace", "destroy", "keep"),
            enums=[
                packet.EnumData(name="Block", values=(0,)),
                packet.EnumData(name="Mode", values=(1, 2, 3)),
            ],
            commands=[
                packet.CommandData(name="setblock", alias_enum=-1, overloads=[
                    self.overload(position, block, block_states, mode, optional_from=3), state_free,
                ]),
                packet.CommandData(name="modify", alias_enum=-1, overloads=[
                    self.overload(position, block, block_states, mode),
                ]),
                packet.CommandData(name="check", alias_enum=-1, overloads=[
                    self.overload(position, block, block_states, optional_from=2),
                ]),
                packet.CommandData(name="other", alias_enum=-1, overloads=[
                    self.overload(position, block, unsupported, mode),
                ]),
            ],
        ))

        def query(text, active, expected):
            with self.subTest(text=text):
                sent = tuple(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), expected))
                self.assertEqual(tuple(self.wire.sent), sent)

        stem = "/setblock 13 220 6 minecraft:rail"
        states = '["rail_direction"=1]'
        query(stem + " d", "d", ("destroy",))
        query(f"{stem} {states} d", "d", ("destroy",))
        query(f"{stem}{states}d", "d", ("destroy",))
        query(f"{stem} [ ] ", "", ("replace", "destroy", "keep"))
        query(stem + r' ["test:property"="a\" ] , b\\"]k', "k", ("keep",))
        query(f"{stem} {states}", states, ())
        query(f"{stem} {states} invent", "invent", ())
        query(f"{stem} {states[:-1]} d", "d", ())
        query(stem.replace("setblock", "modify") + f" {states} d", "d", ("destroy",))
        query(stem.replace("setblock", "modify") + " d", "d", ())
        query(stem.replace("setblock", "check") + f" {states} d", "d", ())
        query(stem.replace("setblock", "other") + f" {states} d", "d", ())

    async def test_block_states_continue_only_the_advertised_native_execute_branch(self):
        packet = self.b.AvailableCommandsPacket
        values = ("if", "unless", "block", "minecraft:golden_rail", "run")
        condition, block, block_name, run = (0x00300000 + index for index in range(4))
        chain, block_states = 0x08100000, 0x00100054
        required = [
            packet.ParamData(name=name, parse_symbol=symbol) for name, symbol in (
                ("subcommand", condition), ("secondary subcommand", block),
                ("position", 0x00100040), ("block", block_name),
            )
        ]
        state = packet.ParamData(name="blockStates", parse_symbol=block_states)
        continuation = packet.ParamData(name="chainedCommand", parse_symbol=chain, optional=True)

        def advertise(with_states):
            overloads = [
                packet.OverloadData(is_chaining=True, params=[*required, continuation]),
                self.overload(run, 0x0010005A, chaining=True),
            ]
            if with_states:
                overloads.append(packet.OverloadData(is_chaining=True, params=[*required, state, continuation]))
            return packet(
                enum_values=values, chained_subcommand_values=values,
                enums=[
                    packet.EnumData(name=name, values=indices) for name, indices in (
                        ("Option_If_Unless", (0, 1)), ("Option_Condition_Block", (2,)),
                        ("Block", (3,)), ("Option_Run", (4,)),
                    )
                ],
                chained_subcommands=[packet.ChainedSubcommandData(name="ExecuteChainedOption_0", values=[
                    packet.ChainedSubcommandRelationship(sub_command_first_value=value, sub_command_second_value=enum)
                    for value, enum in ((0, 0), (1, 0), (4, 3))
                ])],
                commands=[
                    packet.CommandData(name=name, alias_enum=-1, chained_subcommand_indexes=(0,), overloads=overloads)
                    for name in ("execute", "custom")
                ] + [packet.CommandData(name="say", alias_enum=-1)],
            )

        await self.join(advertise(True))

        def query(text, active, expected):
            with self.subTest(text=text):
                sent = tuple(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), expected))
                self.assertEqual(tuple(self.wire.sent), sent)

        predicate = "if block 0 70 0 minecraft:golden_rail"
        integer = ' ["rail_direction"=1]'
        boolean = ' [ "rail_data_bit" = false , "rail_direction" = 1 ]'
        query(f"/execute {predicate} r", "r", ("run",))
        query(f"/execute {predicate}{integer} r", "r", ("run",))
        query(f"/execute {predicate}{integer.lstrip()}r", "r", ("run",))
        query(f" \t/execute run execute {predicate}{boolean} run sa", "sa", ("say",))
        query(f"/execute {predicate}{integer} {predicate}{boolean} r", "r", ("run",))
        query(f'/execute {predicate}["rail_direction"=1]run sa', "sa", ("say",))
        query(f'/execute {predicate} [ "example:mode" = "a ] , b" ] r', "r", ("run",))
        query(f'/execute {predicate} ["rail_data_bit"=FALSE,"rail_direction"=+01] r', "r", ("run",))
        query(f"/execute {predicate} [ ] r", "r", ("run",))
        query(f"/execute {predicate}{integer}", integer.lstrip(), ())
        for states in (
            '["rail_direction"=1', '["rail_direction"=1,]', '["rail_direction"=1 "rail_data_bit"=false]',
            '["rail_direction"=1.0]', '["rail_direction"=2147483648]',
        ):
            query(f"/execute {predicate} {states} r", "r", ())
        query(f"/custom {predicate}{integer} r", "r", ())

        await self.deliver(advertise(False))
        query(f"/execute {predicate} r", "r", ("run",))
        query(f"/execute {predicate}{integer} r", "r", ())

    async def test_embedded_arguments_require_a_unique_advertised_command_and_start(self):
        packet = self.b.AvailableCommandsPacket
        values = ("run", "probe", "green", "guard", "test:probe", "shared")
        run, probe, green, guard = (0x00300000 + index for index in range(4))
        embedded = 0x0010005A

        def advertisement(*, publish_probe):
            start = self.overload(run, embedded, chaining=True)
            commands = [
                packet.CommandData(name="shell", alias_enum=-1, chained_subcommand_indexes=(0,), overloads=[start]),
                packet.CommandData(name="overlap", alias_enum=-1, chained_subcommand_indexes=(0,), overloads=[
                    start, self.overload(run, probe, embedded, chaining=True), self.overload(run, probe, probe, guard),
                ]),
                packet.CommandData(name="other", alias_enum=5, overloads=[self.overload(guard)]),
            ]
            if publish_probe:
                commands.append(packet.CommandData(name="probe", alias_enum=4, overloads=[self.overload(green)]))
            return packet(
                enum_values=values, chained_subcommand_values=("run",),
                enums=[packet.EnumData(name=name, values=indexes) for name, indexes in zip(values, (
                    (0,), (1,), (2,), (3,), (4, 5), (5,),
                ))],
                chained_subcommands=[packet.ChainedSubcommandData(name="branch", values=[
                    packet.ChainedSubcommandRelationship(sub_command_first_value=0, sub_command_second_value=0),
                ])],
                commands=commands,
            )

        await self.join(advertisement(publish_probe=True))

        def query(text, prefix, expected):
            with self.subTest(text=text[:80]):
                sent = list(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(prefix), len(text), expected))
                self.assertEqual(self.wire.sent, sent)

        query("/shell run probe", "probe", ("probe",))
        query("/shell run probe ", "", ("green",))
        query(" \t/shell  run\t test:probe\u2003g", "g", ("green",))
        query("/" + "shell run " * 1500 + "probe g", "g", ("green",))
        query("/shared g", "g", ("guard", "green"))
        query("/overlap run probe probe g", "g", ("guard",))
        query("/overlap run probe ", "", ("probe", "shell", "overlap", "other", "shared", "test:probe"))
        for command in ("prob", "Probe", "missing", "shared", "/probe", '"probe"'):
            query(f"/shell run {command} g", "g", ())

        await self.deliver(advertisement(publish_probe=False))
        query("/shell run probe g", "g", ())
        query("/shell run test:probe g", "g", ())
        query("/shell run shared g", "g", ("guard",))

    async def test_tickingarea_name_and_rotation_use_advertised_slots(self):
        packet = self.b.AvailableCommandsPacket
        values = ("add", "circle", "true", "false", "preload", "rotated", "align", "run")
        add, circle, boolean, preload, rotated, align, run = (0x00300000 + i for i in range(7))
        position, integer, string, rval, chain = 0x00100040, 0x00100001, 0x00100038, 0x00100004, 0x08100000
        name = packet.ParamData(name="name", parse_symbol=string, optional=True)
        preload_option = packet.ParamData(name="preload", parse_symbol=boolean, optional=True)
        ticking_overloads = [
            packet.OverloadData(is_chaining=False, params=[*self.overload(*symbols).params, name, preload_option])
            for symbols in ((add, circle, position, integer), (add, position, position))
        ]
        ticking_overloads.append(packet.OverloadData(is_chaining=False, params=[
            packet.ParamData(name="mode", parse_symbol=preload),
            packet.ParamData(name="name", parse_symbol=string),
            preload_option,
        ]))

        def advertise(pitch=rval, axes_name="axes"):
            return packet(
                enum_values=values, chained_subcommand_values=values,
                enums=[
                    packet.EnumData(name=enum, values=indices)
                    for enum, indices in (
                        ("TickingAreaModeAdd", (0,)), ("AddTickingAreaType", (1,)), ("Boolean", (2, 3)),
                        ("TickingAreaModePreload", (4,)), ("Option_Rotated", (5,)), ("Option_Align", (6,)),
                        ("Option_Run", (7,)),
                    )
                ],
                chained_subcommands=[packet.ChainedSubcommandData(name="ExecuteChainedOption_0", values=[
                    packet.ChainedSubcommandRelationship(sub_command_first_value=value, sub_command_second_value=enum)
                    for value, enum in ((5, 4), (6, 5), (7, 6))
                ])],
                commands=[
                    *(packet.CommandData(name=label, alias_enum=-1, overloads=ticking_overloads)
                      for label in ("tickingarea", "custom")),
                    packet.CommandData(name="execute", alias_enum=-1, chained_subcommand_indexes=(0,), overloads=[
                        packet.OverloadData(is_chaining=True, params=[
                            packet.ParamData(name=label, parse_symbol=symbol)
                            for label, symbol in (
                                ("subcommand", rotated), ("yaw", rval), ("pitch", pitch), ("chainedCommand", chain),
                            )
                        ]),
                        packet.OverloadData(is_chaining=True, params=[
                            packet.ParamData(name=label, parse_symbol=symbol)
                            for label, symbol in (
                                ("subcommand", align), (axes_name, string), ("chainedCommand", chain),
                            )
                        ]),
                        self.overload(run, 0x0010005A, chaining=True),
                    ]),
                    packet.CommandData(name="say", alias_enum=-1),
                ],
            )

        await self.join(advertise())

        def query(text, active, expected):
            with self.subTest(text=text):
                sent = tuple(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), expected))
                self.assertEqual(tuple(self.wire.sent), sent)

        circle_command = "tickingarea add circle 8 220 8 1"
        query(f"/{circle_command} named-iron t", "t", ("true",))
        query(f" \t/execute run {circle_command} section_2 f", "f", ("false",))
        query("/tickingarea add 0 220 0 15 220 15 lids ", "", ("true", "false"))
        query(f"/{circle_command} gameid.probe-1 f", "f", ("false",))
        query(f"/execute run {circle_command} gameid.probe-1 f", "f", ("false",))
        query("/tickingarea add 0 220 0 15 220 15 gameid.probe-1 t", "t", ("true",))
        query("/execute run tickingarea add 0 220 0 15 220 15 gameid.probe-1 ", "", ("true", "false"))
        query(f"/{circle_command} gameid.probe-1", "gameid.probe-1", ())
        query(f"/{circle_command} named-iron", "named-iron", ())
        for invalid in ('"gameid.probe-1"', '"gameid.probe-1', "@s", "gameid:probe-1", "gameid/probe-1", "区块", ""):
            query(f"/{circle_command} {invalid} t", "t", ())
        query(f"/{circle_command.replace('tickingarea', 'custom')} named-iron t", "t", ())
        query("/tickingarea preload named-iron t", "t", ("true",))
        query(" \t/execute run tickingarea preload area_7 f", "f", ("false",))
        query("/tickingarea preload area_7", "area_7", ())
        query('/tickingarea preload "area.7" t', "t", ("true",))
        query('/tickingarea preload area.7 f', "f", ("false",))
        query('/tickingarea preload "area.7 t', "t", ())
        query("/tickingarea preload area_7:other t", "t", ())
        query("/custom preload named-iron t", "t", ())
        query("/execute rotated +.25 -90.0 r", "r", ("rotated", "run"))
        query("/execute run execute rotated 0 0 run sa", "sa", ("say",))
        query("/execute rotated 0 0", "0", ())
        for angles in ("~ ~", "0 ~", "0~", "~.25 ~-.5", "~15~-0.5"):
            query(f"/execute rotated {angles} r", "r", ("rotated", "run"))
        query("/execute rotated ~ ~1r", "r", ("rotated", "run"))
        query("/execute run execute rotated ~~run sa", "sa", ("say",))
        query("/execute rotated ~~", "~~", ())
        query("/execute rotated ~ r", "r", ())
        query("/execute rotated ~ 0r", "0r", ())
        for invalid in ("1e2", '"0"', "inf", ".25", "^", "~1e2", "~+", "~.", "~1.2.3"):
            query(f"/execute rotated 0 {invalid} r", "r", ())
        for axes in ("x", "yx", "xyz", "zyx", '"yz"'):
            query(f"/execute align {axes} r", "r", ("rotated", "run"))
        query("/execute run execute align yz rotated ~ ~ run sa", "sa", ("say",))
        query("/execute align xyz", "xyz", ())
        for axes in ("named-iron", "xx", "XYZ", "x:y", "xyzw", '"x y"', '"xyz', "xyzrun"):
            query(f"/execute align {axes} r", "r", ())

        await self.deliver(advertise(pitch=integer, axes_name="not_axes"))
        query("/execute rotated 0 0 r", "r", ())
        query("/execute rotated ~ ~ r", "r", ())
        query("/execute align xyz r", "r", ())

    async def test_schedule_and_loot_use_the_advertised_postfix_and_current_tools(self):
        packet = self.b.AvailableCommandsPacket
        enum = 0x00300000
        postfix = 0x01000000
        path, integer, position, table, soft = 0x00100011, 0x00100001, 0x00100041, 0x00100038, 0x04100000

        def overload(parameters, optional_from):
            return packet.OverloadData(params=[
                packet.ParamData(name=name, parse_symbol=symbol, optional=index >= optional_from)
                for index, (name, symbol) in enumerate(parameters)
            ])

        def advertisement():
            return packet(
                enum_values=("delay", "add", "replace", "append", "spawn", "loot", "kill"),
                enums=[packet.EnumData(name=name, values=values) for name, values in (
                    ("ScheduleActionDelay", (0,)), ("RequestActionAdd", (1,)), ("DelayMode", (2, 3)),
                    ("TargetSpawn", (4,)), ("SourceLoot", (5,)), ("SourceKill", (6,)),
                )],
                postfixes=("l", "d", "s"),
                soft_enums=[packet.SoftEnumData(name="Tool", values=("mainhand", "diamond_axe", "offhand"))],
                commands=[packet.CommandData(name="schedule", alias_enum=-1, overloads=[
                    overload((("mode", enum), ("condition", enum + 1), ("function", path),
                              ("time", duration), ("DelayMode", enum + 2)), 4)
                    for duration in (integer, postfix, postfix + 2, postfix + 5)
                ]), packet.CommandData(name="loot", alias_enum=-1, overloads=[
                    overload((("target", enum + 3), ("position", position), ("source", enum + 4),
                              ("loot_table", table), ("<tool>|mainhand|offhand", soft)), 4),
                    overload((("target", enum + 3), ("position", position), ("source", enum + 5),
                              ("entity", 0x00100008), ("<tool>|mainhand|offhand", soft)), 4),
                ])],
            )

        await self.join(advertisement())
        sent = tuple(self.wire.sent)

        def query(stem, active, tokens):
            text = stem + active
            self.assertEqual(self.bot.complete_command_with_span(text), CommandCompletion(len(stem), len(text), tokens))
            self.assertEqual(self.bot.complete_command(text), tokens)
            self.assertEqual(tuple(self.wire.sent), sent)

        query("/schedule delay add resource 100 ", "", ("replace", "append"))
        query('/schedule delay add "group/resource.1" 10s ', "a", ("append",))
        for bad in ("10l", "10t", "10d", "10S", "10 s", "2147483648s"):
            query(f"/schedule delay add resource {bad} ", "r", ())
        query('/schedule delay add "group/res ource" 10s ', "r", ())
        query('/loot spawn ~ ~ ~ loot "entities/pig" ', "", ("diamond_axe",))
        query('/loot spawn ~ ~ ~ loot "entities/pig" ', "main", ())
        query("/loot spawn ~ ~ ~ kill @s ", "main", ("mainhand",))
        query("/loot spawn ~ ~ ~ loot entities/pig ", "dia", ())

        await self.deliver(self.b.UpdateSoftEnumPacket(
            enum_name="Tool", type=self.b.SoftEnumUpdateType.REPLACE, values=("diamond_shovel", "offhand", "mainhand"),
        ))
        query('/loot spawn ~ ~ ~ loot "entities/pig" ', "dia", ("diamond_shovel",))
        query('/loot spawn ~ ~ ~ loot "entities/pig" ', "off", ())
        query("/loot spawn ~ ~ ~ kill @s ", "off", ("offhand",))

    async def test_clock_markers_and_player_arguments_after_resource_values(self):
        b = self.b
        packet = b.AvailableCommandsPacket
        enum, clock = 0x00300000, 0x04100000
        target, text, marker, levels = 0x00100008, 0x00100038, 0x00100056, 0x01000001
        peer = UUID(int=41)

        def overload(*required, optional):
            return packet.OverloadData(params=[
                packet.ParamData(name=name, parse_symbol=symbol, optional=(name, symbol) == optional)
                for name, symbol in (*required, optional)
            ])

        await self.join(packet(
            enum_values=("set", "of", "next", "previous", "stay", "change", "npc"),
            enums=[packet.EnumData(name=name, values=values) for name, values in (
                ("TimeModeSet", (0,)), ("TimeOfCommand", (1,)), ("TimeMarkerOccurrence", (2, 3, 4)),
                ("DialogueChangeAction", (5,)), ("EntityTypeSelector", (6,)),
            )],
            postfixes=("s", "l"),
            soft_enums=[packet.SoftEnumData(name="WorldClocks", values=("minecraft:overworld",))],
            commands=[packet.CommandData(name="time", alias_enum=-1, overloads=[
                overload(("mode", enum), ("timeMarkerName", marker), optional=("timeMarkerOccurrence", enum + 2)),
                overload(("command", enum + 1), ("clockName", clock), ("mode", enum), ("timeMarkerName", marker),
                         optional=("timeMarkerOccurrence", enum + 2)),
            ]), packet.CommandData(name="xp", alias_enum=-1, overloads=[
                overload(("amount", levels), optional=("player", target)),
            ]), packet.CommandData(name="playsound", alias_enum=-1, overloads=[
                overload(("sound", text), optional=("player", target)),
            ]), packet.CommandData(name="dialogue", alias_enum=-1, overloads=[
                overload(("change", enum + 3), ("npc", target), ("sceneName", text), optional=("players", target)),
            ])],
        ), b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
            action=b.PlayerListPacketType.ADD, uuid=peer, name="ResourcePlayer",
        )]))
        sent = tuple(self.wire.sent)

        def query(stem, active, tokens):
            query_text = stem + active
            self.assertEqual(self.bot.complete_command_with_span(query_text), CommandCompletion(len(stem), len(query_text), tokens))
            self.assertEqual(self.bot.complete_command(query_text), tokens)
            self.assertEqual(tuple(self.wire.sent), sent)

        query('/time of minecraft:overworld set "minecraft:noon" ', "pr", ("previous",))
        query("/time set ep_missing ", "", ("next", "previous", "stay"))
        query("/time set ", "ep", ())
        query("/time set 123 ", "n", ())
        query("/time of ep:missing set day ", "n", ())
        query('/playsound "minecraft:random.pop" ', "Res", ("ResourcePlayer",))
        query("/playsound random.pop ", "Res", ("ResourcePlayer",))
        query("/dialogue change @e[type=npc,c=1] registered_scene ", "Res", ("ResourcePlayer",))
        query("/dialogue change @e[type=npc,c=2] registered_scene ", "Res", ())
        query("/xp -03L ", "Res", ("ResourcePlayer",))
        query("/xp 03l ", "Res", ("ResourcePlayer",))
        for invalid in ("03s", "03 L", "+3L", "2147483648L"):
            query(f"/xp {invalid} ", "Res", ())

        await self.deliver(b.PlayerListPacket(entries=[b.PlayerListPacket.RemoveEntry(
            action=b.PlayerListPacketType.REMOVE, uuid=peer,
        )]))
        query("/playsound random.pop ", "Res", ())
        query("/dialogue change @e[type=npc,c=1] registered_scene ", "Res", ())
        query("/xp 03l ", "Res", ())

    async def test_camera_rotation_continues_to_advertised_offsets(self):
        packet = self.b.AvailableCommandsPacket
        values = ("set", "rot", "view_offset", "entity_offset", "other_offset", "run", "ease", "linear")
        set_camera, rot, view, entity, other, run, ease, linear = (
            0x00300000 + index for index in range(len(values))
        )
        selection, val, rval = 0x00100008, 0x00100003, 0x00100004
        view_offset = (("view_offset", view), ("xViewOffset", val), ("yViewOffset", val))
        entity_offset = (("entity_offset", entity), ("xEntityOffset", val), ("yEntityOffset", val), ("zEntityOffset", val))

        def advertise(*tails, y_rot=rval, preset_enum="CameraPresets", before_rotation=()):
            prefix = (
                ("players", selection), ("set", set_camera), ("preset", 0x04100000), *before_rotation,
                ("rot", rot), ("xRot", rval), ("yRot", y_rot),
            )
            overloads = [
                packet.OverloadData(is_chaining=False, params=[
                    packet.ParamData(name=name, parse_symbol=symbol) for name, symbol in (*prefix, *tail)
                ])
                for tail in tails
            ]
            return packet(
                enum_values=values, chained_subcommand_values=("run",),
                enums=[packet.EnumData(name=name, values=(index,)) for index, name in enumerate(values)],
                soft_enums=[packet.SoftEnumData(name=preset_enum, values=("minecraft:free",))],
                chained_subcommands=[packet.ChainedSubcommandData(name="ExecuteChainedOption_0", values=[
                    packet.ChainedSubcommandRelationship(sub_command_first_value=0, sub_command_second_value=5),
                ])],
                commands=[
                    *(packet.CommandData(name=name, alias_enum=-1, overloads=overloads) for name in ("camera", "custom")),
                    packet.CommandData(name="execute", alias_enum=-1, chained_subcommand_indexes=(0,), overloads=[
                        self.overload(run, 0x0010005A, chaining=True),
                    ]),
                ],
            )

        await self.join(advertise(view_offset, entity_offset, view_offset + entity_offset,
                                  (("other_offset", other), *view_offset[1:])))

        def query(text, active, tokens):
            with self.subTest(text=text):
                sent = tuple(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), tokens)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), tokens))
                self.assertEqual(tuple(self.wire.sent), sent)

        stem = "/camera @s set minecraft:free rot "
        query(stem + "~ ~ ", "", ("view_offset", "entity_offset"))
        query(stem + "15 -30 v", "v", ("view_offset",))
        query(stem + "~ ~1v", "v", ("view_offset",))
        query(" \t/execute run\t" + stem[1:] + "~.5~-.5 e", "e", ("entity_offset",))
        query(stem + "~ ~ view_offset 0.25 -0.5 e", "e", ("entity_offset",))
        query(stem + "~ ~ view_offset ~0.25 -0.5 e", "e", ())
        query(stem + "~ ~ o", "o", ())
        query(stem + "~ ~", "~", ())
        query(stem + "~ v", "v", ())
        query(stem + "~ 0v", "0v", ())
        query(stem.replace("/camera ", "/custom ") + "~ ~ v", "v", ())

        await self.deliver(advertise(view_offset))
        query(stem + "~ ~ ", "", ("view_offset",))
        await self.deliver(advertise(view_offset, y_rot=val))
        query(stem + "~ ~ v", "v", ())
        await self.deliver(advertise(view_offset, preset_enum="OtherPresets"))
        query(stem + "~ ~ v", "v", ())

        easing = (("ease", ease), ("easeTime", val), ("easeType", linear))
        await self.deliver(advertise(view_offset, entity_offset, view_offset + entity_offset, before_rotation=easing))
        eased = "/camera @s set minecraft:free ease 0.25 linear rot "
        query(eased + "~ ~ v", "v", ("view_offset",))
        query("/execute run " + eased[1:] + "0~.5 e", "e", ("entity_offset",))
        query(eased + "~ ~ view_offset 0.25 -0.5 e", "e", ("entity_offset",))
        query(eased.replace("linear", "unknown") + "~ ~ v", "v", ())
        query(eased.replace("0.25", "~0.25") + "~ ~ v", "v", ())
        unknown_duration = (("ease", ease), ("easeTime", 0x100038), ("easeType", linear))
        await self.deliver(advertise(view_offset, before_rotation=unknown_duration))
        query(eased + "~ ~ v", "v", ())

    async def test_teleport_rotation_continues_to_advertised_booleans(self):
        packet = self.b.AvailableCommandsPacket
        alias, boolean, run = 0x00300000, 0x00300001, 0x00300002
        position, selection, rval, val = 0x00100041, 0x00100008, 0x00100004, 0x00100003

        def advertise(*, pitch=rval, boolean_name="Boolean", rotated=True):
            destination = packet.ParamData(name="destination", parse_symbol=position)
            victim = packet.ParamData(name="victim", parse_symbol=selection)
            checks = [
                packet.ParamData(name=name, parse_symbol=boolean, optional=True)
                for name in ("checkForBlocks", "forceProvidedPositionOnDimensionChange")
            ]
            turns = [
                packet.ParamData(name=name, parse_symbol=symbol, optional=True)
                for name, symbol in (("yRot", rval), ("xRot", pitch))
            ]

            def overload(params):
                return packet.OverloadData(is_chaining=False, params=params)

            rows = [overload([destination, *checks]), overload([victim, destination, *checks])]
            if rotated:
                rows.extend((
                    overload([destination, *turns, *checks]),
                    overload([victim, destination, *turns, *checks]),
                ))
            return packet(
                enum_values=("teleport", "tp", "true", "false", "run"), chained_subcommand_values=("run",),
                enums=[
                    packet.EnumData(name="teleportCommandAliases", values=(0, 1)),
                    packet.EnumData(name=boolean_name, values=(2, 3)),
                    packet.EnumData(name="Option_Run", values=(4,)),
                ],
                chained_subcommands=[packet.ChainedSubcommandData(name="ExecuteChainedOption_0", values=[
                    packet.ChainedSubcommandRelationship(sub_command_first_value=0, sub_command_second_value=2),
                ])],
                commands=[
                    packet.CommandData(name="teleport", alias_enum=0, overloads=rows),
                    packet.CommandData(name="other", alias_enum=-1, overloads=rows),
                    packet.CommandData(name="execute", alias_enum=-1, chained_subcommand_indexes=(0,), overloads=[
                        self.overload(run, 0x0010005A, chaining=True),
                    ]),
                ],
            )

        await self.join(advertise())

        def query(text, active, tokens):
            with self.subTest(text=text):
                sent = tuple(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), tokens)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), tokens))
                self.assertEqual(tuple(self.wire.sent), sent)

        self.assertEqual(self.bot.complete_command_with_span("/tp 8 220 8 -90.0 0 t"),
                         CommandCompletion(20, 21, ("true",)))
        self.assertEqual(self.bot.complete_command_with_span("/execute run tp 8 220 8 -90.0 0 t"),
                         CommandCompletion(32, 33, ("true",)))
        query("/teleport 8 220 8 -90.0 0 f", "f", ("false",))
        query(" \t/execute run\tteleport @s 8 220 8 ~-90~0f", "f", ("false",))
        query("/tp 8 220 8 -90.0 0 false t", "t", ("true",))
        query("/tp 8 220 8 -90.0 0 ", "", ("true", "false"))
        query("/tp 8 220 8 t", "t", ("true",))
        query("/tp 8 220 8 -90.0 t", "t", ())
        query("/tp 8 220 8 -90.0 0t", "0t", ())
        query("/tp 8 220 8 -90.0 ~1e1 t", "t", ())
        query("/tp 8 220 8 -90.0 ^ t", "t", ())
        query("/other 8 220 8 -90.0 0 t", "t", ())
        await self.deliver(advertise(pitch=val))
        query("/tp 8 220 8 -90.0 0 t", "t", ())
        await self.deliver(advertise(boolean_name="CustomBoolean"))
        query("/tp 8 220 8 -90.0 0 t", "t", ())
        await self.deliver(advertise(rotated=False))
        query("/tp 8 220 8 -90.0 0 t", "t", ())
        query("/tp 8 220 8 t", "t", ("true",))

    async def test_summon_rotation_continues_to_current_entity_events(self):
        packet = self.b.AvailableCommandsPacket
        entity, run, events = 0x00300000, 0x00300001, 0x04100000
        position, rval, string = 0x00100041, 0x00100004, 0x00100038

        def advertise(event_name):
            rotation = packet.OverloadData(is_chaining=False, params=[
                packet.ParamData(name=name, parse_symbol=symbol, optional=index > 0)
                for index, (name, symbol) in enumerate((
                    ("entityType", entity), ("spawnPos", position), ("yRot", rval), ("xRot", rval),
                    ("spawnEvent", events), ("nameTag", string),
                ))
            ])
            return packet(
                enum_values=("villager", "horse", "run"), chained_subcommand_values=("run",),
                enums=[
                    packet.EnumData(name="EntityType", values=(0, 1)),
                    packet.EnumData(name="Option_Run", values=(2,)),
                ],
                soft_enums=[packet.SoftEnumData(name=event_name, values=("minecraft:become_farmer",))],
                chained_subcommands=[packet.ChainedSubcommandData(name="ExecuteChainedOption_0", values=[
                    packet.ChainedSubcommandRelationship(sub_command_first_value=0, sub_command_second_value=1),
                ])],
                commands=[
                    *(packet.CommandData(name=name, alias_enum=-1, overloads=[rotation]) for name in ("summon", "custom")),
                    packet.CommandData(name="execute", alias_enum=-1, chained_subcommand_indexes=(0,), overloads=[
                        self.overload(run, 0x0010005A, chaining=True),
                    ]),
                ],
            )

        await self.join(advertise("EntityEvents"))

        def query(text, active, tokens):
            with self.subTest(text=text):
                sent = tuple(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), tokens)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), tokens))
                self.assertEqual(tuple(self.wire.sent), sent)

        direct = "/summon villager 9.5 220 7.5 0 0 "
        embedded = " \t/execute run\tsummon horse ~~~ ~ ~1"
        partial = "minecraft:become_"
        query(direct + partial, partial, ("minecraft:become_farmer",))
        query(embedded + partial, partial, ("minecraft:become_farmer",))
        query(direct + "minecraft:become_farmer N", "N", ())
        query(direct.replace("villager", "unadvertised") + partial, partial, ())
        query(direct.replace("0 0 ", "0 ^ ") + partial, partial, ())
        query(direct.replace("/summon", "/custom") + partial, partial, ())

        update = self.b.SoftEnumUpdateType
        for operation, enum, value, tokens in (
            (update.ADD, "UnrelatedEvents", "minecraft:become_other", ("minecraft:become_farmer",)),
            (update.ADD, "EntityEvents", "minecraft:become_test", ("minecraft:become_farmer", "minecraft:become_test")),
            (update.REMOVE, "EntityEvents", "minecraft:become_farmer", ("minecraft:become_test",)),
            (update.REPLACE, "EntityEvents", "minecraft:become_replacement", ("minecraft:become_replacement",)),
        ):
            await self.deliver(self.b.UpdateSoftEnumPacket(enum_name=enum, type=operation, values=(value,)))
            query(direct + partial, partial, tokens)
            query(embedded + partial, partial, tokens)
        await self.deliver(advertise("UnrelatedEvents"))
        query(direct + partial, partial, ())

    async def test_spreadplayers_consumes_coordinates_and_distances_before_selection(self):
        packet = self.b.AvailableCommandsPacket
        val, rval, selection = 0x00100003, 0x00100004, 0x00100008
        shape = packet.OverloadData(is_chaining=False, params=[
            packet.ParamData(name=name, parse_symbol=symbol, optional=name == "maxHeight")
            for name, symbol in (("x", rval), ("z", rval), ("spreadDistance", val),
                                 ("maxRange", val), ("victim", selection), ("maxHeight", rval))
        ])
        await self.join(packet(commands=[
            packet.CommandData(name=name, alias_enum=-1, overloads=[shape]) for name in ("spreadplayers", "other")
        ]))
        members = self.b.PlayerListPacket
        await self.deliver(members(entries=[members.AddEntry(
            action=self.b.PlayerListPacketType.ADD, uuid=UUID(int=42), name="Rval Player",
        )]))

        sent = tuple(self.wire.sent)
        for text, active, tokens in (
            ("/spreadplayers 8 8 1 4 Rv", "Rv", ('"Rval Player"',)),
            ("/spreadplayers ~ ~ 1.25 4.5 Rv", "Rv", ('"Rval Player"',)),
            ("/spreadplayers ~.5~-.5 1 4 \"Rval P", '"Rval P', ('"Rval Player"',)),
            ("/spreadplayers 8~ 1 4 Rv", "Rv", ('"Rval Player"',)),
            ("/spreadplayers ^ ^ 1 4 Rv", "Rv", ()),
            ("/spreadplayers ~ ~ ~1 4 Rv", "Rv", ()),
            ("/spreadplayers 8 ~+ 1 4 Rv", "Rv", ()),
            ("/spreadplayers 8 .5 1 4 Rv", "Rv", ()),
            ("/spreadplayers 8 8 1 Rv", "Rv", ()),
            ("/spreadplayers 8 8 1 4 @s ", "", ()),
            ('/spreadplayers 8 8 1 4 "Rval Player" 25', "25", ()),
            ("/other 8 8 1 4 Rv", "Rv", ()),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.bot.complete_command(text), tokens)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), tokens))
                self.assertEqual(tuple(self.wire.sent), sent)

    async def test_named_structure_positions_continue_to_advertised_options(self):
        packet = self.b.AvailableCommandsPacket
        load, save, rotation, mode, custom = (0x00300000 + index for index in range(5))
        name, pos = 0x00100038, 0x00100040

        def overload(action, *coordinates, tail):
            fields = [("action", action), ("name", name), *((label, pos) for label in coordinates), ("option", tail)]
            return packet.OverloadData(is_chaining=False, params=[
                packet.ParamData(name=label, parse_symbol=symbol, optional=label == "option")
                for label, symbol in fields
            ])

        await self.join(packet(
            enum_values=("load", "save", "90_degrees", "memory"),
            enums=[
                packet.EnumData(name=label, values=(value,)) for label, value in (
                    ("StructureLoadAction", 0), ("StructureSaveAction", 1), ("Rotation", 2),
                    ("StructureSaveMode", 3), ("UnknownLoadAction", 0),
                )
            ],
            commands=[
                packet.CommandData(name="structure", alias_enum=-1, overloads=[
                    overload(load, "to", tail=rotation),
                    overload(save, "from", "to", tail=mode),
                ]),
                packet.CommandData(name="custom", alias_enum=-1, overloads=[overload(custom, "to", tail=rotation)]),
            ],
        ))
        sent = tuple(self.wire.sent)
        for text, active, expected in (
            ("/structure load endpilot:speed 8 220 8 9", "9", ("90_degrees",)),
            ("/structure load endpilot:unknown 8 220 8 9", "9", ("90_degrees",)),
            ("/structure load endpilot:unknown", "endpilot:unknown", ()),
            ("/structure load endpilot:", "endpilot:", ()),
            ("/structure load speed ~~~ 9", "9", ("90_degrees",)),
            ("/structure save endpilot:layout-q.1 8 220 8 9 221 9 m", "m", ("memory",)),
            ("/structure save endpilot:layout-q.1 8 220 8 m", "m", ()),
            ("/structure load :speed 8 220 8 9", "9", ()),
            ("/structure load endpilot:speed/part 8 220 8 9", "9", ()),
            ("/structure load endpilot:speed:part 8 220 8 9", "9", ()),
            ("/structure load endpilot:speed 8 fail 8 9", "9", ()),
            ("/custom load endpilot:speed 8 220 8 9", "9", ()),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text)-len(active), len(text), expected))
                self.assertEqual(tuple(self.wire.sent), sent)

    async def test_single_entity_selector_only_continues_through_matching_target_overloads(self):
        packet = self.b.AvailableCommandsPacket
        boolean, facing = 0x00300000, 0x00300001
        selection, position = 0x00100008, 0x00100041

        def overload(*fields, check="checkForBlocks"):
            checks = ((check, boolean), ("forceProvidedPositionOnDimensionChange", boolean))
            return packet.OverloadData(is_chaining=False, params=[
                packet.ParamData(name=name, parse_symbol=symbol, optional=index >= len(fields))
                for index, (name, symbol) in enumerate((*fields, *checks))
            ])

        given = ("victim", selection)
        destination = ("destination", selection)
        angle = (("destination", position), ("facing", facing), ("lookAtEntity", selection))
        await self.join(packet(
            enum_values=("true", "false", "facing", "armor_stand", "minecraft:armor_stand"),
            enums=[
                packet.EnumData(name="Boolean", values=(0, 1)),
                packet.EnumData(name="TeleportFacing", values=(2,)),
                packet.EnumData(name="EntityTypeSelector", values=(3, 4)),
            ],
            commands=[
                packet.CommandData(name="teleport", alias_enum=-1, overloads=[
                    overload(given, destination), overload(*angle), overload(given, *angle),
                ]),
                packet.CommandData(name="other", alias_enum=-1, overloads=[
                    overload(given, destination, check="differentFlag"),
                ]),
            ],
        ))
        sent = tuple(self.wire.sent)
        good = "@e[type=armor_stand,c=1]"
        for text, active, expected in (
            (f"/teleport @s {good} t", "t", ("true",)),
            (f"/teleport 8 220 8 facing {good}f", "f", ("false",)),
            (f"/teleport @s 8 220 8 facing {good} true f", "f", ("false",)),
            ("/teleport @s @e[c=+01, type=minecraft:armor_stand] t", "t", ("true",)),
            ("/teleport @s @e[tag=Anchor,c=-1] t", "t", ("true",)),
            ("/teleport @s @p t", "t", ("true",)),
            (f"/teleport {good} t", "t", ()),
            (f"/other @s {good} t", "t", ()),
            (f"/teleport @s {good} -90.0 t", "t", ()),
            ("/teleport @s @e[type=armor_stand] t", "t", ()),
            ("/teleport @s @e[type=armor_stand,c=2] t", "t", ()),
            ("/teleport @s @e[type=armor_stand,c=1,c=1] t", "t", ()),
            ("/teleport @s @e[type=armor_stand,c=1,] t", "t", ()),
            ("/teleport @s @e[type=armor_stand,c=1 t", "t", ()),
            ("/teleport @s @e[type=bad_entity,c=1] t", "t", ()),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text)-len(active), len(text), expected))
                self.assertEqual(tuple(self.wire.sent), sent)

    async def test_scoreboard_continuation_uses_advertised_operator_and_range_slots(self):
        packet = self.b.AvailableCommandsPacket
        values = ("players", "operation", "if", "unless", "score", "matches", "rotated", "run")
        players, operation, condition, score, matches, rotated, run = (0x00300000 + i for i in range(7))
        wildcard_target, target, objective = 0x0010000A, 0x00100008, 0x04100000
        operator, compare, score_range, chain = 0x00100006, 0x00100007, 0x00100017, 0x08100000

        def param(name, symbol, *, optional=False):
            return packet.ParamData(name=name, parse_symbol=symbol, optional=optional)

        def advertise(*, wrong_slots=False):
            operation_overload = packet.OverloadData(is_chaining=False, params=[
                param("category", players), param("action", operation), param("targetName", wildcard_target),
                param("targetObjective", objective), param("operation", compare if wrong_slots else operator),
                param("selector", wildcard_target), param("objective", objective),
            ])
            condition_parameters = [
                param("subcommand", condition), param("secondary subcommand", score),
                param("target", target), param("objective", objective),
            ]
            chain_end = param("chainedCommand", chain, optional=True)
            return packet(
                enum_values=values, chained_subcommand_values=values,
                enums=[
                    packet.EnumData(name=name, values=indices)
                    for name, indices in (
                        ("ScoreboardPlayersCategory", (0,)), ("ScoreboardOperationAction", (1,)),
                        ("Option_If_Unless", (2, 3)), ("Option_Condition_Score", (4,)),
                        ("ScoreRangeMode", (5,)), ("Option_Rotated", (6,)), ("Option_Run", (7,)),
                    )
                ],
                soft_enums=[packet.SoftEnumData(name="ScoreboardObjectives", values=("sq_a", "sq_b"))],
                chained_subcommands=[packet.ChainedSubcommandData(name="ExecuteChainedOption_0", values=[
                    packet.ChainedSubcommandRelationship(sub_command_first_value=value, sub_command_second_value=enum)
                    for value, enum in ((2, 2), (3, 2), (6, 5), (7, 6))
                ])],
                commands=[
                    packet.CommandData(name="scoreboard", alias_enum=-1, overloads=[operation_overload]),
                    packet.CommandData(name="custom", alias_enum=-1, overloads=[operation_overload]),
                    packet.CommandData(name="execute", alias_enum=-1, chained_subcommand_indexes=(0,), overloads=[
                        packet.OverloadData(is_chaining=True, params=[
                            *condition_parameters, param("operation", operator if wrong_slots else compare),
                            param("source", target), param("objective", objective), chain_end,
                        ]),
                        packet.OverloadData(is_chaining=True, params=[
                            *condition_parameters, param("matches", matches),
                            param("range", 0x00100005 if wrong_slots else score_range), chain_end,
                        ]),
                        self.overload(rotated, chain, chaining=True),
                        self.overload(run, 0x0010005A, chaining=True),
                    ]),
                    packet.CommandData(name="say", alias_enum=-1),
                ],
            )

        await self.join(advertise())

        def query(text, active, expected=()):
            with self.subTest(text=text):
                sent = tuple(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), expected))
                self.assertEqual(tuple(self.wire.sent), sent)

        board = "/scoreboard players operation Probe sq_a"
        compare_score = "/execute if score @s sq_a"
        match_score = " \t/execute run execute unless score @s sq_a matches"
        query(f"{board} ><Source sq_", "sq_", ("sq_a", "sq_b"))
        query(f"{board} += Source sq_b", "sq_b", ("sq_b",))
        for invalid in ("<=", "< >", "==", "+"):
            query(f"{board} {invalid} Source sq_", "sq_")
        query("/custom players operation Probe sq_a =Source sq_", "sq_")
        query(f"{compare_score} =@s sq_", "sq_", ("sq_a", "sq_b"))
        query(f"{compare_score} >= @s sq_b run sa", "sa", ("say",))
        query(f"{compare_score} >< @s sq_b r", "r")
        query(f"{compare_score} = Probe sq_", "sq_")
        for spelling in ("7", "..7", "7..", "7 .. 7", "8..7", "-2147483648..2147483647"):
            query(f"{match_score} {spelling} r", "r", ("rotated", "run"))
        query(f"{match_score} 7..r", "r", ("rotated", "run"))
        query(f"{match_score} 7 ..run sa", "sa", ("say",))
        for invalid in ("..", "+7", "7..+7", "7...7", "..2147483648", "-2147483649..", "7e0", "7..7run"):
            query(f"{match_score} {invalid} r", "r")
        for unfinished in ("7", "7..", "7..7", "7..7r"):
            query(f"{match_score} {unfinished}", unfinished)

        await self.deliver(advertise(wrong_slots=True))
        query(f"{board} =Source sq_", "sq_")
        query(f"{compare_score} =@s sq_", "sq_")
        query(f"{match_score} 7..r", "7..r")
        query(f"{match_score.rsplit(' ', 1)[0]} m", "m", ("matches",))

    async def test_val_completion_uses_exact_single_precision_boundaries(self):
        packet = self.b.AvailableCommandsPacket
        val, relative_value, detail = 0x00100003, 0x00100004, 0x00300000
        await self.join(packet(
            enum_values=("legend",),
            enums=[packet.EnumData(name="Detail", values=(0,))],
            commands=[
                packet.CommandData(name="measure", alias_enum=-1, overloads=[self.overload(val, detail)]),
                packet.CommandData(name="relative", alias_enum=-1, overloads=[self.overload(relative_value, detail)]),
            ],
        ))

        def query(text, active, expected):
            with self.subTest(text=text):
                sent = list(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), expected))
                self.assertEqual(self.wire.sent, sent)

        zero_midpoint_digits = 5 ** 150
        overflow_midpoint = (1 << 128) - (1 << 103)
        with localcontext(prec=1, Emin=-3, Emax=3):
            for word in (
                "0", "-000.0000", "3", "+.25", "-.25", "1.", "+0.25", "000.25",
                str(overflow_midpoint - 1), str(-(overflow_midpoint - 1)),
                f"0.{zero_midpoint_digits + 1:0150d}", f"-0.{zero_midpoint_digits + 1:0150d}",
            ):
                query(f"/measure {word} l", "l", ("legend",))
            for word in (
                ".25", ".", "-", "+.", "0..25", "1_0", "１", "2.5e-1", "1E2", "NaN", "-inf",
                '"0.25"', "~0.25", str(overflow_midpoint), str(-overflow_midpoint),
                f"0.{zero_midpoint_digits:0150d}", f"0.{zero_midpoint_digits - 1:0150d}",
            ):
                query(f"/measure {word} l", "l", ())
            query("/measure +.25", "+.25", ())
            query("/measure +.25 ", "", ("legend",))
            query("/relative 0.25 l", "l", ())
            query("/relative ~0.25 l", "l", ())

    async def test_position_parameters_consume_three_complete_words_per_position(self):
        packet = self.b.AvailableCommandsPacket
        position, block_position, float_value, wildcard_integer = 0x00100041, 0x00100040, 0x00100002, 0x00100005
        first, second, label = 0x00300000, 0x00300001, 0x00300002
        await self.join(packet(
            enum_values=("map", "mark", "merge", "area~name"),
            enums=[packet.EnumData(name="First", values=(0, 1)), packet.EnumData(name="Second", values=(1, 2)),
                   packet.EnumData(name="Label", values=(3,))],
            commands=[
                packet.CommandData(name="region", alias_enum=-1, overloads=[
                    self.overload(position, block_position, first),
                    self.overload(position, block_position, second),
                ]),
                packet.CommandData(name="lookup", alias_enum=-1, overloads=[self.overload(label, first)]),
                packet.CommandData(name="floatvalue", alias_enum=-1, overloads=[self.overload(float_value, first)]),
                packet.CommandData(name="wildcard", alias_enum=-1, overloads=[self.overload(wildcard_integer, first)]),
            ],
        ))

        def query(text, active, expected):
            with self.subTest(text=text):
                sent = list(self.wire.sent)
                self.assertEqual(self.bot.complete_command(text), expected)
                self.assertEqual(self.bot.complete_command_with_span(text),
                                 CommandCompletion(len(text) - len(active), len(text), expected))
                self.assertEqual(self.wire.sent, sent)

        candidates = ("map", "mark", "merge")
        query("\t /region 1 -2.5 +3.125 0 ~-64 ~ m", "m", candidates)
        query("/region ~ ~-0.25 ~1.75 0 64 2 ma", "ma", ("map", "mark"))
        query("/region ^ ^0.5 ^-0.25 1 ~0 ~ m", "m", candidates)
        query("/region 0 0 0 ^0.5 ^ ^ m", "m", candidates)
        query("/region 0 0 0 ~0.5 ~ 8.5 m", "m", candidates)
        query("/region -.5 2 3. ^.5 ^ ^ m", "m", candidates)
        query("/region ~.5 ~ ~ 0 0 ~.25 m", "m", candidates)
        query("/region ~ ~ ~ 1 64 2\t", "", candidates)
        query("/region ~1~2 ~3 0~~m", "m", candidates)
        query("/region ~~~^^^1ma", "ma", ("map", "mark"))
        query("/region +.5 0 0 ~ ~1~m", "m", candidates)
        query("/lookup area~n", "area~n", ("area~name",))
        query("/lookup area~name m", "m", ("map", "mark"))
        query("/floatvalue 5 m", "m", ())
        query("/wildcard 5 m", "m", ())
        for arguments, active in (
            ("~ ~ ~ 1 64 2", "2"), ("~ ~ ~ 1 64m", "64m"), ("1 2 0 ~ ~ m", "m"),
            ('"1" 2 3 0 ~ ~ m', "m"), ('1 2 3 0 "~" ~ m', "m"),
            ("^ ^0.5 ~ 0 ~ ~ m", "m"), ("~ ~ ^ 0 ~ ~ m", "m"),
            ("0 0 0 ^ ~ ^ m", "m"), ("0 0 0 ^ 64 ^ m", "m"),
            (".5 2 3 0 ~ ~ m", "m"), ("1 2 3 .5 ~ ~ m", "m"), ("1 2 3 0 ~1e0 ~ m", "m"),
            ("+. 2 3 0~~m", "0~~m"), ("1+2+3 0~~m", "0~~m"), ("~1~2~3 0 64 2m", "2m"),
            ("~1~2~3 0~~", "0~~"), ("~1~2~3 0~^m", "0~^m"),
            ("NaN 2 3 0 ~ ~ m", "m"), ("1 2 3e1 0 ~ ~ m", "m"),
        ):
            query(f"/region {arguments}", active, ())

    async def test_soft_enum_updates_follow_catalog_and_spawn_in_wire_order(self):
        packet = self.b.AvailableCommandsPacket
        enum_name = "ScoreboardObjectives"
        update_type = self.b.SoftEnumUpdateType
        query = "/scoreboard objectives remove "

        def catalog(*values):
            return packet(
                enum_values=("objectives", "remove", "inspect", "hard-only", "confirm"),
                enums=[
                    packet.EnumData(name=name, values=(index,))
                    for index, name in enumerate(("Category", "Remove", "Inspect", enum_name, "Confirm"))
                ],
                soft_enums=[packet.SoftEnumData(name=enum_name, values=values)],
                commands=[packet.CommandData(name="scoreboard", alias_enum=-1, overloads=[
                    self.overload(0x00300000, 0x00300001, 0x04100000, 0x00300004),
                    self.overload(0x00300000, 0x00300002, 0x00300003),
                ])],
            )

        def update(operation, *values, name=enum_name):
            return self.b.UpdateSoftEnumPacket(enum_name=name, values=values, type=operation)

        for transport in ("nethernet", "raknet"):
            with self.subTest(transport=transport):
                try:
                    self.assertIsNone(self.bot.complete_command(query))
                    await self.join(
                        update(update_type.ADD, "before"),
                        catalog("first"),
                        update(update_type.ADD, "old"),
                        catalog("base"),
                        update(update_type.ADD, "kept", "base", "kept"),
                        after_spawn=(update(update_type.REMOVE, "base"),),
                        transport=transport,
                    )
                    sent = list(self.wire.sent)
                    self.assertEqual(self.bot.complete_command(query), ("base", "kept"))

                    await self.deliver()
                    self.assertEqual(self.bot.complete_command(query), ("kept",))
                    await self.deliver(
                        update(update_type.REPLACE, "wrong-case", name=enum_name.lower()),
                        update(update_type.ADD, "later", "kept"),
                    )
                    self.assertEqual(self.bot.complete_command(query), ("kept", "later"))
                    self.assertEqual(self.bot.complete_command(query + "l"), ("later",))
                    self.assertEqual(self.bot.complete_command(query + "kept c"), ("confirm",))
                    self.assertEqual(self.bot.complete_command(query + "Kept c"), ())

                    await self.deliver(update(update_type.REPLACE, "fresh", "first", "fresh"))
                    self.assertEqual(self.bot.complete_command(query), ("fresh", "first"))
                    self.assertEqual(self.bot.complete_command("/scoreboard objectives inspect "), ("hard-only",))
                    await self.deliver(catalog())
                    self.assertEqual(self.bot.complete_command(query), ())
                    self.assertEqual(self.bot.complete_command("/scoreb"), ("scoreboard",))

                    await self.deliver(self.b.DisconnectPacket(), update(update_type.ADD, "late"))
                    self.assertIsNone(self.bot.complete_command(query))
                    self.assertEqual(self.wire.sent, sent)
                finally:
                    await self.bot.close()

    async def test_disconnect_clears_lookup_and_rejoin_rebuilds_it(self):
        await self.join(self.catalog((("visible", -1),)))
        snapshot = self.bot.command_catalog
        await self.deliver(self.b.DisconnectPacket(), self.catalog((("late", -1),)),
                           self.b.SetCommandsEnabledPacket(commands_enabled=True))
        self.assertIsNone(self.bot.command_catalog)
        self.assertIsNone(self.bot.commands_enabled)
        self.assertIsNone(self.bot.complete_command_name("visible"))
        await self.bot.close()
        self.assertEqual(snapshot.commands[0].name, "visible")

        await self.join(enabled=False)
        self.assertIsNone(self.bot.command_catalog)
        self.assertIs(self.bot.commands_enabled, False)
        await self.deliver(self.catalog((("new", -1),)))
        self.assertEqual(self.bot.complete_command_name("/n"), ("new",))
        await self.bot.close()
        self.assertIsNone(self.bot.command_catalog)
        self.assertIsNone(self.bot.commands_enabled)
        self.assertIsNone(self.bot.complete_command_name(""))

    async def test_reader_failure_clears_its_observations(self):
        await self.join(self.catalog((("visible", -1),)))
        ended = asyncio.Event()
        self.bot.packets.subscribe_reader_end(lambda _cause: ended.set())
        self.wire.incoming.put_nowait(ConnectionError("test transport lost"))
        await asyncio.wait_for(ended.wait(), timeout=1)
        self.assertIsNone(self.bot.command_catalog)
        self.assertIsNone(self.bot.commands_enabled)
        with self.assertRaisesRegex(ConnectionError, "test transport lost"):
            await self.bot.close()
