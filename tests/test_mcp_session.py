import asyncio
from contextlib import asynccontextmanager
import errno
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path
import socket
import ssl
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import UUID

from endpilot import Bot, ResourcePackDecision, Skin
from endpilot._mcp_accounts import AccountError
from endpilot.login import LoginRefused, SessionEnd
from endpilot.mcp_server import MCPPlayer
from endpilot.protocol import Protocol, read_batch, write_batch
from test_mcp import FakeBot
from test_resource_packs import PackTransport, archive_bytes
from test_skin import _png, _texture


async def _accept_raknet(peer, player_id, **start_game_options):
    protocol = Protocol(2225)
    binding = protocol.binding
    wire = await peer.accept()

    async def receive(packet_id):
        while True:
            frame = await wire.recv()
            if frame.startswith(b"\xfe") and any(raw.packet_id == packet_id for raw in read_batch(frame[1:])):
                return

    async def send(*packets):
        await wire.send(b"\xfe" + write_batch(protocol.encode(packet) for packet in packets))

    await receive(binding.RequestNetworkSettingsPacket.ID)
    await send(binding.NetworkSettingsPacket(compression_algorithm=binding.PacketCompressionAlgorithm.NONE))
    await receive(binding.LoginPacket.ID)
    await send(binding.StartGamePacket(runtime_id=player_id, entity_id=player_id, **start_game_options),
               binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN))
    return wire


@asynccontextmanager
async def _tls_alert_front(backend_port, requests, *, alert=40):
    async def forward(reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()

    async def handle(reader, writer):
        upstream = None
        try:
            first = await reader.readexactly(1)
            if first == b"\x16":
                requests.append("https")
                # TLS fatal alert before sending a certificate. Alert 40 is handshake_failure.
                writer.write(b"\x15\x03\x03\x00\x02\x02" + bytes([alert]))
                await writer.drain()
                return
            requests.append("http")
            upstream_reader, upstream = await asyncio.open_connection("127.0.0.1", backend_port)
            upstream.write(first)
            await asyncio.gather(forward(reader, upstream), forward(upstream_reader, writer))
        finally:
            writer.close()
            if upstream is not None:
                upstream.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        yield server.sockets[0].getsockname()[1]


class MCPSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.factory = self.enterContext(patch("endpilot.mcp_server.Bot", side_effect=FakeBot))
        self.player = MCPPlayer()
        self.addAsyncCleanup(self.player.disconnect)

    async def test_server_end_releases_ownership_and_waits_for_explicit_reconnect(self):
        player = self.player
        self.assertEqual((await player.session_status())["state"], "idle")
        await player.connect("http://localhost:19132", "Original")
        old = player.connected_bot()
        await player.watch_block(1, 100, 2)
        self.addAsyncCleanup(old.close)
        watching = player._pending[((1, 100, 2), 0)]
        draining, release = asyncio.Event(), asyncio.Event()

        async def cleanup():
            self.assertIs(player.bot, old)
            self.assertFalse(old.closed)
            draining.set()
            await release.wait()

        player.add_connection_cleanup(cleanup)
        end = SessionEnd("server_disconnect", 55, "KICKED", "fixture kick", "filtered")
        old._session_end.finish(end)
        with self.assertRaisesRegex(RuntimeError, "connect a player"):
            player.connected_bot()
        tasks = []
        try:
            async with asyncio.timeout(2):
                await draining.wait()
                status = await player.session_status()
                self.assertEqual((status["state"], status["last_end"]), ("disconnecting", end))
                self.assertIsNone(status["last_join_failure"])
                self.factory.assert_called_once_with("Original")
                reconnecting = asyncio.create_task(player.reconnect())
                tasks.append(reconnecting)
                await asyncio.sleep(0)
                self.assertFalse(reconnecting.done())
                self.factory.assert_called_once_with("Original")
                release.set()
                await reconnecting
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            player._connection_cleanups.remove(cleanup)
        self.assertTrue(old.closed)
        self.assertTrue(watching.cancelled())
        self.assertIsNot(player.connected_bot(), old)
        status = await player.session_status()
        self.assertEqual((status["state"], status["last_end"]), ("connected", end))

    async def test_join_refusal_and_reader_end_are_distinct_and_keep_original_reasons(self):
        player = self.player
        old = FakeBot("Player")
        refused = FakeBot("Player")
        denial = LoginRefused("fixture detail")
        denial.reason_name = "NOT_ALLOWED"
        denial.server_message = "join refused on fixture server"
        refused.join_raknet = AsyncMock(side_effect=denial)
        self.factory.side_effect = [old, refused]
        await player.connect("raknet://localhost:19132", "Player")
        end = SessionEnd("reader_end", error_type="ConnectionResetError")
        old._session_end.finish(end)
        watcher = player._session_watch
        await asyncio.wait_for(watcher, 2)
        self.assertEqual((await player.session_status())["state"], "disconnected")
        self.assertTrue(old.closed)
        with self.assertRaisesRegex(RuntimeError, "NOT_ALLOWED") as error:
            await player.reconnect()
        self.assertNotIn("join refused on fixture server", str(error.exception))
        status = await player.session_status()
        self.assertEqual((status["state"], status["last_end"]), ("join_failed", end))
        self.assertEqual(status["last_join_failure"], {
            "error_type": "LoginRefused", "reason_name": "NOT_ALLOWED", "message": "join refused on fixture server",
            "diagnostic": "Bedrock login was refused over RakNet. Check the server's login requirements.",
        })
        self.assertTrue(refused.closed)

    async def test_join_does_not_expose_transport_error_text_or_url_credentials(self):
        player = self.player
        bot = FakeBot("Player")
        bot.join_nethernet = AsyncMock(side_effect=OSError("fixture-private-query"))
        self.factory.side_effect = None
        self.factory.return_value = bot
        with self.assertRaisesRegex(RuntimeError, r"^Join failed \(OSError\)\. The NetherNet HTTPS join failed") as error:
            await player.connect("https://user:fixture-private-password@localhost:8443/a?fixture-private-query")
        self.assertTrue(error.exception.__suppress_context__)
        status = await player.session_status()
        self.assertEqual(status["server"], "https://localhost:8443")
        self.assertEqual(status["last_join_failure"], {
            "error_type": "OSError", "reason_name": None, "message": None,
            "diagnostic": "The NetherNet HTTPS join failed at an unknown stage. Confirm the server address and transport.",
        })
        self.assertIn(status["last_join_failure"]["diagnostic"], str(error.exception))
        self.assertNotIn("fixture-private", str(error.exception))
        self.assertTrue(bot.closed)

    async def test_bare_join_keeps_unknown_stage_when_no_candidate_is_attributed(self):
        bot = FakeBot("Player")
        bot.join_address = AsyncMock(side_effect=OSError("private adapter data"))
        self.factory.side_effect = [bot]
        with self.assertRaisesRegex(RuntimeError, "at an unknown stage") as error:
            await self.player.connect("[::1]:19132")
        status = await self.player.session_status()
        self.assertEqual(status["server"], "[::1]:19132")
        self.assertEqual(status["last_join_failure"]["diagnostic"],
                         "The join failed at an unknown stage. Confirm the server address and transport.")
        for value in ("NetherNet", "RakNet", "private adapter data"):
            self.assertNotIn(value, str(error.exception))

    async def test_join_refusal_with_a_selected_account_keeps_reason_without_offline_advice(self):
        bot = FakeBot("Player")
        denial = LoginRefused("private packet repr")
        denial.reason_name = "NOT_AUTHENTICATED"
        denial.server_message = "The server refused the supplied profile"
        bot.join_nethernet = AsyncMock(side_effect=denial)
        self.factory.side_effect = [bot]
        with (patch.object(self.player._accounts, "credential_provider"),
              self.assertRaisesRegex(RuntimeError, "Bedrock login was refused over NetherNet HTTP") as error):
            await self.player.connect("http://localhost:19132", xuid="123")
        status = await self.player.session_status()
        self.assertEqual(status["xuid"], "123")
        self.assertEqual(status["last_join_failure"]["reason_name"], "NOT_AUTHENTICATED")
        self.assertNotIn("account_list", str(error.exception))
        self.assertNotIn("private packet repr", str(error.exception))

    async def test_join_refusal_does_not_repeat_credentials_echoed_by_server(self):
        denial = LoginRefused("private packet repr")
        denial.reason_name = "NOT_ALLOWED"
        for url, reflected in (
            ("https://name:fixture-pass@localhost:8443", "fixture-pass"),
            ("https://localhost:8443/signaling/secret-path", "secret-path"),
            ("https://localhost:8443?key=secret%20query%2F", "secret%20query"),
            ("https://localhost:8443#secret-fragment", "secret-fragment"),
        ):
            with self.subTest(url=url):
                bot = FakeBot("Player")
                denial.server_message = f"The join used {reflected}"
                bot.join_nethernet = AsyncMock(side_effect=denial)
                self.factory.side_effect = [bot]
                with self.assertRaisesRegex(RuntimeError, "NOT_ALLOWED") as error:
                    await self.player.connect(url)
                status = await self.player.session_status()
                self.assertEqual(status["server"], "https://localhost:8443")
                self.assertIsNone(status["last_join_failure"]["message"])
                self.assertNotIn(reflected, str(status))
                self.assertNotIn(reflected, str(error.exception))

    async def test_canonical_authentication_message_does_not_reclassify_other_server_text(self):
        denial = LoginRefused("private packet repr")
        denial.reason_name = "DISCONNECTED"
        for message, xbox_required in (
            ("disconnectionScreen.notAuthenticated", True),
            ("Another player mentioned disconnectionScreen.notAuthenticated", False),
        ):
            with self.subTest(message=message):
                bot = FakeBot("Player")
                denial.server_message = message
                bot.join_nethernet = AsyncMock(side_effect=denial)
                self.factory.side_effect = [bot]
                with self.assertRaisesRegex(RuntimeError, "Bedrock login was refused") as error:
                    await self.player.connect("http://localhost:19132")
                failure = (await self.player.session_status())["last_join_failure"]
                self.assertEqual((failure["reason_name"], failure["message"]), ("DISCONNECTED", message))
                self.assertEqual("account_list" in failure["diagnostic"], xbox_required)
                self.assertNotIn(message, str(error.exception))

    async def test_switch_account_closes_old_bot_then_uses_new_credentials(self):
        player = self.player
        bot = FakeBot("Original")
        replacement = FakeBot("Original")
        offline = FakeBot("Offline")
        self.factory.side_effect = [bot, replacement, offline]
        bot.join_nethernet = AsyncMock()
        offline.join_nethernet = AsyncMock()
        skin = Skin(bytes(64 * 64 * 4))
        with patch("endpilot.mcp_server._load_skin_source", return_value=skin):
            await player.connect("http://localhost:19132", "Original", accept_resource_packs=True, skin_path="skin.png")
        self.assertIs(bot.join_nethernet.call_args.kwargs["on_resource_packs"](None), ResourcePackDecision.ACCEPT)
        credential = AsyncMock()
        provider = Mock(return_value=credential)

        async def join(url, *, credential_provider, on_resource_packs):
            self.assertTrue(bot.closed)
            self.assertEqual(url, "http://localhost:19132")
            self.assertIs(on_resource_packs(None), ResourcePackDecision.ACCEPT)
            await credential_provider("fixture public key")
            replacement.identity = SimpleNamespace(name="Gamertag")

        replacement.join_nethernet = join
        with patch.object(player._accounts, "credential_provider", provider):
            self.assertEqual(await player.switch_account(xuid="123"),
                             {"name": "Gamertag", "player_id": 17, "transport": "nethernet_http"})
        provider.assert_called_once_with(replacement, xuid="123")
        credential.assert_awaited_once_with("fixture public key")
        self.assertEqual((await player.session_status())["xuid"], "123")
        self.assertEqual(await player.switch_account(name="Offline"),
                         {"name": "Offline", "player_id": 17, "transport": "nethernet_http"})
        self.assertIs(offline.join_nethernet.call_args.kwargs["on_resource_packs"](None), ResourcePackDecision.ACCEPT)
        self.assertTrue(replacement.closed)
        self.assertEqual(self.factory.call_args_list, [call("Original", skin=skin), call("Original"), call("Offline")])
        await player.disconnect()
        status = await player.session_status()
        self.assertEqual((status["state"], status["last_end"]), ("disconnected", SessionEnd("local_close")))

    async def test_offline_identity_target_validation_does_not_replace_live_bot(self):
        player = self.player
        await player.connect("http://localhost:19132", "Original")
        original = player.connected_bot()
        player_uuid = "12121212-1212-4212-8212-121212121212"
        self_signed_id = "34343434-3434-4434-8434-343434343434"
        for options, message in (
            ({"offline_uuid": player_uuid}, "supplied together"),
            ({"offline_self_signed_id": self_signed_id}, "supplied together"),
            ({"offline_uuid": "00000000-0000-0000-0000-000000000000",
              "offline_self_signed_id": self_signed_id}, "invalid UUID"),
            ({"offline_uuid": "not-a-uuid", "offline_self_signed_id": self_signed_id}, "invalid UUID"),
            ({"xuid": "123", "offline_uuid": player_uuid, "offline_self_signed_id": self_signed_id},
             "cannot be used with xuid"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                await player.connect("http://localhost:19132", "Other", **options)
        self.assertIs(player.connected_bot(), original)
        self.assertFalse(original.closed)
        self.factory.assert_called_once_with("Original")

    async def test_reconnect_and_switch_preserve_or_clear_offline_identity(self):
        player = self.player
        player_uuid = "56565656-5656-4656-8656-565656565656"
        self_signed_id = "78787878-7878-4878-8878-787878787878"
        bots = [FakeBot("Stable") for _ in range(7)]
        for bot in bots:
            bot.join_raknet = AsyncMock()
        self.factory.side_effect = bots

        await player.connect("raknet://localhost:19132", "Stable",
                             offline_uuid=player_uuid, offline_self_signed_id=self_signed_id)
        await player.reconnect()
        await player.switch_account(name="Stable")
        expected_pair = call("Stable", offline_uuid=player_uuid, offline_self_signed_id=self_signed_id)
        self.assertEqual(self.factory.call_args_list, [expected_pair, expected_pair, expected_pair])

        await player.switch_account(name="Other")
        await player.reconnect()
        self.assertEqual(self.factory.call_args_list[3:], [call("Other"), call("Other")])
        await player.disconnect()

        await player.connect("raknet://localhost:19132", "Stable",
                             offline_uuid=player_uuid, offline_self_signed_id=self_signed_id)
        bots[6].identity = SimpleNamespace(name="Gamertag")
        with patch.object(player._accounts, "credential_provider", Mock(return_value=AsyncMock())):
            await player.switch_account(xuid="123")
        self.assertEqual(self.factory.call_args_list[-2:], [expected_pair, call("Stable")])
        self.assertEqual((await player.session_status())["xuid"], "123")

    async def test_reconnect_keeps_raknet_pack_choice_and_new_target_defaults_to_refusal(self):
        player = self.player
        bots = [FakeBot("EndPilot") for _ in range(4)]
        for bot in bots:
            bot.join_raknet = AsyncMock()
        self.factory.side_effect = bots

        with self.assertRaisesRegex(TypeError, "must be a boolean"):
            await player.connect("raknet://localhost:19132", accept_resource_packs="true")
        self.factory.assert_not_called()
        await player.connect("raknet://localhost:19132", accept_resource_packs=True)
        await player.reconnect()
        await player.disconnect()
        await player.connect("raknet://localhost:19133")
        await player.reconnect()

        for bot in bots[:2]:
            args, options = bot.join_raknet.await_args
            self.assertEqual(args, ("localhost", 19132))
            self.assertIs(options["on_resource_packs"](None), ResourcePackDecision.ACCEPT)
        for bot in bots[2:]:
            bot.join_raknet.assert_awaited_once_with("localhost", 19133)

    @unittest.skipUnless(find_spec("PIL"), "install the skin extra")
    async def test_offline_skin_is_reloaded_and_stays_with_the_selected_identity(self):
        url = "raknet://localhost:19132"
        player = self.player
        names = ("Original", "Original", "Original", "Other", "Original")
        bots = [FakeBot(name) for name in names]
        self.factory.side_effect = bots
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "skin.png"
            first, second = (_texture(seed) for seed in (2, 3))
            path.write_bytes(_png(64, 64, first))
            await player.connect(url, "Original", skin_path=str(path))
            path.write_bytes(_png(64, 64, second))
            await player.reconnect()
            await player.switch_account(name="Original")
            await player.switch_account(name="Other")
            await player.switch_account(name="Original")

        first_skin, second_skin = (Skin(b"".join(rows)) for rows in (first, second))
        self.assertEqual(self.factory.call_args_list, [
            call("Original", skin=first_skin), call("Original", skin=second_skin),
            call("Original", skin=second_skin), call("Other"), call("Original"),
        ])
        self.assertTrue(all(bot.closed for bot in bots[:-1]))
        self.assertIs(player.connected_bot(), bots[-1])

    @unittest.skipUnless(find_spec("PIL"), "install the skin extra")
    async def test_invalid_skin_keeps_the_existing_session_and_its_reconnect_target(self):
        url = "raknet://localhost:19132"
        player = self.player
        self.factory.side_effect = [FakeBot("Original"), FakeBot("Original")]
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "skin.png"
            with self.assertRaisesRegex(ValueError, "Could not load the skin PNG"):
                await player.connect(url, "Original", skin_path=str(path))
            self.assertEqual((await player.session_status())["state"], "idle")
            self.factory.assert_not_called()
            image = _png(64, 64, _texture(4))
            path.write_bytes(image)
            await player.connect(url, "Original", skin_path=str(path))
            original, status = player.connected_bot(), await player.session_status()
            path.unlink()
            with self.assertRaisesRegex(RuntimeError, "already connected"):
                await player.connect(url, "Other", skin_path=str(path))
            with self.assertRaisesRegex(ValueError, "Could not load the skin PNG"):
                await player.reconnect()
            self.assertEqual(await player.session_status(), status)
            self.assertIs(player.connected_bot(), original)
            self.assertFalse(original.closed)
            self.factory.assert_called_once()
            path.write_bytes(image)
            await player.reconnect()
            self.assertTrue(original.closed)
            self.assertEqual(self.factory.call_args_list[0], self.factory.call_args_list[1])

    async def test_failed_join_keeps_the_skin_path_for_explicit_reconnect(self):
        url = "raknet://localhost:19132"
        failed, replacement = FakeBot("Original"), FakeBot("Original")
        failed.join_raknet = AsyncMock(side_effect=OSError("connection refused"))
        self.factory.side_effect = [failed, replacement]
        skin = Skin(bytes(64 * 64 * 4))
        with patch("endpilot.mcp_server._load_skin_source", return_value=skin) as load:
            with self.assertRaisesRegex(RuntimeError, "Join failed"):
                await self.player.connect(url, "Original", skin_path="skin.png")
            self.assertTrue(failed.closed)
            self.assertEqual((await self.player.session_status())["state"], "join_failed")
            await self.player.reconnect()
        self.assertEqual(load.call_args_list, [call("skin.png"), call("skin.png")])
        self.assertEqual(self.factory.call_args_list, [call("Original", skin=skin)] * 2)
        self.assertIs(self.player.connected_bot(), replacement)

    async def test_protocol_persists_across_reconnect_and_offline_name_switch(self):
        player = self.player
        url = "raknet://localhost:19132"
        self.assertIsNone((await player.session_status())["protocol"])
        for invalid in (True, "2193", 2193.0, None):
            with self.subTest(protocol=invalid), self.assertRaisesRegex(TypeError, "protocol must be an integer"):
                await player.connect(url, protocol=invalid)
        self.factory.assert_not_called()

        self.factory.side_effect = [FakeBot(name) for name in ("Original", "Offline", "Offline", "EndPilot")]
        await player.connect(url, "Original", protocol=2193)
        original = player.connected_bot()
        status = await player.session_status()
        self.assertEqual((status["state"], status["protocol"]), ("connected", 2193))
        with (patch.object(player._accounts, "credential_provider") as credentials,
              self.assertRaisesRegex(AccountError, "Xbox login requires Bedrock protocol 2225")):
            await player.switch_account(xuid="123")
        credentials.assert_not_called()
        self.assertEqual(await player.session_status(), status)
        self.assertIs(player.connected_bot(), original)
        self.assertFalse(original.closed)

        await player.switch_account(name="Offline")
        await player.disconnect()
        status = await player.session_status()
        self.assertEqual((status["state"], status["protocol"]), ("disconnected", 2193))
        await player.reconnect()
        status = await player.session_status()
        self.assertEqual((status["state"], status["name"], status["protocol"]), ("connected", "Offline", 2193))
        await player.disconnect()
        await player.connect(url)
        self.assertEqual((await player.session_status())["protocol"], 2225)
        self.assertEqual(self.factory.call_args_list, [
            call("Original", protocol=2193), call("Offline", protocol=2193),
            call("Offline", protocol=2193), call("EndPilot"),
        ])

    async def test_codec_missing_selected_protocol_reports_join_failure(self):
        self.factory.side_effect = Bot
        with self.assertRaisesRegex(RuntimeError, "installed Bedrock codec does not support protocol 999999"):
            await self.player.connect("raknet://localhost:19132", protocol=999999)
        status = await self.player.session_status()
        self.assertEqual((status["state"], status["protocol"], status["player_id"]), ("join_failed", 999999, None))
        self.assertEqual(status["last_join_failure"]["reason_name"], "UNSUPPORTED_PROTOCOL")

    async def test_offline_refusal_on_older_protocol_explains_xbox_requirement(self):
        bot = FakeBot("EndPilot")
        denial = LoginRefused("private packet repr")
        denial.reason_name = "NOT_AUTHENTICATED"
        bot.join_raknet = AsyncMock(side_effect=denial)
        self.factory.side_effect = [bot]
        with self.assertRaisesRegex(RuntimeError, "Xbox login requires Bedrock protocol 2225"):
            await self.player.connect("raknet://localhost:19132", protocol=2193)
        status = await self.player.session_status()
        self.assertEqual(status["last_join_failure"]["reason_name"], "NOT_AUTHENTICATED")
        self.assertNotIn("account_list", status["last_join_failure"]["diagnostic"])

    async def test_queued_identity_requests_cannot_use_replacement_target(self):
        for same_address in (False, True):
            with self.subTest(same_address=same_address):
                await self._check_queued_identity_requests(same_address)

    async def _check_queued_identity_requests(self, same_address):
        player = MCPPlayer()
        self.addAsyncCleanup(player.disconnect)
        url = "http://localhost:19132"
        new_url = url if same_address else "http://localhost:19133"
        new_name = "Original" if same_address else "Replacement"
        original, replacement = FakeBot("Original"), FakeBot(new_name)
        replacement.join_nethernet = AsyncMock()
        self.factory.reset_mock()
        self.factory.side_effect = [original, replacement]
        await player.connect(url, "Original")
        draining, release = asyncio.Event(), asyncio.Event()

        async def cleanup():
            draining.set()
            await release.wait()

        player.add_connection_cleanup(cleanup)
        async with asyncio.timeout(3):
            closing = asyncio.create_task(player.disconnect())
            tasks = [closing]
            try:
                await draining.wait()
                pending_join = player.reconnect() if same_address else player.connect(new_url, new_name)
                joining = asyncio.create_task(pending_join)
                tasks.append(joining)
                await asyncio.sleep(0)  # The replacement join queues behind A's blocked cleanup.
                switch = asyncio.create_task(player.switch_account(xuid="123"))
                reconnect = asyncio.create_task(player.reconnect())
                tasks.extend((switch, reconnect))
                await asyncio.sleep(0)  # Both identity requests are admitted against A.
                self.assertTrue(all(not task.done() for task in tasks))
                with patch.object(player._accounts, "credential_provider") as credentials:
                    release.set()
                    self.assertEqual((await joining)["name"], new_name)
                    for stale in (switch, reconnect):
                        with self.assertRaisesRegex(RuntimeError, "connection changed while this request was waiting"):
                            await stale
                    credentials.assert_not_called()
                self.assertIs(player.connected_bot(), replacement)
                self.assertFalse(replacement.closed)
                replacement.join_nethernet.assert_awaited_once_with(new_url)
                self.assertEqual(self.factory.call_count, 2)
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_handoff_leaves_the_transferred_bot_outside_the_mcp_monitor(self):
        player = self.player
        await player.connect("http://localhost:19132")
        watch = player._session_watch
        bot = await player.handoff()
        self.addAsyncCleanup(bot.close)
        bot._session_end.finish(SessionEnd("reader_end"))
        with self.assertRaises(asyncio.CancelledError):
            await watch
        self.assertFalse(bot.closed)
        self.assertEqual((await player.session_status())["state"], "idle")

    @unittest.skipUnless(find_spec("mcp"), "optional MCP dependency unavailable")
    async def test_connect_schema_exposes_strict_optional_offline_identity_strings(self):
        from mcp.server.mcpserver.exceptions import ToolError

        from endpilot.mcp_server import create_server

        server = create_server()
        tools = {tool.name: tool for tool in await server.list_tools()}
        schema = tools["connect"].input_schema
        self.assertEqual(set(schema["required"]), {"url"})
        for field in ("offline_uuid", "offline_self_signed_id"):
            self.assertIn(field, schema["properties"])
            self.assertIsNone(schema["properties"][field]["default"])
            self.assertEqual({choice["type"] for choice in schema["properties"][field]["anyOf"]}, {"string", "null"})
        with self.assertRaisesRegex(ToolError, "valid string"):
            await server.call_tool("connect", {
                "url": "http://localhost:19132", "offline_uuid": 7,
                "offline_self_signed_id": "12121212-1212-4212-8212-121212121212",
            })
        self.factory.assert_not_called()

    @unittest.skipUnless(find_spec("mcp"), "optional MCP dependency unavailable")
    async def test_connect_tool_reports_offline_identity_validation_before_bot_creation(self):
        from mcp.server.mcpserver.exceptions import ToolError

        from endpilot.mcp_server import create_server

        server = create_server()
        offline_uuid = "12121212-1212-4212-8212-121212121212"
        offline_self_signed_id = "34343434-3434-4434-8434-343434343434"
        for arguments, message in (
            ({"url": "localhost:19132", "offline_uuid": offline_uuid},
             "offline_uuid and offline_self_signed_id must be supplied together"),
            ({"url": "localhost:19132", "xuid": "123", "offline_uuid": offline_uuid,
              "offline_self_signed_id": offline_self_signed_id},
             "offline_uuid and offline_self_signed_id cannot be used with xuid"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ToolError, message):
                await server.call_tool("connect", arguments)
            self.factory.assert_not_called()

    @unittest.skipUnless(find_spec("anyio"), "optional MCP dependency unavailable")
    async def test_eof_cancels_authorization_while_bot_cleanup_is_in_progress(self):
        player = self.player
        await player.connect("http://localhost:19132")
        bot = player.connected_bot()
        account_closing, bot_closing = asyncio.Event(), asyncio.Event()

        async def close_account():
            account_closing.set()
            await asyncio.wait_for(bot_closing.wait(), 2)

        async def cleanup_bot():
            bot_closing.set()
            await asyncio.wait_for(account_closing.wait(), 2)

        player.add_connection_cleanup(cleanup_bot)
        with patch.object(player._accounts, "close", side_effect=close_account) as close:
            async with player.lifespan(None):
                self.assertFalse(account_closing.is_set())
        close.assert_awaited_once()
        self.assertTrue(bot.closed)
        self.assertEqual((await player.session_status())["last_end"], SessionEnd("local_close"))


@unittest.skipUnless(find_spec("nethernet") and find_spec("aiohttp"), "requires local NetherNet HTTP transport")
class MCPJoinDiagnosticTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from aiortc import RTCIceGatherer

        self.enterContext(patch.object(RTCIceGatherer, "getDefaultIceServers", return_value=[]))
        self.enterContext(patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]))

    @unittest.skipUnless(find_spec("raknet"), "requires local RakNet transport")
    async def test_raknet_dial_and_send_preserve_os_codes_and_distinct_stages(self):
        player = MCPPlayer()
        self.addAsyncCleanup(player.disconnect)
        for phase, source, code in (("connection", "winerror", 10054), ("send", "errno", errno.EMSGSIZE)):
            with self.subTest(phase=phase):
                cause = OSError(errno.EMSGSIZE, "private adapter data")
                if source == "winerror":
                    cause.winerror = code
                connection = SimpleNamespace(send=AsyncMock(), close=AsyncMock())
                peer = SimpleNamespace(connect=AsyncMock(return_value=connection), close=AsyncMock())
                failed_call = peer.connect if phase == "connection" else connection.send
                failed_call.side_effect = cause
                with (patch("endpilot.transport.raknet._create_peer", return_value=peer),
                      self.assertRaisesRegex(RuntimeError, f"Transport {phase} failed over RakNet") as error):
                    await player.connect("raknet://127.0.0.1:19132")
                failure = (await player.session_status())["last_join_failure"]
                self.assertIn(f"[{source}={code}]", failure["diagnostic"])
                self.assertIn(failure["diagnostic"], str(error.exception))
                self.assertNotIn("private adapter data", str(error.exception))

    async def test_no_signaling_channel_preserves_http_status(self):
        from aiohttp import web
        from test_join_address import _listen

        async def deny(_request):
            return web.Response(status=403, text="private HTTP response")

        player = MCPPlayer()
        self.addAsyncCleanup(player.disconnect)
        async with _listen([web.get("/fixture/v1/join", deny)]) as authority:
            with self.assertRaisesRegex(RuntimeError, "NO_SIGNALING_CHANNEL.*HTTP 403") as error:
                await player.connect(f"http://{authority}/fixture")
        status = await player.session_status()
        self.assertEqual(status["server"], f"http://{authority}")
        failure = status["last_join_failure"]
        self.assertEqual(failure["reason_name"], "NO_SIGNALING_CHANNEL")
        self.assertIn("NetherNet HTTP signaling discovery failed (HTTP 403)", failure["diagnostic"])
        self.assertIsNone(failure["message"])
        self.assertNotIn("private HTTP response", str(error.exception))

    async def test_bare_untrusted_tls_retains_https_and_does_not_downgrade(self):
        from test_join_address import _listen, _untrusted_tls
        from endpilot.transport.nethernet import _check_signaling_endpoint

        player = MCPPlayer()
        self.addAsyncCleanup(player.disconnect)
        with TemporaryDirectory() as directory:
            context = _untrusted_tls(Path(directory))
            async with _listen([], ssl_context=context) as authority:
                with (patch("endpilot.transport.nethernet._check_signaling_endpoint", wraps=_check_signaling_endpoint) as probe,
                      patch("endpilot.transport.raknet.connect") as raknet,
                      self.assertRaisesRegex(RuntimeError, "NetherNet HTTPS signaling discovery.*certificate") as error):
                    await player.connect(authority)
        probe.assert_awaited_once_with(f"https://{authority}")
        raknet.assert_not_awaited()
        failure = (await player.session_status())["last_join_failure"]
        self.assertIn(failure["diagnostic"], str(error.exception))
        self.assertNotIn("http://host:port", failure["diagnostic"])
        self.assertIsNone(failure["message"])

    async def test_https_signaling_preserves_tls_alert_and_http_guidance(self):
        from test_join_address import _untrusted_tls

        player = MCPPlayer()
        self.addAsyncCleanup(player.disconnect)
        with TemporaryDirectory() as directory, socket.create_server(("127.0.0.1", 0)) as listener:
            context = _untrusted_tls(Path(directory))
            context.maximum_version = ssl.TLSVersion.TLSv1_2
            # The server's ECDSA certificate cannot use this RSA-only cipher.
            context.set_ciphers("ECDHE-RSA-AES256-GCM-SHA384")
            listener.settimeout(3)
            authority = f"127.0.0.1:{listener.getsockname()[1]}"

            def serve():
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(3)
                    with self.assertRaises(ssl.SSLError) as error:
                        with context.wrap_socket(connection, server_side=True):
                            self.fail("fixture accepted the mismatched TLS cipher")
                    return error.exception.reason

            server = asyncio.create_task(asyncio.to_thread(serve))
            try:
                with self.assertRaisesRegex(RuntimeError, "NetherNet HTTPS signaling discovery.*TLS handshake") as error:
                    await player.connect(f"https://{authority}")
            finally:
                self.assertEqual(await server, "NO_SHARED_CIPHER")
        failure = (await player.session_status())["last_join_failure"]
        self.assertIn("[openssl_reason=SSLV3_ALERT_HANDSHAKE_FAILURE]", failure["diagnostic"])
        self.assertIn("If the server operator confirms HTTP signaling", failure["diagnostic"])
        self.assertIn(failure["diagnostic"], str(error.exception))

    async def test_nethernet_identity_rejection_is_distinct_from_bedrock_login(self):
        from nethernet import ConnectionFailed, SessionError
        from test_join_address import JoinAddressTests

        player = MCPPlayer()
        self.addAsyncCleanup(player.disconnect)
        refusal = ConnectionFailed(SessionError.IDENTITY_NOT_ALLOWED)
        connection = JoinAddressTests._mock_connection()
        connection._await_connected.side_effect = refusal
        with (patch("endpilot.transport._nethernet_http._make_http_session", return_value=connection),
              patch("endpilot.transport._nethernet_http._request_answer", return_value="v=0"),
              patch("endpilot.transport.nethernet.PlayerSigner", return_value=Mock(sign=str)),
              self.assertRaisesRegex(RuntimeError, "IDENTITY_NOT_ALLOWED") as error):
            await player.connect("http://127.0.0.1:19132")
        failure = (await player.session_status())["last_join_failure"]
        self.assertEqual((failure["reason_name"], failure["message"]), ("IDENTITY_NOT_ALLOWED", None))
        self.assertIn("NetherNet HTTP rejected the player identity", failure["diagnostic"])
        self.assertIn("If the server requires Xbox authentication, use account_list", failure["diagnostic"])
        self.assertIn(failure["diagnostic"], str(error.exception))
        self.assertNotIn("Bedrock login", failure["diagnostic"])


@unittest.skipUnless(find_spec("mcp") and find_spec("raknet"), "optional MCP and RakNet dependencies unavailable")
class MCPSessionStdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_transport_close_without_disconnect_packet_reports_reader_end(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from raknet.asyncio import create_server

        source = Path(__file__).resolve().parents[1] / "src"
        params = StdioServerParameters(command=sys.executable, args=["-B", "-m", "endpilot.mcp_server"],
                                       env={"PYTHONPATH": str(source)})
        async with asyncio.timeout(15):
            async with await create_server(("127.0.0.1", 0)) as peer:
                async with stdio_client(params) as (incoming, outgoing), ClientSession(
                    incoming, outgoing, read_timeout_seconds=5,
                ) as session:
                    await session.initialize()
                    async with asyncio.TaskGroup() as tasks:
                        connection = tasks.create_task(_accept_raknet(peer, 42))
                        url = f"raknet://127.0.0.1:{peer.local_address[1]}"
                        joined = await session.call_tool("connect", {"url": url, "accept_resource_packs": True})
                        self.assertFalse(joined.is_error, joined.content)
                    await connection.result().close()
                    while True:
                        status = await session.call_tool("session_status")
                        self.assertFalse(status.is_error, status.content)
                        report = status.structured_content
                        if report["state"] == "disconnected":
                            break
                        await asyncio.sleep(0.025)
                    self.assertEqual(report["last_end"]["kind"], "reader_end")
                    self.assertIsNotNone(report["last_end"]["error_type"])
                    self.assertIsNone(report["last_join_failure"])
                    self.assertEqual(peer.connections, [])


@unittest.skipUnless(find_spec("mcp"), "optional MCP dependency unavailable")
class MCPStandaloneShutdownTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def host(self, *args):
        from mcp_types import LATEST_PROTOCOL_VERSION

        source = Path(__file__).resolve().parents[1] / "src"
        with TemporaryDirectory() as directory:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-B", *args, cwd=directory,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "PYTHONPATH": str(source), "LOCALAPPDATA": directory, "XDG_STATE_HOME": directory},
            )
            next_id = 0

            async def send(method, params, request_id=None):
                message = {"jsonrpc": "2.0", "method": method, "params": params}
                if request_id is not None:
                    message["id"] = request_id
                process.stdin.write(json.dumps(message).encode() + b"\n")
                await process.stdin.drain()
                if request_id is not None:
                    response = await asyncio.wait_for(process.stdout.readline(), 8)
                    self.assertTrue(response.endswith(b"\n"), response)
                    frame = json.loads(response)
                    self.assertEqual(frame["id"], request_id)
                    return frame

            async def call(tool, *, error=False, request_id=None, **arguments):
                nonlocal next_id
                next_id += 1
                frame = await send("tools/call", {"name": tool, "arguments": arguments},
                                   next_id if request_id is None else request_id)
                result = frame["result"]
                self.assertIs(result.get("isError", False), error, result)
                if error:
                    return result["content"][0]["text"]
                return result.get("structuredContent") or json.loads(result["content"][0]["text"])

            try:
                await send("initialize", {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                                          "clientInfo": {"name": "shutdown-test", "version": "1"}}, 0)
                await send("notifications/initialized", {})
                yield process, call, send, Path(directory)
            finally:
                try:
                    await asyncio.wait_for(process.communicate(), 4)
                except TimeoutError:
                    process.kill()
                    await process.communicate()

    @unittest.skipUnless(all(find_spec(name) for name in ("nethernet", "aiohttp", "raknet")),
                         "requires local NetherNet and RakNet transports")
    async def test_bare_address_transport_attempts_over_stdio(self):
        from aiortc import RTCIceGatherer
        from aiohttp import web
        from nethernet import SessionError, serve_http
        from raknet.asyncio import create_server
        from test_join_address import _listen, _untrusted_tls

        source = Path(__file__).resolve().parents[1] / "src" / "endpilot"
        entry = f"""
import asyncio
from pathlib import Path
from unittest.mock import patch

from aiortc import RTCIceGatherer
from raknet.asyncio import Peer
import endpilot.mcp_server as server

assert Path(server.__file__).resolve() == Path({str(source / 'mcp_server.py')!r})

dial = Peer.connect
async def fast_dial(self, address):
    assert address[0] == '127.0.0.1'
    return await dial(self, address, attempts=3, attempt_interval=0.05)

with (patch.object(RTCIceGatherer, 'getDefaultIceServers', return_value=[]),
      patch('aioice.ice.get_host_addresses', return_value=['127.0.0.1']),
      patch.object(Peer, 'connect', fast_dial)):
    asyncio.run(server._run_stdio())
"""
        protocol = Protocol(2225)
        b = protocol.binding

        async def nethernet_peer(connection):
            raw, = read_batch(await connection.recv())
            self.assertEqual(raw.packet_id, b.RequestNetworkSettingsPacket.ID)
            await connection.send(write_batch([protocol.encode(
                b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
            )]))
            raw, = read_batch(await connection.recv())
            self.assertEqual(raw.packet_id, b.LoginPacket.ID)
            await connection.send(write_batch(protocol.encode(packet) for packet in (
                b.StartGamePacket(runtime_id=41, entity_id=41), b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
            )))
            async for _ in connection:
                pass

        https_failure = ("nethernet_https", "signaling_discovery", "openssl_reason", "SSLV3_ALERT_HANDSHAKE_FAILURE")
        raknet_failure = ("raknet", "transport_connect", "raknet_result", "ID_CONNECTION_ATTEMPT_FAILED")
        with (patch.object(RTCIceGatherer, "getDefaultIceServers", return_value=[]),
              patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"])):
            async with self.host("-c", entry) as (process, call, send, directory):
                async def failed(url, expected, *, reason_name=None):
                    response = await send("tools/call", {"name": "connect", "arguments": {"url": url}}, "failed")
                    result = response["result"]
                    self.assertTrue(result["isError"], result)
                    status = await call("session_status")
                    self.assertEqual((status["state"], status["server"]), ("join_failed", url))
                    report = status["last_join_failure"]
                    self.assertEqual(result["structuredContent"], {"attempts": report["attempts"]})
                    actual = [tuple(row[key] for key in ("transport", "stage", "code_source", "code"))
                              for row in report["attempts"]]
                    self.assertEqual(actual, expected)
                    lines = result["content"][0]["text"].splitlines()
                    if reason_name is not None:
                        self.assertEqual(report["reason_name"], reason_name)
                        self.assertIn(reason_name, lines[0])
                    for line, (transport, stage, source, code) in zip(lines[2:], expected, strict=True):
                        self.assertIn(f"{transport} at {stage}", line)
                        if code is not None:
                            self.assertIn(f"{source}={code}", line)

                requests = []
                async with serve_http(nethernet_peer, host="127.0.0.1", ice_servers=[]) as nethernet:
                    async with _tls_alert_front(nethernet.bound_port, requests) as port:
                        address = f"127.0.0.1:{port}"
                        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                            udp.bind(("127.0.0.1", port))
                            udp.setblocking(False)
                            joined = await call("connect", url=address)
                            self.assertEqual((joined["transport"], joined["player_id"]), ("nethernet_http", 41))
                            self.assertEqual(requests, ["https", "http", "http"])
                            with self.assertRaises(BlockingIOError):
                                udp.recvfrom(2048)
                            await call("disconnect")
                            requests.clear()
                            await failed(f"https://{address}", [https_failure])
                            self.assertEqual(requests, ["https"])
                            requests.clear()
                            self.assertEqual((await call("connect", url=f"http://{address}"))["transport"],
                                             "nethernet_http")
                            self.assertTrue(requests)
                            self.assertEqual(set(requests), {"http"})
                            await call("disconnect")

                requests.clear()
                status_code = 404

                async def http_response(_request):
                    return web.Response(status=status_code)

                async def reject_identity(request):
                    self.assertEqual(request.content_type, "application/sdp")
                    self.assertIn("a=identity:", await request.text())
                    return web.Response(text=str(SessionError.IDENTITY_NOT_ALLOWED.value), content_type="application/sdp")

                routes = [web.get("/v1/join", http_response), web.post("/v1/join/{id}", reject_identity)]
                async with _listen(routes) as backend:
                    async with _tls_alert_front(int(backend.rpartition(":")[2]), requests) as port:
                        address = f"127.0.0.1:{port}"
                        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                            udp.bind(("127.0.0.1", port))
                            udp.setblocking(False)
                            await failed(address, [https_failure,
                                                   ("nethernet_http", "signaling_discovery", "http_status", 404),
                                                   raknet_failure])
                            self.assertTrue(udp.recvfrom(2048)[0])
                            self.assertEqual(requests, ["https", "http"])
                        async with await create_server(("127.0.0.1", port)) as peer:
                            requests.clear()
                            async with asyncio.TaskGroup() as tasks:
                                tasks.create_task(_accept_raknet(peer, 42))
                                joined = await call("connect", url=address)
                            self.assertEqual((joined["transport"], joined["player_id"]), ("raknet", 42))
                            self.assertEqual(requests, ["https", "http"])
                            await call("disconnect")
                            requests.clear()
                            async with asyncio.TaskGroup() as tasks:
                                tasks.create_task(_accept_raknet(peer, 43))
                                joined = await call("connect", url=f"raknet://{address}")
                            self.assertEqual((joined["transport"], joined["player_id"]), ("raknet", 43))
                            self.assertEqual(requests, [])
                            await call("disconnect")
                        status_code = 403
                        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                            udp.bind(("127.0.0.1", port))
                            udp.setblocking(False)
                            await failed(address, [https_failure,
                                                   ("nethernet_http", "signaling_discovery", "http_status", 403)])
                            with self.assertRaises(BlockingIOError):
                                udp.recvfrom(2048)
                            self.assertEqual(requests, ["https", "http"])
                            requests.clear()
                            status_code = 200
                            await failed(address, [https_failure, ("nethernet_http", "signaling_connect",
                                                                  "nethernet_session_error", "IDENTITY_NOT_ALLOWED")],
                                         reason_name="IDENTITY_NOT_ALLOWED")
                            with self.assertRaises(BlockingIOError):
                                udp.recvfrom(2048)
                            self.assertEqual(requests, ["https", "http", "http"])

                    requests.clear()
                    # Alert 42 is bad_certificate, an explicit certificate rejection by the TLS peer.
                    async with _tls_alert_front(int(backend.rpartition(":")[2]), requests, alert=42) as port:
                        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                            udp.bind(("127.0.0.1", port))
                            udp.setblocking(False)
                            await failed(f"127.0.0.1:{port}", [("nethernet_https", "signaling_discovery",
                                                               "openssl_reason", "SSLV3_ALERT_BAD_CERTIFICATE")])
                            self.assertEqual(requests, ["https"])
                            with self.assertRaises(BlockingIOError):
                                udp.recvfrom(2048)

                async with _listen([], ssl_context=_untrusted_tls(directory)) as address:
                    result = await send("tools/call", {"name": "connect", "arguments": {"url": address}}, "cert")
                    attempt, = result["result"]["structuredContent"]["attempts"]
                    self.assertEqual(attempt["reason"], "tls_certificate_verification")
                    self.assertEqual(attempt["code_source"], "verify_code")
                    self.assertIs(type(attempt["code"]), int)
                    await failed(address, [("nethernet_https", "signaling_discovery", "verify_code", attempt["code"])])
                self.assertEqual(await call("shutdown"), {"shutdown": True})
                self.assertEqual(await asyncio.wait_for(process.wait(), 8), 0)

    @unittest.skipUnless(all(find_spec(name) for name in ("nethernet", "aiohttp")),
                         "requires local NetherNet transport")
    async def test_bare_address_reports_missing_raknet_over_stdio(self):
        from test_join_address import _listen

        source = Path(__file__).resolve().parents[1] / "src" / "endpilot" / "mcp_server.py"
        entry = f"""
import asyncio
from pathlib import Path
import sys

sys.modules['raknet'] = None
import endpilot.mcp_server as server
assert Path(server.__file__).resolve() == Path({str(source)!r})
asyncio.run(server._run_stdio())
"""
        requests = []
        async with _listen([]) as backend:
            async with _tls_alert_front(int(backend.rpartition(":")[2]), requests) as port:
                async with self.host("-c", entry) as (process, call, send, _):
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                        udp.bind(("127.0.0.1", port))
                        udp.setblocking(False)
                        address = f"127.0.0.1:{port}"
                        frame = await send("tools/call", {"name": "connect", "arguments": {"url": address}}, "missing")
                        result = frame["result"]
                        self.assertTrue(result["isError"])
                        report = (await call("session_status"))["last_join_failure"]
                        self.assertEqual(report["reason_name"], "MISSING_RAKNET")
                        self.assertIn(report["diagnostic"], result["content"][0]["text"])
                        self.assertIn("endpilot[raknet]", report["diagnostic"])
                        attempts = report["attempts"]
                        self.assertEqual(result["structuredContent"], {"attempts": attempts})
                        self.assertEqual([row["transport"] for row in attempts], ["nethernet_https", "nethernet_http"])
                        self.assertEqual(requests, ["https", "http"])
                        with self.assertRaises(BlockingIOError):
                            udp.recvfrom(2048)
                        requests.clear()
                        self.assertIn("MISSING_RAKNET", await call("connect", url=f"raknet://{address}", error=True))
                        explicit = (await call("session_status"))["last_join_failure"]
                        self.assertEqual(explicit["reason_name"], "MISSING_RAKNET")
                        self.assertNotIn("attempts", explicit)
                        self.assertEqual(requests, [])
                    self.assertEqual(await call("shutdown"), {"shutdown": True})
                    self.assertEqual(await asyncio.wait_for(process.wait(), 8), 0)

    @unittest.skipUnless(all(find_spec(name) for name in ("nethernet", "aiohttp", "raknet")),
                         "requires local NetherNet and RakNet transports")
    async def test_join_address_diagnostics_and_xbox_retry_over_stdio(self):
        from aiortc import RTCIceGatherer
        from nethernet import serve_http

        entry = f"import sys\nsys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n" + """
import asyncio
from unittest.mock import patch

from aiortc import RTCIceGatherer
from nethernet import PlayerSigner
from raknet.asyncio import Peer
from endpilot._mcp_accounts import _Account, _LegacyAccount
from endpilot.mcp_server import _run_stdio
from test_join import _online_identity

identity = _online_identity()
async def account_list(self) -> list[_Account | _LegacyAccount]:
    return [{"xuid": identity._xuid, "gamertag": identity.name}]

async def acquire(provider):
    assert provider == identity._xuid
    return identity

dial = Peer.connect
async def fast_dial(self, address):
    return await dial(self, address, attempts=3, attempt_interval=0.05)

with (patch.object(RTCIceGatherer, "getDefaultIceServers", return_value=[]),
      patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]),
      patch.object(Peer, "connect", fast_dial),
      patch("endpilot._mcp_accounts.MCPAccounts.account_list", account_list),
      patch("endpilot._mcp_accounts.MCPAccounts.credential_provider", lambda self, bot, *, xuid: xuid),
      patch("endpilot.bot.acquire_online_identity", acquire),
      patch("endpilot.transport.nethernet._OnlinePlayerSigner",
            lambda key, token, issuer: PlayerSigner(key, domain="self"))):
    asyncio.run(_run_stdio())
"""
        protocol = Protocol(2225)
        b = protocol.binding
        offers, logins = [], []
        denial = b.DisconnectPacket(
            reason=b.DisconnectFailReason.NOT_AUTHENTICATED,
            messages=b.DisconnectPacketMessages(
                message="Sign in to Xbox to join this fixture.", filtered_message="private filtered text",
            ),
        )

        async def validate_offer(_offer):
            offers.append("http")

        async def peer(connection):
            async def receive():
                raw, = read_batch(await connection.recv())
                return protocol.decode(raw)

            async def send(*packets):
                await connection.send(write_batch(protocol.encode(packet) for packet in packets))

            self.assertIsInstance(await receive(), b.RequestNetworkSettingsPacket)
            await send(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
            login = await receive()
            self.assertIsInstance(login, b.LoginPacket)
            length = int.from_bytes(login.connection_request[:4], "little")
            kind = json.loads(login.connection_request[4:4 + length])["AuthenticationType"]
            logins.append(kind)
            if kind == 2:
                await send(denial)
            else:
                self.assertEqual(kind, 0)
                await send(b.StartGamePacket(runtime_id=123, entity_id=123),
                           b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
            async for _ in connection:
                pass

        with (patch.object(RTCIceGatherer, "getDefaultIceServers", return_value=[]),
              patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"])):
            async with asyncio.timeout(35), serve_http(peer, host="127.0.0.1", ice_servers=[],
                                                       validate_offer=validate_offer) as server:
                authority = f"127.0.0.1:{server.bound_port}"
                # Reserve the peer's UDP address without opening a RakNet listener.
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                    udp.bind(("127.0.0.1", server.bound_port))
                    async with self.host("-c", entry) as (process, call, send, _):
                        tools = (await send("tools/list", {}, "tools"))["result"]["tools"]
                        self.assertEqual(len(tools), 27)
                        connect = next(tool for tool in tools if tool["name"] == "connect")
                        for term in ("host:port", "[IPv6]:port", "https://host:port", "http://host:port",
                                     "raknet://host:port", "does not identify"):
                            self.assertIn(term, connect["description"])

                        async def failure(url, *words):
                            response = await call("connect", url=url, error=True)
                            status = await call("session_status")
                            self.assertEqual((status["state"], status["server"]), ("join_failed", url))
                            row = status["last_join_failure"]
                            self.assertIn(row["diagnostic"], response)
                            for word in words:
                                self.assertIn(word, row["diagnostic"])
                            return row, response

                        row, _ = await failure(f"raknet://{authority}", "Transport connection failed over RakNet")
                        self.assertEqual((row["error_type"], row["reason_name"]),
                                         ("ConnectError", "ID_CONNECTION_ATTEMPT_FAILED"))
                        await failure(f"https://{authority}", "NetherNet HTTPS signaling discovery", "confirms HTTP signaling")
                        self.assertEqual((offers, logins), ([], []))
                        for url in (authority, f"http://{authority}"):
                            row, error = await failure(url, "Bedrock login was refused over NetherNet HTTP",
                                                       "account_list", "switch_account(xuid=...)", "connect(url=..., xuid=...)")
                            self.assertEqual((row["reason_name"], row["message"]),
                                             ("NOT_AUTHENTICATED", denial.messages.message))
                            self.assertNotIn("private filtered text", error)
                        self.assertEqual((offers, logins), (["http", "http"], [2, 2]))
                        account, = (await call("account_list"))["result"]
                        joined = await call("switch_account", xuid=account["xuid"])
                        self.assertEqual(joined, {"name": account["gamertag"], "player_id": 123,
                                                  "transport": "nethernet_http"})
                        self.assertEqual((await call("session_status"))["xuid"], account["xuid"])
                        self.assertEqual((offers, logins), (["http", "http", "http"], [2, 2, 0]))
                        self.assertEqual(await call("shutdown"), {"shutdown": True})
                        self.assertEqual(await asyncio.wait_for(process.wait(), 8), 0)

    @unittest.skipUnless(find_spec("raknet"), "optional RakNet dependency unavailable")
    async def test_shutdown_flushes_reply_with_stdin_open_and_drains_worker_and_player(self):
        from raknet import ConnectionClosedOK
        from raknet.asyncio import create_server

        async def require_closed(wire):
            async with asyncio.timeout(5):
                with self.assertRaises(ConnectionClosedOK):
                    while True:
                        await wire.recv()

        async with asyncio.timeout(30), await create_server(("127.0.0.1", 0)) as peer:
            async with self.host("-m", "endpilot.mcp_server") as (process, call, send, _):
                self.assertIn("does not accept arguments", await call("shutdown", error=True, unexpected=False))
                malformed = await send("tools/call", {"name": "shutdown", "arguments": []}, "invalid")
                self.assertIn("error", malformed)
                self.assertEqual((await call("session_status"))["state"], "idle")
                url = f"raknet://127.0.0.1:{peer.local_address[1]}"

                async with asyncio.TaskGroup() as tasks:
                    first = tasks.create_task(_accept_raknet(peer, 71))
                    self.assertEqual((await call("connect", url=url))["player_id"], 71)
                self.assertEqual(await call("disconnect"), {"disconnected": True})
                await require_closed(first.result())
                async with asyncio.TaskGroup() as tasks:
                    second = tasks.create_task(_accept_raknet(peer, 72))
                    self.assertEqual((await call("reconnect"))["player_id"], 72)

                active = await call("run_script", code="""
import socket

async def main(bot):
    with socket.socket() as fixture:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            fixture.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        fixture.bind(('127.0.0.1', 0))
        print(fixture.getsockname()[1])
        while True:
            pass
""", mode="worker")
                async with asyncio.timeout(8):
                    while True:
                        progress = await call("observe_script", run_id=active["run_id"])
                        self.assertEqual(progress["state"], "running", progress)
                        output = "".join(chunk["text"] for chunk in progress["output"])
                        if output.endswith("\n"):
                            port = int(output)
                            break
                        await asyncio.sleep(0.025)
                with socket.socket() as probe, self.assertRaises(OSError):
                    probe.bind(("127.0.0.1", port))

                self.assertEqual(await call("shutdown", request_id="final-response"), {"shutdown": True})
                # The parent leaves stdin open through the response and process exit.
                self.assertEqual(await asyncio.wait_for(process.wait(), 8), 0)
                self.assertEqual(await process.stdout.read(), b"")
                await require_closed(second.result())
                self.assertEqual(peer.connections, [])
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", port))

    @unittest.skipUnless(find_spec("raknet"), "optional RakNet dependency unavailable")
    async def test_entity_placement_and_events_cross_stdio_and_worker_as_independent_snapshots(self):
        from raknet.asyncio import create_server

        protocol = Protocol(2225)
        b = protocol.binding
        cart, boat = 373, 496
        target = (4, 90, 7)
        inventory = b.ContainerID.INVENTORY

        def held(item_id, count, net_id):
            return b.InventorySlotPacket(inventory_id=inventory, slot=0, item=b.SerializedNetworkItemStackDescriptor(
                id=item_id, stack_size=count, net_id_variant=net_id, user_data_buffer=b"\x01\x02",
            ))

        def block(at, runtime_id):
            return b.UpdateBlockPacket(pos=b.BlockPos(x=at[0], y=at[1], z=at[2]), runtime_id=runtime_id)

        async def send(wire, *packets):
            await wire.send(b"\xfe" + write_batch(map(protocol.encode, packets)))

        async def next_click(wire):
            async with asyncio.timeout(3):
                while True:
                    frame = await wire.recv()
                    if frame.startswith(b"\xfe"):
                        for raw in read_batch(frame[1:]):
                            if raw.packet_id == b.InventoryTransactionPacket.ID:
                                return protocol.decode(raw).variant_transaction

        async def until_status(call, run_id, ready):
            async with asyncio.timeout(6):
                while True:
                    status = await call("observe_script", run_id=run_id)
                    if ready(status) or status["state"] != "running":
                        return status
                    await asyncio.sleep(.025)

        place = """
import asyncio
import os

async def main(bot, host_pid, method, position, complete):
    assert os.getpid() != host_pid
    events = []
    lifecycle = []
    observed = asyncio.Event()
    bot.subscribe_entity_lifecycle(lifecycle.append)
    def seen(event):
        events.append(event)
        observed.set()
    bot.subscribe_entity_placement_completions(seen)
    await bot.wait_for_position_sync(timeout=2)
    result = await getattr(bot, method)(position, timeout=1 if complete else 0.5)
    if complete:
        await asyncio.wait_for(observed.wait(), 2)
        await bot.wait_ticks(2)
        (event,) = events
        assert event == result and event is not result and event.spawn is not result.spawn
        assert event.inventory_change.before is not result.inventory_change.before
        assert event.inventory_change.before.user_data_bytes == bytes.fromhex('0102')
        assert event.inventory_change.before.user_data_hex == event.inventory_change.before.user_data_buffer == '0102'
        event.inventory_change.before.count += 10
        assert event.inventory_change.before.count != result.inventory_change.before.count
        event.inventory_change.before.count -= 10
    assert len(lifecycle) >= (1 if result.spawn is not None else 0)
    return {'result': result, 'events': events, 'pid': os.getpid(), 'lifecycle': len(lifecycle)}
"""
        watch = """
import asyncio

async def main(bot):
    received = []
    bot.subscribe_entity_placement_completions(received.append)
    seen = asyncio.Event()
    bot.subscribe_entity_lifecycle(lambda event: seen.set() if event.kind == 'entered' else None)
    print('subscribed', flush=True)
    await asyncio.wait_for(seen.wait(), 4)
    await bot.wait_ticks(2)
    return received
"""
        idle = """
import asyncio

async def main(bot):
    bot.subscribe_entity_placement_completions(lambda event: print('unexpected', flush=True))
    print('subscribed', flush=True)
    await asyncio.Future()
"""

        async def registered(call, source):
            run = (await call("run_script", code=source, mode="worker"))["run_id"]
            status = await until_status(call, run, lambda value: any("subscribed" in row["text"] for row in value["output"]))
            self.assertEqual(status["state"], "running", status)
            return run

        async with asyncio.timeout(40), await create_server(("127.0.0.1", 0)) as peer:
            async with self.host("-m", "endpilot.mcp_server") as (process, call, _, _):
                async with asyncio.TaskGroup() as tasks:
                    first = tasks.create_task(_accept_raknet(peer, 71, entity_game_type=b.GameType.SURVIVAL,
                                                           block_network_ids_are_hashes=True))
                    url = f"raknet://127.0.0.1:{peer.local_address[1]}"
                    self.assertEqual((await call("connect", url=url))["player_id"], 71)
                wire = first.result()
                await send(wire, b.ItemRegistryPacket(items=[b.ItemData(id=cart, name="minecraft:minecart"),
                                                             b.ItemData(id=boat, name="minecraft:oak_boat")]),
                           block((4, 89, 7), 2150698529),
                           b.MovePlayerPacket(player_id=71, pos=b.Vec3(x=3.5, y=92.62, z=7.5),
                                              reset_position=2, on_ground=True))

                observer = await registered(call, watch)
                await send(wire, b.AddActorPacket(entity_id=-70, runtime_id=70, actor_type="minecraft:minecart",
                                                  pos=b.Vec3(x=4.5, y=90.5, z=7.5)))
                status = await until_status(call, observer, lambda value: False)
                self.assertEqual((status["state"], status["result"]), ("succeeded", []), status)

                for index, (method, item_id, actor_type, surface, height, complete) in enumerate((
                    ("place_entity", cart, "minecraft:minecart", 2560510590, .5, True),
                    ("place_oak_boat", boat, "minecraft:boat", 1211861802, .875, True),
                    ("place_entity", cart, "minecraft:minecart", 2560510590, .5, False),
                )):
                    await send(wire, block(target, surface), held(item_id, 2, 21))
                    run = (await call("run_script", code=place, mode="worker", args=[process.pid, method, target, complete]))["run_id"]
                    click = await next_click(wire)
                    self.assertEqual((click.action_type.name, click.face, click.slot, click.target_block_id),
                                     ("PLACE", 1, 0, surface))
                    self.assertEqual((click.item.id, click.item.stack_size), (item_id, 2))
                    actor = b.AddActorPacket(entity_id=-80-index, runtime_id=80+index, actor_type=actor_type,
                                             pos=b.Vec3(x=4.5, y=90+height, z=7.5))
                    debit = held(item_id, 1, 22)
                    ordered = (actor, debit) if index else (debit, actor)
                    packets = (*ordered, *ordered) if complete else (actor, actor)
                    await send(wire, *packets)
                    status = await until_status(call, run, lambda value: False)
                    self.assertEqual(status["state"], "succeeded", status)
                    response = status["result"]
                    result = response["result"]
                    self.assertNotEqual(response["pid"], process.pid)
                    self.assertEqual(result["reason"], "observations_complete" if complete else "timed_out")
                    self.assertEqual((result["dimension_id"], result["position"], result["slot"], result["submitted"]),
                                     (0, list(target), 0, True))
                    self.assertEqual(result["spawn"], {"entity_id": -80-index, "runtime_id": 80+index,
                                                     "actor_type": actor_type, "position": [4.5, 90+height, 7.5]})
                    self.assertEqual(response["events"], [result] if complete else [])
                    item_name = "minecraft:minecart" if item_id == cart else "minecraft:oak_boat"
                    expected = {name: {"item_id": item_id, "item_name": item_name, "count": count, "aux_value": 0, "net_id": net_id,
                                       "block_runtime_id": 0, "user_data_buffer": "0102"}
                                for name, count, net_id in (("before", 2, 21), ("after", 1, 22))}
                    self.assertEqual(result["inventory_change"], expected if complete else None)

                stopped = await registered(call, idle)
                self.assertEqual((await call("stop_script", run_id=stopped))["state"], "stopped")
                displaced = await registered(call, idle)
                async with asyncio.TaskGroup() as tasks:
                    replacement = tasks.create_task(_accept_raknet(peer, 72))
                    self.assertEqual((await call("reconnect"))["player_id"], 72)
                self.assertIsNotNone(replacement.result())
                self.assertEqual((await call("observe_script", run_id=displaced))["state"], "stopped")
                self.assertEqual((await call("session_status"))["player_id"], 72)
                self.assertEqual(await call("shutdown"), {"shutdown": True})
                self.assertEqual(await asyncio.wait_for(process.wait(), 8), 0)

    @unittest.skipIf(os.name == "nt" and find_spec("pywintypes") is None, "optional Windows Xbox dependency unavailable")
    async def test_shutdown_drains_pending_device_authorization(self):
        entry = """
import asyncio
import os
from pathlib import Path
from unittest.mock import patch

from endpilot.mcp_server import _run_stdio

async def authorize(self, public_key, *, add):
    assert os.read(0, 1) == b''
    os.write(1, b'fixture-direct-output\\n')
    self._on_device_code('https://example.invalid/', 'FIXTURE')
    try:
        await asyncio.Future()
    finally:
        Path('auth.drained').write_text('cancelled', encoding='utf-8')

with patch('endpilot.xbox.XboxCredentialProvider._credentials_for_account', authorize):
    asyncio.run(_run_stdio())
"""
        async with self.host("-c", entry) as (process, call, _, base):
            pending = await call("account_add")
            async with asyncio.timeout(8):
                while True:
                    status = await call("account_authorization_status", authorization_id=pending["authorization_id"])
                    self.assertEqual(status["status"], "pending", status)
                    if status.get("challenge"):
                        break
                    await asyncio.sleep(0.02)
            self.assertEqual(await call("shutdown"), {"shutdown": True})
            self.assertEqual(await asyncio.wait_for(process.wait(), 8), 0)
            self.assertIn(b"fixture-direct-output", await process.stderr.read())
            self.assertEqual((base / "auth.drained").read_text(encoding="utf-8"), "cancelled")


class MCPResourcePackTests(unittest.IsolatedAsyncioTestCase):
    async def test_required_pack_is_downloaded_and_verified_only_on_opt_in(self):
        protocol = Protocol(2225)
        binding = protocol.binding
        pack_id = UUID("7ff41856-bc81-466a-89f6-a0f005bf8e91")
        resource_name = f"{pack_id}_1.0.0"
        data = archive_bytes(pack_id, b"MCP pack fixture")
        response = binding.ResourcePackClientResponsePacket
        offer = binding.ResourcePacksInfoPacket(resource_pack_required=True, resource_packs=[
            binding.PackInfoData(pack_id_version=binding.PackIdVersion(
                id=pack_id, version=binding.SemVersion(version="1.0.0")), pack_size=len(data)),
        ])
        player = MCPPlayer()
        self.addAsyncCleanup(player.disconnect)

        for mode in ("default", "bad_hash", "verified"):
            with self.subTest(mode=mode):
                wire = PackTransport(protocol)
                wire.deliver(binding.NetworkSettingsPacket(
                    compression_algorithm=binding.PacketCompressionAlgorithm.ZLIB, compression_threshold=0,
                ), compressed_connection=False)
                wire.deliver(offer)
                with patch("endpilot.transport.nethernet.connect", return_value=wire):
                    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                        options = {} if mode == "default" else {"accept_resource_packs": True}

                        async def join():
                            if mode == "verified":
                                return await player.connect("http://localhost:19132", **options)
                            reason = "MISSING_CLIENT" if mode == "default" else "resource-pack SHA-256 does not match"
                            with self.assertRaisesRegex(RuntimeError, reason):
                                await player.connect("http://localhost:19132", **options)

                        joining = tasks.create_task(join())
                        decision = (await wire.outgoing.get()).response
                        if mode == "default":
                            self.assertIsInstance(decision, response.Cancel)
                            reason = binding.DisconnectFailReason.MISSING_CLIENT
                            wire.deliver(binding.DisconnectPacket(reason=reason))
                        else:
                            self.assertEqual(decision.downloading_packs, [resource_name])
                            hash_data = b"incorrect archive" if mode == "bad_hash" else data
                            wire.deliver(binding.ResourcePackDataInfoPacket(
                                resource_name=resource_name, file_size=len(data), chunk_size=len(data),
                                nb_chunks=1, pack_type=binding.PackType.RESOURCES, file_hash=sha256(hash_data).digest(),
                            ))
                            request = await wire.outgoing.get()
                            self.assertEqual((request.resource_name, request.chunk), (resource_name, 0))
                            wire.deliver(binding.ResourcePackChunkDataPacket(
                                resource_name=resource_name, chunk_id=0, byte_offset=0, data=data,
                            ))
                            if mode == "verified":
                                self.assertIsInstance((await wire.outgoing.get()).response, response.DownloadingFinished)
                                wire.deliver(binding.ResourcePackStackPacket(texture_pack_ids_and_versions=[
                                    binding.PackInstanceId(pack_id=str(pack_id), version="1.0.0"),
                                ]))
                                self.assertIsInstance((await wire.outgoing.get()).response,
                                                      response.ResourcePackStackFinished)
                                wire.deliver(binding.StartGamePacket(runtime_id=42, entity_id=42),
                                             binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN))
                if mode == "verified":
                    self.assertEqual(joining.result()["player_id"], 42)
                    self.assertEqual(player.connected_bot().resource_pack_index.read("texts/en_US.lang"), b"MCP pack fixture")
                else:
                    self.assertTrue(wire.closed)
                    self.assertTrue(wire.outgoing.empty())
                    status = await player.session_status()
                    self.assertEqual(status["state"], "join_failed")
                    if mode == "default":
                        self.assertEqual(status["last_join_failure"]["reason_name"], "MISSING_CLIENT")
                    else:
                        self.assertEqual(status["last_join_failure"]["message"],
                                         "resource-pack SHA-256 does not match the received archive")


class MCPLanguageSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_language_survives_connection_replacement_on_the_real_bot(self):
        protocol = Protocol(2225)
        b = protocol.binding
        translations = {
            "en_US": b"death.attack.lava=%s fell into lava\n",
            "zh_CN": "death.attack.lava=%s 掉进了岩浆\n".encode(),
        }
        cases = (
            ({}, {}, None),
            (translations, {"locale": "en_US"}, "Victim fell into lava"),
            (translations, {"locale": "zh_CN"}, "Victim 掉进了岩浆"),
        )
        for languages, options, message in cases:
            with self.subTest(locale=options.get("locale", "default"), has_languages=bool(languages)):
                player = MCPPlayer(chat_languages=languages)
                previous = None
                try:
                    joins = (
                        (player.connect, ("http://localhost:19132", "Original"), options, "Original"),
                        (player.reconnect, (), {}, "Original"),
                        (player.switch_account, (), {"name": "Replacement"}, "Replacement"),
                    )
                    for player_id, (join, args, kwargs, name) in enumerate(joins, start=41):
                        wire = PackTransport(protocol)
                        wire.deliver(b.NetworkSettingsPacket(
                            compression_algorithm=b.PacketCompressionAlgorithm.ZLIB, compression_threshold=0,
                        ), compressed_connection=False)
                        wire.deliver(b.StartGamePacket(runtime_id=player_id, entity_id=player_id),
                                     b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
                        with patch("endpilot.transport.nethernet.connect", return_value=wire):
                            async with asyncio.timeout(3):
                                self.assertEqual(await join(*args, **kwargs),
                                                 {"name": name, "player_id": player_id, "transport": "nethernet_http"})
                        if previous is not None:
                            self.assertTrue(previous.closed)
                        banner = asyncio.get_running_loop().create_future()
                        unsubscribe = player.connected_bot().subscribe_chat(banner.set_result)
                        try:
                            wire.deliver(b.TextPacket(localize=True, body=b.TextPacket.MessageAndParams(
                                type=b.TextPacketType.TRANSLATE, message="death.attack.lava", params=["Victim"],
                            )))
                            delivered = await asyncio.wait_for(banner, 2)
                            self.assertEqual((delivered.message, delivered.translation_key, delivered.params),
                                             (message, "death.attack.lava", ("Victim",)))
                        finally:
                            unsubscribe()
                        previous = wire
                finally:
                    await player.disconnect()
