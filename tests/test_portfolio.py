import csv
from contextlib import closing
from decimal import Decimal
import json
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from investing_os.exports import export_transactions
from investing_os.fixture import bundled_fixture, validate_fixture
from investing_os.paths import database_path
from investing_os.portfolio import portfolio_summary
from investing_os import store
from pathlib import Path


class PortfolioTests(TestCase):
    def setUp(self):
        root = TemporaryDirectory(prefix="investing-os-portfolio-")
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.database = database_path(self.root)
        self.fixture = bundled_fixture()

    def import_fixture(self):
        store.ingest(self.database, validate_fixture(json.dumps(self.fixture)))

    def test_seeded_portfolio_matches_independent_values(self):
        self.import_fixture()
        view = portfolio_summary(self.database)
        self.assertEqual(view["status"], "ready")
        self.assertEqual(view["totals"]["total_value_gbp"], "1924.8")
        self.assertEqual(view["totals"]["cash_gbp"], "1539.8")
        self.assertEqual(view["totals"]["holdings_gbp"], "385")
        self.assertEqual(view["totals"]["realised_gain_gbp"], "10")
        self.assertIsNone(view["totals"]["unrealised_gain_gbp"])
        holdings = {row["instrument_id"]: row for row in view["holdings"]}
        uk, us = holdings["sample-uk"], holdings["sample-us"]
        self.assertAlmostEqual(Decimal(uk["weight_pct"]), Decimal("11.6895261845"), places=9)
        self.assertEqual(uk["average_cost_native"], "100")
        self.assertEqual(uk["remaining_basis_gbp"], "200")
        self.assertEqual(uk["unrealised_gain_gbp"], "25")
        self.assertEqual(us["remaining_basis_native"], "187.5")
        self.assertEqual(us["unrealised_gain_native"], "12.5")
        self.assertIsNone(us["unrealised_gain_gbp"])
        realised = view["realised"][0]
        self.assertEqual((realised["disposed_basis_gbp"], realised["gain_pct_gbp"]), ("50", "20"))
        flows = view["flows"]
        self.assertEqual(flows["net_external"]["native"], {"GBP": "1475", "USD": "500"})
        self.assertIsNone(flows["net_external"]["gbp"])
        self.assertEqual(flows["net_transfers"]["gbp"], "0")
        self.assertEqual(flows["standalone_fees"]["gbp"], "-1.2")
        account_values = {"long-term": "933.8", "income": "416", "reserve": "575"}
        for account, expected in account_values.items():
            account_view = portfolio_summary(self.database, account)
            self.assertEqual(account_view["totals"]["total_value_gbp"], expected)
            self.assertTrue(all(row["account_id"] == account for row in account_view["transactions"]))
        self.assertEqual(portfolio_summary(self.database, "reserve")["flows"]["net_transfers"]["gbp"], "100")

    def test_missing_mark_and_fx_never_look_like_zero(self):
        self.fixture["schema_version"] = 2
        self.fixture["gbp_per_currency"].pop("USD")
        self.import_fixture()
        combined = portfolio_summary(self.database)
        self.assertIsNone(combined["totals"]["total_value_gbp"])
        self.assertEqual(combined["totals"]["valued_subtotal_gbp"], "1508.8")
        self.assertTrue(all(row["weight_pct"] is None for row in combined["holdings"]))
        self.assertEqual(portfolio_summary(self.database, "long-term")["totals"]["total_value_gbp"], "933.8")
        self.fixture["revision"] = 2
        self.fixture["gbp_per_currency"]["USD"] = "0.80"
        self.fixture["prices"].pop("sample-us")
        self.import_fixture()
        self.assertEqual(portfolio_summary(self.database)["totals"]["valued_subtotal_gbp"], "1764.8")

    def test_event_fx_applies_to_basis_not_to_closing_valuation(self):
        self.fixture["schema_version"] = 2
        self.fixture["dated_fx"] = {
            "2025-01-03": {"USD": "0.70"}, "2025-01-06": {"USD": "0.72"},
            "2025-01-20": {"USD": "0.75"},
        }
        self.import_fixture()
        view = portfolio_summary(self.database, "income")
        self.assertEqual(view["totals"]["total_value_gbp"], "416")
        self.assertEqual(view["holdings"][0]["remaining_basis_gbp"], "135")
        self.assertEqual(view["holdings"][0]["unrealised_gain_gbp"], "25")
        self.assertEqual(view["flows"]["deposits"]["gbp"], "350")
        self.assertEqual(view["flows"]["dividends"]["gbp"], "5.625")

    def test_split_with_pence_quote_and_explicit_fees(self):
        self.fixture = {
            "schema_version": 2, "revision": 1, "as_of": "2025-01-31",
            "accounts": {"test": "Test"}, "instruments": {"equity": {"currency": "GBp", "name": "Equity"}},
            "events": [
                self.event("funding", "deposit", "500", "2025-01-01"),
                self.event("buy", "buy", "-100", "2025-01-02", instrument="equity", quantity="2"),
                self.event("buy-fee", "fee", "-2", "2025-01-02", related_trade_id="buy"),
                self.event("b-split", "split", "0", "2025-01-03", instrument="equity", quantity="2", sequence=1),
                self.event("a-sell", "sell", "30", "2025-01-03", instrument="equity", quantity="-1", sequence=2),
                self.event("sell-fee", "fee", "-1", "2025-01-03", related_trade_id="a-sell"),
            ],
            "observations": {"test": {"cash": {"GBP": "427"}, "positions": {"equity": "3"}}},
            "prices": {"equity": "2750"}, "gbp_per_currency": {"GBP": "1"},
        }
        self.import_fixture()
        view = portfolio_summary(self.database)
        self.assertEqual(view["totals"]["total_value_gbp"], "509.5")
        self.assertEqual(view["holdings"][0]["remaining_basis_gbp"], "76.5")
        self.assertEqual(view["holdings"][0]["average_cost_gbp"], "25.5")
        self.assertEqual(view["totals"]["realised_gain_gbp"], "3.5")
        self.assertEqual(view["totals"]["unrealised_gain_gbp"], "6")
        self.assertEqual(view["flows"]["trade_fees"]["gbp"], "-3")
        self.fixture["events"][4].pop("sequence")
        with self.assertRaisesRegex(ValueError, "distinct sequence"):
            validate_fixture(json.dumps(self.fixture))
        self.fixture["events"][4]["sequence"] = 2
        self.fixture["events"][5]["related_trade_id"] = "wrong-id"
        with self.assertRaisesRegex(ValueError, "Fee must reference"):
            validate_fixture(json.dumps(self.fixture))

    @staticmethod
    def event(id, kind, cash, date, **values):
        return {"id": id, "account": "test", "kind": kind, "cash": cash, "date": date, "currency": "GBP", **values}

    def test_exact_available_dates_and_corrections(self):
        self.import_fixture()
        self.fixture["revision"] = 2
        self.fixture["as_of"] = "2025-02-28"
        self.fixture["prices"]["sample-uk"] = "120"
        self.import_fixture()
        self.assertEqual(portfolio_summary(self.database)["totals"]["total_value_gbp"], "1939.8")
        self.assertEqual(portfolio_summary(self.database, as_of="2025-01-31")["totals"]["total_value_gbp"], "1924.8")
        self.assertEqual(portfolio_summary(self.database, as_of="2025-02-01")["status"], "unavailable")

    def test_true_v1_database_can_be_read_and_migrated_on_ingest(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.executescript(store.SCHEMA)
            connection.execute(f"PRAGMA application_id = {store.APPLICATION_ID}")
            connection.execute("PRAGMA user_version = 1")
            connection.execute("INSERT INTO snapshot VALUES (1, '2025-01-01', 'legacy', '2025-01-01T00:00:00Z')")
            connection.execute("INSERT INTO account VALUES (1, 'test', 'Test')")
        self.assertEqual(store.status(self.database)["schema_version"], 1)
        self.assertEqual(portfolio_summary(self.database)["totals"]["total_value_gbp"], "0")
        self.fixture["revision"] = 2
        self.import_fixture()
        self.assertEqual(store.status(self.database)["schema_version"], 2)
        self.assertEqual(portfolio_summary(self.database, as_of="2025-01-01")["revision"], 1)

    def test_scoped_transaction_export_parity(self):
        self.import_fixture()
        json_path = self.root / "transactions.json"
        csv_path = self.root / "transactions.csv"
        export_transactions(self.database, json_path, "json", "income")
        export_transactions(self.database, csv_path, "csv", "income")
        document = json.loads(json_path.read_text(encoding="utf-8"))
        with csv_path.open(encoding="utf-8", newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(document["scope"], "income")
        self.assertEqual([row["id"] for row in rows], [row["id"] for row in document["transactions"]])
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["scope"] == "income" and row["cash_currency"] == "USD" for row in rows))
        with self.assertRaises(FileExistsError):
            export_transactions(self.database, csv_path, "csv")
