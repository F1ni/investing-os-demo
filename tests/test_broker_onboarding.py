"""Exercise terminal onboarding against disposable databases and invented credentials."""

from contextlib import closing
from getpass import GetPassWarning
import io
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from investing_os.broker_cli import parser, run
from investing_os.broker_config import config_lock, credential_pair, update_credentials
from investing_os.live_store import AccountStoreError, LiveStore
from investing_os.paths import CREDENTIAL_PREFERENCE
from investing_os.trading212 import Trading212ReadError, Trading212Snapshot, broker_identity_digest


class Terminal(io.StringIO):
    def isatty(self):
        return True


class OwnerOnboardingTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = LiveStore(self.root / "accounts.sqlite3")
        self.config = self.root / ".env"
        self.enterContext(patch("investing_os.broker_cli.require_connector"))
        self.reader = self.enterContext(patch("investing_os.broker_cli.authorized_reader"))
        self.reader.side_effect = self.make_reader
        self.enterContext(patch("socket.socket", side_effect=AssertionError("Network prohibited during tests")))

    @staticmethod
    def make_reader(factory, account_id, *, credential_path, expected_account_id, verify_identity):
        identity = broker_identity_digest(expected_account_id)
        verify_identity(account_id, identity)
        credential_pair(credential_path, account_id)
        reader = Mock()
        reader.read_snapshot.return_value = Trading212Snapshot(
            {"currency": "GBP", "totalValue": 25,
             "cash": {"availableToTrade": 25, "inPies": 0, "reservedForOrders": 0},
             "investments": {"currentValue": 0}}, (), (), (),
            ({"reference": "fixture-deposit", "type": "DEPOSIT", "dateTime": "2025-01-04T00:00:00+00:00",
              "currency": "GBP", "amount": 25},),
            broker_account_identity=identity,
        )
        return reader

    def args(self, *arguments):
        return parser().parse_args(["--data-dir", str(self.root), *arguments])

    def command(self, command, responses, secrets=(), *, credential_path=None):
        options = ["--credentials", str(credential_path)] if credential_path is not None else []
        with (patch("sys.stdin", Terminal()), patch("sys.stdout", Terminal()) as output,
              patch("sys.stderr", Terminal()), patch("builtins.input", side_effect=responses),
              patch("investing_os.broker_onboarding.getpass", side_effect=secrets)):
            result = run(self.args(*options, command))
        self.output = output.getvalue()
        for value in secrets:
            if isinstance(value, str) and len(value) > 3:
                self.assertNotIn(value, self.output + repr(result))
        return result

    def setup_portfolio(self, name, number=123):
        self.assertEqual(self.command("setup", ["0", name, "ACTIVATE"], (str(number), "key-first", "secret-first")),
                         {"status": "ready", "operation": "setup", "counts": {"updated": 1}})
        return next(row["id"] for row in self.store.list_accounts() if row["display_name"] == name)

    def test_noninteractive_and_cancelled_setup_leave_store_untouched(self):
        with patch("sys.stdin", io.StringIO()), patch("builtins.input") as input_prompt:
            result = run(self.args("setup"))
            self.assertEqual(result["status"], "error")
            input_prompt.assert_not_called()
        cancelled = self.command("setup", ["0", "Unapproved portfolio", "no"], ("123", "fixture-key", "fixture-secret"))
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.store.list_accounts(), [])
        self.assertFalse(self.config.exists())
        self.reader.assert_not_called()

    def test_hidden_input_never_falls_back_to_terminal_echo(self):
        result = self.command("setup", ["0", "Portfolio"], ("123", GetPassWarning()))
        self.assertEqual(result["status"], "error")
        self.assertIn("cannot hide", result["message"])
        self.assertEqual(self.store.list_accounts(), [])
        self.reader.assert_not_called()

    def test_setup_reuses_existing_slot_and_mismatch_keeps_other_configuration(self):
        pending = self.store.add_account("Named in dashboard")["id"]
        result = self.command("setup", ["1", "ACTIVATE"], ("123", "fixture-key", "fixture-secret"))
        self.assertEqual(result["counts"], {"updated": 1})
        self.assertTrue(self.store.get_account(pending)["live_enabled"])
        self.assertEqual(self.store.activity(pending)[0]["kind"], "DEPOSIT")
        another = self.store.add_account("Another portfolio")["id"]
        self.reader.reset_mock()
        result = self.command("setup", ["1", "ACTIVATE"], ("123", "other-key", "other-secret"))
        self.assertIn("already linked", result["message"])
        self.assertFalse(self.store.get_account(another)["live_enabled"])
        self.assertEqual(credential_pair(self.config, pending), ("fixture-key", "fixture-secret"))
        self.reader.assert_not_called()

    def test_successful_setup_remembers_the_selected_location(self):
        custom = self.root / "Custom" / ".env"
        result = self.command("setup", ["0", "Custom portfolio", "ACTIVATE"],
                              ("123", "custom-key", "custom-secret"), credential_path=custom)
        self.assertEqual(result["status"], "ready")
        preference = self.root / CREDENTIAL_PREFERENCE
        self.assertEqual(preference.read_text(encoding="utf-8"), str(custom.resolve()))
        self.assertEqual(self.command("test", ["1"])["status"], "ready")
        self.assertEqual(self.reader.call_args.kwargs["credential_path"], custom.resolve())

        account = self.store.list_accounts()[0]["id"]
        update_credentials(self.config, account, ("override-key", "override-secret"))
        self.assertEqual(self.command("test", ["1"], credential_path=self.config)["status"], "ready")
        self.assertEqual(self.reader.call_args.kwargs["credential_path"], self.config.resolve())
        self.assertEqual(preference.read_text(encoding="utf-8"), str(custom.resolve()))

    def test_manual_test_rotate_and_reconnect_preserve_same_portfolio_history(self):
        account = self.setup_portfolio("Primary")
        result = self.command("test", ["1"])
        self.assertEqual(result["counts"], {"updated": 1})
        result = self.command("rotate", ["1", "ROTATE"], ("key-new", "secret-new"))
        self.assertEqual(result["counts"], {"updated": 1})
        self.assertEqual(credential_pair(self.config, account), ("key-new", "secret-new"))
        self.store.update_account(account, connected=False, display_name="Renamed portfolio")
        self.assertEqual(len(self.store.history(account)), 3)
        result = self.command("reconnect", ["1", "", "RECONNECT"])
        self.assertEqual(result["counts"], {"updated": 1})
        self.assertEqual(self.store.get_account(account)["display_name"], "Renamed portfolio")
        self.assertEqual(self.store.live_broker_account(account), 123)
        self.assertEqual(len(self.store.history(account)), 4)

    def test_delete_removes_only_confirmed_account_and_leaves_backup(self):
        account = self.setup_portfolio("First")
        second = self.setup_portfolio("Second", 456)
        backup = self.root / "backup.sqlite3"
        self.store.backup(backup)
        self.reader.reset_mock()
        self.assertEqual(self.command("delete", ["1", "DELETE Second"])["status"], "cancelled")
        self.assertTrue(self.store.get_account(account)["live_enabled"])
        self.assertEqual(self.command("delete", ["1", "DELETE First"]),
                         {"status": "ready", "operation": "delete", "network_used": False})
        self.reader.assert_not_called()
        with self.assertRaisesRegex(AccountStoreError, "account_not_found"):
            self.store.get_account(account)
        with self.assertRaises(Trading212ReadError):
            credential_pair(self.config, account)
        self.assertEqual(credential_pair(self.config, second), ("key-first", "secret-first"))
        self.assertEqual(len(self.store.history(second)), 1)
        self.assertEqual(len(LiveStore(backup).history(account)), 1)
        with closing(sqlite3.connect(self.store.path)) as connection:
            for table in ("snapshot", "event_version", "checkpoint"):
                self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table} WHERE account_id = ?",
                                                    (account,)).fetchone()[0], 0)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_delete_failure_keeps_disconnected_history_and_can_retry(self):
        account = self.setup_portfolio("Portfolio")
        with self.store.account_lock(account) as locked:
            self.assertTrue(locked)
            result = self.command("delete", ["1", "DELETE Portfolio"])
            self.assertIn("being refreshed", result["message"])
        self.assertTrue(self.store.get_account(account)["live_enabled"])
        with patch("investing_os.broker_config.os.replace", side_effect=OSError):
            result = self.command("delete", ["1", "DELETE Portfolio"])
        self.assertEqual(result["status"], "error")
        self.assertFalse(self.store.get_account(account)["connected"])
        self.assertEqual(len(self.store.history(account)), 1)
        self.assertEqual(credential_pair(self.config, account), ("key-first", "secret-first"))
        self.assertFalse(list(self.root.glob(".env-*")))
        self.assertEqual(self.command("delete", ["1", "DELETE Portfolio"])["status"], "ready")

    def test_config_writer_keeps_unrelated_lines_and_bounds_concurrent_edits(self):
        account = self.store.add_account("Portfolio")["id"]
        unrelated = b"# Owner comment\r\n# Second comment\r\n"
        self.config.write_bytes(unrelated)
        self.config.chmod(0o600)
        with config_lock(self.config):
            with self.assertRaisesRegex(Trading212ReadError, "credential_config_unavailable"):
                update_credentials(self.config, account, ("key", "secret"))
        self.assertEqual(self.config.read_bytes(), unrelated)
        update_credentials(self.config, account, ("key", "secret"))
        self.assertEqual(credential_pair(self.config, account), ("key", "secret"))
        update_credentials(self.config, account)
        self.assertEqual(self.config.read_bytes(), unrelated)

    @skipUnless(os.name == "posix", "POSIX owner permission bits")
    def test_new_config_has_owner_only_permissions(self):
        self.setup_portfolio("Portfolio")
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
