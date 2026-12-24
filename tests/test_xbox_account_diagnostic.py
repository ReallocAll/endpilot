"""Offline regression tests for the public account-add CLI."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import builtins
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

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
