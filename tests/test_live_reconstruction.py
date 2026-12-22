"""Tests for historical portfolio reconstruction, snapshot reconciliation, and flow-adjusted metrics."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from investing_os.live_reconstruction import (
    compute_window_metrics, holding_period_returns, portfolio_chart_model, reconstruct_account, reconstruct_portfolio,
)
from investing_os.market_data import MarketDataCache, import_market_bundle


class LiveReconstructionTests(TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cache = MarketDataCache(Path(self._dir.name) / "market_data.sqlite3")

    def test_verified_inception_with_split_dividend_flow_and_reconciliation(self):
        # Day 1 (2026-01-05): Deposit £1,000, buy 10 shares at 10,000 GBp (£100) -> V = £1,000
        # Day 2 (2026-01-06): Close at 11,000 GBp (£110) -> V = £1,100 (+10%)
        # Day 3 (2026-01-07): 2-for-1 split -> 20 shares, raw close 5,500 GBp (£55) -> V = £1,100 (0% split-neutral!)
        # Day 4 (2026-01-08): Dividend £20 received, close 5,000 GBp (£50) -> Inv £1,000 + Cash £20 = £1,020
        # Day 5 (2026-01-09): Deposit £500, close 5,500 GBp (£55) -> Inv £1,100 + Cash £520 = £1,620 (Broker snapshot!)
        import_market_bundle(self.cache, {
            "daily_prices": [
                {"listing_key": "uk1", "session_date": "2026-01-05", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "10000"},
                {"listing_key": "uk1", "session_date": "2026-01-06", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "11000"},
                {"listing_key": "uk1", "session_date": "2026-01-07", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "5500"},
                {"listing_key": "uk1", "session_date": "2026-01-08", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "5000"},
                {"listing_key": "uk1", "session_date": "2026-01-09", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "5500"},
            ],
            "corporate_actions": [
                {"listing_key": "uk1", "effective_date": "2026-01-07", "action_type": "split",
                 "ratio_numerator": "2", "ratio_denominator": "1", "source": "test"},
            ],
        })
        account = {"id": "acc1", "display_name": "Synthetic ISA"}
        events = [
            {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-01-05T09:00:00+00:00",
             "currency": "GBP", "amount": "1000"},
            {"stream": "orders", "kind": "MARKET", "side": "BUY", "occurred_at": "2026-01-05T10:00:00+00:00",
             "listing_id": "uk1", "ticker": "UK1_UK_EQ", "isin": "GB0000000001", "quote_currency": "GBp",
             "quantity": "10", "quote": "10000", "currency": "GBP", "amount": "-1000", "charge_observations": []},
            {"stream": "dividends", "kind": "ORDINARY", "occurred_at": "2026-01-08",
             "listing_id": "uk1", "ticker": "UK1_UK_EQ", "currency": "GBP", "amount": "20"},
            {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-01-09T11:00:00+00:00",
             "currency": "GBP", "amount": "500"},
        ]
        snapshots = [{
            "revision": 1, "observed_at": "2026-01-09T16:30:00+00:00", "currency": "GBP",
            "total_value": "1620", "investment_value": "1100",
            "available_cash": "520", "in_pies": "0", "reserved_cash": "0",
            "holdings": [{
                "listing_id": "uk1", "ticker": "UK1_UK_EQ", "isin": "GB0000000001", "quote_currency": "GBp",
                "quantity": "20", "quote": "5500", "broker_value": "1100", "broker_value_currency": "GBP",
            }],
        }]

        recon = reconstruct_account(account, snapshots, events, cache=self.cache)
        flagged = [{**snapshots[0], "reconciliation": {"status": "holdings_unreconciled"}}]
        unverified = reconstruct_account(account, flagged, events, cache=self.cache)
        self.assertFalse(unverified["reconciled"])
        self.assertEqual(unverified["status"], "unreconciled")
        self.assertEqual(unverified["points"][0]["valuation_origin"], "broker_observed")
        self.assertEqual(recon["status"], "ready")
        self.assertEqual(recon["window_origin"], "verified_inception")
        self.assertTrue(recon["is_inception_verified"])
        self.assertTrue(recon["reconciled"])
        self.assertEqual(recon["verified_start_date"], "2026-01-05")
        self.assertEqual(recon["verified_end_date"], "2026-01-09")

        by_date = {p["date"]: p for p in recon["points"]}
        self.assertEqual(by_date["2026-01-05"]["total_value"], Decimal("1000"))
        self.assertEqual(by_date["2026-01-05"]["valuation_origin"], "reconstructed")
        self.assertEqual(by_date["2026-01-06"]["total_value"], Decimal("1100"))
        # Split day stays exact £1,100 (20 shares * £55)
        self.assertEqual(by_date["2026-01-07"]["total_value"], Decimal("1100"))
        self.assertEqual(by_date["2026-01-08"]["total_value"], Decimal("1020"))
        self.assertEqual(by_date["2026-01-09"]["valuation_origin"], "broker_observed")
        self.assertEqual(by_date["2026-01-09"]["reconstructed_value"], Decimal("1620"))
        self.assertEqual(recon["reconciliation_checks"][0]["residual"], Decimal("0"))
        self.assertTrue(recon["reconciliation_checks"][0]["within_tolerance"])

        # Metrics over the full 5-day verified window
        metrics = compute_window_metrics(
            recon["points"], recon["external_flows_by_date"],
            is_inception_verified=True, totals=recon["totals"],
        )
        self.assertEqual(metrics["status"], "ready")
        # Opening £1,000 + £500 flow on Jan 9 -> Ending £1,620 -> Investment gain = +£120
        self.assertEqual(metrics["net_contributions"], Decimal("500"))
        self.assertEqual(metrics["investment_gain"], Decimal("120"))
        # TWR: 1000 -> 1100 (1.1) -> 1100 (1.0) -> 1020 (1020/1100) -> (1620-500)/1020 = 1120/1020
        # Product = (1120 / 1000) = 1.12 -> +12.00%
        self.assertEqual(Decimal(metrics["twr_pct"]["value"]), Decimal("12"))
        # Drawdown: peak 110 on Jan 6/7 -> trough 102 on Jan 8 -> (110 - 102)/110 * 100 = 7.2727...%
        dd = Decimal(metrics["max_drawdown_pct"]["value"])
        self.assertAlmostEqual(float(dd), 8 / 110 * 100, places=6)
        self.assertEqual(metrics["max_drawdown_pct"]["peak_date"], "2026-01-06")
        self.assertEqual(metrics["max_drawdown_pct"]["trough_date"], "2026-01-08")
        self.assertEqual(recon["totals"]["dividends"], Decimal("20"))
        self.assertEqual(recon["totals"]["net_contributions"], Decimal("1500"))

    def test_opening_snapshot_anchor_when_inception_is_unverified(self):
        # Account already holds 5 shares & £100 cash at earliest snapshot (no prior buy history)
        import_market_bundle(self.cache, {
            "daily_prices": [
                {"listing_key": "uk1", "session_date": "2026-02-02", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "10000"},
                {"listing_key": "uk1", "session_date": "2026-02-03", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "10400"},
                {"listing_key": "uk1", "session_date": "2026-02-04", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "10600"},
            ],
        })
        account = {"id": "acc2", "display_name": "Existing Portfolio"}
        snapshots = [
            {"revision": 1, "observed_at": "2026-02-02T16:30:00+00:00", "currency": "GBP",
             "total_value": "600", "investment_value": "500", "available_cash": "100", "in_pies": "0", "reserved_cash": "0",
             "holdings": [{"listing_id": "uk1", "ticker": "UK1_UK_EQ", "quote_currency": "GBp",
                           "quantity": "5", "quote": "10000", "broker_value": "500", "broker_value_currency": "GBP"}]},
            {"revision": 2, "observed_at": "2026-02-04T16:30:00+00:00", "currency": "GBP",
             "total_value": "630", "investment_value": "530", "available_cash": "100", "in_pies": "0", "reserved_cash": "0",
             "holdings": [{"listing_id": "uk1", "ticker": "UK1_UK_EQ", "quote_currency": "GBp",
                           "quantity": "5", "quote": "10600", "broker_value": "530", "broker_value_currency": "GBP"}]},
        ]
        recon = reconstruct_account(account, snapshots, [], cache=self.cache)
        self.assertEqual(recon["status"], "ready")
        self.assertEqual(recon["window_origin"], "opening_snapshot")
        self.assertFalse(recon["is_inception_verified"])
        self.assertTrue(recon["reconciled"])
        self.assertEqual([p["date"] for p in recon["points"]], ["2026-02-02", "2026-02-03", "2026-02-04"])
        self.assertEqual(recon["points"][1]["valuation_origin"], "reconstructed")
        self.assertEqual(recon["points"][1]["total_value"], Decimal("620"))

    def test_unreconciled_gap_preserves_broker_observations_without_fabrication(self):
        # Shares jump from 5 to 10 with no order or split -> must flag unreconciled
        account = {"id": "acc3", "display_name": "Broken History"}
        snapshots = [
            {"revision": 1, "observed_at": "2026-02-02T16:30:00+00:00", "currency": "GBP",
             "total_value": "500", "investment_value": "500", "available_cash": "0", "in_pies": "0", "reserved_cash": "0",
             "holdings": [{"listing_id": "uk1", "ticker": "UK1_UK_EQ", "quote_currency": "GBp",
                           "quantity": "5", "quote": "10000", "broker_value": "500", "broker_value_currency": "GBP"}]},
            {"revision": 2, "observed_at": "2026-02-05T16:30:00+00:00", "currency": "GBP",
             "total_value": "1000", "investment_value": "1000", "available_cash": "0", "in_pies": "0", "reserved_cash": "0",
             "holdings": [{"listing_id": "uk1", "ticker": "UK1_UK_EQ", "quote_currency": "GBp",
                           "quantity": "10", "quote": "10000", "broker_value": "1000", "broker_value_currency": "GBP"}]},
        ]
        recon = reconstruct_account(account, snapshots, [], cache=self.cache)
        self.assertEqual(recon["status"], "unreconciled")
        self.assertFalse(recon["reconciled"])
        self.assertEqual(recon["window_origin"], "broker_snapshots_only")
        self.assertEqual(len(recon["points"]), 2)
        self.assertTrue(all(p["valuation_origin"] == "broker_observed" for p in recon["points"]))

    def test_incompatible_adjusted_only_prices_are_rejected(self):
        self.cache.put_daily_prices([{
            "listing_key": "uk1", "session_date": "2026-02-03", "source": "bad_vendor",
            "quote_currency": "GBp", "exchange": "LSE", "close": "10400",
            "adjustment_convention": "split_and_dividend_adjusted_only",
        }])
        account = {"id": "acc4", "display_name": "Adjusted Reject"}
        snapshots = [
            {"revision": 1, "observed_at": "2026-02-02T16:30:00+00:00", "currency": "GBP",
             "total_value": "500", "investment_value": "500", "available_cash": "0", "in_pies": "0", "reserved_cash": "0",
             "holdings": [{"listing_id": "uk1", "ticker": "UK1_UK_EQ", "quote_currency": "GBp",
                           "quantity": "5", "quote": "10000", "broker_value": "500", "broker_value_currency": "GBP"}]},
            {"revision": 2, "observed_at": "2026-02-04T16:30:00+00:00", "currency": "GBP",
             "total_value": "520", "investment_value": "520", "available_cash": "0", "in_pies": "0", "reserved_cash": "0",
             "holdings": [{"listing_id": "uk1", "ticker": "UK1_UK_EQ", "quote_currency": "GBp",
                           "quantity": "5", "quote": "10400", "broker_value": "520", "broker_value_currency": "GBP"}]},
        ]
        recon = reconstruct_account(account, snapshots, [], cache=self.cache)
        mid = next(p for p in recon["points"] if p["date"] == "2026-02-03")
        self.assertEqual(mid["valuation_origin"], "missing")
        self.assertIsNone(mid["total_value"])
        self.assertIn("incompatible_adjustment_convention", mid["missing_reasons"])

    def test_combined_portfolio_aligns_common_dates_and_cancels_matched_transfers(self):
        acc_a = {"id": "a", "display_name": "ISA"}
        acc_b = {"id": "b", "display_name": "Invest"}
        histories = {
            "a": [
                {"revision": 1, "observed_at": "2026-03-02T16:00:00+00:00", "currency": "GBP",
                 "total_value": "1000", "investment_value": "0", "available_cash": "1000", "in_pies": "0", "reserved_cash": "0", "holdings": []},
                {"revision": 2, "observed_at": "2026-03-03T16:00:00+00:00", "currency": "GBP",
                 "total_value": "1200", "investment_value": "0", "available_cash": "1200", "in_pies": "0", "reserved_cash": "0", "holdings": []},
            ],
            "b": [
                {"revision": 1, "observed_at": "2026-03-02T16:00:00+00:00", "currency": "GBP",
                 "total_value": "500", "investment_value": "0", "available_cash": "500", "in_pies": "0", "reserved_cash": "0", "holdings": []},
                {"revision": 2, "observed_at": "2026-03-03T16:00:00+00:00", "currency": "GBP",
                 "total_value": "300", "investment_value": "0", "available_cash": "300", "in_pies": "0", "reserved_cash": "0", "holdings": []},
            ],
        }
        activities = {
            "a": [{"stream": "transactions", "kind": "TRANSFER", "occurred_at": "2026-03-03T10:00:00+00:00",
                   "currency": "GBP", "amount": "200"}],
            "b": [{"stream": "transactions", "kind": "TRANSFER", "occurred_at": "2026-03-03T10:00:00+00:00",
                   "currency": "GBP", "amount": "-200"}],
        }
        combined = reconstruct_portfolio([acc_a, acc_b], histories, activities, cache=self.cache)
        self.assertEqual(combined["status"], "ready")
        self.assertTrue(combined["reconciled"])
        self.assertEqual([p["total_value"] for p in combined["points"]], [Decimal("1500"), Decimal("1500")])
        metrics = compute_window_metrics(combined["points"], combined["external_flows_by_date"])
        # Transfer cancels in combined scope -> £0 net contributions, £0 gain, 0% TWR!
        self.assertEqual(metrics["net_contributions"], Decimal("0"))
        self.assertEqual(metrics["investment_gain"], Decimal("0"))
        self.assertEqual(Decimal(metrics["twr_pct"]["value"]), Decimal("0"))

    def test_audit_regressions_post_snapshot_same_day_flows_and_combined_missing_day_flow(self):
        # 1. Opening-day post-snapshot deposit must NOT be treated as investment gain
        acc = {"id": "mid1", "display_name": "Midday Anchor"}
        snaps = [
            {"revision": 1, "observed_at": "2026-02-02T12:00:00+00:00", "currency": "GBP",
             "total_value": "500", "investment_value": "0", "available_cash": "500", "in_pies": "0", "reserved_cash": "0", "holdings": []},
            {"revision": 2, "observed_at": "2026-02-03T16:30:00+00:00", "currency": "GBP",
             "total_value": "700", "investment_value": "0", "available_cash": "700", "in_pies": "0", "reserved_cash": "0", "holdings": []},
        ]
        evs = [{"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-02-02T15:00:00+00:00",
                "currency": "GBP", "amount": "200"}]
        recon = reconstruct_account(acc, snaps, evs, cache=self.cache)
        self.assertTrue(recon["reconciled"])
        m = compute_window_metrics(
            recon["points"], recon["external_flows_by_date"],
            post_valuation_flows=recon["post_valuation_flows_by_date"],
        )
        self.assertEqual(m["net_contributions"], Decimal("200"))
        self.assertEqual(m["investment_gain"], Decimal("0"))
        self.assertEqual(Decimal(m["twr_pct"]["value"]), Decimal("0"))

        # 2. Mid-window snapshot day with post-snapshot deposit must keep 0% TWR
        snaps2 = [
            {"revision": 1, "observed_at": "2026-02-02T16:30:00+00:00", "currency": "GBP",
             "total_value": "1000", "investment_value": "0", "available_cash": "1000", "in_pies": "0", "reserved_cash": "0", "holdings": []},
            {"revision": 2, "observed_at": "2026-02-03T12:00:00+00:00", "currency": "GBP",
             "total_value": "1000", "investment_value": "0", "available_cash": "1000", "in_pies": "0", "reserved_cash": "0", "holdings": []},
            {"revision": 3, "observed_at": "2026-02-04T16:30:00+00:00", "currency": "GBP",
             "total_value": "1500", "investment_value": "0", "available_cash": "1500", "in_pies": "0", "reserved_cash": "0", "holdings": []},
        ]
        evs2 = [
            {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-02-02T09:00:00+00:00",
             "currency": "GBP", "amount": "1000"},
            {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-02-03T15:00:00+00:00",
             "currency": "GBP", "amount": "500"},
        ]
        recon2 = reconstruct_account({"id": "mid2", "display_name": "Midday Flow"}, snaps2, evs2, cache=self.cache)
        m2 = compute_window_metrics(
            recon2["points"], recon2["external_flows_by_date"],
            post_valuation_flows=recon2["post_valuation_flows_by_date"],
        )
        self.assertEqual(m2["net_contributions"], Decimal("500"))
        self.assertEqual(m2["investment_gain"], Decimal("0"))
        self.assertEqual(Decimal(m2["twr_pct"]["value"]), Decimal("0"))

        # 3. Combined portfolio preserves external flow on a missing-valuation day (no phantom gain/TWR)
        self.cache.put_daily_prices([{
            "listing_key": "bad_p", "session_date": "2026-03-03", "source": "bad",
            "quote_currency": "GBp", "exchange": "LSE", "close": "10000",
            "adjustment_convention": "split_and_dividend_adjusted_only",
        }])
        a_hist = [
            {"revision": 1, "observed_at": "2026-03-02T16:00:00+00:00", "currency": "GBP",
             "total_value": "1000", "investment_value": "1000", "available_cash": "0", "in_pies": "0", "reserved_cash": "0",
             "holdings": [{"listing_id": "bad_p", "ticker": "BAD_UK_EQ", "quote_currency": "GBp",
                           "quantity": "10", "quote": "10000", "broker_value": "1000", "broker_value_currency": "GBP"}]},
            {"revision": 2, "observed_at": "2026-03-04T16:00:00+00:00", "currency": "GBP",
             "total_value": "1500", "investment_value": "1000", "available_cash": "500", "in_pies": "0", "reserved_cash": "0",
             "holdings": [{"listing_id": "bad_p", "ticker": "BAD_UK_EQ", "quote_currency": "GBp",
                           "quantity": "10", "quote": "10000", "broker_value": "1000", "broker_value_currency": "GBP"}]},
        ]
        b_hist = [
            {"revision": 1, "observed_at": "2026-03-02T16:00:00+00:00", "currency": "GBP",
             "total_value": "500", "investment_value": "0", "available_cash": "500", "in_pies": "0", "reserved_cash": "0", "holdings": []},
            {"revision": 2, "observed_at": "2026-03-04T16:00:00+00:00", "currency": "GBP",
             "total_value": "500", "investment_value": "0", "available_cash": "500", "in_pies": "0", "reserved_cash": "0", "holdings": []},
        ]
        comb = reconstruct_portfolio(
            [{"id": "a", "display_name": "A"}, {"id": "b", "display_name": "B"}],
            {"a": a_hist, "b": b_hist},
            {"a": [{"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-03-03T10:00:00+00:00",
                    "currency": "GBP", "amount": "500"}], "b": []},
            cache=self.cache,
        )
        cm = compute_window_metrics(
            comb["points"], comb["external_flows_by_date"],
            post_valuation_flows=comb["post_valuation_flows_by_date"],
        )
        self.assertEqual(cm["net_contributions"], Decimal("500"))
        self.assertEqual(cm["investment_gain"], Decimal("0"))
        self.assertEqual(cm["twr_pct"]["reason"], "missing_valuation_on_external_flow_date")

    def test_combined_1d_intraday_and_holding_period_returns(self):
        import_market_bundle(self.cache, {
            "intraday_prices": [
                {"listing_key": "goog1", "observed_at": "2026-03-05T14:30:00+00:00", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "price": "100"},
                {"listing_key": "goog1", "observed_at": "2026-03-05T15:30:00+00:00", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "price": "110"},
                {"listing_key": "uk1", "observed_at": "2026-03-05T14:30:00+00:00", "source": "yahoo_finance",
                 "quote_currency": "GBp", "exchange": "LSE", "price": "5000"},
                {"listing_key": "uk1", "observed_at": "2026-03-05T15:30:00+00:00", "source": "yahoo_finance",
                 "quote_currency": "GBp", "exchange": "LSE", "price": "5200"},
            ],
            "daily_prices": [
                {"listing_key": "goog1", "session_date": "2026-02-05", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "raw_unadjusted", "close": "200"},
                {"listing_key": "goog1", "session_date": "2026-03-05", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "raw_unadjusted", "close": "85"},
                {"listing_key": "uk1", "session_date": "2026-02-05", "source": "yahoo_finance",
                 "quote_currency": "GBp", "exchange": "LSE", "adjustment_convention": "split_adjusted", "close": "5000"},
                {"listing_key": "uk1", "session_date": "2026-03-05", "source": "yahoo_finance",
                 "quote_currency": "GBp", "exchange": "LSE", "adjustment_convention": "split_adjusted", "close": "5500"},
            ],
            "corporate_actions": [
                # 2-for-1 split on goog1: $200 raw -> $100 split-adjusted; end $85 -> -15% drop!
                {"listing_key": "goog1", "effective_date": "2026-02-20", "action_type": "split",
                 "ratio_numerator": "2", "ratio_denominator": "1", "source": "test"},
            ],
            "fx_rates": [
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-03-05",
                 "source": "ECB", "target_per_source": "0.80"},
            ],
        })
        acc_a = {"id": "a", "display_name": "ISA"}
        acc_b = {"id": "b", "display_name": "Invest"}
        histories = {
            "a": [{"revision": 1, "observed_at": "2026-03-05T16:00:00+00:00", "currency": "GBP",
                   "total_value": "980", "investment_value": "880", "available_cash": "100", "in_pies": "0", "reserved_cash": "0",
                   "holdings": [{"listing_id": "goog1", "ticker": "GOOG_US_EQ", "quote_currency": "USD",
                                 "quantity": "10", "quote": "110", "broker_value": "880", "broker_value_currency": "GBP"}]}],
            "b": [{"revision": 1, "observed_at": "2026-03-05T16:00:00+00:00", "currency": "GBP",
                   "total_value": "520", "investment_value": "520", "available_cash": "0", "in_pies": "0", "reserved_cash": "0",
                   "holdings": [{"listing_id": "uk1", "ticker": "UK1_UK_EQ", "quote_currency": "GBp",
                                 "quantity": "10", "quote": "5200", "broker_value": "520", "broker_value_currency": "GBP"}]}],
        }
        chart_1d = portfolio_chart_model([acc_a, acc_b], histories, {"a": [], "b": []}, cache=self.cache, range_code="1d")
        self.assertEqual(chart_1d["status"], "ready")
        self.assertEqual(chart_1d["series_style"], "line")
        # 14:30: (10*100*0.80 = 800) + (10*50 = 500) + 100 cash = 1400
        # 15:30: (10*110*0.80 = 880) + (10*52 = 520) + 100 cash = 1500 -> +£100 gain
        self.assertEqual(chart_1d["start_value"], Decimal("1400"))
        self.assertEqual(chart_1d["end_value"], Decimal("1500"))
        self.assertEqual(chart_1d["investment_gain"], Decimal("100"))

        # Check 1M holding period returns (goog1 split-adjusted -15%, uk1 +10%)
        period_rows = holding_period_returns(
            [{"listing_id": "goog1", "ticker": "GOOG_US_EQ", "quote_currency": "USD"},
             {"listing_id": "uk1", "ticker": "UK1_UK_EQ", "quote_currency": "GBp"}],
            self.cache, range_code="1m",
        )
        by_t = {r["ticker"]: r for r in period_rows}
        self.assertEqual(by_t["GOOG_US_EQ"]["price_change_pct"], Decimal("-15"))
        self.assertEqual(by_t["UK1_UK_EQ"]["price_change_pct"], Decimal("10"))
