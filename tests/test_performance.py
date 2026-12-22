import json
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from investing_os.fixture import validate_fixture
from investing_os.performance import performance_summary, xirr
from investing_os.store import ingest


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="investing-os-performance-")
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "portfolio.sqlite3"

    def commit(self, revision, at, events, cash, quote=None, *, fx=None, dated_fx=None):
        accounts = {key: f"Account {key}" for key in cash}
        observed = {
            key: {"cash": currencies, "positions": {"sample": "1"} if quote is not None and key == "a" else {}}
            for key, currencies in cash.items()
        }
        fixture = {
            "schema_version": 2, "revision": revision, "as_of": at,
            "accounts": accounts, "instruments": {"sample": {"name": "Sample", "currency": "GBP"}},
            "events": events, "observations": observed,
            "prices": {"sample": quote} if quote is not None else {},
            "gbp_per_currency": {"GBP": "1", **(fx or {})},
        }
        if dated_fx:
            fixture["dated_fx"] = dated_fx
        ingest(self.database, validate_fixture(json.dumps(fixture)))

    @staticmethod
    def event(key, at, kind, cash, *, account="a", currency="GBP", **fields):
        return {"id": key, "account": account, "date": at, "kind": kind, "cash": cash, "currency": currency, **fields}

    def growth_history(self, *, with_flow_mark):
        first, middle, last = "2022-01-01", "2023-01-01", "2024-01-01"
        opening = [self.event("opening", first, "deposit", "100"),
                   self.event("buy", first, "buy", "-100", instrument="sample", quantity="1")]
        self.commit(1, first, opening, {"a": {"GBP": "0"}}, "100")
        through_flow = [*opening, self.event("contribution", middle, "deposit", "100")]
        if with_flow_mark:
            self.commit(2, middle, through_flow, {"a": {"GBP": "100"}}, "110")
        self.commit(3, last, through_flow, {"a": {"GBP": "100"}}, "131")

    def test_hand_calculated_gain_twr_xirr_and_no_synthetic_daily_drawdown(self):
        self.growth_history(with_flow_mark=True)
        result = performance_summary(self.database)
        metrics = result["metrics"]
        self.assertEqual(metrics["investment_gain_gbp"]["value"], "31")
        self.assertEqual(metrics["twr_pct"]["value"], "21")
        self.assertEqual(metrics["twr_pct"]["status"], "qualified")
        self.assertAlmostEqual(Decimal(metrics["xirr_pct"]["value"]), Decimal("10"), places=9)
        self.assertFalse(metrics["xirr_pct"]["short_period"])
        self.assertEqual([row["index"] for row in result["wealth_index"]], ["100", "110", "121"])
        self.assertEqual(metrics["max_drawdown_pct"]["reason"], "incomplete_daily_valuation_coverage")
        self.assertEqual(metrics["sampled_max_drawdown_pct"]["value"], "0")
        self.assertEqual(result["flows"]["deposits"]["gbp"], "100")
        self.assertEqual([row["id"] for row in result["flow_transactions"]], ["contribution"])

    def test_no_flow_date_mark_blocks_twr_without_blocking_gain_or_xirr(self):
        self.growth_history(with_flow_mark=False)
        result = performance_summary(self.database)
        self.assertEqual(result["metrics"]["investment_gain_gbp"]["value"], "31")
        self.assertAlmostEqual(Decimal(result["metrics"]["xirr_pct"]["value"]), Decimal("10"), places=9)
        self.assertEqual(result["metrics"]["twr_pct"]["reason"], "missing_valuation_on_external_flow_date")
        self.assertEqual(result["metrics"]["twr_pct"]["missing_valuation_dates"], ["2023-01-01"])
        self.assertEqual(performance_summary(self.database, end="2023-01-01")["status"], "unavailable")

    def test_drawdown_from_daily_unitised_values_and_corrected_snapshot(self):
        opening = [self.event("fund", "2025-01-01", "deposit", "100"),
                   self.event("buy", "2025-01-01", "buy", "-100", instrument="sample", quantity="1")]
        for revision, at, quote in [(1, "2025-01-01", "100"), (2, "2025-01-02", "119"),
                                    (3, "2025-01-02", "120"), (4, "2025-01-03", "90"),
                                    (5, "2025-01-04", "110")]:
            self.commit(revision, at, opening, {"a": {"GBP": "0"}}, quote)
        result = performance_summary(self.database)
        self.assertEqual([row["revision"] for row in result["valuations"]], [1, 3, 4, 5])
        drawdown = result["metrics"]["max_drawdown_pct"]
        self.assertEqual(drawdown["value"], "25")
        self.assertEqual((drawdown["peak_date"], drawdown["trough_date"]), ("2025-01-02", "2025-01-03"))
        self.assertEqual(result["metrics"]["investment_gain_gbp"]["value"], "10")
        self.assertTrue(result["metrics"]["xirr_pct"]["short_period"])

    def test_transfer_is_a_cash_flow_for_each_account_and_cancels_combined(self):
        first, last = "2025-01-01", "2025-01-02"
        opening = [self.event("fund", first, "deposit", "100", account=account) for account in ("a", "b")]
        self.commit(1, first, opening, {"a": {"GBP": "100"}, "b": {"GBP": "100"}})
        transfers = [self.event("pair-leg", last, "transfer", amount, account=account, transfer="pair")
                     for amount, account in (("60", "a"), ("-60", "b"))]
        self.commit(2, last, [*opening, *transfers], {"a": {"GBP": "160"}, "b": {"GBP": "40"}})
        for account, net in ((None, "0"), ("a", "60"), ("b", "-60")):
            with self.subTest(account=account):
                result = performance_summary(self.database, account)
                self.assertEqual(result["metrics"]["investment_gain_gbp"]["value"], "0")
                self.assertEqual(result["metrics"]["twr_pct"]["value"], "0")
                self.assertEqual(result["flows"]["net_transfers"]["gbp"], net)
                self.assertEqual(result["flows"]["net_scope"]["gbp"], net)
                self.assertTrue(all(row["included_in_scope_flow"] == (account is not None)
                                    for row in result["flow_transactions"]))

    def test_missing_or_dated_fx_and_conflicting_old_ledger(self):
        first, middle, last = "2025-01-01", "2025-01-02", "2025-01-04"
        opening = [self.event("fund", first, "deposit", "100")]
        foreign = self.event("usd", middle, "deposit", "100", currency="USD")
        cash = {"a": {"GBP": "100", "USD": "100"}}
        self.commit(1, first, opening, {"a": {"GBP": "100"}})
        self.commit(2, last, [*opening, foreign], cash, fx={"USD": "0.8"})
        blocked = performance_summary(self.database)
        self.assertEqual(blocked["metrics"]["investment_gain_gbp"]["reason"], "missing_external_flow_fx")
        self.assertEqual(blocked["flows"]["net_scope"]["native"], {"USD": "100"})
        self.commit(3, last, [*opening, foreign], cash, fx={"USD": "0.8"}, dated_fx={middle: {"USD": "0.7"}})
        supported = performance_summary(self.database)
        self.assertEqual(supported["metrics"]["investment_gain_gbp"]["value"], "10")
        self.assertEqual(supported["metrics"]["twr_pct"]["reason"], "missing_valuation_on_external_flow_date")
        self.assertEqual(supported["flow_transactions"][0]["fx_source"], "dated_fx_rate")
        revised_opening = [self.event("fund", first, "deposit", "120")]
        self.commit(4, last, [*revised_opening, foreign], {"a": {"GBP": "120", "USD": "100"}}, fx={"USD": "0.8"})
        conflicted = performance_summary(self.database)
        self.assertEqual(conflicted["metrics"]["investment_gain_gbp"]["reason"], "revisions_disagree_on_earlier_events")

    def test_prior_committed_flow_date_fx_and_same_day_netting(self):
        first, middle, last = "2025-01-01", "2025-01-02", "2025-01-03"
        opening = [self.event("fund", first, "deposit", "100")]
        cash = {"a": {"GBP": "100"}}
        later = [*opening, self.event("payout", middle, "withdrawal", "-100", currency="USD"),
                 self.event("new-funds", middle, "deposit", "100", currency="USD")]
        self.commit(1, first, opening, cash)
        self.commit(2, middle, later, cash, fx={"USD": "0.7"})
        self.commit(3, last, later, cash, fx={"USD": "0.8"})
        report = performance_summary(self.database)
        self.assertEqual(report["flows"]["net_scope"]["gbp"], "0")
        self.assertEqual(report["flows"]["withdrawals"]["gbp"], "-70")
        self.assertEqual(report["flows"]["deposits"]["gbp"], "70")
        self.assertEqual(report["metrics"]["twr_pct"]["status"], "qualified")
        self.assertEqual(
            {row["fx_source"] for row in report["flow_transactions"]}, {"committed_snapshot_fx_rate"}
        )

    def test_prior_committed_dated_fx_precedes_same_day_closing_rate(self):
        first, middle, last = "2025-01-01", "2025-01-02", "2025-01-03"
        opening = [self.event("fund", first, "deposit", "100")]
        later = [*opening, self.event("usd", middle, "deposit", "100", currency="USD")]
        cash = {"a": {"GBP": "100", "USD": "100"}}
        self.commit(1, first, opening, {"a": {"GBP": "100"}})
        self.commit(2, middle, later, cash, fx={"USD": "0.8"}, dated_fx={middle: {"USD": "0.7"}})
        self.commit(3, last, later, cash, fx={"USD": "0.8"})
        report = performance_summary(self.database)
        self.assertEqual(report["valuations"][-1]["value_gbp"], "180")
        self.assertEqual(report["flows"]["net_scope"]["gbp"], "70")
        self.assertEqual(report["metrics"]["investment_gain_gbp"]["value"], "10")
        self.assertEqual(report["flow_transactions"][0]["gbp_per_unit"], "0.7")
        self.assertEqual(report["flow_transactions"][0]["fx_source"], "committed_dated_fx_rate")

    def test_root_classification_and_tangent_root(self):
        first = date(2022, 1, 1)
        dates = [first + timedelta(days=365 * count) for count in range(3)]
        def flows(values):
            return list(zip(dates, map(Decimal, values)))

        alternative = xirr(flows([-100, 230, -132]))
        self.assertEqual(alternative["status"], "ambiguous")
        self.assertIsNone(alternative["value"])
        for actual, expected in zip(alternative["roots_pct"], [10, 20], strict=True):
            self.assertAlmostEqual(Decimal(actual), Decimal(expected), places=8)
        self.assertEqual(xirr(flows([-100, -90, -100]))["status"], "no_admissible_root")
        double = xirr(flows([-100, 220, -121]))
        self.assertAlmostEqual(Decimal(double["value"]), Decimal("10"), places=8)

    def test_near_tangent_inputs_distinguish_no_roots_from_two_roots(self):
        first = date(2022, 1, 1)
        preceding = [(first, Decimal("-100")), (first + timedelta(days=365), Decimal("220"))]
        last = first + timedelta(days=730)

        absent = xirr([*preceding, (last, Decimal("-121.0000000001"))])
        self.assertEqual(absent["status"], "not_found_in_search_domain")
        self.assertEqual(absent["roots_pct"], [])
        self.assertIsNone(absent["value"])

        close = xirr([*preceding, (last, Decimal("-120.9999999999"))])
        self.assertEqual(close["status"], "ambiguous")
        self.assertIsNone(close["value"])
        for actual, expected in zip(close["roots_pct"], [Decimal("9.9999"), Decimal("10.0001")], strict=True):
            self.assertAlmostEqual(Decimal(actual), expected, places=12)


if __name__ == "__main__":
    unittest.main()
