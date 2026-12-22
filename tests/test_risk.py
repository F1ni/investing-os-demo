from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from investing_os.fixture import bundled_fixture, validate_fixture
from investing_os.performance import performance_summary
from investing_os.risk import fund_look_through, fund_overlap, historical_risk, risk_summary
from investing_os.store import ingest


CLASSIFICATIONS = {
    "alpha-gbp": {"issuer_id": "alpha", "issuer": "Alpha", "sector": "Technology", "domicile": "United States", "asset_type": "Equity"},
    "alpha-usd": {"issuer_id": "alpha", "issuer": "Alpha", "sector": "Technology", "domicile": "United States", "asset_type": "Equity"},
    "bank": {"issuer_id": "bank", "issuer": "UK Bank", "sector": "Financials", "domicile": "United Kingdom", "asset_type": "Equity"},
    "fund-a": {"asset_type": "ETF"},
    "fund-b": {"asset_type": "ETF"},
}


def fixture():
    securities = {
        "alpha-gbp": ("Alpha GBP", "GBP", "100", "uk"),
        "alpha-usd": ("Alpha USD", "USD", "50", "other"),
        "bank": ("UK Bank", "GBP", "60", "uk"),
        "unidentified": ("Unidentified", "CAD", "100", "other"),
        "fund-a": ("Fund A", "GBP", "250", "uk"),
        "fund-b": ("Fund B", "USD", "250", "other"),
    }
    events = [
        {"id": "gbp-deposit", "account": "uk", "kind": "deposit", "currency": "GBP", "cash": "610", "date": "2025-01-02"},
        {"id": "usd-deposit", "account": "other", "kind": "deposit", "currency": "USD", "cash": "425", "date": "2025-01-02"},
        {"id": "cad-deposit", "account": "other", "kind": "deposit", "currency": "CAD", "cash": "100", "date": "2025-01-02"},
    ]
    events.extend({"id": key, "account": account, "kind": "buy", "instrument": key, "quantity": "1",
                   "currency": currency, "cash": f"-{quote}", "date": "2025-01-03"}
                  for key, (_, currency, quote, account) in securities.items())
    return {
        "schema_version": 2, "revision": 1, "as_of": "2025-01-31", "accounts": {"uk": "UK", "other": "Other"},
        "instruments": {key: {"name": name, "currency": currency} for key, (name, currency, _, _) in securities.items()},
        "events": events, "prices": {key: row[2] for key, row in securities.items()},
        "gbp_per_currency": {"GBP": "1", "USD": "0.8", "CAD": "0.5"},
        "observations": {
            account: {"cash": cash, "positions": {key: "1" for key, row in securities.items() if row[3] == account}}
            for account, cash in {"uk": {"GBP": "200"}, "other": {"USD": "125", "CAD": "0"}}.items()
        },
    }


def indexed(view, dimension):
    return {row["key"]: row for row in view["allocations"][dimension]["rows"]}


def month_end_history():
    data = fixture()
    yield deepcopy(data)
    data["events"].append({"id": "extra-funding", "account": "uk", "kind": "deposit", "currency": "GBP",
                           "cash": "100", "date": "2025-02-28"})
    data["observations"]["uk"]["cash"]["GBP"] = "300"
    for revision, date, price in [(2, "2025-02-28", "70"), (3, "2025-03-31", "58.9"), (4, "2025-04-30", "80.878")]:
        data.update(revision=revision, as_of=date)
        data["prices"]["bank"] = price
        yield deepcopy(data)


class AllocationTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="investing-os-risk-")
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "portfolio.sqlite"

    def load(self, data):
        ingest(self.path, validate_fixture(json.dumps(data)))

    def test_combined_gbp_exposure_weights_and_issuer_rollup(self):
        self.load(fixture())
        view = risk_summary(self.path, classifications=CLASSIFICATIONS)
        self.assertEqual(view["status"], "ready")
        self.assertEqual(view["denominator_gbp"], "1000")
        self.assertEqual((view["cash_gbp"], view["cash_weight_pct"]), ("300", "30"))
        currencies = indexed(view, "currency")
        for currency, weights in {"GBP": ("61", "410", "200"), "USD": ("34", "240", "100"), "CAD": ("5", "50", "0")}.items():
            row = currencies[currency]
            self.assertEqual((row["weight_pct"], row["holdings_gbp"], row["cash_gbp"]), weights)
        self.assertEqual(indexed(view, "issuer")["alpha"]["weight_pct"], "14")
        self.assertEqual(indexed(view, "issuer")["bank"]["weight_pct"], "6")
        self.assertEqual(indexed(view, "geography")["United States"]["weight_pct"], "14")
        self.assertEqual(indexed(view, "asset_type")["ETF"]["weight_pct"], "45")
        sectors = indexed(view, "sector")
        self.assertEqual({key: row["weight_pct"] for key, row in sectors.items()},
                         {"Technology": "14", "Financials": "6", "unknown": "50", "cash": "30"})
        self.assertEqual(view["allocations"]["sector"]["coverage_pct"], "20")
        self.assertEqual(view["allocations"]["asset_type"]["coverage_pct"], "95")
        largest = view["concentration"]["largest_holding"]
        self.assertEqual((largest["instrument_id"], largest["weight_pct"]), ("fund-a", "25"))
        self.assertEqual(view["concentration"]["top_holdings_weight_pct"], "66")
        self.assertEqual(view["historical_risk"]["status"], "unavailable")
        self.assertEqual(view["etf_look_through"]["status"], "unavailable")
        account = risk_summary(self.path, "other", classifications=CLASSIFICATIONS)
        self.assertEqual(account["denominator_gbp"], "390")
        self.assertEqual(indexed(account, "issuer")["alpha"]["value_gbp"], "40")

    def test_hypothetical_revalues_only_supplied_holding_and_gbp_cash(self):
        self.load(fixture())
        view = risk_summary(self.path, classifications=CLASSIFICATIONS,
                            hypothetical={"instrument_id": "bank", "amount_gbp": "50"})
        scenario = view["hypothetical"]
        self.assertEqual(scenario["before"]["denominator_gbp"], scenario["after"]["denominator_gbp"])
        self.assertEqual(indexed(scenario["after"], "issuer")["bank"]["weight_pct"], "11")
        self.assertEqual(scenario["after"]["cash_weight_pct"], "25")
        self.assertEqual(scenario["changes"]["cash_weight_pp"], "-5")
        self.assertEqual(scenario["changes"]["allocations"]["currency"], [])
        self.assertEqual(indexed(scenario["after"], "currency")["GBP"]["weight_pct"], "61")
        self.assertEqual(risk_summary(self.path)["cash_gbp"], "300")
        foreign = risk_summary(self.path, hypothetical={"instrument_id": "alpha-usd", "amount_gbp": "50"})["hypothetical"]
        self.assertEqual(indexed(foreign["after"], "currency")["GBP"]["weight_pct"], "56")
        self.assertEqual(indexed(foreign["after"], "currency")["USD"]["weight_pct"], "39")
        with self.assertRaisesRegex(ValueError, "exceeds available GBP cash"):
            risk_summary(self.path, hypothetical={"instrument_id": "bank", "amount_gbp": "201"})
        with self.assertRaisesRegex(ValueError, "existing holding in the selected scope"):
            risk_summary(self.path, "other", hypothetical={"instrument_id": "bank", "amount_gbp": "1"})

    def test_partial_and_missing_inputs_suppress_weights(self):
        data = fixture()
        del data["prices"]["fund-a"]
        self.load(data)
        view = risk_summary(self.path, classifications=CLASSIFICATIONS)
        self.assertEqual((view["status"], view["denominator_gbp"], view["valued_subtotal_gbp"]), ("partial", None, "750"))
        gbp = indexed(view, "currency")["GBP"]
        self.assertEqual((gbp["weight_pct"], gbp["value_gbp"], gbp["valued_subtotal_gbp"]), (None, None, "360"))
        self.assertIsNone(view["allocations"]["sector"]["coverage_pct"])
        self.assertIsNone(view["concentration"]["largest_holding"])
        with self.assertRaisesRegex(ValueError, "complete, positive baseline valuation"):
            risk_summary(self.path, hypothetical={"instrument_id": "bank", "amount_gbp": "1"})
        self.assertEqual(risk_summary(self.path, as_of="2025-01-20")["status"], "unavailable")

    def test_default_classifications_match_named_demo_listings_only(self):
        self.load(bundled_fixture())
        actual = risk_summary(self.path)
        self.assertEqual(indexed(actual, "geography")["United States"]["value_gbp"], "160")
        actual = risk_summary(self.path, classifications={})
        self.assertEqual(indexed(actual, "geography")["unknown"]["value_gbp"], "385")
        unclassified = risk_summary(self.path)["allocations"]["sector"]
        self.assertEqual(unclassified["coverage_pct"], "0")

    def test_monthly_snapshot_volatility_uses_flow_adjusted_wealth(self):
        for data in month_end_history():
            self.load(data)
        risk = risk_summary(self.path)["historical_risk"]
        self.assertEqual((risk["status"], risk["periods_per_year"], risk["revision"]), ("qualified", 12, 4))
        self.assertEqual((risk["window"]["start"], risk["window"]["end"]), ("2025-01-31", "2025-04-30"))
        self.assertEqual(risk["window"]["eligible_observations"], 3)
        self.assertAlmostEqual(Decimal(risk["annualised_volatility_pct"]), Decimal("5.2915026221"), places=10)
        self.assertIn("end_of_day_flow_timing_assumption", risk["qualifications"])
        self.assertIn("fewer_than_twelve_monthly_observations", risk["qualifications"])
        self.assertEqual(risk["correlation"]["status"], "unavailable")
        earlier = risk_summary(self.path, as_of="2025-03-31")["historical_risk"]
        self.assertEqual(earlier["reason"], "insufficient_consecutive_month_end_valuations")

    def test_monthly_history_never_bridges_a_missing_month_end(self):
        for data in month_end_history():
            if data["as_of"] != "2025-02-28":
                self.load(data)
        risk = risk_summary(self.path)["historical_risk"]
        self.assertEqual(risk["window"]["start"], "2025-03-31")
        self.assertEqual(risk["reason"], "insufficient_consecutive_month_end_valuations")

    def test_monthly_risk_requires_same_ending_revision_as_allocation(self):
        for data in month_end_history():
            self.load(data)

        def correct_ending_snapshot(*args, **kwargs):
            data["revision"] += 1
            data["prices"]["bank"] = "81"
            self.load(data)
            return performance_summary(*args, **kwargs)

        with patch("investing_os.risk.performance_summary", side_effect=correct_ending_snapshot):
            view = risk_summary(self.path)
        self.assertEqual(view["revision"], 4)
        self.assertEqual(view["historical_risk"]["reason"], "historical_risk_snapshot_revision_mismatch")

    def test_monthly_correlation_pairs_flow_adjusted_account_intervals(self):
        uk_prices = ("60", "66.1", "58.939", "73.11778")
        other_prices = ("250", "245.125", "249.95125", "240.202225")
        for data, uk, other in zip(month_end_history(), uk_prices, other_prices):
            data["prices"].update({"bank": uk, "fund-b": other})
            self.load(data)
        account = risk_summary(self.path, "uk", compare_account="other")["historical_risk"]["correlation"]
        self.assertEqual((account["status"], account["compare_account"]), ("qualified", "other"))
        self.assertAlmostEqual(Decimal(account["pearson"]), Decimal(-1), places=12)
        self.assertEqual((account["eligible_observations"], account["coverage_pct"]), (3, "100"))
        self.assertEqual((account["start"], account["end"]), ("2025-01-31", "2025-04-30"))
        self.assertIn("end_of_day_flow_timing_assumption", account["qualifications"])
        combined = risk_summary(self.path, compare_account="other")["historical_risk"]["correlation"]
        self.assertIn("comparison_account_included_in_combined_scope", combined["qualifications"])
        with self.assertRaisesRegex(ValueError, "must differ from the selected scope"):
            risk_summary(self.path, "uk", compare_account="uk")

    def test_unavailable_comparator_preserves_portfolio_volatility(self):
        for data in month_end_history():
            if data["revision"] == 3:
                del data["prices"]["fund-b"]
            self.load(data)
        account = risk_summary(self.path, "uk", compare_account="other")["historical_risk"]
        self.assertIsNotNone(account["annualised_volatility_pct"])
        missing = account["correlation"]
        self.assertEqual((missing["status"], missing["reason"], missing["pearson"]),
                         ("unavailable", "incomplete_month_end_valuations", None))
        self.assertEqual((missing["expected_observations"], missing["eligible_observations"]), (3, 1))
        unidentified = risk_summary(self.path, "uk", compare_account="missing")["historical_risk"]["correlation"]
        self.assertEqual(unidentified["reason"], "comparison_account_unavailable_at_snapshot")


class CalculatedRiskTests(TestCase):
    def setUp(self):
        dates = ["2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09", "2025-01-10"]
        intervals = tuple(zip(dates, dates[1:]))
        self.left = dict(zip(intervals, ("0.01", "-0.01", "0.02", "-0.02")))
        self.right = dict(zip(intervals, ("0.02", "-0.01", "0.01", "-0.02")))

    def test_aligned_annualised_volatility_and_pearson(self):
        result = historical_risk(self.left, self.right, min_observations=4)
        for side in ("left", "right"):
            self.assertAlmostEqual(Decimal(result[side]["annualised_volatility_pct"]), Decimal("28.9827534924"), places=10)
        self.assertEqual(result["correlation"]["pearson"], "0.9")
        self.assertEqual(result["correlation"]["coverage_pct"], "100")
        self.assertEqual(result["correlation"]["start"], "2025-01-06")
        self.assertEqual(result["correlation"]["end"], "2025-01-10")

    def test_incomplete_nonmatching_and_constant_return_series(self):
        partial = dict(self.right)
        partial[next(iter(partial))] = None
        missing = historical_risk(self.left, partial, min_observations=4)["correlation"]
        self.assertEqual((missing["coverage_pct"], missing["reason"]), ("75", "insufficient_matched_observations"))
        constant = historical_risk(self.left, dict.fromkeys(self.right, "0.01"))
        self.assertEqual(constant["right"]["annualised_volatility_pct"], "0")
        self.assertEqual(constant["correlation"]["reason"], "constant_paired_series")
        different_length = {("2025-01-05", "2025-01-07"): "0.02", ("2025-01-08", "2025-01-10"): "0.01"}
        different = historical_risk(self.left, different_length)["correlation"]
        self.assertEqual(different["eligible_observations"], 0)
        self.assertEqual(different["reason"], "insufficient_matched_observations")

    def test_partial_fund_look_through_and_overlap(self):
        metadata = {"as_of": "2025-01-31", "weight_basis": "net_assets"}
        fund_a = {**metadata, "constituents": {"alpha": "40", "gamma": "30"}, "cash_pct": "10", "unidentified_pct": "10"}
        fund_b = {**metadata, "constituents": {"alpha": "25", "gamma": "10", "delta": "40"}, "cash_pct": "5"}
        through = fund_look_through(fund_a, "25")
        self.assertEqual(through["identified_coverage_pct"], "70")
        self.assertEqual(through["portfolio_identified_weight_pct"], "17.5")
        self.assertEqual(through["portfolio_issuer_weights_pct"], {"alpha": "10", "gamma": "7.5"})
        self.assertEqual((through["portfolio_cash_pct"], through["portfolio_unidentified_pct"], through["portfolio_residual_pct"]),
                         ("2.5", "2.5", "2.5"))
        overlap = fund_overlap(fund_a, fund_b)
        self.assertEqual((overlap["status"], overlap["known_overlap_pct"], overlap["lower_bound"]), ("partial", "35", True))
        self.assertEqual((overlap["left_identified_coverage_pct"], overlap["right_identified_coverage_pct"]), ("70", "75"))
        self.assertEqual(fund_overlap(fund_a, {**fund_b, "as_of": "2025-01-30"})["status"], "unavailable")
        self.assertEqual(fund_overlap(fund_a, None)["status"], "unavailable")
