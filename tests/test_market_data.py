"""Tests for exchange calendars, local market-data cache, and bounded provider adapters."""

from datetime import UTC, date, datetime
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from investing_os.market_calendar import (
    canonical_exchange, is_trading_day, normalize_quote_to_major, previous_trading_day, session_status,
)
from investing_os.market_data import (
    EcbFxAdapter, EodhdMarketAdapter, MarketDataCache, MarketDataError,
    _default_http_get, import_market_bundle, split_factor_between,
)


ECB_SAMPLE_CSV = """DATAFLOW,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE
ECB:EXR(1.0),D,USD,EUR,SP00,A,2025-01-02,1.0321
ECB:EXR(1.0),D,GBP,EUR,SP00,A,2025-01-02,0.83118
ECB:EXR(1.0),D,USD,EUR,SP00,A,2025-01-03,1.0299
ECB:EXR(1.0),D,GBP,EUR,SP00,A,2025-01-03,0.82950
ECB:EXR(1.0),D,USD,EUR,SP00,A,2025-01-06,1.0419
ECB:EXR(1.0),D,GBP,EUR,SP00,A,2025-01-06,0.83042
"""


class MarketCalendarTests(TestCase):
    def test_exchange_calendars_and_holidays(self):
        self.assertEqual(canonical_exchange("Nasdaq"), "NASDAQ")
        self.assertEqual(canonical_exchange(None, quote_currency="GBp"), "LSE")
        self.assertEqual(canonical_exchange(None, quote_currency="USD"), "NASDAQ")

        # 2025-01-01 New Year's Day is a holiday on both US and UK exchanges
        self.assertFalse(is_trading_day("NASDAQ", date(2025, 1, 1)))
        self.assertFalse(is_trading_day("LSE", date(2025, 1, 1)))
        # Good Friday 2025 is April 18; Easter Monday April 21 is UK holiday, US open
        self.assertFalse(is_trading_day("NASDAQ", date(2025, 4, 18)))
        self.assertFalse(is_trading_day("LSE", date(2025, 4, 18)))
        self.assertTrue(is_trading_day("NASDAQ", date(2025, 4, 21)))
        self.assertFalse(is_trading_day("LSE", date(2025, 4, 21)))
        self.assertEqual(previous_trading_day("LSE", date(2025, 4, 22)), date(2025, 4, 17))

    def test_session_status_open_weekend_and_pre_market(self):
        # Wednesday 2026-01-07 15:00 UTC -> 10:00 EST (NASDAQ open), 15:00 GMT (LSE open)
        us_open = session_status("NASDAQ", datetime(2026, 1, 7, 15, 0, tzinfo=UTC))
        self.assertEqual(us_open["state"], "open")
        self.assertTrue(us_open["is_market_open"])
        self.assertEqual(us_open["latest_session_date"], "2026-01-07")
        self.assertEqual(us_open["previous_session_date"], "2026-01-06")

        # Saturday 2026-01-10 -> weekend, previous session context -> Fri 9th vs Thu 8th
        weekend = session_status("LSE", datetime(2026, 1, 10, 12, 0, tzinfo=UTC))
        self.assertEqual(weekend["state"], "weekend")
        self.assertTrue(weekend["is_previous_session_context"])
        self.assertEqual(weekend["latest_session_date"], "2026-01-09")
        self.assertEqual(weekend["previous_session_date"], "2026-01-08")

        # Monday 2026-01-12 12:00 UTC -> 07:00 EST (NASDAQ pre-market)
        pre = session_status("NASDAQ", datetime(2026, 1, 12, 12, 0, tzinfo=UTC))
        self.assertEqual(pre["state"], "pre_market")
        self.assertEqual(pre["latest_session_date"], "2026-01-09")
        self.assertEqual(pre["previous_session_date"], "2026-01-08")

    def test_pence_normalisation_preserves_exact_decimal(self):
        val, cur = normalize_quote_to_major("10525", "GBp")
        self.assertEqual(val, Decimal("105.25"))
        self.assertEqual(cur, "GBP")
        val_x, cur_x = normalize_quote_to_major("250", "GBX")
        self.assertEqual(val_x, Decimal("2.5"))
        self.assertEqual(cur_x, "GBP")
        val_u, cur_u = normalize_quote_to_major("198.5", "USD")
        self.assertEqual(val_u, Decimal("198.5"))
        self.assertEqual(cur_u, "USD")


class MarketDataCacheAndAdapterTests(TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cache = MarketDataCache(Path(self._dir.name) / "market_data.sqlite3")

    def test_origin_allowlist_rejects_unapproved_hosts(self):
        with self.assertRaises(MarketDataError) as ctx:
            _default_http_get("https://evil.example.invalid/data")
        self.assertEqual(str(ctx.exception), "origin_not_allowed")
        with self.assertRaises(MarketDataError) as ctx2:
            _default_http_get("http://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A")
        self.assertEqual(str(ctx2.exception), "origin_not_allowed")

    def test_ecb_adapter_caches_and_avoids_duplicate_downloads(self):
        calls = []

        def fake_get(url, headers=None):
            calls.append(url)
            return 200, ECB_SAMPLE_CSV

        adapter = EcbFxAdapter(self.cache, http_get=fake_get)
        first = adapter.sync_rates(["USD"], "2025-01-02", "2025-01-06", target_currency="GBP")
        self.assertEqual(first["status"], "fetched")
        self.assertEqual(first["fetched_windows"], 1)
        self.assertEqual(first["stored_rates"], 3)
        self.assertEqual(len(calls), 1)

        # Second call over same or narrower range performs zero HTTP requests
        second = adapter.sync_rates(["USD"], "2025-01-02", "2025-01-06", target_currency="GBP")
        self.assertEqual(second["status"], "cached")
        self.assertEqual(len(calls), 1)

        # Exact date verification against EU Official Journal fixing (0.83118 / 1.0321)
        rate = self.cache.fx_rate("USD", "GBP", "2025-01-02")
        self.assertIsNotNone(rate)
        self.assertEqual(Decimal(rate["target_per_source"]).quantize(Decimal("0.00000001")), Decimal("0.80532894"))
        self.assertIsNone(rate["carried_from_date"])

        # Weekend 2025-01-05 has no exact fixing; carry_backward_days=3 carries Friday 2025-01-03 explicitly
        self.assertIsNone(self.cache.fx_rate("USD", "GBP", "2025-01-05", carry_backward_days=0))
        carried = self.cache.fx_rate("USD", "GBP", "2025-01-05", carry_backward_days=3)
        self.assertEqual(carried["carried_from_date"], "2025-01-03")
        # Identity currency pair
        self.assertEqual(self.cache.fx_rate("GBP", "GBP", "2025-01-05")["target_per_source"], "1")

    def test_eodhd_adapter_prices_splits_quotes_and_caching(self):
        calls = []

        def fake_get(url, headers=None):
            calls.append(url)
            if "/eod/" in url:
                return 200, json.dumps([
                    {"date": "2020-08-28", "open": 504.05, "high": 505.77, "low": 498.31,
                     "close": 499.23, "adjusted_close": 121.35, "volume": 46907500},
                    {"date": "2020-08-31", "open": 127.58, "high": 131.0, "low": 126.0,
                     "close": 129.04, "adjusted_close": 125.47, "volume": 225702700},
                ])
            if "/splits/" in url:
                return 200, json.dumps([{"date": "2020-08-31", "split": "4.000000/1.000000"}])
            if "/real-time/" in url:
                return 200, json.dumps({
                    "code": "AAPL.US", "timestamp": 1736200800,
                    "close": 245.50, "previousClose": 243.36,
                })
            return 404, ""

        adapter = EodhdMarketAdapter(self.cache, "demo-token", http_get=fake_get)
        eod = adapter.sync_daily_prices(
            "aapl", "AAPL.US", "2020-08-28", "2020-08-31", quote_currency="USD", exchange="NASDAQ",
        )
        self.assertEqual(eod["stored_rows"], 2)
        # Re-requesting covered range skips network
        self.assertEqual(
            adapter.sync_daily_prices("aapl", "AAPL.US", "2020-08-28", "2020-08-31",
                                      quote_currency="USD", exchange="NASDAQ")["status"],
            "cached",
        )
        prices = self.cache.daily_prices("aapl")
        self.assertEqual(prices[0]["close"], "499.23")
        self.assertEqual(prices[0]["adjustment_convention"], "raw_ohlc_with_adjusted_close")

        splits = adapter.sync_splits("aapl", "AAPL.US", "2020-01-01", "2020-12-31")
        self.assertEqual(splits["stored_rows"], 1)
        actions = self.cache.corporate_actions("aapl")
        self.assertEqual(split_factor_between(actions, "2020-08-28", "2020-08-31"), Decimal("4"))
        self.assertEqual(split_factor_between(actions, "2020-08-31", "2020-09-04"), Decimal("1"))

        quote = adapter.fetch_quote("aapl", "AAPL.US", quote_currency="USD", exchange="NASDAQ")
        self.assertEqual(quote["latest_price"], "245.5")
        self.assertEqual(quote["previous_close"], "243.36")
        self.assertEqual(quote["is_delayed"], 1)
        self.assertEqual(quote["delay_minutes"], 15)
        self.assertEqual(quote["freshness"], "delayed_15m")

    def test_import_market_bundle_and_incremental_windows(self):
        counts = import_market_bundle(self.cache, {
            "daily_prices": [
                {"listing_key": "uk_etf", "session_date": "2026-01-05", "source": "local_bundle",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "10200"},
                {"listing_key": "uk_etf", "session_date": "2026-01-06", "source": "local_bundle",
                 "quote_currency": "GBp", "exchange": "LSE", "close": "10400"},
            ],
            "intraday_prices": [
                {"listing_key": "uk_etf", "observed_at": "2026-01-06T09:00:00+00:00", "source": "local_bundle",
                 "quote_currency": "GBp", "exchange": "LSE", "price": "10250", "interval_minutes": 60},
                {"listing_key": "uk_etf", "observed_at": "2026-01-06T15:00:00+00:00", "source": "local_bundle",
                 "quote_currency": "GBp", "exchange": "LSE", "price": "10400", "interval_minutes": 60},
            ],
            "quotes": [
                {"listing_key": "uk_etf", "source": "local_bundle", "observed_at": "2026-01-06T16:30:00+00:00",
                 "quote_currency": "GBp", "exchange": "LSE", "latest_price": "10400",
                 "previous_close": "10200", "previous_close_date": "2026-01-05", "session_date": "2026-01-06",
                 "freshness": "session_close", "is_delayed": False},
            ],
            "corporate_actions": [],
            "fx_rates": [],
        })
        self.assertEqual(counts["daily_prices"], 2)
        self.assertEqual(counts["intraday_prices"], 2)
        self.assertEqual(counts["quotes"], 1)
        self.assertEqual(self.cache.latest_close_before("uk_etf", "2026-01-06")["close"], "10200")
        self.assertEqual(len(self.cache.intraday_prices("uk_etf", session_date="2026-01-06")), 2)

        # Verify missing_windows splits correctly around existing coverage
        self.cache.record_coverage("test", "k", "2026-01-10", "2026-01-20")
        self.assertEqual(self.cache.missing_windows("test", "k", "2026-01-12", "2026-01-18"), [])
        self.assertEqual(
            self.cache.missing_windows("test", "k", "2026-01-05", "2026-01-25"),
            [("2026-01-05", "2026-01-09"), ("2026-01-21", "2026-01-25")],
        )
