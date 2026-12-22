import json
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from investing_os.attribution import attribution_summary
from investing_os.fixture import validate_fixture
from investing_os.portfolio import portfolio_summary
from investing_os.store import ingest


class AttributionTests(unittest.TestCase):
    first, middle, last = "2025-01-01", "2025-01-02", "2025-01-03"

    def setUp(self):
        temporary = TemporaryDirectory(prefix="investing-os-attribution-")
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "portfolio.sqlite3"
        self.currencies = {"sample": "GBP"}

    def commit(self, revision, at, events, balances, holdings, prices, *, fx=None, dated_fx=None):
        fixture = {
            "schema_version": 2, "revision": revision, "as_of": at, "accounts": {key: key for key in balances},
            "instruments": {key: {"name": key, "currency": currency} for key, currency in self.currencies.items()},
            "events": events, "observations": {key: {"cash": cash, "positions": holdings.get(key, {})}
                                               for key, cash in balances.items()},
            "prices": prices, "gbp_per_currency": {"GBP": "1", **(fx or {})},
        }
        if dated_fx:
            fixture["dated_fx"] = dated_fx
        ingest(self.database, validate_fixture(json.dumps(fixture)))

    @staticmethod
    def event(key, day, kind, cash, *, account="a", currency="GBP", **fields):
        return {"id": key, "date": day, "kind": kind, "cash": cash, "account": account, "currency": currency, **fields}

    def benchmark(self, *marks):
        return {"label": "Synthetic total return", "source": "Hand-calculated vector", "currency": "GBP",
                "return_convention": "gross_total_return",
                "observations": [{"date": day, "level": level} for day, level in marks]}

    def test_fx_price_dividend_fee_and_aligned_benchmark(self):
        self.currencies = {"sample": "USD", "uk": "GBp"}
        buys = [self.event("usd", self.first, "deposit", "150", currency="USD"),
                self.event("buy", self.first, "buy", "-100", currency="USD", instrument="sample", quantity="2"),
                self.event("gbp", self.first, "deposit", "10"),
                self.event("uk", self.first, "buy", "-2.50", instrument="uk", quantity="1")]
        owned = {"a": {"sample": "2", "uk": "1"}}
        self.commit(1, self.first, buys, {"a": {"USD": "50", "GBP": "7.50"}}, owned,
                    {"sample": "50", "uk": "250"}, fx={"USD": "0.8"})
        entries = [*buys, self.event("income", self.middle, "dividend", "4", currency="USD", instrument="sample"),
                   self.event("standalone-fee", self.last, "fee", "-2"), self.event("new-cash", self.last, "deposit", "20")]
        self.commit(2, self.last, entries, {"a": {"USD": "54", "GBP": "25.50"}}, owned,
                    {"sample": "55", "uk": "275"}, fx={"USD": "0.9"}, dated_fx={self.middle: {"USD": "0.85"}})
        report = attribution_summary(self.database, benchmark=self.benchmark((self.first, "100"), (self.last, "105")))
        self.assertEqual(report["reconciliation"], {"status": "reconciled", "reason": None, "investment_gain_gbp": "25.85",
                                                    "known_components_gbp": "25.85", "residual_gbp": "0"})
        sample, uk = report["holdings"]
        self.assertEqual(sample["price_effect_gbp"], "8")
        self.assertEqual(sample["currency_effect_gbp"], "11")
        self.assertEqual(sample["price_return_pct_native"], "10")
        self.assertEqual(sample["price_return_pct_gbp"], "23.75")
        self.assertEqual(sample["total_return_pct_native"], "14")
        self.assertEqual(sample["total_return_pct_gbp"], "28")
        self.assertEqual(sample["dividends_gbp"], "3.4")
        self.assertEqual(sample["contribution_gbp"], "22.4")
        self.assertEqual(uk["opening_value_gbp"], "2.5")
        self.assertEqual(uk["price_return_pct_gbp"], "10")
        self.assertEqual(uk["contribution_gbp"], "0.25")
        self.assertEqual(report["totals"]["cash_currency_effect_gbp"], "5.2")
        self.assertEqual(report["totals"]["standalone_fees_gbp"], "-2")
        self.assertEqual(report["benchmark"]["return_pct"]["value"], "5")
        excess = report["benchmark"]["excess_return_pct"]
        self.assertEqual(excess["status"], "qualified")
        self.assertAlmostEqual(Decimal(excess["value"]), Decimal("14.88461538461538461538"), places=20)
        self.assertEqual([row["date"] for row in report["benchmark"]["boundaries"]], [self.first, self.last])

    def test_trades_round_trip_fees_and_income_without_double_counting(self):
        self.currencies["round-trip"] = "GBP"
        opening = [self.event("deposit", self.first, "deposit", "150"),
                   self.event("buy-old", self.first, "buy", "-50", instrument="sample", quantity="1")]
        self.commit(1, self.first, opening, {"a": {"GBP": "100"}}, {"a": {"sample": "1"}}, {"sample": "50"})
        entries = [*opening, self.event("buy-new", self.middle, "buy", "-55", instrument="sample", quantity="1"),
                   self.event("linked", self.middle, "fee", "-2", related_trade_id="buy-new"),
                   self.event("income", self.middle, "dividend", "1", instrument="sample"),
                   self.event("enter", self.middle, "buy", "-10", instrument="round-trip", quantity="1"),
                   self.event("exit", self.last, "sell", "12", instrument="round-trip", quantity="-1"),
                   self.event("exit-fee", self.last, "fee", "-1", related_trade_id="exit"),
                   self.event("platform-fee", self.last, "fee", "-3")]
        self.commit(2, self.last, entries, {"a": {"GBP": "42"}}, {"a": {"sample": "2"}}, {"sample": "60"})
        report = attribution_summary(self.database)
        round_trip, sample = report["holdings"]
        self.assertEqual(round_trip["contribution_gbp"], "1")
        self.assertEqual(round_trip["unallocated_movement_gbp"], "2")
        self.assertIsNone(round_trip["total_return_pct_gbp"])
        self.assertEqual(sample["gross_trade_cash_gbp"], "-55")
        self.assertEqual(sample["mark_and_trade_gain_gbp"], "15")
        self.assertEqual(sample["linked_fees_gbp"], "-2")
        self.assertEqual(sample["contribution_gbp"], "14")
        self.assertEqual(sample["unavailable"]["price_effect_gbp"], "position_changed_during_period")
        self.assertEqual(report["totals"]["fees_gbp"], "-6")
        self.assertEqual(report["totals"]["dividends_gbp"], "1")
        self.assertEqual(report["reconciliation"]["investment_gain_gbp"], "12")
        self.assertEqual(report["reconciliation"]["known_components_gbp"], "12")
        self.assertEqual(report["reconciliation"]["residual_gbp"], "0")

    def test_unknown_trade_fx_retains_independent_dividend_and_exposes_residual(self):
        opening = [self.event("fund", self.first, "deposit", "100"),
                   self.event("first-share", self.first, "buy", "-50", instrument="sample", quantity="1")]
        self.commit(1, self.first, opening, {"a": {"GBP": "50"}}, {"a": {"sample": "1"}}, {"sample": "50"})
        later = [*opening, self.event("extra-share", self.middle, "buy", "-10", currency="USD", instrument="sample", quantity="1"),
                 self.event("dividend", self.last, "dividend", "1", instrument="sample")]
        end_cash = {"a": {"GBP": "51", "USD": "-10"}}
        end_holdings = {"a": {"sample": "2"}}
        self.commit(2, self.last, later, end_cash, end_holdings, {"sample": "55"}, fx={"USD": "0.8"})
        report = attribution_summary(self.database)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["holdings"][0]["unavailable"]["mark_and_trade_gain_gbp"], "missing_trade_date_fx")
        self.assertIsNone(report["holdings"][0]["contribution_gbp"])
        self.assertEqual(report["totals"]["dividends_gbp"], "1")
        self.assertEqual(report["cash"][1]["reason"], "missing_transaction_date_fx")
        self.assertEqual(report["reconciliation"], {"status": "partial", "reason": "missing_attribution_inputs",
                                                    "investment_gain_gbp": "53", "known_components_gbp": "1",
                                                    "residual_gbp": "52"})
        self.database = self.database.with_name("complete.sqlite3")
        self.commit(1, self.first, opening, {"a": {"GBP": "50"}}, {"a": {"sample": "1"}}, {"sample": "50"})
        self.commit(2, self.middle, later[:-1], {"a": {"GBP": "50", "USD": "-10"}}, end_holdings,
                    {"sample": "54"}, fx={"USD": "0.7"})
        self.commit(3, self.last, later, end_cash, end_holdings, {"sample": "55"}, fx={"USD": "0.8"})
        supported = attribution_summary(self.database)
        self.assertEqual(supported["holdings"][0]["contribution_gbp"], "54")
        self.assertEqual(supported["cash"][1]["currency_effect_gbp"], "-1")
        self.assertEqual(supported["reconciliation"]["status"], "reconciled")
        self.assertEqual(supported["transactions"][0]["fx_source"], "committed_snapshot_fx_rate")

    def test_split_is_neutral_and_paired_transfer_respects_scope(self):
        self.currencies["sample"] = "USD"
        opening = [self.event("fund", self.first, "deposit", "100", account=account, currency="USD")
                   for account in ("a", "b")]
        opening.append(self.event("buy", self.first, "buy", "-50", currency="USD", instrument="sample", quantity="1"))
        self.commit(1, self.first, opening, {"a": {"USD": "50"}, "b": {"USD": "100"}}, {"a": {"sample": "1"}},
                    {"sample": "50"}, fx={"USD": "0.8"})
        later = [*opening, self.event("split", self.last, "split", "0", currency="USD", instrument="sample", quantity="2"),
                 self.event("transfer", self.last, "transfer", "-30", currency="USD", transfer="pair"),
                 self.event("transfer", self.last, "transfer", "30", account="b", currency="USD", transfer="pair")]
        self.commit(2, self.last, later, {"a": {"USD": "20"}, "b": {"USD": "130"}}, {"a": {"sample": "2"}},
                    {"sample": "25"}, fx={"USD": "0.8"})
        for account in (None, "a", "b"):
            with self.subTest(account=account):
                report = attribution_summary(self.database, account)
                self.assertEqual(report["reconciliation"]["known_components_gbp"], "0")
                self.assertEqual(report["reconciliation"]["status"], "reconciled")
                if account != "b":
                    self.assertEqual(report["holdings"][0]["contribution_gbp"], "0")
                    self.assertEqual(report["holdings"][0]["unavailable"]["total_return_pct_gbp"], "position_changed_during_period")
                transfers = [event for event in report["transactions"] if event["kind"] == "transfer"]
                self.assertEqual(len(transfers), 0 if account is None else 1)
                self.assertTrue(all(event["external_to_scope"] for event in transfers))

    def test_missing_dividend_fx_still_supports_native_return_and_known_income(self):
        self.currencies["sample"] = "USD"
        opening = [self.event("fund", self.first, "deposit", "60", currency="USD"),
                   self.event("buy", self.first, "buy", "-50", currency="USD", instrument="sample", quantity="1")]
        holdings = {"a": {"sample": "1"}}
        self.commit(1, self.first, opening, {"a": {"USD": "10"}}, holdings, {"sample": "50"}, fx={"USD": "0.8"})
        later = [*opening, self.event("usd-income", self.middle, "dividend", "4", currency="USD", instrument="sample"),
                 self.event("gbp-income", self.last, "dividend", "2", instrument="sample"),
                 self.event("fee", self.last, "fee", "-1")]
        self.commit(2, self.last, later, {"a": {"USD": "14", "GBP": "1"}}, holdings,
                    {"sample": "55"}, fx={"USD": "0.9"})
        report = attribution_summary(self.database)
        holding = report["holdings"][0]
        self.assertEqual(holding["price_return_pct_gbp"], "23.75")
        self.assertAlmostEqual(Decimal(holding["total_return_pct_native"]), Decimal("22.44444444444444444444"), places=20)
        self.assertEqual(holding["unavailable"]["total_return_pct_gbp"], "missing_dividend_date_fx")
        self.assertIsNone(report["totals"]["dividends_gbp"])
        self.assertEqual(report["totals"]["known_dividends_gbp"], "2")
        self.assertEqual(report["totals"]["standalone_fees_gbp"], "-1")
        self.assertEqual(report["reconciliation"]["investment_gain_gbp"], "15.1")
        self.assertEqual(report["reconciliation"]["known_components_gbp"], "10.5")
        self.assertEqual(report["reconciliation"]["residual_gbp"], "4.6")

    def test_prior_dated_fx_precedes_exact_snapshot_closing_rate(self):
        opening = [self.event("fund", self.first, "deposit", "100"),
                   self.event("buy", self.first, "buy", "-50", instrument="sample", quantity="1")]
        holdings, quotes = {"a": {"sample": "1"}}, {"sample": "50"}
        self.commit(1, self.first, opening, {"a": {"GBP": "50"}}, holdings, quotes)
        entries = [*opening, self.event("usd-fund", self.middle, "deposit", "100", currency="USD"),
                   self.event("income", self.middle, "dividend", "100", currency="USD", instrument="sample")]
        balances = {"a": {"USD": "200", "GBP": "50"}}
        self.commit(2, self.middle, entries, balances, holdings, quotes,
                    fx={"USD": "0.8"}, dated_fx={self.middle: {"USD": "0.7"}})
        self.commit(3, self.last, entries, balances, holdings, quotes, fx={"USD": "0.8"})
        report = attribution_summary(self.database)
        self.assertEqual(report["totals"]["dividends_gbp"], "70")
        self.assertEqual(report["totals"]["cash_currency_effect_gbp"], "20")
        self.assertEqual(report["reconciliation"]["investment_gain_gbp"], "90")
        self.assertEqual(report["reconciliation"]["residual_gbp"], "0")
        self.assertTrue(all(event["fx_source"] == "committed_dated_fx_rate" for event in report["transactions"]))
        self.commit(4, self.last, entries, balances, holdings, quotes,
                    fx={"USD": "0.8"}, dated_fx={self.middle: {"USD": "0.75"}})
        corrected = attribution_summary(self.database)
        self.assertEqual(corrected["totals"]["dividends_gbp"], "75")
        self.assertEqual(corrected["totals"]["cash_currency_effect_gbp"], "10")
        self.assertEqual(corrected["reconciliation"]["investment_gain_gbp"], "85")
        self.assertEqual(corrected["reconciliation"]["residual_gbp"], "0")

    def test_missing_boundary_marks_or_invalid_benchmark_series_do_not_publish_comparison(self):
        opening = [self.event("fund", self.first, "deposit", "100"),
                   self.event("buy", self.first, "buy", "-50", instrument="sample", quantity="1")]
        balance, holdings = {"a": {"GBP": "50"}}, {"a": {"sample": "1"}}
        self.commit(1, self.first, opening, balance, holdings, {"sample": "50"})
        self.commit(2, self.last, opening, balance, holdings, {})
        good = self.benchmark((self.first, "100"), (self.last, "105"))
        report = attribution_summary(self.database, benchmark=good)
        self.assertEqual(report["reconciliation"]["reason"], "missing_boundary_valuation")
        self.assertIsNone(report["reconciliation"]["residual_gbp"])
        self.assertIsNone(report["holdings"][0]["price_return_pct_native"])
        self.assertEqual(report["benchmark"]["return_pct"]["value"], "5")
        self.assertEqual(report["benchmark"]["excess_return_pct"]["reason"], "missing_boundary_valuation")
        cases = (
            (self.benchmark((self.first, "100"), (self.middle, "103")), "missing_benchmark_boundary_observation"),
            (self.benchmark((self.first, "100"), (self.first, "101")), "invalid_benchmark_series"),
            (self.benchmark((self.first, "0"), (self.last, "105")), "invalid_benchmark_series"),
            ({**good, "currency": "USD"}, "benchmark_requires_gbp_total_return"),
            ({**good, "return_convention": "price_return"}, "benchmark_requires_gbp_total_return"),
        )
        for benchmark, reason in cases:
            with self.subTest(reason=reason):
                report = attribution_summary(self.database, benchmark=benchmark)
                self.assertEqual(report["benchmark"]["return_pct"]["reason"], reason)
                self.assertIsNone(report["benchmark"]["excess_return_pct"]["value"])
        report = attribution_summary(self.database, end=self.middle,
                                     benchmark=self.benchmark((self.first, "100"), (self.middle, "105")))
        self.assertEqual(report["status"], "unavailable")
        self.assertFalse(report["holdings"])
        self.assertEqual(report["benchmark"]["return_pct"]["reason"], "no_comparison_window")

    def test_inconsistent_snapshot_revision_blocks_attribution(self):
        opening = [self.event("fund", self.first, "deposit", "50")]
        balance = {"a": {"GBP": "50"}}
        self.commit(1, self.first, opening, balance, {}, {})
        self.commit(2, self.last, opening, balance, {}, {})
        def changed_snapshot(path, account_id, *, as_of):
            return {**portfolio_summary(path, account_id, as_of=as_of), "revision": 99}
        with patch("investing_os.attribution.portfolio_summary", side_effect=changed_snapshot):
            report = attribution_summary(self.database)
        self.assertEqual(report["reconciliation"]["reason"], "boundary_snapshot_changed_during_attribution")
        self.assertFalse(report["transactions"])
