"""Offline regression tests for the public account-add CLI."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import asyncio
import builtins
from io import StringIO
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from endpilot import __main__ as cli, xbox
from endpilot.xbox import _cache


class XboxAccountDiagnosticTest(unittest.TestCase):
    def run_add(self, *, failure=None, error=None, remembered=True):
        out, err = StringIO(), StringIO()
        with TemporaryDirectory() as directory, ExitStack() as stack:
            cache_path = Path(directory) / "account.json"
            stack.enter_context(patch.object(xbox, "account_cache_path", return_value=cache_path))
            stack.enter_context(patch.object(cli, "_device_terminal", return_value=StringIO()))
            deps = (object(), object(), object(), SimpleNamespace(verify_account=object()))
            dep_mock = stack.enter_context(patch.object(xbox, "_authorization_dependencies", return_value=deps))
            device = stack.enter_context(patch.object(
                xbox, "_device_access_token", new_callable=AsyncMock,
                return_value=("mock-token", ("mock-account", "{}") if remembered else None),
            ))
            profile = stack.enter_context(patch.object(
                xbox, "_exchange_credentials", new_callable=AsyncMock,
                return_value=(object(), ("12345", "MockFixture")),
            ))
            save = stack.enter_context(patch.object(_cache, "upsert_account"))
            stack.enter_context(patch.object(_cache, "load_accounts", return_value=[]))
            mocks = {"dependencies": dep_mock, "device": device, "profile": profile, "cache": save}
            if failure:
                mocks[failure].side_effect = error
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            result = cli.main(["account", "add"])
            return result, out.getvalue(), err.getvalue(), device.await_count, profile.await_count, save.call_count

    def run_step_add(self, failure=None, error=None):
        """Exercise the original credential orchestration through the public CLI using mocks only."""
        out, err = StringIO(), StringIO()
        client = AsyncMock()
        client_factory = Mock(return_value=client)
        exchange = AsyncMock(return_value=object())
        verify = AsyncMock(return_value=("12345", "MockFixture"))
        operations = {"setup": client_factory, "context": client.__aenter__,
                      "exchange": exchange, "verify": verify}
        if failure:
            operations[failure].side_effect = error if error is not None else RuntimeError("NEVER_PRINT_TEST_SENTINEL")
        with TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch.object(xbox, "account_cache_path",
                                             return_value=Path(directory) / "account.json"))
            stack.enter_context(patch.object(cli, "_device_terminal", return_value=StringIO()))
            dependencies = (object(), SimpleNamespace(AsyncClient=client_factory),
                            exchange, SimpleNamespace(verify_account=verify))
            stack.enter_context(patch.object(xbox, "_authorization_dependencies", return_value=dependencies))
            stack.enter_context(patch.object(xbox, "_device_access_token", new_callable=AsyncMock,
                                             return_value=("mock-token", ("mock-account", "{}"))))
            stack.enter_context(patch.object(_cache, "load_accounts", return_value=[]))
            save = stack.enter_context(patch.object(_cache, "upsert_account"))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            result = cli.main(["account", "add"])
            return result, out.getvalue(), err.getvalue(), exchange.await_count, verify.await_count, save.call_count

    def test_high_level_substage_failures_and_unknown_context(self):
        for failure, message, counts in (
            ("setup", "Xbox account command failed while initializing the credential client.", (0, 0, 0)),
            ("exchange", "Xbox account command failed while obtaining Xbox credentials.", (1, 0, 0)),
            ("verify", "Xbox account command failed while verifying Xbox credentials.", (1, 1, 0)),
            ("context", "Xbox account command failed while obtaining or verifying Xbox credentials.", (0, 0, 0)),
        ):
            with self.subTest(failure=failure):
                result, out, err, *calls = self.run_step_add(failure)
                self.assertEqual(result, 1)
                self.assertEqual(err.strip(), message)
                self.assertNotIn("NEVER_PRINT_TEST_SENTINEL", out + err)
                self.assertNotIn("Traceback", out + err)
                self.assertEqual(tuple(calls), counts)

    def test_high_level_substage_success_is_unchanged(self):
        result, out, err, *calls = self.run_step_add()
        self.assertEqual(result, 0)
        self.assertIn("Remembered Xbox account MockFixture (12345).", out)
        self.assertEqual(err, "")
        self.assertEqual(tuple(calls), (1, 1, 1))

    def test_high_level_substage_preserves_original_exception(self):
        for operation, stage in (("exchange", xbox._AccountFailureStage.EXCHANGE),
                                 ("verify", xbox._AccountFailureStage.VERIFY)):
            with self.subTest(operation=operation):
                error = RuntimeError("NEVER_PRINT_TEST_SENTINEL")
                client = AsyncMock()
                exchange = AsyncMock(return_value=object())
                verify = AsyncMock(return_value=("12345", "MockFixture"))
                (exchange if operation == "exchange" else verify).side_effect = error
                with self.assertRaises(RuntimeError) as raised:
                    with xbox._account_failure_stage(xbox._AccountFailureStage.PROFILE):
                        asyncio.run(xbox._exchange_credentials(SimpleNamespace(AsyncClient=Mock(return_value=client)),
                                                               exchange, verify, "mock-token", "mock-public-key"))
                self.assertIs(raised.exception, error)
                self.assertIs(getattr(error, "_endpilot_account_failure_stage"), stage)

    def test_exchange_detail_import_unavailable_keeps_original_safe_message(self):
        original_import = builtins.__import__

        def unavailable(name, globals=None, locals=None, fromlist=(), level=0):
            if level == 1 and name == "xbox._exchange" and "ExchangeError" in fromlist:
                raise ImportError("NEVER_PRINT_TEST_SENTINEL")
            return original_import(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", side_effect=unavailable):
            result, out, err, *calls = self.run_step_add("exchange")
        self.assertEqual(result, 1)
        self.assertEqual(err.strip(), "Xbox account command failed while obtaining Xbox credentials.")
        self.assertNotIn("NEVER_PRINT_TEST_SENTINEL", out + err)
        self.assertEqual(tuple(calls), (1, 0, 0))

    @unittest.skipUnless(find_spec("httpx"), "Xbox extra is not installed")
    def test_exchange_categories_are_fixed_and_never_render_raw_error(self):
        from endpilot.xbox._exchange import ExchangeError, _ExchangeFailureKind as Kind

        base = "Xbox account command failed while obtaining Xbox credentials."
        for kind, status, detail in (
            (Kind.REQUEST, None, " The HTTP request did not complete."),
            (Kind.SERVICE, 400, " The service returned HTTP 400 (bad request)."),
            (Kind.SERVICE, 401, " The service returned HTTP 401 (unauthorized)."),
            (Kind.SERVICE, 403, " The service returned HTTP 403 (forbidden)."),
            (Kind.SERVICE, 429, " The service returned HTTP 429 (too many requests)."),
            (Kind.SERVICE, 418, " The service returned an HTTP 4xx response."),
            (Kind.SERVICE, 503, " The service returned an HTTP 5xx response."),
            (Kind.SERVICE, 302, " The service returned an HTTP 3xx response."),
            (Kind.SERVICE, 201, " The service response was not accepted."),
            (Kind.SERVICE, "PRIVATE_STATUS_SENTINEL", " The service response was not accepted."),
            (Kind.SERVICE, True, " The service response was not accepted."),
            (Kind.RESPONSE_FORMAT, None, " The service response format was invalid."),
            (Kind.CREDENTIAL_VALIDATION, None, " Returned credential data failed local validation."),
            (Kind.LOCAL_INPUT, None, " Local credential preparation failed validation."),
            (Kind.UNKNOWN, None, ""),
            ("unrecognized", None, ""),
        ):
            with self.subTest(kind=kind, status=status):
                error = ExchangeError("PRIVATE_STAGE_SENTINEL", "PRIVATE_REASON_SENTINEL", status_code=status, kind=kind)
                before = error.args
                result, out, err, *calls = self.run_step_add("exchange", error)
                self.assertEqual(result, 1)
                self.assertEqual(err.strip(), base + detail)
                self.assertEqual(tuple(calls), (1, 0, 0))
                self.assertNotIn("PRIVATE_STAGE_SENTINEL", out + err)
                self.assertNotIn("PRIVATE_REASON_SENTINEL", out + err)
                self.assertNotIn("Traceback", out + err)
                if status is not None and status not in (400, 401, 403, 429):
                    self.assertNotIn(str(status), err)
                self.assertEqual(error.args, before)
                self.assertEqual(error.status_code, status)
                self.assertEqual(error.stage, "PRIVATE_STAGE_SENTINEL")

    @unittest.skipUnless(find_spec("httpx"), "Xbox extra is not installed")
    def test_exchange_service_stage_is_coarse_and_unknown_is_not_rendered(self):
        from endpilot.xbox._exchange import ExchangeError, _ExchangeFailureKind as Kind

        for stage, expected in (
            ("xbox-user", " This occurred during Xbox identity authorization."),
            ("xsts-bedrock", " This occurred during Xbox identity authorization."),
            ("xsts-playfab", " This occurred during Xbox identity authorization."),
            ("playfab-login", " This occurred during Minecraft game authentication."),
            ("minecraft-session", " This occurred during Minecraft game session startup."),
            ("minecraft-multiplayer-token", " This occurred during Minecraft game authentication."),
            ("bedrock-chain", " This occurred during Minecraft game authentication."),
            ("PRIVATE_STAGE_SENTINEL", ""),
        ):
            with self.subTest(stage=stage):
                error = ExchangeError(stage, "PRIVATE_REASON_SENTINEL", status_code=403, kind=Kind.SERVICE)
                original_args = error.args
                result, out, err, *calls = self.run_step_add("exchange", error)
                self.assertEqual(result, 1)
                self.assertEqual(err.strip(), "Xbox account command failed while obtaining Xbox credentials."
                                 " The service returned HTTP 403 (forbidden)." + expected)
                self.assertNotIn(stage, out + err)
                self.assertNotIn("PRIVATE_REASON_SENTINEL", out + err)
                self.assertEqual(error.args, original_args)
                self.assertEqual(tuple(calls), (1, 0, 0))
        # Non-service failures must not display fine-grained status or stage.
        error = ExchangeError("xbox-user", "PRIVATE_REASON_SENTINEL", status_code=403, kind=Kind.REQUEST)
        result, _, err, *_ = self.run_step_add("exchange", error)
        self.assertEqual(result, 1)
        self.assertEqual(err.strip(), "Xbox account command failed while obtaining Xbox credentials."
                         " The HTTP request did not complete.")

    @unittest.skipUnless(find_spec("httpx"), "Xbox extra is not installed")
    def test_exchange_existing_request_response_boundaries_with_mock_client(self):
        import httpx
        from endpilot.xbox import _exchange

        Kind = _exchange._ExchangeFailureKind
        fixtures = (
            (AsyncMock(side_effect=httpx.ReadError("PRIVATE_TRANSPORT_SENTINEL")), Kind.REQUEST, None),
            (AsyncMock(return_value=SimpleNamespace(status_code=429)), Kind.SERVICE, 429),
            (AsyncMock(return_value=SimpleNamespace(status_code=200, json=Mock(side_effect=ValueError("PRIVATE_JSON_SENTINEL")))),
             Kind.RESPONSE_FORMAT, None),
            (AsyncMock(return_value=SimpleNamespace(status_code=200, json=Mock(return_value=[]))),
             Kind.RESPONSE_FORMAT, None),
        )
        for send, kind, status in fixtures:
            with self.subTest(kind=kind, status=status):
                client = SimpleNamespace(send=send)
                with self.assertRaises(_exchange.ExchangeError) as raised:
                    asyncio.run(_exchange._post(client, "fixture-stage", "https://example.invalid/", {}))
                error = raised.exception
                self.assertIs(error.kind, kind)
                self.assertEqual(error.status_code, status)
                self.assertEqual(error.stage, "fixture-stage")
                self.assertEqual(send.await_count, 1)
                self.assertNotIn("PRIVATE_TRANSPORT_SENTINEL", str(error))
                self.assertNotIn("PRIVATE_JSON_SENTINEL", str(error))
        payload = {"fixture": "value"}
        send = AsyncMock(return_value=SimpleNamespace(status_code=200, json=Mock(return_value=payload)))
        self.assertIs(asyncio.run(_exchange._post(SimpleNamespace(send=send), "fixture-stage", "https://example.invalid/", {})), payload)
        self.assertEqual(send.await_count, 1)

    @unittest.skipUnless(find_spec("httpx"), "Xbox extra is not installed")
    def test_exchange_existing_credential_validation_boundary(self):
        from endpilot.xbox import _exchange

        with self.assertRaises(_exchange.ExchangeError) as raised:
            _exchange._text(None, "fixture-stage")
        self.assertIs(raised.exception.kind, _exchange._ExchangeFailureKind.CREDENTIAL_VALIDATION)
        self.assertEqual(raised.exception.stage, "fixture-stage")
        self.assertIsNone(raised.exception.status_code)

    def test_stage_failure_is_fixed_and_stops(self):
        secret = "NEVER_PRINT_TEST_SENTINEL"
        for stage, message, counts in (
            ("dependencies", "Xbox authorization dependencies could not be initialized.", (0, 0, 0)),
            ("device", "Xbox account command failed during Microsoft device authorization.", (1, 0, 0)),
            ("profile", "Xbox account command failed while obtaining or verifying Xbox credentials.", (1, 1, 0)),
            ("cache", "The local Xbox account cache is unreadable, invalid, or inaccessible.", (1, 1, 1)),
        ):
            with self.subTest(stage=stage):
                error = RuntimeError(secret)
                exit_code, out, err, *calls = self.run_add(failure=stage, error=error)
                self.assertEqual(exit_code, 1)
                self.assertIn(message, err)
                self.assertNotIn(secret, out + err)
                self.assertNotIn("Traceback", out + err)
                self.assertEqual(tuple(calls), counts)

    def test_known_failures_and_unchanged_success(self):
        sentinel = "NEVER_PRINT_TEST_SENTINEL"
        for stage, error, message in (
            ("device", TimeoutError(sentinel), "Xbox account authorization timed out."),
            ("profile", xbox.XboxProfileMismatch(sentinel), "Xbox account identity verification failed."),
        ):
            with self.subTest(stage=stage):
                exit_code, out, err, *_ = self.run_add(failure=stage, error=error)
                self.assertEqual(exit_code, 1)
                self.assertIn(message, err)
                self.assertNotIn(sentinel, out + err)
        exit_code, out, err, *calls = self.run_add()
        self.assertEqual(exit_code, 0)
        self.assertIn("Remembered Xbox account MockFixture (12345).", out)
        self.assertEqual(err, "")
        self.assertEqual(tuple(calls), (1, 1, 1))
        exit_code, out, err, *calls = self.run_add(remembered=False)
        self.assertEqual(exit_code, 1)
        self.assertIn("Xbox sign-in succeeded, but the account could not be remembered.", err)
        self.assertEqual(tuple(calls), (1, 1, 0))

    def test_inner_stage_and_original_exception_are_preserved(self):
        original = RuntimeError("NEVER_PRINT_TEST_SENTINEL")
        with self.assertRaises(RuntimeError) as raised:
            with xbox._account_failure_stage(xbox._AccountFailureStage.DEVICE):
                with xbox._account_failure_stage(xbox._AccountFailureStage.PROFILE):
                    raise original
        self.assertIs(raised.exception, original)
        self.assertEqual(cli._account_add_failure_message(original),
                         "Xbox account command failed while obtaining or verifying Xbox credentials.")

    def test_xbox_module_import_failure_remains_generic(self):
        original_import = builtins.__import__

        def unavailable(name, globals=None, locals=None, fromlist=(), level=0):
            if level == 1 and "xbox" in fromlist and globals.get("__package__") == "endpilot":
                raise ImportError("NEVER_PRINT_TEST_SENTINEL")
            return original_import(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", side_effect=unavailable), redirect_stderr(StringIO()) as err:
            self.assertEqual(cli.main(["account", "add"]), 1)
        self.assertIn("Xbox account command failed. Check the Xbox extra and local account cache.", err.getvalue())
        self.assertNotIn("NEVER_PRINT_TEST_SENTINEL", err.getvalue())

    def test_unknown_error_remains_generic(self):
        with patch.object(cli, "_run_xbox", new_callable=AsyncMock,
                          side_effect=RuntimeError("NEVER_PRINT_TEST_SENTINEL")), redirect_stderr(StringIO()) as err:
            self.assertEqual(cli.main(["account", "add"]), 1)
        self.assertIn("Xbox account command failed. Check the Xbox extra and local account cache.", err.getvalue())
        self.assertNotIn("NEVER_PRINT_TEST_SENTINEL", err.getvalue())


if __name__ == "__main__":
    unittest.main()
