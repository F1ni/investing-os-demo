"""Unit tests for the optional YahooFinanceMarketAdapter and split-adjusted price compatibility."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from investing_os.daily_analytics import holding_daily_movement
from investing_os.live_reconstruction import reconstruct_account
from investing_os.market_data import APPLICATION_ID, MarketDataCache, MarketDataError, SCHEMA
from investing_os.yahoo_finance import YahooFinanceMarketAdapter, yahoo_symbol_for_listing


class FakeTicker:
    def __init__(self, *, fast_info=None, info=None, daily=None, intraday=None, error=None):
        self.fast_info = fast_info or {}
        self.info = info or {}
        self._daily = daily if daily is not None else []
        self._intraday = intraday if intraday is not None else []
        self._error = error
        self.history_calls = []

    def history(self, **kwargs):
        self.history_calls.append(kwargs)
        if self._error is not None:
            raise self._error
        if kwargs.get("interval") == "1d":
            return self._daily
        return self._intraday


class YahooFinanceAdapterTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = MarketDataCache(Path(self._tmp.name) / "market_data.sqlite3")

    def test_symbol_resolution_uses_verified_identities_only(self):
        self.assertEqual(
            yahoo_symbol_for_listing({"ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD"}),
            "GOOG",
        )
        self.assertEqual(
            yahoo_symbol_for_listing({"ticker": "GOOGL_US_EQ", "isin": "US02079K3059", "quote_currency": "USD"}),
            "GOOGL",
        )
        # Unresolved / ambiguous listings must never be guessed
        self.assertIsNone(
            yahoo_symbol_for_listing({"ticker": "MYSTERY_EQ", "isin": "XX0000000000", "quote_currency": "USD"}),
        )

    def test_us_equity_split_adjusted_history_splits_dividends_and_incremental_cache(self):
        fake = FakeTicker(
            fast_info={"currency": "USD", "exchange": "NMS", "last_price": 129.04, "regular_market_previous_close": 124.8075},
            info={
                "currency": "USD", "exchange": "NMS", "longName": "Apple Inc.", "quoteType": "EQUITY",
                "sector": "Technology", "industry": "Consumer Electronics", "country": "United States",
                "marketCap": 2200000000000, "fiftyTwoWeekHigh": 135.0, "fiftyTwoWeekLow": 55.0,
                "dividendYield": 0.0065, "trailingPE": 35.2, "exchangeDataDelayedBy": 15,
                "regularMarketTime": 1598904000,
                "longBusinessSummary": "Designs and manufactures consumer electronics and software.",
            },
            daily=[
                {"Date": "2020-08-28", "Open": 126.01, "High": 126.44, "Low": 124.58,
                 "Close": 124.8075, "Adj Close": 122.10, "Volume": 187630000, "Dividends": 0.0, "Stock Splits": 0.0},
                {"Date": "2020-08-31", "Open": 127.58, "High": 131.00, "Low": 126.00,
                 "Close": 129.04, "Adj Close": 126.24, "Volume": 225702700, "Dividends": 0.205, "Stock Splits": 4.0},
            ],
            intraday=[
                {"Datetime": "2020-08-31T13:35:00+00:00", "Close": 127.80},
                {"Datetime": "2020-08-31T14:00:00+00:00", "Close": 129.04},
            ],
        )
        adapter = YahooFinanceMarketAdapter(self.cache, ticker_factory=lambda _sym: fake, sleep=lambda _: None)

        res = adapter.sync_daily_prices("AAPL_US", "AAPL", "2020-08-28", "2020-08-31", quote_currency="USD")
        self.assertEqual(res["status"], "fetched")
        self.assertEqual(res["stored_rows"], 2)
        self.assertEqual(res["stored_splits"], 1)
        self.assertEqual(res["stored_dividends"], 1)

        # Second sync for same range hits cache without issuing any new provider call
        calls_before = len(fake.history_calls)
        cached_res = adapter.sync_daily_prices("AAPL_US", "AAPL", "2020-08-28", "2020-08-31", quote_currency="USD")
        self.assertEqual(cached_res["status"], "cached")
        self.assertEqual(len(fake.history_calls), calls_before)

        bars = self.cache.daily_prices("AAPL_US")
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]["adjustment_convention"], "split_adjusted")
        self.assertEqual(bars[0]["close"], "124.8075")
        splits = self.cache.corporate_actions("AAPL_US", action_type="split")
        self.assertEqual((splits[0]["effective_date"], splits[0]["ratio_numerator"], splits[0]["ratio_denominator"]),
                         ("2020-08-31", "4", "1"))
        divs = self.cache.dividends("AAPL_US")
        self.assertEqual((divs[0]["ex_date"], divs[0]["amount"]), ("2020-08-31", "0.205"))

        # Intraday, delayed quote, and company metadata
        intra = adapter.sync_intraday_prices("AAPL_US", "AAPL", quote_currency="USD")
        self.assertEqual(intra["stored_rows"], 2)
        quote = adapter.fetch_quote("AAPL_US", "AAPL", quote_currency="USD")
        self.assertEqual(quote["is_delayed"], 1)
        self.assertEqual(quote["latest_price"], "129.04")
        self.assertEqual(quote["previous_close"], "124.8075")
        meta = adapter.fetch_metadata("AAPL_US", "AAPL", quote_currency="USD")
        self.assertEqual(meta["name"], "Apple Inc.")
        self.assertEqual(meta["sector"], "Technology")
        self.assertEqual(meta["exchange"], "NASDAQ")

    def test_uk_pence_equity_etf_and_currency_mismatch_guard(self):
        vod = FakeTicker(
            fast_info={"currency": "GBp", "exchange": "LSE"},
            daily=[{"Date": "2026-01-06", "Close": 72.5, "Adj Close": 70.1, "Dividends": 0.0, "Stock Splits": 0.0}],
        )
        vuke = FakeTicker(
            fast_info={"currency": "GBp", "exchange": "LSE"},
            daily=[{"Date": "2026-01-06", "Close": 3650.0, "Adj Close": 3650.0, "Dividends": 0.0, "Stock Splits": 0.0}],
        )
        bench = FakeTicker(
            fast_info={"currency": "USD", "exchange": "SNP"},
            daily=[{"Date": "2026-01-06", "Close": 5950.25, "Adj Close": 5950.25, "Dividends": 0.0, "Stock Splits": 0.0}],
        )
        factory = {"VOD.L": vod, "VUKE.L": vuke, "^GSPC": bench}.__getitem__
        adapter = YahooFinanceMarketAdapter(self.cache, ticker_factory=factory, sleep=lambda _: None)

        adapter.sync_daily_prices("VOD_LSE", "VOD.L", "2026-01-06", "2026-01-06", quote_currency="GBp")
        adapter.sync_daily_prices("VUKE_LSE", "VUKE.L", "2026-01-06", "2026-01-06", quote_currency="GBp")
        adapter.sync_daily_prices("SP500", "^GSPC", "2026-01-06", "2026-01-06", quote_currency="USD")

        self.assertEqual(self.cache.daily_prices("VOD_LSE")[0]["quote_currency"], "GBp")
        self.assertEqual(self.cache.daily_prices("VOD_LSE")[0]["exchange"], "LSE")
        self.assertEqual(self.cache.daily_prices("VUKE_LSE")[0]["close"], "3650")
        self.assertEqual(self.cache.daily_prices("SP500")[0]["close"], "5950.25")

        # Reject silent 100x mismatch if expected GBP but Yahoo returns GBp, OR GBp vs USD
        with self.assertRaises(MarketDataError) as ctx:
            adapter.sync_daily_prices("VOD_BAD", "VOD.L", "2026-01-06", "2026-01-06", quote_currency="GBP")
        self.assertEqual(str(ctx.exception), "quote_currency_mismatch")
        with self.assertRaises(MarketDataError) as ctx2:
            adapter.sync_daily_prices("VOD_USD_BAD", "VOD.L", "2026-01-06", "2026-01-06", quote_currency="USD")
        self.assertEqual(str(ctx2.exception), "quote_currency_mismatch")

    def test_split_adjusted_bars_preserve_exact_valuation_and_daily_pnl_across_4_for_1_split(self):
        # Store Yahoo-style split_adjusted bars observed AFTER the 2020-08-31 4:1 split
        self.cache.put_daily_prices([
            {"listing_key": "AAPL_US", "session_date": "2020-08-28", "source": "yahoo_finance",
             "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted",
             "close": "124.8075", "observed_at": "2026-01-10T12:00:00+00:00"},
            {"listing_key": "AAPL_US", "session_date": "2020-08-31", "source": "yahoo_finance",
             "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted",
             "close": "129.04", "observed_at": "2026-01-10T12:00:00+00:00"},
        ])
        self.cache.put_corporate_actions([
            {"listing_key": "AAPL_US", "effective_date": "2020-08-31", "action_type": "split",
             "ratio_numerator": "4", "ratio_denominator": "1", "source": "yahoo_finance"},
        ])
        self.cache.put_fx_rates([
            {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2020-08-28",
             "source": "ECB", "target_per_source": "0.80"},
            {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2020-08-31",
             "source": "ECB", "target_per_source": "0.80"},
        ])

        # 1. Daily movement on split day must NOT double-divide 124.8075 by 4!
        # 4 post-split shares at $129.04 (val £412.928) vs 124.8075 (val £399.384) -> daily gain +£13.544 (+3.39%)
        holding = {
            "listing_id": "AAPL_US", "ticker": "AAPL", "quote_currency": "USD",
            "quantity": "4", "quote": "129.04", "broker_value": "412.928", "broker_value_currency": "GBP",
        }
        snap = {"observed_at": "2020-08-31T20:00:00+00:00", "currency": "GBP"}
        daily = holding_daily_movement(holding, snap, cache=self.cache, orders=[], orders_complete=True)
        self.assertEqual(daily["status"], "ready")
        self.assertEqual(daily["previous_close"], Decimal("124.8075"))
        self.assertEqual(daily["daily_change_native"], Decimal("4.2325"))
        self.assertEqual(daily["daily_pnl_gbp"], Decimal("13.544"))

        # 2. Historical reconstruction restores pre-split close 124.8075 * 4 = 499.23 for 1 pre-split share!
        account = {"id": "acc1", "display_name": "Split Test"}
        events = [
            {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2020-08-28T10:00:00+00:00",
             "currency": "GBP", "amount": "500"},
            {"stream": "orders", "side": "BUY", "listing_id": "AAPL_US", "ticker": "AAPL",
             "quote_currency": "USD", "occurred_at": "2020-08-28T14:00:00+00:00",
             "currency": "GBP", "amount": "-399.384", "quantity": "1"},
        ]
        snapshots = [
            {"revision": 1, "observed_at": "2020-08-31T20:00:00+00:00", "currency": "GBP",
             "total_value": "513.544", "investment_value": "412.928",
             "available_cash": "100.616", "in_pies": "0", "reserved_cash": "0",
             "holdings": [holding]},
        ]
        recon = reconstruct_account(account, snapshots, events, cache=self.cache)
        self.assertTrue(recon["reconciled"])
        by_day = {p["date"]: p for p in recon["points"]}
        # On 2020-08-28: 1 share * $499.23 * 0.80 = £399.384 + cash £100.616 = £500.00!
        self.assertEqual(by_day["2020-08-28"]["total_value"], Decimal("500"))
        self.assertEqual(by_day["2020-08-31"]["total_value"], Decimal("513.544"))

        # 3. Evaluating a PRE-split day against a POST-split observed split_adjusted bar restores pre-split basis
        self.cache.put_daily_prices([
            {"listing_key": "AAPL_US", "session_date": "2020-08-27", "source": "yahoo_finance",
             "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted",
             "close": "125.0", "observed_at": "2026-01-10T12:00:00+00:00"},
        ])
        pre_holding = {
            "listing_id": "AAPL_US", "ticker": "AAPL", "quote_currency": "USD",
            "quantity": "1", "quote": "499.23", "broker_value": "399.384", "broker_value_currency": "GBP",
        }
        pre_snap = {"observed_at": "2020-08-28T20:00:00+00:00", "currency": "GBP"}
        pre_daily = holding_daily_movement(pre_holding, pre_snap, cache=self.cache, orders=[], orders_complete=True)
        # 2020-08-27 split_adjusted 125.0 * 4 = 500.00 pre-split -> 499.23 - 500.00 = -0.77
        self.assertEqual(pre_daily["previous_close"], Decimal("500"))
        self.assertEqual(pre_daily["daily_change_native"], Decimal("-0.77"))

        # 4. Non-GBP account must NOT treat USD/USD = 1.0 as GBP FX
        usd_holding = {
            "listing_id": "AAPL_US", "ticker": "AAPL", "quote_currency": "USD",
            "quantity": "1", "quote": "499.23", "broker_value": "499.23", "broker_value_currency": "USD",
        }
        usd_daily = holding_daily_movement(usd_holding, {"observed_at": "2020-08-28T20:00:00+00:00", "currency": "USD"},
                                           cache=self.cache, orders=[], orders_complete=True)
        # Uses cached ECB 0.80 USD->GBP rather than 1.0 USD/USD!
        self.assertAlmostEqual(float(usd_daily["daily_pnl_gbp"]), -0.77 * 0.80, places=4)

    def test_rate_limit_retries_and_v1_cache_migration(self):
        class RateLimitError(RuntimeError):
            pass

        sleeps = []
        failing = FakeTicker(fast_info={"currency": "USD", "exchange": "NMS"}, error=RateLimitError("429 Too Many Requests"))
        adapter = YahooFinanceMarketAdapter(
            self.cache, ticker_factory=lambda _s: failing, max_retries=2, retry_backoff_seconds=0.5, sleep=sleeps.append,
        )
        with self.assertRaises(MarketDataError) as ctx:
            adapter.sync_daily_prices("AAPL_US", "AAPL", "2026-01-01", "2026-01-05", quote_currency="USD")
        self.assertEqual(str(ctx.exception), "market_quota_exhausted")
        self.assertEqual(sleeps, [0.5, 1.0])

        # Verify v1 market_data.sqlite3 migrates cleanly to v2 preserving existing rows
        v1_path = Path(self._tmp.name) / "v1_market.sqlite3"
        conn = sqlite3.connect(v1_path)
        for stmt in SCHEMA:
            conn.execute(stmt)
        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO daily_price (listing_key, session_date, source, quote_currency, exchange, "
            "adjustment_convention, close, observed_at) VALUES ('OLD', '2026-01-02', 'test', 'GBP', 'LSE', "
            "'raw_unadjusted', '100', '2026-01-02T17:00:00+00:00')"
        )
        conn.commit()
        conn.close()

        v1_cache = MarketDataCache(v1_path)
        # Read-only on v1 works before migration
        self.assertIsNone(v1_cache.get_metadata("OLD"))
        self.assertEqual(len(v1_cache.daily_prices("OLD")), 1)
        # Write triggers v1 -> v2 migration while preserving existing rows
        v1_cache.put_metadata({"listing_key": "OLD", "source": "test", "name": "Old Corp"})
        self.assertEqual(v1_cache.get_metadata("OLD")["name"], "Old Corp")
        self.assertEqual(len(v1_cache.daily_prices("OLD")), 1)
