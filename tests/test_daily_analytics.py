"""Independent deterministic financial vectors for daily movements and Today's Movers."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from investing_os.daily_analytics import holding_daily_movement, todays_movers
from investing_os.market_data import MarketDataCache, import_market_bundle


class DailyAnalyticsTests(TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cache = MarketDataCache(Path(self._dir.name) / "market_data.sqlite3")

    def test_price_vs_fx_decomposition_has_zero_residual(self):
        # 10 shares USD stock: prev close $100 @ FX 0.80 (£800); latest $110 @ FX 0.75 (£825)
        # Price effect = 10 * ($110 - $100) * 0.80 = +£80
        # FX effect = 10 * $110 * (0.75 - 0.80) = -£55
        # Total actual daily P&L = +£25
        import_market_bundle(self.cache, {
            "daily_prices": [
                {"listing_key": "goog", "session_date": "2026-01-06", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "close": "100"},
            ],
            "fx_rates": [
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-06",
                 "source": "ECB", "target_per_source": "0.80"},
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-07",
                 "source": "ECB", "target_per_source": "0.75"},
            ],
        })
        holding = {
            "listing_id": "goog", "ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
            "quantity": "10", "quote": "110", "broker_value": "825", "broker_value_currency": "GBP",
        }
        snapshot = {"observed_at": "2026-01-07T16:00:00+00:00", "currency": "GBP"}
        result = holding_daily_movement(
            holding, snapshot, cache=self.cache, orders=[], orders_complete=True,
            now_utc=datetime(2026, 1, 7, 16, 0, tzinfo=UTC),
        )
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["pnl_method"], "actual_daily_pnl")
        self.assertFalse(result["is_estimate"])
        self.assertEqual(result["daily_change_native"], Decimal("10"))
        self.assertEqual(result["daily_change_pct"], Decimal("10"))
        self.assertEqual(result["daily_price_effect_gbp"], Decimal("80"))
        self.assertEqual(result["daily_fx_effect_gbp"], Decimal("-55"))
        self.assertEqual(result["daily_pnl_gbp"], Decimal("25"))
        self.assertEqual(result["daily_price_effect_gbp"] + result["daily_fx_effect_gbp"], result["daily_pnl_gbp"])

    def test_intraday_buy_is_not_treated_as_daily_gain(self):
        # Open with 10 shares at 10,000 GBp (£100) -> V_open = £1,000
        # Intraday buy 5 shares at 10,200 GBp (£102) -> wallet netValue = -£510
        # Latest price 10,500 GBp (£105), ending 15 shares -> V_end = £1,575
        # Actual daily P&L = £1,575 - £1,000 + (-£510) = +£65 (10*£5 + 5*£3)
        import_market_bundle(self.cache, {
            "daily_prices": [
                {"listing_key": "uk1", "session_date": "2026-01-06", "source": "test",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "10000"},
            ],
        })
        holding = {
            "listing_id": "uk1", "ticker": "UK1_UK_EQ", "isin": "GB0000000001", "quote_currency": "GBp",
            "quantity": "15", "quote": "10500", "broker_value": "1575", "broker_value_currency": "GBP",
        }
        snapshot = {"observed_at": "2026-01-07T14:00:00+00:00", "currency": "GBP"}
        orders = [{
            "stream": "orders", "listing_id": "uk1", "ticker": "UK1_UK_EQ", "side": "BUY",
            "occurred_at": "2026-01-07T10:30:00+00:00", "currency": "GBP", "amount": "-510",
            "quantity": "5", "quote": "10200",
        }]
        result = holding_daily_movement(
            holding, snapshot, cache=self.cache, orders=orders, orders_complete=True,
            now_utc=datetime(2026, 1, 7, 14, 0, tzinfo=UTC),
        )
        self.assertEqual(result["daily_change_native"], Decimal("500"))
        self.assertEqual(result["daily_change_pct"], Decimal("5"))
        self.assertEqual(result["pnl_method"], "actual_daily_pnl")
        self.assertFalse(result["is_estimate"])
        self.assertEqual(result["intraday_trades_count"], 1)
        self.assertEqual(result["daily_pnl_gbp"], Decimal("65"))

    def test_split_neutrality_and_estimate_labelling(self):
        # 4-for-1 split effective 2026-01-07: raw prev close $400 -> split-adj $100
        # Latest price $102 -> +$2 / +2.00%, NOT -74.5%!
        import_market_bundle(self.cache, {
            "daily_prices": [
                {"listing_key": "splt", "session_date": "2026-01-06", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "close": "400"},
            ],
            "corporate_actions": [
                {"listing_key": "splt", "effective_date": "2026-01-07", "action_type": "split",
                 "ratio_numerator": "4", "ratio_denominator": "1", "source": "test"},
            ],
        })
        holding = {
            "listing_id": "splt", "ticker": "SPLT_US_EQ", "isin": "US0000000002", "quote_currency": "USD",
            "quantity": "40", "quote": "102", "broker_value": "3264", "broker_value_currency": "GBP",
        }
        snapshot = {"observed_at": "2026-01-07T16:00:00+00:00", "currency": "GBP"}
        # Missing prev FX & incomplete orders -> must clearly label as estimate
        result = holding_daily_movement(
            holding, snapshot, cache=self.cache, orders=None, orders_complete=False,
            now_utc=datetime(2026, 1, 7, 16, 0, tzinfo=UTC),
        )
        self.assertEqual(result["split_factor"], Decimal("4"))
        self.assertEqual(result["previous_close"], Decimal("100"))
        self.assertEqual(result["daily_change_native"], Decimal("2"))
        self.assertEqual(result["daily_change_pct"], Decimal("2"))
        self.assertTrue(result["is_estimate"])
        self.assertEqual(result["pnl_method"], "estimated_current_qty_impact")
        # Broker implied FX = 3264 / (40 * 102) = 0.80 -> Est impact = 40 * $2 * 0.80 = £64
        self.assertEqual(result["daily_pnl_gbp"], Decimal("64"))

    def test_weekend_previous_session_delayed_quote_and_movers_with_sparkline(self):
        import_market_bundle(self.cache, {
            "quotes": [
                {"listing_key": "win", "source": "eodhd", "observed_at": "2026-01-09T20:45:00+00:00",
                 "quote_currency": "USD", "exchange": "NASDAQ", "latest_price": "110",
                 "previous_close": "100", "previous_close_date": "2026-01-08", "session_date": "2026-01-09",
                 "freshness": "delayed_15m", "is_delayed": True, "delay_minutes": 15},
                {"listing_key": "lose", "source": "eodhd", "observed_at": "2026-01-09T20:45:00+00:00",
                 "quote_currency": "USD", "exchange": "NASDAQ", "latest_price": "95",
                 "previous_close": "100", "previous_close_date": "2026-01-08", "session_date": "2026-01-09",
                 "freshness": "delayed_15m", "is_delayed": True, "delay_minutes": 15},
            ],
            "intraday_prices": [
                {"listing_key": "win", "observed_at": "2026-01-09T15:00:00+00:00", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "price": "101"},
                {"listing_key": "win", "observed_at": "2026-01-09T18:00:00+00:00", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "price": "106"},
                {"listing_key": "win", "observed_at": "2026-01-09T20:45:00+00:00", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "price": "110"},
            ],
        })
        # Evaluated on Saturday 2026-01-10 -> previous-session context
        sat = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
        snap = {"observed_at": "2026-01-09T19:00:00+00:00", "currency": "GBP"}
        h_win = {"listing_id": "win", "ticker": "WIN_US_EQ", "quote_currency": "USD",
                 "quantity": "10", "quote": None, "broker_value": "880", "broker_value_currency": "GBP"}
        h_lose = {"listing_id": "lose", "ticker": "LOSE_US_EQ", "quote_currency": "USD",
                  "quantity": "20", "quote": None, "broker_value": "1520", "broker_value_currency": "GBP"}
        d_win = holding_daily_movement(h_win, snap, cache=self.cache, now_utc=sat)
        d_lose = holding_daily_movement(h_lose, snap, cache=self.cache, now_utc=sat)

        self.assertTrue(d_win["is_previous_session"])
        self.assertTrue(d_win["is_delayed"])
        self.assertIsNotNone(d_win["sparkline_points"])
        self.assertIsNone(d_lose["sparkline_points"])

        movers = todays_movers([{**h_win, "daily": d_win}, {**h_lose, "daily": d_lose}])
        self.assertEqual(movers["status"], "ready")
        self.assertTrue(movers["any_previous_session"])
        self.assertTrue(movers["any_delayed"])
        self.assertEqual([r["ticker"] for r in movers["gainers"]], ["WIN_US_EQ"])
        self.assertEqual([r["ticker"] for r in movers["decliners"]], ["LOSE_US_EQ"])
        # WIN: 10 * +10 * 0.8 = +£80; LOSE: 20 * -5 * 0.8 = -£80; net = £0
        self.assertEqual(movers["total_daily_pnl_gbp"], Decimal("0"))

    def test_audit_regressions_adjusted_bar_rejection_stale_broker_value_and_gbp_residual(self):
        # 1. Adjusted-only daily bar must be rejected (no double split division)
        self.cache.put_daily_prices([{
            "listing_key": "adj_only", "session_date": "2026-01-06", "source": "bad",
            "quote_currency": "USD", "exchange": "NASDAQ", "close": "100",
            "adjustment_convention": "split_adjusted_only",
        }])
        h_adj = {"listing_id": "adj_only", "ticker": "ADJ_US_EQ", "quote_currency": "USD",
                 "quantity": "10", "quote": "102", "broker_value": "816", "broker_value_currency": "GBP"}
        snap = {"observed_at": "2026-01-07T16:00:00+00:00", "currency": "GBP"}
        r_adj = holding_daily_movement(h_adj, snap, cache=self.cache, now_utc=datetime(2026, 1, 7, 16, 0, tzinfo=UTC))
        self.assertEqual(r_adj["status"], "unavailable")
        self.assertEqual(r_adj["reason"], "incompatible_adjustment_convention")

        # 2. Newer cached quote_price must NOT pair with stale broker_value to fabricate FX loss
        import_market_bundle(self.cache, {
            "quotes": [{
                "listing_key": "freshq", "source": "eodhd", "observed_at": "2026-01-07T18:00:00+00:00",
                "quote_currency": "USD", "exchange": "NASDAQ", "latest_price": "120",
                "previous_close": "100", "previous_close_date": "2026-01-06", "session_date": "2026-01-07",
                "freshness": "delayed_15m", "is_delayed": True, "delay_minutes": 15,
            }],
            "fx_rates": [
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-06",
                 "source": "ECB", "target_per_source": "0.80"},
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-07",
                 "source": "ECB", "target_per_source": "0.80"},
            ],
        })
        h_fresh = {"listing_id": "freshq", "ticker": "FRESH_US_EQ", "quote_currency": "USD",
                   "quantity": "10", "quote": "100", "broker_value": "800", "broker_value_currency": "GBP"}
        r_fresh = holding_daily_movement(
            h_fresh, snap, cache=self.cache, orders=[], orders_complete=True,
            now_utc=datetime(2026, 1, 7, 18, 5, tzinfo=UTC),
        )
        # 10 shares * ($120 - $100) * 0.80 = +£160, fx_eff = £0
        self.assertEqual(r_fresh["daily_pnl_gbp"], Decimal("160"))
        self.assertEqual(r_fresh["daily_price_effect_gbp"], Decimal("160"))
        self.assertEqual(r_fresh["daily_fx_effect_gbp"], Decimal("0"))

        # 3. GBp holding with 1p broker rounding retains zero decomposition residual
        import_market_bundle(self.cache, {
            "daily_prices": [{
                "listing_key": "gbp_rnd", "session_date": "2026-01-06", "source": "test",
                "quote_currency": "GBp", "exchange": "LSE", "close": "10000",
            }],
        })
        h_gbp = {"listing_id": "gbp_rnd", "ticker": "GBPR_UK_EQ", "quote_currency": "GBp",
                 "quantity": "15", "quote": "10500", "broker_value": "1575.01", "broker_value_currency": "GBP"}
        r_gbp = holding_daily_movement(
            h_gbp, snap, cache=self.cache, orders=[], orders_complete=True,
            now_utc=datetime(2026, 1, 7, 16, 0, tzinfo=UTC),
        )
        self.assertEqual(r_gbp["daily_fx_effect_gbp"], Decimal("0"))
        self.assertEqual(r_gbp["daily_price_effect_gbp"] + r_gbp["daily_fx_effect_gbp"], r_gbp["daily_pnl_gbp"])
