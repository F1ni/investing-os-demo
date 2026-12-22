import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from investing_os import paths, store
from investing_os.fixture import bundled_fixture, validate_fixture


class SyntheticPortfolioTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="investing-os-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.database = paths.database_path(self.root)
        self.fixture = bundled_fixture()

    def validate(self):
        return validate_fixture(json.dumps(self.fixture))

    def test_import_reconciles_amounts_and_account_scoped_ids(self):
        self.assertEqual(store.status(self.database)["status"], "empty")
        result = store.ingest(self.database, self.fixture)
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["events"], 11)
        self.assertEqual(result["as_of"], "2025-01-31")
        accounts = {item["account"]: item for item in result["accounts"]}
        self.assertEqual(accounts["long-term"]["cash"][0]["calculated"], "708.80")
        self.assertEqual(accounts["long-term"]["positions"][0]["calculated"], "2.0")
        self.assertEqual(accounts["income"]["cash"][0]["calculated"], "320.00")
        self.assertEqual(accounts["income"]["positions"][0]["calculated"], "1.25")
        self.assertEqual(accounts["reserve"]["cash"][0]["calculated"], "575")
        self.assertEqual(accounts["reserve"]["positions"], [])
        with closing(store.read_database(self.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM fx_rate").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM price").fetchone()[0], 2)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_identical_and_reordered_replays_insert_nothing(self):
        first = store.ingest(self.database, self.fixture)
        self.fixture["events"].reverse()
        replay = store.ingest(self.database, self.validate())
        self.assertEqual(replay, {**first, "status": "unchanged"})
        with closing(store.read_database(self.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM event").fetchone()[0], 11)
            self.assertEqual(conn.execute("SELECT count(*) FROM snapshot").fetchone()[0], 1)

    def test_duplicate_same_account_and_unmatched_transfer_are_rejected(self):
        self.fixture["events"].append(self.fixture["events"][0].copy())
        with self.assertRaisesRegex(ValueError, "Duplicate event identity"):
            self.validate()
        self.fixture["events"].pop()
        self.fixture["events"] = [
            event for event in self.fixture["events"]
            if not (event["id"] == "move-cash" and event["account"] == "reserve")
        ]
        with self.assertRaisesRegex(ValueError, "two legs"):
            self.validate()
        self.assertFalse(self.database.exists())

    def test_fixture_rejects_bad_fields_amounts_and_schema(self):
        for bad_amount in (3, True, None, "NaN", "1E-9"):
            with self.subTest(bad_amount=bad_amount):
                self.fixture["events"][0]["cash"] = bad_amount
                with self.assertRaisesRegex(ValueError, "Invalid decimal amount"):
                    self.validate()
        self.fixture = bundled_fixture()
        self.fixture["events"][0]["unexpected"] = "unexpected"
        with self.assertRaisesRegex(ValueError, "Invalid event fields"):
            self.validate()
        self.fixture["schema_version"] = True
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            self.validate()
        with self.assertRaisesRegex(ValueError, "Duplicate JSON field"):
            validate_fixture('{"revision": 1, "revision": 2}')

    def test_fee_correction_retains_old_snapshot_without_duplication_in_current_view(self):
        first = bundled_fixture()
        store.ingest(self.database, first)
        self.fixture["revision"] = 2
        fee = next(event for event in self.fixture["events"] if event["kind"] == "fee")
        fee["cash"] = "-1.30"
        self.fixture["observations"]["long-term"]["cash"]["GBP"] = "708.70"
        updated = store.ingest(self.database, self.validate())
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["events"], 11)
        self.assertEqual(store.ingest(self.database, first)["revision"], 2)
        with closing(store.read_database(self.database)) as conn:
            fees = conn.execute("SELECT cash FROM event WHERE kind = 'fee' ORDER BY revision")
            self.assertEqual([row["cash"] for row in fees], ["-1.20", "-1.30"])

    def test_same_revision_with_a_different_content_is_rejected(self):
        store.ingest(self.database, self.fixture)
        self.fixture["prices"]["sample-us"] = "162"
        with self.assertRaisesRegex(ValueError, "conflicts"):
            store.ingest(self.database, self.validate())
        self.assertEqual(store.status(self.database)["revision"], 1)

    def test_cash_and_position_mismatches_roll_back_new_snapshot(self):
        store.ingest(self.database, self.fixture)
        self.fixture["revision"] = 2
        self.fixture["observations"]["long-term"]["cash"]["GBP"] = "700"
        self.fixture["observations"]["income"]["positions"]["sample-us"] = "1"
        with self.assertRaises(store.ReconciliationFailed) as failure:
            store.ingest(self.database, self.validate())
        mismatches = {row["account"] for row in failure.exception.result["accounts"] if not row["reconciled"]}
        self.assertEqual(mismatches, {"long-term", "income"})
        self.assertEqual(store.status(self.database)["revision"], 1)
        with closing(store.read_database(self.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM event").fetchone()[0], 11)

    def test_concurrent_imports_commit_one_snapshot(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: store.ingest(self.database, self.fixture), range(2)))
        self.assertCountEqual([result["status"] for result in results], ["imported", "unchanged"])
        self.assertEqual(store.status(self.database)["events"], 11)

    def test_backup_restore_and_no_overwrite(self):
        store.ingest(self.database, self.fixture)
        target = self.root / "backup.sqlite3"
        self.assertEqual(store.backup(self.database, target)["status"], "backed_up")
        before = target.read_bytes()
        with self.assertRaises(FileExistsError):
            store.backup(self.database, target)
        self.assertEqual(target.read_bytes(), before)
        restored = self.root / "restored" / "portfolio.sqlite3"
        restored.parent.mkdir()
        shutil.copyfile(target, restored)
        self.assertEqual(store.status(restored), store.status(self.database))

    def test_foreign_database_is_not_initialised_or_replaced(self):
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("CREATE TABLE unrelated (id INTEGER)")
        with self.assertRaisesRegex(ValueError, "not a supported"):
            store.ingest(self.database, self.fixture)
        with closing(sqlite3.connect(self.database)) as conn:
            self.assertEqual([row[0] for row in conn.execute("SELECT name FROM sqlite_schema")], ["unrelated"])

    def test_platform_storage_default_rules_and_checkout_rejection(self):
        for operating_system, variable in (("nt", "LOCALAPPDATA"), ("posix", "XDG_DATA_HOME")):
            with self.subTest(operating_system=operating_system):
                fake_os = SimpleNamespace(name=operating_system, environ={variable: str(self.root)})
                with patch.object(paths, "os", fake_os):
                    self.assertEqual(paths.default_data_home(), self.root)
        with self.assertRaisesRegex(ValueError, "outside the source checkout"):
            paths.database_path(paths.CHECKOUT)

    def test_cli_produces_machine_readable_status_and_replay(self):
        command = [sys.executable, "-B", "-m", "investing_os", "--data-dir", str(self.root)]
        for subcommand, desired in (("status", "empty"), ("ingest-demo", "imported"),
                                    ("ingest-demo", "unchanged"), ("status", "ready")):
            run = subprocess.run(
                [*command, subcommand], cwd=paths.CHECKOUT, check=True, capture_output=True, text=True,
            )
            self.assertEqual(run.stderr, "")
            self.assertEqual(json.loads(run.stdout)["status"], desired)


if __name__ == "__main__":
    unittest.main()
