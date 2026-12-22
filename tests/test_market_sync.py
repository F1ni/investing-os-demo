"""Unit tests for opt-in market-data sync, deduplication, freshness, rate limits, and isolation."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from investing_os.live_store import LiveStore, STREAMS
from investing_os.market_data import MarketDataCache, MarketDataError, market_cache_path
from investing_os.market_sync import (
    collect_sync_targets, load_market_config, save_market_config, sync_market_data,
)
from investing_os.trading212 import broker_identity_digest
from investing_os.yahoo_finance import YahooFinanceMarketAdapter


class FakeFxAdapter:
    def __init__(self, *, fail=False):
        self.calls = []
        self.fail = fail

    def sync_rates(self, currencies, start_date, end_date, *, target_currency="GBP"):
        self.calls.append((tuple(currencies), start_date, end_date, target_currency))
        if self.fail:
            raise MarketDataError("ecb_http_error")
        return {"status": "fetched", "fetched_windows": 1, "stored_rates": len(currencies)}


class FakeTicker:
    def __init__(self, symbol, *, fail_code=None):
        self.symbol = symbol
        self.fail_code = fail_code
        self.fast_info = {"currency": "USD", "exchange": "NMS", "last_price": 155.0, "regular_market_previous_close": 150.0}
        self.info = {
            "currency": "USD", "exchange": "NMS", "longName": f"{symbol} Corp",
            "quoteType": "EQUITY", "sector": "Technology", "regularMarketTime": 1768000000,
        }
        self.calls = 0

    def history(self, **kwargs):
        self.calls += 1
        if self.fail_code == "429":
            raise RuntimeError("429 Too Many Requests")
        if kwargs.get("interval") == "1d":
            return [{"Date": "2026-01-06", "Close": 150.0, "Adj Close": 150.0, "Dividends": 0.0, "Stock Splits": 0.0}]
        return [{"Datetime": "2026-01-07T15:00:00+00:00", "Close": 155.0}]


class MarketSyncTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = LiveStore(self.root / "accounts.sqlite3")
        self.cache = MarketDataCache(market_cache_path(self.store.path))
        self._seed_two_portfolios()

    def _seed_two_portfolios(self):
        now = datetime(2026, 1, 7, 15, 0, tzinfo=UTC)
        a1 = self.store.add_account("ISA")["id"]
        a2 = self.store.add_account("Invest")["id"]
        self.store.activate_account(a1, 100001)
        self.store.activate_account(a2, 100002)
        for acc_id, broker_id, holdings in (
            (a1, 100001, [
                {"listing_id": "goog-1", "ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
                 "quantity": "2", "quote": "155", "broker_value": "248", "broker_value_currency": "GBP"},
                {"listing_id": "unknown-1", "ticker": "MYSTERY_EQ", "isin": "XX0000000001", "quote_currency": "USD",
                 "quantity": "1", "quote": "10", "broker_value": "8", "broker_value_currency": "GBP"},
            ]),
            (a2, 100002, [
                # Overlapping verified GOOG across second account -> must be deduplicated!
                {"listing_id": "goog-2", "ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
                 "quantity": "3", "quote": "155", "broker_value": "372", "broker_value_currency": "GBP"},
                # Distinct share class GOOGL -> kept separate!
                {"listing_id": "googl-2", "ticker": "GOOGL_US_EQ", "isin": "US02079K3059", "quote_currency": "USD",
                 "quantity": "1", "quote": "153", "broker_value": "122.4", "broker_value_currency": "GBP"},
            ]),
        ):
            _, (token, seq, _) = self.store.start_attempt(
                acc_id, now - timedelta(seconds=1), scheduled=False, pending_only=False,
            )
            inv = sum(float(h["broker_value"]) for h in holdings)
            obs = {
                "currency": "GBP", "total_value": str(inv), "investment_value": str(inv),
                "available_cash": "0", "reserved_cash": "0", "in_pies": "0",
                "holdings": holdings, "reconciliation": {"status": "observations_checked"}, "coverage": [],
            }
            self.store.publish(
                acc_id, token, seq, now=now, observation=obs,
                streams={s: [] for s in STREAMS}, history_start={},
                identity=broker_identity_digest(broker_id),
            )

    def test_disabled_by_default_and_privacy_safe_deduplicated_targets(self):
        cfg = load_market_config(self.store.path)
        self.assertFalse(cfg["enabled"])
        self.assertFalse(cfg["portfolio_symbols_enabled"])

        res = sync_market_data(self.store, cache=self.cache)
        self.assertEqual(res["status"], "disabled")

        targets = collect_sync_targets(self.store, provider="yahoo_finance")
        # GOOG deduplicated across both accounts; GOOGL kept separate; MYSTERY skipped!
        syms = sorted(t["provider_symbol"] for t in targets["symbols"])
        self.assertEqual(syms, ["GOOG", "GOOGL"])
        self.assertEqual(targets["fx_currencies"], ["USD"])
        self.assertEqual(targets["skipped_unresolved_count"], 1)
        # Ensure no private fields (balances, quantities, account IDs) exist in target dicts
        for target in targets["symbols"]:
            self.assertFalse(set(target.keys()) & {"quantity", "broker_value", "broker_cost", "account_id"})

    def test_opt_in_incremental_sync_freshness_and_graceful_rate_limit(self):
        now = datetime(2026, 1, 7, 16, 0, tzinfo=UTC)
        tickers = {"GOOG": FakeTicker("GOOG"), "GOOGL": FakeTicker("GOOGL")}
        fx = FakeFxAdapter()
        adapter = YahooFinanceMarketAdapter(self.cache, ticker_factory=tickers.__getitem__, sleep=lambda _: None)

        # Enabled with ECB only (portfolio_symbols_enabled=False) -> fetches FX only, NEVER queries equities!
        res_fx = sync_market_data(
            self.store, cache=self.cache,
            config={"enabled": True, "provider": "yahoo_finance", "ecb_fx_enabled": True, "portfolio_symbols_enabled": False},
            fx_adapter=fx, equity_adapter=adapter, now=now,
        )
        self.assertEqual(res_fx["status"], "ready")
        self.assertEqual(res_fx["fx_status"], "fetched")
        self.assertEqual(res_fx["symbols_updated"], 0)
        self.assertEqual(tickers["GOOG"].calls, 0)

        # Opt-in portfolio symbols -> fetches GOOG once (deduped across 2 accounts) and GOOGL once
        cfg = save_market_config(self.store.path, {
            "enabled": True, "provider": "yahoo_finance", "ecb_fx_enabled": True,
            "portfolio_symbols_enabled": True, "include_intraday": True, "include_metadata": True,
        })
        res1 = sync_market_data(self.store, cache=self.cache, config=cfg, fx_adapter=fx, equity_adapter=adapter, now=now)
        self.assertEqual(res1["status"], "ready")
        self.assertEqual(res1["symbols_updated"], 2)
        self.assertEqual(res1["symbols_failed"], 0)
        self.assertIsNotNone(self.cache.get_quote("GOOG"))
        self.assertIsNotNone(self.cache.get_metadata("GOOG"))

        # Immediate second sync within freshness TTL hits cache without refetching!
        calls_before = tickers["GOOG"].calls
        res2 = sync_market_data(
            self.store, cache=self.cache, config=cfg, fx_adapter=fx, equity_adapter=adapter,
            now=now + timedelta(minutes=2),
        )
        self.assertEqual(res2["symbols_cached"], 2)
        self.assertEqual(res2["symbols_updated"], 0)
        self.assertEqual(tickers["GOOG"].calls, calls_before)

        # Rate-limit on provider yields graceful partial_rate_limited without raising
        bad_tickers = {"GOOG": FakeTicker("GOOG", fail_code="429"), "GOOGL": FakeTicker("GOOGL")}
        bad_cache = MarketDataCache(self.root / "rate_limited.sqlite3")
        bad_adapter = YahooFinanceMarketAdapter(bad_cache, ticker_factory=bad_tickers.__getitem__, max_retries=0, sleep=lambda _: None)
        res_rl = sync_market_data(
            self.store, cache=bad_cache, config=cfg, fx_adapter=fx, equity_adapter=bad_adapter, now=now,
        )
        self.assertEqual(res_rl["status"], "partial_rate_limited")
        self.assertIn("symbol:market_quota_exhausted", res_rl["errors"])
