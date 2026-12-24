import contextlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric import ec

from endpilot import __main__ as cli
from endpilot import xbox
from endpilot.authentication import _public_key_b64

try:
    import httpx

    from endpilot.xbox import _exchange
except ImportError:
    httpx = None


@unittest.skipIf(httpx is None, "httpx is not installed")
class XboxSessionDeviceTest(unittest.IsolatedAsyncioTestCase):
    async def test_session_request_identifies_platform_and_store(self):
        expiry = "2099-01-01T00:00:00+00:00"
        key = _public_key_b64(ec.generate_private_key(ec.SECP384R1()).public_key())
        for system, release, store, expected in (
            ("Linux", "", False, ("Linux", "Linux", "Unknown")),
            ("Windows", "10", True, ("Windows10", "Windows10", "uwp.store")),
            ("Windows", "11", True, ("Windows10", "Windows10", "uwp.store")),
            ("Windows", "11", False, ("Windows10", "Windows10", "Unknown")),
        ):
            with self.subTest(system=system, release=release, store=store):
                devices = []

                def handler(request):
                    if request.url == _exchange._XBOX_USER:
                        return httpx.Response(200, json={"Token": "test-xbox-user", "NotAfter": expiry})
                    if request.url == _exchange._XSTS:
                        return httpx.Response(200, json={
                            "Token": "test-xsts", "NotAfter": expiry, "DisplayClaims": {"xui": [{"uhs": "test-user"}]},
                        })
                    if request.url == _exchange._PLAYFAB_LOGIN:
                        return httpx.Response(200, json={"data": {"SessionTicket": "test-playfab"}})
                    self.assertEqual(request.url.path, "/api/v1.0/session/start")
                    devices.append(json.loads(request.content)["device"])
                    return httpx.Response(400, json={"message": "never render this response"})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    with (patch.object(_exchange.platform, "system", return_value=system),
                          patch.object(_exchange.platform, "release", return_value=release),
                          patch.object(_exchange, "_physical_memory_bytes", return_value=4096),
                          patch.object(_exchange, "_has_windows_minecraft_store_package", return_value=store) as detect,
                          self.assertRaises(_exchange.ExchangeError) as failed):
                        await _exchange.exchange(client, "test-access", key)
                self.assertEqual(detect.call_count, int(system == "Windows"))
                self.assertEqual(len(devices), 1)
                device, = devices
                self.assertEqual((device["platform"], device["type"], device["storePlatform"]), expected)
                self.assertEqual(device["memory"], "4096")
                self.assertEqual((failed.exception.stage, failed.exception.status_code), ("minecraft-session", 400))
                self.assertNotIn("never render", str(failed.exception))


@unittest.skipIf(httpx is None, "httpx is not installed")
class XboxExchangeDiagnosticTest(unittest.TestCase):
    def test_account_add_and_join_report_only_known_stage_and_status(self):
        async def join(args, authorize_account, *, selected_account=None):
            await authorize_account("unused")

        for args in (["account", "add"], ["join", "--xbox", "raknet://127.0.0.1:19132"]):
            with self.subTest(args=args):
                error = _exchange.ExchangeError("minecraft-session", "do not print this body", status_code=400,
                                                kind=_exchange._ExchangeFailureKind.SERVICE)
                error._endpilot_account_failure_stage = xbox._AccountFailureStage.EXCHANGE
                output = io.StringIO()
                with (patch.object(xbox, "account_cache_path", return_value=Path("unused")),
                      patch.object(xbox, "_cache_file_present", return_value=False),
                      patch.object(cli, "_authorize_account", new=AsyncMock(side_effect=error)),
                      patch.object(cli, "_join", new=join),
                      contextlib.redirect_stderr(output)):
                    self.assertEqual(cli.main(args), 1)
                prefix = ("Xbox account command failed while obtaining Xbox credentials." if args[0] == "account"
                          else "Xbox sign-in or connection failed. Check the Xbox extra and server settings.")
                self.assertEqual(output.getvalue(), prefix + " The service returned HTTP 400 (bad request)."
                                 " This occurred during Minecraft game session startup.\n")

    def test_unknown_stage_and_missing_status_do_not_render_untrusted_detail(self):
        error = _exchange.ExchangeError("untrusted-stage", "untrusted-body")
        error._endpilot_account_failure_stage = xbox._AccountFailureStage.EXCHANGE
        output = io.StringIO()
        with (patch.object(xbox, "account_cache_path", return_value=Path("unused")),
              patch.object(cli, "_authorize_account", new=AsyncMock(side_effect=error)),
              contextlib.redirect_stderr(output)):
            self.assertEqual(cli.main(["account", "add"]), 1)
        self.assertEqual(output.getvalue(), "Xbox account command failed while obtaining Xbox credentials.\n")


if __name__ == "__main__":
    unittest.main()
