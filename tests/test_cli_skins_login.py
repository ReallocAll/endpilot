"""Verify CLI skin selection in signed login packets over RakNet loopback."""

import asyncio
import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from importlib.util import find_spec
from io import StringIO
import json
import os
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs
from uuid import UUID
import warnings
from zipfile import ZipFile

from cryptography.hazmat.primitives import serialization

from endpilot import __main__ as cli, _cli_terminal
import test_online_join as wire
from test_skin import SLIM, WIDE, _png, _texture
from test_xbox_cache_storage import _HAS_STORAGE, _msal_state
from test_xbox_provider_join import HttpIssuers, OAUTH_ENDPOINT, RETAIL_ISSUER, USER_CODE


KNIGHT = ("knight.tenant", "9007199254740993", "Knight")
OTHER = ("other.tenant", "9007199254740995", "Other Player")
DEFAULT_SKIN = (64, 32, "wide", bytes((0, 0, 0, 255)) * 64 * 32)
PACK_GEOMETRY_NAME = "geometry.endpilot.entry_fixture"
PACK_GEOMETRY = {
    "format_version": "1.12.0",
    "minecraft:geometry": [{
        "description": {"identifier": PACK_GEOMETRY_NAME, "texture_width": 64, "texture_height": 64},
        "bones": [{"name": "head", "pivot": [0, 24, 0], "cubes": [
            {"origin": [-4, 24, -4], "size": [8, 8, 8], "uv": [0, 0]},
        ]}],
    }],
}


def write_skin_pack(path, entries, *, geometry_version="1.12.0"):
    skins = []
    manifest = {
        "format_version": 1,
        "header": {"name": "EndPilot fixture", "uuid": "6b70d9cf-4ae4-489f-ab41-aa61340a630c", "version": [1, 0, 0]},
        "modules": [{"type": "skin_pack", "uuid": "474feb04-5018-46a8-9352-f1e2fded0bbd", "version": [1, 0, 0]}],
    }
    files = {"manifest.json": json.dumps(manifest),
             "geometry.json": json.dumps({**PACK_GEOMETRY, "format_version": geometry_version})}
    for index, (key, rows, geometry) in enumerate(entries):
        name = f"texture-{index}.png"
        skins.append({"localization_name": key, "geometry": geometry, "texture": name, "type": "free"})
        files[name] = _png(64, 64, rows)
    files["skins.json"] = json.dumps({
        "serialize_name": "EndPilotFixture", "localization_name": "EndPilotFixture", "skins": skins,
    })

    if path.suffix.lower() == ".mcpack":
        with ZipFile(path, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
    else:
        path.mkdir(exist_ok=True)
        for name, data in files.items():
            (path / name).write_bytes(data.encode() if isinstance(data, str) else data)


class LoginCapture:
    def __init__(self, services=None):
        self.services = services
        self.identity = None
        self.client = None

    def verify_login(self, request, address):
        auth_size, = struct.unpack_from("<i", request)
        auth_end = 4 + auth_size
        client_size, = struct.unpack_from("<i", request, auth_end)
        assert auth_size > 0 and client_size == len(request) - auth_end - 4
        auth = json.loads(request[4:auth_end])
        token = auth["Token"]
        if self.services is None:
            assert auth["AuthenticationType"] == 2
            unverified = json.loads(wire.unurl(token.split(".")[1]))
            public = serialization.load_der_public_key(base64.b64decode(unverified["cpk"], validate=True))
            identity = wire.claims_from(token, public)
            wire.verify_validity(identity)
        else:
            assert auth["AuthenticationType"] == 0
            issued, = self.services.issued
            assert token == issued.token
            identity = self.services.verify_multiplayer_token(token)
            public = issued.public
            assert identity["cpk"] == wire.der64(public)
        self.client = wire.claims_from(request[auth_end + 4:].decode(), public)
        assert self.client["ServerAddress"] == address
        assert self.client["ThirdPartyName"] == identity["xname"]
        self.identity = (identity.get("xid"), identity["xname"])
        return SimpleNamespace(spki=wire.der64(public))


@unittest.skipUnless(find_spec("PIL") and find_spec("raknet"), "requires the skin and RakNet extras")
class CliSkinLoginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        self.home = Path(home)
        self.enterContext(patch.dict(os.environ, {
            "HOME": home, "USERPROFILE": home, "LOCALAPPDATA": home, "XDG_STATE_HOME": home,
        }))

    async def run_cli(self, *argv, answer=None):
        out, err = StringIO(), StringIO()
        terminal = StringIO() if answer is not None else None
        with (
            redirect_stdout(out), redirect_stderr(err),
            patch.object(sys, "stdin", StringIO(answer or "")),
            patch.object(cli, "_can_read_terminal", return_value=terminal is not None),
            patch.object(cli, "_device_terminal", return_value=terminal),
            patch.object(_cli_terminal, "_is_terminal", side_effect=lambda stream, **_: (
                terminal is not None and stream is terminal
            )),
        ):
            status = await asyncio.to_thread(cli.main, list(argv))
        return status, out.getvalue(), err.getvalue(), terminal.getvalue() if terminal else ""

    def make_skin(self, seed, width, height, model):
        rows = _texture(seed, width, height)
        path = self.home / f"skin {seed}.png"
        path.write_bytes(_png(width, height, rows))
        return path, (width, height, model, b"".join(rows))

    async def assert_login(self, identity, expected_skin, *options, services=None, answer=None, geometry_version=None,
                           expect_compatibility_warning=False):
        capture = LoginCapture(services)
        # Refuse only after receiving the signed login so the CLI exits before spawn.
        async with wire.LocalServer(capture, "raknet", reject=True).listen() as peer:
            status, out, err, terminal = await self.run_cli(
                "join", f"raknet://{peer.address}", "--hold", "0", *options, answer=answer,
            )
            if peer.failure is not None:
                raise peer.failure
            self.assertEqual((status, out), (1, ""))
            if expect_compatibility_warning:
                self.assertIn("UserWarning: Loaded skin geometry as 1.12.0 for Bedrock compatibility (declared 1.11.0)", err)
                self.assertTrue(err.strip().endswith("Login refused by the server."))
            else:
                self.assertEqual(err.strip(), "Login refused by the server.")
            self.assertTrue(peer.login_seen.is_set())
            self.assertEqual(len(peer.login_keys), 1)
        self.assertEqual(capture.identity, identity)
        width, height, model, rgba = expected_skin
        client = capture.client
        self.assertEqual((client["SkinImageWidth"], client["SkinImageHeight"]), (width, height))
        self.assertEqual(client["ArmSize"], model)
        geometry = PACK_GEOMETRY_NAME if geometry_version else (SLIM if model == "slim" else WIDE)
        self.assertEqual(json.loads(base64.b64decode(client["SkinResourcePatch"], validate=True)),
                         {"geometry": {"default": geometry}})
        self.assertEqual(base64.b64decode(client["SkinData"], validate=True), rgba)
        if geometry_version:
            self.assertEqual(json.loads(base64.b64decode(client["SkinGeometryData"], validate=True)),
                             {**PACK_GEOMETRY, "format_version": geometry_version})
        return terminal

    async def seed_account(self, account):
        from msal import SerializableTokenCache

        from endpilot import xbox
        from endpilot.xbox import _cache

        home_id, xuid, name = account
        path = xbox.account_cache_path()
        state = _msal_state(home_id, client_id=xbox.DEFAULT_CLIENT_ID, refresh_token=f"refresh-{home_id}")
        cache = SerializableTokenCache()
        for kind, entries in state.items():
            for entry in entries.values():
                cache.modify(kind, entry, dict(entry, credential_type=kind))
        async with _cache.locked_cache(path):
            _cache.upsert_account(path, _cache.AccountRecord(home_id, cache.serialize(), xuid, name))

    async def account_skin(self, *arguments):
        status, out, err, _ = await self.run_cli("account", "skin", *arguments)
        self.assertEqual(status, 0, out + err)

    async def assert_xbox_login(self, account, skin, *arguments, answer=None, expired=None, geometry_version=None):
        import httpx
        from endpilot.xbox import _verify

        home_id, xuid, name = account
        services = HttpIssuers()
        refreshes = []

        def oauth(_transport, request):
            if str(request.url) != f"{OAUTH_ENDPOINT}/token":
                return services.oauth(request)
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["refresh_token"]:
                refreshes.extend(form["refresh_token"])
                if expired:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                # Make every saved-account join reveal which refresh token it selected.
                token = {"access_token": "local-msal-access", "expires_in": 0, "scope": "XboxLive.signin"}
            else:
                token = services.oauth(request).json()
            uid, utid = home_id.split(".")
            client_info = wire.url64(json.dumps({"uid": uid, "utid": utid}).encode())
            return httpx.Response(200, json=dict(token, refresh_token=f"refresh-{home_id}", client_info=client_info))

        async def exchange(_transport, request):
            return await services.exchange(request)

        uuid_bytes = hashlib.md5(f"pocket-auth-1-xuid:{xuid}".encode(), usedforsecurity=False).digest()
        with (
            patch.object(httpx.HTTPTransport, "handle_request", new=oauth),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", new=exchange),
            patch.object(_verify, "_MOJANG_ROOT", wire.der64(services.root.public_key())),
            patch.multiple(wire, XUID=xuid, PROFILE=name, PLAYER_UUID=UUID(bytes=uuid_bytes, version=3),
                           ISSUER=RETAIL_ISSUER),
        ):
            terminal = await self.assert_login((xuid, name), skin, "--xbox", *arguments,
                                               services=services, answer=answer, geometry_version=geometry_version)
        self.assertEqual(refreshes, [f"refresh-{expired or home_id}"])
        self.assertEqual(services.calls.count("device-grant"), int(expired is not None))
        return terminal

    async def test_offline_join_sends_explicit_png_once(self):
        path, skin = self.make_skin(11, 128, 128, "slim")
        await self.assert_login((None, "EndPilot"), skin, "--skin", str(path), "--skin-model", "slim")
        await self.assert_login((None, "EndPilot"), DEFAULT_SKIN)
        status, _, err, _ = await self.run_cli("join", "raknet://127.0.0.1:1", "--skin", str(path),
                                                "--preserve-geometry-version")
        self.assertEqual(status, 1)
        self.assertIn("Preserving the geometry version requires a .mcpack file or skin-pack directory.", err)

    async def test_offline_join_uses_selected_mcpack_entry(self):
        path = self.home / "skins.mcpack"
        wide, custom = _texture(11), _texture(17)
        write_skin_pack(path, [("wide", wide, WIDE), ("custom", custom, PACK_GEOMETRY_NAME)], geometry_version="1.11.0")
        options = ("--skin", str(path), "--skin-entry", "custom")
        expected = (64, 64, "wide", b"".join(custom))
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            await self.assert_login((None, "EndPilot"), expected, *options, geometry_version="1.12.0",
                                    expect_compatibility_warning=True)
            await self.assert_login((None, "EndPilot"), expected, *options, "--preserve-geometry-version",
                                    geometry_version="1.11.0")

        address = "raknet://127.0.0.1:1"
        status, out, err, _ = await self.run_cli("join", address, "--skin", str(path))
        self.assertEqual((status, out), (1, ""))
        self.assertIn("Could not load the skin pack.", err)
        self.assertIn("entry", err.lower())
        status, _, err, _ = await self.run_cli("join", address, "--skin", str(path), "--skin-model", "wide")
        self.assertEqual(status, 1)
        self.assertIn("arm model for a skin pack", err)

    @unittest.skipUnless(_HAS_STORAGE, "requires the Xbox extra")
    async def test_saved_pack_loads_from_directory_and_keeps_binding_on_invalid_replacement(self):
        from endpilot import xbox
        from endpilot.xbox import _cache

        directory = self.home / "unpacked skins"
        slim = _texture(23)
        write_skin_pack(directory, [("slim", slim, SLIM)])
        await self.seed_account(KNIGHT)
        await self.account_skin("set", str(directory))
        cache = xbox.account_cache_path()
        record, = _cache.load_accounts(cache)
        self.assertEqual(record.skin, _cache.SkinBinding(str(directory.resolve()), None))
        previous = cache.read_bytes()

        status, _, err, _ = await self.run_cli("account", "skin", "set", str(directory), "--entry", "missing")
        self.assertEqual(status, 1)
        self.assertIn("Could not load the skin pack.", err)
        self.assertIn("entry", err.lower())
        self.assertEqual(cache.read_bytes(), previous)
        await self.assert_xbox_login(KNIGHT, (64, 64, "slim", b"".join(slim)))

    @unittest.skipUnless(_HAS_STORAGE, "requires the Xbox extra")
    async def test_saved_pack_preserves_geometry_version_on_later_login(self):
        from endpilot import xbox
        from endpilot.xbox import _cache

        directory = self.home / "unpacked skins"
        rows = _texture(25)
        write_skin_pack(directory, [("custom", rows, PACK_GEOMETRY_NAME)], geometry_version="1.11.0")
        await self.seed_account(KNIGHT)
        await self.account_skin("set", str(directory), "--preserve-geometry-version")
        record, = _cache.load_accounts(xbox.account_cache_path())
        self.assertTrue(record.skin.preserve_geometry_version)
        await self.assert_xbox_login(KNIGHT, (64, 64, "wide", b"".join(rows)), geometry_version="1.11.0")

    @unittest.skipUnless(_HAS_STORAGE, "requires the Xbox extra")
    async def test_saved_mcpack_symlink_to_zip_reloads_on_login(self):
        from endpilot import xbox
        from endpilot.xbox import _cache

        archive = self.home / "original.mcpack"
        rows = _texture(27)
        write_skin_pack(archive, [("wide", rows, WIDE)])
        target = archive.rename(self.home / "original.zip")
        alias = self.home / "selected.mcpack"
        try:
            alias.symlink_to(target)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("creating Windows symlinks requires developer mode or a privilege")
            raise

        await self.seed_account(KNIGHT)
        await self.account_skin("set", str(alias))
        record, = _cache.load_accounts(xbox.account_cache_path())
        self.assertEqual(record.skin, _cache.SkinBinding(str(alias.absolute()), None))
        await self.assert_xbox_login(KNIGHT, (64, 64, "wide", b"".join(rows)))

    @unittest.skipUnless(_HAS_STORAGE, "requires the Xbox extra")
    async def test_saved_selection_override_and_clear(self):
        bound_path, bound = self.make_skin(17, 64, 64, "slim")
        other_path, other = self.make_skin(23, 64, 32, "wide")
        temporary_path, temporary = self.make_skin(29, 128, 128, "wide")

        await self.seed_account(KNIGHT)
        await self.account_skin("set", str(bound_path), "--name", "Knight", "--model", "slim")
        await self.assert_xbox_login(KNIGHT, bound)

        await self.seed_account(OTHER)
        await self.account_skin("set", str(other_path), "--xuid", OTHER[1])
        menu = await self.assert_xbox_login(OTHER, other, answer="2\n")
        self.assertIn("1. Knight", menu)
        self.assertIn("2. Other Player", menu)
        await self.assert_xbox_login(KNIGHT, temporary, "--name", "kNiGhT", "--skin", str(temporary_path))
        await self.assert_xbox_login(KNIGHT, bound, "--xuid", KNIGHT[1])

        await self.account_skin("clear", "--name", "KNIGHT")
        await self.assert_xbox_login(KNIGHT, DEFAULT_SKIN, "--name", "Knight")
        await self.assert_xbox_login(OTHER, other, "--xuid", OTHER[1])

    @unittest.skipUnless(_HAS_STORAGE, "requires the Xbox extra")
    async def test_sole_saved_skin_does_not_follow_a_different_device_account(self):
        bound_path, bound = self.make_skin(31, 64, 64, "slim")
        await self.seed_account(KNIGHT)
        await self.account_skin("set", str(bound_path), "--name", "Knight", "--model", "slim")

        prompt = await self.assert_xbox_login(OTHER, DEFAULT_SKIN, answer="", expired=KNIGHT[0])
        self.assertIn(USER_CODE, prompt)
        await self.assert_xbox_login(KNIGHT, bound, "--xuid", KNIGHT[1])
