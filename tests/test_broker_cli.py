"""Activation and schedule controls checked against a disposable SQLite store."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from investing_os.broker_cli import broker_results, parser, run
from investing_os.live_store import LiveStore
from investing_os.paths import CREDENTIAL_PREFERENCE
from investing_os.trading212 import Trading212ReadError


class BrokerRunnerTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = LiveStore(self.root / "accounts.sqlite3")
        self.account = self.store.add_account("Test portfolio")["id"]
        self.credentials = self.root / ".env"
        self.enterContext(patch("investing_os.broker_cli.require_connector"))
        self.reader = self.enterContext(patch("investing_os.broker_cli.authorized_reader"))
        self.reader.side_effect = Trading212ReadError("authorization_failed")

    def command(self, *args):
        return run(parser().parse_args(["--data-dir", str(self.root), *args]))

    def activate(self, account, number):
        return self.command("--confirm-live", "activate", "--account", account,
                            "--broker-account-id", str(number))

    def test_offline_confirmation_is_required_before_manual_refresh(self):
        with self.assertRaisesRegex(ValueError, "Explicit confirmation"):
            self.command("activate", "--account", self.account, "--broker-account-id", "123")
        with self.assertRaisesRegex(ValueError, "live_not_authorized"):
            self.command("--credentials", str(self.credentials), "refresh", "--account", self.account)
        self.reader.assert_not_called()
        self.assertFalse(self.activate(self.account, 123)["network_used"])
        self.assertFalse(self.command("preflight", "--account", self.account)["network_used"])
        self.reader.assert_not_called()
        self.assertEqual(self.command("--credentials", str(self.credentials), "refresh",
                                      "--account", self.account)["counts"], {"failed": 1})
        self.assertEqual(self.reader.call_args.kwargs["expected_account_id"], 123)
        self.reader.reset_mock()
        self.command("deactivate", "--account", self.account)
        with self.assertRaisesRegex(ValueError, "live_not_authorized"):
            self.command("preflight", "--account", self.account)
        self.reader.assert_not_called()

    def test_remember_credentials_stores_only_the_path_and_respects_overrides(self):
        external = self.root / "External credentials" / ".env"
        external.parent.mkdir()
        external.write_text("synthetic contents", encoding="utf-8")
        self.activate(self.account, 123)
        with patch("investing_os.broker_config.read_config", side_effect=AssertionError("credential read")):
            result = self.command("--credentials", str(external), "remember-credentials")
        self.assertEqual(result, {"status": "ready", "operation": "remember_credentials", "network_used": False})
        self.reader.assert_not_called()
        preference = self.root / CREDENTIAL_PREFERENCE
        self.assertEqual(preference.read_text(encoding="utf-8"), str(external.resolve()))
        self.assertEqual(self.command("--credentials", "relative/.env", "remember-credentials")["status"], "error")
        self.assertEqual(self.command("remember-credentials")["status"], "error")

        self.command("refresh", "--account", self.account)
        self.assertEqual(self.reader.call_args.kwargs["credential_path"], external.resolve())
        self.command("--credentials", str(self.credentials), "refresh", "--account", self.account)
        self.assertEqual(self.reader.call_args.kwargs["credential_path"], self.credentials)
        self.assertEqual(preference.read_text(encoding="utf-8"), str(external.resolve()))

    def test_http_failures_are_grouped_and_only_allowed_details_are_reported(self):
        outcomes = [
            {"status": "error", "account_id": f"private-{index}", "code": code}
            for index, code in enumerate((
                "unexpected_status:400:order_history",
                "unexpected_status:400:order_history",
                "authorization_failed:403:positions",
                "unexpected_status:400:/private?cursor=secret",
                "unexpected_status",
            ))
        ]
        self.assertEqual(broker_results(outcomes), {
            "status": "error", "operation": "refresh", "counts": {"failed": 5},
            "http_failures": [
                {"code": "authorization_failed", "http_status": 403, "endpoint": "positions", "count": 1},
                {"code": "unexpected_status", "http_status": 400, "endpoint": "order_history", "count": 2},
            ],
        })

    def test_unattended_runs_require_dashboard_schedule_opt_in(self):
        secondary = self.store.add_account("Another portfolio", refresh_minutes=30)["id"]
        self.activate(self.account, 123)
        self.activate(secondary, 456)
        self.store.update_account(self.account, refresh_minutes=30, scheduled_enabled=True)
        self.store.request_refresh(self.account, require_live=True)
        self.store.request_refresh(secondary, require_live=True)
        self.command("--credentials", str(self.credentials), "refresh", "--scheduled")
        self.assertEqual([call.args[1] for call in self.reader.call_args_list], [self.account])
        self.assertTrue(self.store.get_account(secondary)["pending_refresh"])
        self.reader.reset_mock()
        self.command("--credentials", str(self.credentials), "refresh", "--pending")
        self.reader.assert_not_called()
        self.command("--credentials", str(self.credentials), "refresh", "--all")
        self.assertEqual({call.args[1] for call in self.reader.call_args_list}, {self.account, secondary})
