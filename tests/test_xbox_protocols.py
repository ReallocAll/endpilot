"""Exercise the Xbox login envelopes without accounts or network access."""

import json
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from bedrock_protocol import ProtocolVersion
from cryptography.hazmat.primitives.asymmetric import ec

from endpilot.authentication import (
    BedrockCredentials, _public_key_b64, _read_jwt, _sign, _verify_certificate, acquire_online_identity,
)
from endpilot.login import JoinSession, LoginRefused, _PendingOnlineJoin, _validate_join
from endpilot.mcp_server import AccountError, _ConnectionTarget
from endpilot.protocol import Protocol, read_batch, write_batch


class XboxProtocols(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = ec.generate_private_key(ec.SECP384R1())
        self.delegate = ec.generate_private_key(ec.SECP384R1())
        self.profile = {"identity": str(UUID(int=123)), "displayName": "Player", "XUID": "12345"}

    async def issue(self, public):
        claims = {"iss": "Mojang", "exp": int(time.time()) + 300}
        chain = (
            _sign({**claims, "identityPublicKey": _public_key_b64(self.delegate.public_key()),
                   "certificateAuthority": True}, self.root),
            _sign({**claims, "identityPublicKey": public, "extraData": self.profile}, self.delegate),
        )
        token = _sign({**claims, "iss": "https://test.invalid", "xid": "12345", "xname": "Player",
                       "cpk": public}, self.delegate)
        self.credentials = BedrockCredentials(chain, token)
        return self.credentials

    async def test_login_on_registered_protocols(self):
        identity = await acquire_online_identity(self.issue)
        for release in ProtocolVersion.SUPPORTED_VERSIONS:
            n = release.protocol
            with self.subTest(protocol=n):
                protocol = Protocol(n)
                if n < 589:
                    self.assertFalse(protocol.supports_feature("xbox_login"))
                    with self.assertRaisesRegex(ValueError, "589"):
                        _validate_join(protocol, 8, "en_US", 5, online=True)
                    with self.assertRaisesRegex(ValueError, "589"):
                        identity.login_request("localhost", protocol=n)
                    continue
                self.assertTrue(protocol.supports_feature("xbox_login"))
                _validate_join(protocol, 8, "en_US", 5, online=True)
                session = JoinSession(SimpleNamespace(protocol=protocol), identity, "localhost:19132")
                expected_uuid = UUID(self.profile["identity"]) if n < 818 else identity.uuid
                self.assertEqual(session.identity.uuid, expected_uuid)
                request = session.identity.login_request("localhost:19132", protocol=n)
                login = protocol.binding.LoginPacket(client_network_version=n, connection_request=request)
                raw = protocol.decode(protocol.encode(login)).connection_request
                size, = struct.unpack_from("<i", raw)
                auth = json.loads(raw[4:4 + size])
                if n >= 818:
                    self.assertEqual(auth["AuthenticationType"], 0)
                    self.assertEqual(auth["Token"], self.credentials.multiplayer_token)
                    auth = json.loads(auth["Certificate"])
                self.assertEqual(set(auth), {"chain"})
                delegation, *issued = auth["chain"]
                self.assertEqual(tuple(issued), self.credentials.certificate_chain)
                _, claims, sig, body = _read_jwt(delegation, ("ES384",), "delegation")
                _verify_certificate(identity.key.public_key(), sig, body, "delegation")
                self.assertEqual(claims["identityPublicKey"], _public_key_b64(self.root.public_key()))
                _, client, sig, body = _read_jwt(raw[8 + size:].decode(), ("ES384",), "client")
                _verify_certificate(identity.key.public_key(), sig, body, "client")
                self.assertEqual(client["SkinId"], f"endpilot.{expected_uuid}")
                self.assertEqual(client["GameVersion"], "1.26.66" if n == 2225 else release.name)

    def test_mcp_uses_the_same_account_boundary(self):
        for n in (None, 589, 800, 818, 2193, 2259):
            _ConnectionTarget("localhost:19132", "Player", xuid="12345", protocol=n)
        with self.assertRaisesRegex(AccountError, "589"):
            _ConnectionTarget("localhost:19132", "Player", xuid="12345", protocol=582)
        _ConnectionTarget("localhost:19132", "Player", protocol=582)

    async def test_identity_checks_still_apply_to_legacy_logins(self):
        identity = await acquire_online_identity(self.issue)
        identity._expires_at = 0
        for n in (589, 800, 818, 2259):
            with self.assertRaisesRegex(ValueError, "expired"):
                identity.login_request("localhost", protocol=n)
        self.profile["XUID"] = "12346"
        with self.assertRaisesRegex(ValueError, "XUID"):
            await acquire_online_identity(self.issue)

    async def test_unadvertised_raknet_replaces_only_prelogin_links(self):
        identity = await acquire_online_identity(self.issue)
        for kind in ("raknet", "nethernet"):
            pending = _PendingOnlineJoin()
            links = []

            class Link:
                closed = 0

                async def send(self, batch):
                    raw, = read_batch(batch)
                    self.number = Protocol().decode(raw).client_network_version

                async def recv(self):
                    p = Protocol(self.number)
                    b = p.binding
                    packet = (b.NetworkSettingsPacket() if self.number == 2193 else
                              b.PlayStatusPacket(status=b.PlayStatus.LOGIN_FAILED_SERVER_OLD))
                    return write_batch([p.encode(packet)])

                async def close(self):
                    self.closed += 1

            async def dial(_on_protocol=None):
                if _on_protocol:
                    await _on_protocol(None)
                links.append(Link())
                return links[-1]

            async def join(negotiate, *args, **kwargs):
                link, protocol, _ = await negotiate(None)
                self.assertIs(pending.transport, link)
                self.assertEqual(protocol.number, 2193)
                raise LoginRefused("login rejected after negotiation")

            with patch.object(JoinSession, "_join_connected", side_effect=join):
                with self.assertRaises(LoginRefused):
                    await JoinSession._connect_transport(
                        dial, identity, "localhost:19132", None, 5, None, None,
                        _online_join=pending, _candidate_transport=kind,
                    )
            self.assertIsNone(pending.transport)
            self.assertEqual([link.number for link in links], [2259, 2225, 2193] if kind == "raknet" else [2259])
            self.assertTrue(all(link.closed == 1 for link in links))
