"""Exercise the isolated account store and sync flow with invented data only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from investing_os import live_store
from investing_os.live_store import AccountStoreError, LiveStore
from investing_os.live_sync import refresh_account, refresh_accounts
from investing_os.paths import CHECKOUT
from investing_os.trading212 import Trading212ReadError, Trading212Snapshot, broker_identity_digest

START = datetime(2025, 3, 15, 12, 30, tzinfo=UTC)
TRADE_TIME = "2025-02-21T16:30:00+00:00"
CASH_TIME = "2025-02-20T09:15:00+00:00"
LISTING = {"ticker": "DEMO_UK", "isin": "GB00TESTONLY", "name": "Synthetic UK", "currency": "GBp"}
MONEY = Decimal


def observation(identity="a" * 64):
    return Trading212Snapshot(
        {
            "currency": "GBP", "totalValue": MONEY("240.75"),
            "cash": {"availableToTrade": MONEY("29.25"), "inPies": MONEY("7.50"), "reservedForOrders": 4},
            "investments": {"currentValue": 200, "totalCost": 180, "realizedProfitLoss": 0, "unrealizedProfitLoss": 20},
        },
        ({
            "instrument": LISTING, "quantity": MONEY("2.5"), "currentPrice": 8000, "averagePricePaid": 7200,
            "walletImpact": {"currency": "GBP", "currentValue": 200, "totalCost": 180, "unrealizedProfitLoss": 20},
        },),
        ({
            "id": 1, "filledAt": TRADE_TIME, "side": "BUY", "type": "TRADE", "instrument": LISTING,
            "quantity": MONEY("2.5"), "price": 7200,
            "walletImpact": {"currency": "GBP", "netValue": -180, "taxes": (
                {"name": "STAMP_DUTY", "currency": "GBP", "quantity": MONEY("-0.60")},
            )},
        },),
        ({
            "reference": "private-dividend-ref", "instrument": LISTING, "type": "ORDINARY",
            "paidOn": "2025-02-28", "grossAmountPerShare": 10, "amount": MONEY("0.25"), "currency": "GBP",
        },),
        ({
            "reference": "private-cash-ref", "dateTime": CASH_TIME, "currency": "GBP", "amount": 200,
            "type": "DEPOSIT",
        },),
        broker_account_identity=identity,
    )


class Reader:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.used = []

    def read_snapshot(self, *, checkpoints):
        self.used.append(checkpoints)
        if isinstance(self.snapshot, Exception):
            raise self.snapshot
        return self.snapshot


class LiveSyncTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory, "test.sqlite3")
        self.store = LiveStore(self.path)
        self.first = self.store.add_account("Example primary", refresh_minutes=30)["id"]
        self.second = self.store.add_account("Example second")["id"]

    def refresh(self, snapshot, *, account_id=None, when=START, **options):
        reader = Reader(snapshot)
        result = refresh_account(self.store, account_id or self.first, lambda _: reader, now=lambda: when, **options)
        return result, reader.used

    def test_private_storage_preserves_scope_and_decimal_values(self):
        outcome, seen = self.refresh(observation())
        self.assertEqual(outcome["status"], "updated")
        self.assertEqual(seen, [{}])
        snap = self.store.portfolio(self.first)["accounts"][0]["snapshot"]
        self.assertEqual(snap["total_value"], "240.75")
        self.assertEqual(snap["holdings"][0]["quote_currency"], "GBp")
        self.assertEqual(snap["holdings"][0]["quote"], "8000")
        self.assertEqual(snap["holdings"][0]["quantity"], "2.5")
        self.assertEqual(snap["reconciliation"]["summary_residual"], "0")
        self.assertEqual(snap["reconciliation"]["holdings_residual"], "0")
        self.assertIn("local_performance_unavailable", snap["coverage"])
        events = self.store.activity(self.first)
        self.assertEqual([event["stream"] for event in events], ["dividends", "orders", "transactions"])
        self.assertEqual(events[1]["charge_observations"][0]["amount"], "-0.6")
        self.assertEqual(self.store.activity(self.first, stream="dividends", limit=1), [events[0]])
        self.assertNotIn("private-cash-ref", repr(events))
        self.assertNotIn(b"private-cash-ref", self.path.read_bytes())
        self.assertEqual(self.store.activity(self.second), [])
        self.assertEqual(self.store.portfolio()["status"], "partial")
        self.assertIsNone(self.store.portfolio()["totals"]["total_value"])

    def test_watermarks_corrections_backfill_and_unchanged_replay(self):
        old = observation()
        self.refresh(old)
        corrected = {**old.transactions[0], "amount": 250}
        late = {**corrected, "reference": "private-late-ref", "amount": -10, "type": "WITHDRAW",
                "dateTime": "2025-02-01T08:30:00+02:00"}
        updated = replace(old, transactions=(corrected, late),
                          history_start={"transactions": "2025-01-21T09:15:00+00:00"})
        outcome, seen = self.refresh(updated, when=START + timedelta(days=1))
        self.assertEqual(outcome["revision"], 2)
        self.assertEqual(seen[0]["transactions"]["latest"], "2025-02-20T09:15:00.000000+00:00")
        self.assertEqual(self.store.activity(self.first)[-1]["occurred_at"], "2025-02-01T06:30:00.000000+00:00")
        self.assertEqual([event["amount"] for event in self.store.activity(self.first)], ["0.25", "-180", "250", "-10"])
        self.assertEqual(self.store.activity(self.first, as_of="2025-03-15")[-1]["amount"], "200")
        self.assertEqual(self.store.activity(self.first, through_revision=1)[-1]["amount"], "200")
        self.assertEqual([saved["revision"] for saved in self.store.history(self.first, through_revision=1)], [1])
        # A bounded fetch may omit both earlier entries. The committed history must retain them.
        smaller = replace(updated, transactions=())
        outcome, seen = self.refresh(smaller, when=START + timedelta(days=2), full_history=True)
        self.assertEqual(seen, [None])
        self.assertEqual(outcome["revision"], 3)
        self.assertEqual(len(self.store.activity(self.first)), 4)
        with closing(sqlite3.connect(self.path)) as connection:
            count = connection.execute("SELECT count(*) FROM event_version WHERE account_id = ?", (self.first,)).fetchone()
        self.assertEqual(count, (5,))

    def test_reconciliation_failure_keeps_snapshot_and_checkpoint_and_other_account_updates(self):
        initial = observation()
        self.refresh(initial)
        wrong_total = replace(initial, summary={**initial.summary, "totalValue": 99})
        outcome, _ = self.refresh(wrong_total, when=START + timedelta(hours=1))
        self.assertEqual((outcome["status"], outcome["code"]), ("error", "cash_components_mismatch"))
        self.assertEqual(len(self.store.history(self.first)), 1)
        result = refresh_accounts(
            self.store, lambda account_id: Reader(wrong_total if account_id == self.first else observation("b" * 64)),
            now=lambda: START + timedelta(hours=2),
        )
        self.assertEqual({item["account_id"]: item["status"] for item in result},
                         {self.first: "error", self.second: "updated"})
        self.assertEqual(self.store.portfolio()["totals"],
                         {"currency": "GBP", "total_value": "481.50", "status": "asynchronous"})
        _, seen = self.refresh(initial, when=START + timedelta(hours=3))
        self.assertEqual(seen[0]["transactions"]["latest"], "2025-02-20T09:15:00.000000+00:00")

    def test_unreconciled_holdings_are_saved_and_allocated_from_displayed_values(self):
        from investing_os.live_analytics import allocation_summary

        initial = observation()
        summary = {**initial.summary, "totalValue": MONEY("241.75"),
                   "investments": {**initial.summary["investments"], "currentValue": 201}}
        result, _ = self.refresh(replace(initial, summary=summary))
        self.assertEqual(result["status"], "updated")
        accounts = self.store.portfolio(self.first)["accounts"]
        recon = accounts[0]["snapshot"]["reconciliation"]
        self.assertEqual(recon["status"], "holdings_unreconciled")
        self.assertEqual(recon["holdings_residual"], "1")
        allocation = allocation_summary(accounts)
        self.assertEqual(allocation["status"], "ready")
        self.assertEqual(allocation["investment_value"], MONEY(200))
        self.assertEqual(allocation["holdings"][0]["weight_pct"], MONEY(100))

    def test_missing_optional_cost_and_quote_do_not_erase_broker_values(self):
        opening = observation()
        investments = {"currentValue": 200}
        holding = {**opening.positions[0], "currentPrice": None}
        holding["walletImpact"] = {"currency": "GBP", "currentValue": 200}
        snapshot = replace(opening, summary={**opening.summary, "investments": investments}, positions=(holding,))
        result, _ = self.refresh(snapshot)
        self.assertEqual(result["status"], "updated")
        saved = self.store.history(self.first)[0]
        self.assertIsNone(saved["broker_realised_pnl"])
        self.assertIsNone(saved["holdings"][0]["broker_cost"])
        self.assertIsNone(saved["holdings"][0]["quote"])
        self.assertEqual(saved["holdings"][0]["broker_value"], "200")

    def test_local_rename_disconnect_and_backups_preserve_identity_and_history(self):
        self.refresh(observation())
        self.store.update_account(self.first, display_name="New display name")
        self.store.update_account(self.first, connected=False)
        self.assertEqual(self.store.portfolio(self.first)["accounts"][0]["snapshot"]["total_value"], "240.75")
        self.assertNotIn(self.first, [account["id"] for account in self.store.portfolio()["accounts"]])
        outcome, seen = self.refresh(observation())
        self.assertEqual((outcome["code"], seen), ("disconnected", []))
        self.store.update_account(self.first, connected=True)
        self.store.request_refresh(self.first)
        destination = self.path.with_name("restored.sqlite3")
        self.store.backup(destination)
        restored = LiveStore(destination)
        self.assertEqual(restored.get_account(self.first)["display_name"], "New display name")
        self.assertTrue(restored.get_account(self.first)["pending_refresh"])
        self.assertEqual(restored.history(self.first), self.store.history(self.first))
        self.assertEqual(restored.activity(self.first), self.store.activity(self.first))
        reader = Reader(observation())
        refresh_account(restored, self.first, lambda _: reader, now=lambda: START, pending_only=True)
        self.assertIn("transactions", reader.used[0])

    def test_account_binding_and_sanitised_failures(self):
        broker_id = 1_235
        digest = broker_identity_digest(broker_id)
        self.store.activate_account(self.first, broker_id)
        self.refresh(observation(digest))
        self.store.verify_broker_identity(self.first, digest)
        with self.assertRaisesRegex(AccountStoreError, "broker_identity_changed"):
            self.store.verify_broker_identity(self.first, "b" * 64)
        with self.assertRaisesRegex(AccountStoreError, "live_not_authorized"):
            self.store.verify_broker_identity(self.second, digest)
        result, _ = self.refresh(observation("b" * 64))
        self.assertEqual(result["code"], "broker_identity_changed")
        result, _ = self.refresh(observation(digest), account_id=self.second)
        self.assertEqual(result["code"], "broker_account_already_configured")
        result, _ = self.refresh(Trading212ReadError("untrusted payload example-secret"), account_id=self.second)
        self.assertEqual(result["code"], "sync_failed")
        self.assertEqual(self.store.get_account(self.second)["error_code"], "sync_failed")
        self.assertNotIn(b"example-secret", self.path.read_bytes())

    def test_onboarding_keeps_manual_and_scheduled_authorisation_separate(self):
        with self.assertRaisesRegex(AccountStoreError, "live_not_authorized"):
            self.store.live_broker_account(self.first)
        with self.assertRaisesRegex(AccountStoreError, "schedule_requires_active_account_and_interval"):
            self.store.update_account(self.first, scheduled_enabled=True)
        self.assertEqual(self.store.request_refresh(require_live=True), 0)
        active = self.store.activate_account(self.first, 123_456_789)
        self.assertTrue(active["live_enabled"])
        self.assertFalse(active["scheduled_enabled"])
        self.assertNotIn("123456789", repr(active))
        self.assertEqual(self.store.live_broker_account(self.first), 123_456_789)
        self.assertEqual(self.store.request_refresh(require_live=True), 1)
        self.assertFalse(self.store.get_account(self.second)["pending_refresh"])
        with self.assertRaisesRegex(AccountStoreError, "scheduled_refresh_not_authorized"):
            self.store.live_broker_account(self.first, unattended=True)
        with self.assertRaisesRegex(AccountStoreError, "scheduled_refresh_not_authorized"):
            self.store.verify_broker_identity(self.first, broker_identity_digest(123_456_789), unattended=True)

        self.store.update_account(self.first, scheduled_enabled=True)
        self.assertEqual(self.store.live_broker_account(self.first, unattended=True), 123_456_789)
        self.store.verify_broker_identity(self.first, broker_identity_digest(123_456_789), unattended=True)
        self.store.update_account(self.first, refresh_minutes=None)
        self.assertFalse(self.store.get_account(self.first)["scheduled_enabled"])
        self.assertEqual(self.store.live_broker_account(self.first), 123_456_789)

    def test_onboarding_pin_survives_disconnect_rename_and_reapproval(self):
        broker_id = 1_234
        self.store.activate_account(self.first, broker_id)
        self.refresh(observation(broker_identity_digest(broker_id)))
        with self.assertRaisesRegex(AccountStoreError, "broker_account_already_configured"):
            self.store.activate_account(self.second, broker_id)
        self.store.update_account(self.first, scheduled_enabled=True)
        disconnected = self.store.update_account(self.first, connected=False, scheduled_enabled=True)
        self.assertFalse(disconnected["live_enabled"])
        self.assertFalse(disconnected["scheduled_enabled"])
        with self.assertRaisesRegex(AccountStoreError, "live_not_authorized"):
            self.store.verify_broker_identity(self.first, broker_identity_digest(broker_id), unattended=True)
        self.assertFalse(self.store.deactivate_account(self.first)["connected"])
        with self.assertRaisesRegex(AccountStoreError, "account_disconnected"):
            self.store.activate_account(self.first, broker_id)

        reopened = self.store.update_account(self.first, display_name="Renamed", connected=True)
        self.assertFalse(reopened["live_enabled"])
        self.assertFalse(reopened["scheduled_enabled"])
        with self.assertRaisesRegex(AccountStoreError, "live_not_authorized"):
            self.store.live_broker_account(self.first)
        with self.assertRaisesRegex(AccountStoreError, "broker_identity_changed"):
            self.store.activate_account(self.first, broker_id + 1)
        self.store.activate_account(self.first, broker_id)
        self.assertEqual(self.store.history(self.first)[0]["total_value"], "240.75")
        self.assertEqual(self.store.get_account(self.first)["display_name"], "Renamed")

    def test_live_reader_remains_bound_to_its_attempt_after_reapproval(self):
        broker_id = 615
        digest = broker_identity_digest(broker_id)
        self.store.activate_account(self.first, broker_id)
        with self.assertRaisesRegex(AccountStoreError, "refresh_attempt_unavailable"):
            self.store.broker_refresh_target(self.first)
        with self.store.account_lock(self.first):
            skip, claim = self.store.start_attempt(self.first, START, scheduled=False, pending_only=False)
            self.assertIsNone(skip)
            expected, token = self.store.broker_refresh_target(self.first)
            self.assertEqual((expected, token), (broker_id, claim[0]))
            self.store.verify_broker_identity(self.first, digest, run_token=token)

            self.store.deactivate_account(self.first)
            self.store.activate_account(self.first, broker_id)
            self.store.verify_broker_identity(self.first, digest)
            with self.assertRaisesRegex(AccountStoreError, "refresh_attempt_changed"):
                self.store.verify_broker_identity(self.first, digest, run_token=token)

    def test_existing_v1_history_is_readable_and_migrates_without_enabling_live(self):
        broker_id = 8_765
        self.refresh(observation(broker_identity_digest(broker_id)))
        old_path = self.path.with_name("legacy.sqlite3")
        with (closing(sqlite3.connect(old_path)) as old, old,
              closing(sqlite3.connect(self.path)) as current):
            for statement in live_store.SCHEMA:
                old.execute(statement)
            old.execute(f"PRAGMA application_id = {live_store.APPLICATION_ID}")
            old.execute("PRAGMA user_version = 1")
            for table in ("account", "snapshot", "event_version", "checkpoint"):
                columns = [field[1] for field in old.execute(f"PRAGMA table_info({table})")]
                names = ", ".join(columns)
                values = current.execute(f"SELECT {names} FROM {table}").fetchall()
                placeholders = ", ".join("?" for _ in columns)
                old.executemany(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", values)
        old_path.chmod(0o600)
        old_store = LiveStore(old_path)
        self.assertFalse(old_store.get_account(self.first)["live_enabled"])
        self.assertFalse(old_store.get_account(self.first)["scheduled_enabled"])
        with self.assertRaisesRegex(AccountStoreError, "live_not_authorized"):
            old_store.live_broker_account(self.first)
        with closing(sqlite3.connect(old_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (1,))

        old_store.update_account(self.first, display_name="Updated legacy name")
        with closing(sqlite3.connect(old_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (2,))
        with self.assertRaisesRegex(AccountStoreError, "broker_identity_changed"):
            old_store.activate_account(self.first, broker_id + 1)
        old_store.activate_account(self.first, broker_id)
        self.assertEqual(old_store.history(self.first), self.store.history(self.first))
        self.assertEqual(old_store.activity(self.first), self.store.activity(self.first))
        reader = Reader(observation(broker_identity_digest(broker_id)))
        self.assertEqual(refresh_account(old_store, self.first, lambda _: reader, now=lambda: START)["status"],
                         "updated")
        self.assertEqual(reader.used[0]["transactions"]["latest"], "2025-02-20T09:15:00.000000+00:00")

    def test_backup_preserves_pin_and_history_but_cannot_restore_live_authorisation(self):
        broker_id = 4_321
        digest = broker_identity_digest(broker_id)
        self.store.activate_account(self.first, broker_id)
        self.store.update_account(self.first, scheduled_enabled=True)
        self.refresh(observation(digest))
        self.store.request_refresh(self.first, require_live=True)
        destination = self.path.with_name("inactive-backup.sqlite3")
        with self.store.account_lock(self.first):
            self.store.start_attempt(self.first, START, scheduled=False, pending_only=True)
            self.store.backup(destination)
            source = self.store.get_account(self.first)
            self.assertTrue(source["live_enabled"])
            self.assertTrue(source["scheduled_enabled"])
            self.assertTrue(source["pending_refresh"])
            self.assertEqual(source["status"], "refreshing")

        restored = LiveStore(destination)
        restored_account = restored.get_account(self.first)
        self.assertFalse(restored_account["live_enabled"])
        self.assertFalse(restored_account["scheduled_enabled"])
        self.assertFalse(restored_account["pending_refresh"])
        self.assertEqual(restored_account["status"], "interrupted")
        self.assertEqual(restored_account["refresh_minutes"], 30)
        with self.assertRaisesRegex(AccountStoreError, "live_not_authorized"):
            restored.live_broker_account(self.first)
        with self.assertRaisesRegex(AccountStoreError, "broker_identity_changed"):
            restored.activate_account(self.first, broker_id + 1)
        restored.activate_account(self.first, broker_id)
        self.assertEqual(restored.history(self.first), self.store.history(self.first))
        self.assertEqual(restored.activity(self.first), self.store.activity(self.first))

    def test_backup_interruption_before_sanitising_never_publishes_destination(self):
        self.store.activate_account(self.first, 415)
        self.store.update_account(self.first, scheduled_enabled=True)
        destination = self.path.with_name("interrupted-backup.sqlite3")
        compatible_schema = live_store.compatible_schema

        def interrupt(database, *, create=False, migrate=False):
            if migrate:
                flags = database.execute(
                    "SELECT live_enabled, scheduled_enabled FROM account WHERE id = ?", (self.first,),
                ).fetchone()
                self.assertEqual(flags, (1, 1))
                self.assertFalse(destination.exists())
                raise KeyboardInterrupt
            return compatible_schema(database, create=create, migrate=migrate)

        with patch.object(live_store, "compatible_schema", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.store.backup(destination)
        self.assertFalse(destination.exists())
        self.assertEqual(list(destination.parent.glob(".investing-os-backup-*")), [])
        self.assertEqual(self.store.live_broker_account(self.first, unattended=True), 415)

    def test_backup_publication_protects_a_destination_created_after_copy(self):
        self.store.activate_account(self.first, 614)
        destination = self.path.with_name("backup-collision.sqlite3")
        canonical_destination = destination.resolve()
        operation = "rename" if os.name == "nt" else "link"
        publish = getattr(os, operation)
        competing_content = b"another local backup or file"

        def collide(staging, target):
            self.assertFalse(destination.exists())
            self.assertEqual(target, canonical_destination)
            self.assertEqual(staging.parent, canonical_destination.parent)
            destination.write_bytes(competing_content)
            publish(staging, target)

        with patch.object(os, operation, side_effect=collide), self.assertRaises(FileExistsError):
            self.store.backup(destination)
        self.assertEqual(destination.read_bytes(), competing_content)
        self.assertEqual(list(destination.parent.glob(".investing-os-backup-*")), [])

    def test_schedule_queue_and_same_account_overlap(self):
        self.assertEqual(self.store.request_refresh(), 2)
        self.refresh(observation(), pending_only=True)
        self.assertFalse(self.store.get_account(self.first)["pending_refresh"])
        skipped, seen = self.refresh(observation(), when=START + timedelta(minutes=29), scheduled=True)
        self.assertEqual((skipped["code"], seen), ("not_due", []))
        self.assertTrue(self.store.get_account(self.second)["pending_refresh"])
        reached = Event()
        release = Event()

        class ConcurrentReader(Reader):
            def read_snapshot(self, *, checkpoints):
                reached.set()
                if not release.wait(5):
                    raise TimeoutError
                return super().read_snapshot(checkpoints=checkpoints)

        with ThreadPoolExecutor() as workers:
            future = workers.submit(refresh_account, self.store, self.first, lambda _: ConcurrentReader(observation()),
                                    now=lambda: START + timedelta(minutes=30), scheduled=True)
            self.assertTrue(reached.wait(5))
            try:
                self.assertEqual(self.refresh(observation())[0]["status"], "busy")
                self.assertEqual(self.refresh(observation("b" * 64), account_id=self.second)[0]["status"], "updated")
                self.store.request_refresh(self.first)
            finally:
                release.set()
            self.assertEqual(future.result(timeout=5)["status"], "updated")
        self.assertTrue(self.store.get_account(self.first)["pending_refresh"])

    def test_disconnect_fences_in_flight_work_after_reconnection(self):
        store = self.store
        account_id = self.first
        broker_id = 6_543
        store.activate_account(account_id, broker_id)

        class ReconnectedReader(Reader):
            def read_snapshot(self, *, checkpoints):
                store.update_account(account_id, connected=False)
                store.update_account(account_id, connected=True)
                store.activate_account(account_id, broker_id)
                return super().read_snapshot(checkpoints=checkpoints)

        snapshot = observation(broker_identity_digest(broker_id))
        outcome = refresh_account(store, account_id, lambda _: ReconnectedReader(snapshot), now=lambda: START)
        self.assertEqual(outcome["code"], "connection_changed")
        self.assertEqual(store.history(account_id), [])

    def test_interrupted_run_can_be_reclaimed_without_erasing_pending_intent(self):
        self.store.request_refresh(self.first)
        with self.store.account_lock(self.first):
            self.store.start_attempt(self.first, START, scheduled=False, pending_only=True)
        self.assertTrue(self.store.get_account(self.first)["pending_refresh"])
        outcome, _ = self.refresh(observation(), pending_only=True, when=START + timedelta(seconds=1))
        self.assertEqual(outcome["status"], "updated")
        self.assertFalse(self.store.get_account(self.first)["pending_refresh"])

    def test_foreign_database_and_in_tree_storage_are_rejected(self):
        foreign = self.path.with_name("foreign.sqlite3")
        with closing(sqlite3.connect(foreign)) as connection, connection:
            connection.execute("CREATE TABLE unrelated(id INTEGER)")
        foreign.chmod(0o600)
        with self.assertRaisesRegex(AccountStoreError, "unsupported_private_database"):
            LiveStore(foreign).add_account("Another example")
        with self.assertRaises(ValueError):
            LiveStore(CHECKOUT / "private-test.sqlite3")
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA application_id").fetchone(), (live_store.APPLICATION_ID,))

    def test_private_sqlite_refuses_broader_posix_permissions(self):
        if os.name == "nt":
            self.skipTest("Windows uses inherited filesystem ACLs.")
        self.path.chmod(0o644)
        with self.assertRaisesRegex(AccountStoreError, "private_database_requires_owner_permissions"):
            self.store.list_accounts()
