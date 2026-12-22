"""Bounded, opt-in market-data synchronization and caching across portfolios.

Privacy and data-rights guarantees:
- Portfolio-derived symbol queries are **disabled by default** and require explicit owner opt-in
  (``enabled=True`` and ``portfolio_symbols_enabled=True``) in local ``market_config.json``.
- Never transmits account balances, share quantities, cost basis, account IDs, or credentials.
- Deduplicates verified instruments across all connected portfolios and uses ``fetch_coverage``
  and freshness thresholds to avoid redundant downloads.
- Market-data failures never block or degrade Trading 212 portfolio tracking.
"""

from datetime import UTC, date, datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import mkstemp

from .instruments import describe_listing
from .live_analytics import holding_canonical_key
from .market_calendar import canonical_exchange
from .market_data import EcbFxAdapter, EodhdMarketAdapter, MarketDataCache, MarketDataError, market_cache_path
from .paths import external_path
from .yahoo_finance import YahooFinanceMarketAdapter, yahoo_symbol_for_listing


PROVIDERS = frozenset({"none", "ecb_only", "yahoo_finance", "eodhd"})
DEFAULT_CONFIG = {
    "schema_version": 1,
    "enabled": False,
    "provider": "ecb_only",
    "ecb_fx_enabled": True,
    "portfolio_symbols_enabled": False,
    "include_intraday": False,
    "include_metadata": True,
    "quote_freshness_minutes": 15,
    "metadata_freshness_days": 7,
    "lookback_days": 400,
    "max_symbols_per_run": 40,
}


def market_config_path(private_db_path):
    """Return the local market-data settings file path beside accounts.sqlite3."""
    return external_path(Path(private_db_path).expanduser()).with_name("market_config.json")


def _validated_config(raw):
    if not isinstance(raw, dict):
        raise ValueError("Invalid market-data configuration.")
    cfg = dict(DEFAULT_CONFIG)
    provider = str(raw.get("provider", cfg["provider"])).strip().lower()
    if provider not in PROVIDERS:
        raise ValueError("Unsupported market-data provider.")
    cfg["provider"] = provider
    for key in ("enabled", "ecb_fx_enabled", "portfolio_symbols_enabled", "include_intraday", "include_metadata"):
        if key in raw:
            if type(raw[key]) is not bool:
                raise ValueError(f"Invalid boolean setting: {key}")
            cfg[key] = raw[key]
    for key, low, high in (
        ("quote_freshness_minutes", 1, 1440),
        ("metadata_freshness_days", 1, 90),
        ("lookback_days", 7, 3650),
        ("max_symbols_per_run", 1, 200),
    ):
        if key in raw:
            val = raw[key]
            if type(val) is not int or not low <= val <= high:
                raise ValueError(f"Out-of-range integer setting: {key}")
            cfg[key] = val
    return cfg


def load_market_config(private_db_path):
    """Load local market-data sync settings, returning safe disabled defaults if absent."""
    path = market_config_path(private_db_path)
    if not path.exists():
        return dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _validated_config(raw)
    except (OSError, ValueError):
        return dict(DEFAULT_CONFIG)


def save_market_config(private_db_path, config):
    """Atomically write validated local market-data preferences (no secrets stored)."""
    validated = _validated_config(config)
    path = market_config_path(private_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = mkstemp(prefix=".market_config.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(validated, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return validated


def _eodhd_symbol_for_listing(record):
    identity = describe_listing(record)
    if not identity or identity.get("status") != "verified" or identity.get("listing") is None:
        return None
    listing = identity["listing"]
    exch = canonical_exchange(listing.exchange, quote_currency=listing.currency)
    if exch in {"NASDAQ", "NYSE", "US"}:
        return f"{listing.ticker}.US"
    if exch == "LSE":
        return f"{listing.ticker}.LSE"
    return None


def collect_sync_targets(store, *, account_ids=None, provider="yahoo_finance"):
    """Collect deduplicated public verified symbols and FX currencies across selected portfolios.

    Returns ONLY public instrument keys/symbols and currency codes — zero balances,
    quantities, cost bases, or account identifiers.
    """
    accounts = store.portfolio(None)["accounts"]
    if account_ids:
        allowed = set(account_ids)
        accounts = [acc for acc in accounts if acc["id"] in allowed]

    symbols = {}
    currencies = set()
    account_currencies = set()
    earliest_dates = []
    skipped_unresolved = []

    for acc in accounts:
        snap = acc.get("snapshot")
        if not snap:
            continue
        acc_ccy = snap.get("currency")
        if acc_ccy:
            account_currencies.add(acc_ccy)
        if snap.get("observed_at"):
            earliest_dates.append(snap["observed_at"][:10])
        # Check saved snapshot history & orders for earliest date and historical held instruments
        try:
            history = store.history(acc["id"], limit=100, through_revision=snap["revision"])
            for mark in history:
                if mark.get("observed_at"):
                    earliest_dates.append(mark["observed_at"][:10])
        except Exception:
            pass

        candidates = list(snap.get("holdings", ()))
        try:
            orders = store.activity(acc["id"], limit=1000, through_revision=snap["revision"], stream="orders")
            for order in orders:
                if order.get("occurred_at"):
                    earliest_dates.append(order["occurred_at"][:10])
                candidates.append(order)
        except Exception:
            pass

        for item in candidates:
            quote_ccy = item.get("quote_currency")
            if quote_ccy:
                major = "GBP" if quote_ccy in {"GBp", "GBX"} else quote_ccy
                currencies.add(major)
            identity = describe_listing(item)
            if not identity or identity.get("status") != "verified":
                label = item.get("ticker") or item.get("listing_id") or "unknown"
                if label not in skipped_unresolved:
                    skipped_unresolved.append(label)
                continue
            listing = identity["listing"]
            provider_sym = (
                yahoo_symbol_for_listing(item)
                if provider == "yahoo_finance"
                else _eodhd_symbol_for_listing(item)
            )
            if not provider_sym:
                continue
            # Use canonical listing_id if present so cache lookups match both listing_id and verified ticker
            listing_key = item.get("listing_id") or listing.ticker
            dedupe_key = holding_canonical_key(item, identity)
            if dedupe_key not in symbols:
                symbols[dedupe_key] = {
                    "dedupe_key": dedupe_key,
                    "listing_keys": [listing_key],
                    "provider_symbol": provider_sym,
                    "verified_ticker": listing.ticker,
                    "quote_currency": quote_ccy or listing.currency,
                    "exchange": canonical_exchange(listing.exchange, quote_currency=quote_ccy or listing.currency),
                }
            elif listing_key not in symbols[dedupe_key]["listing_keys"]:
                symbols[dedupe_key]["listing_keys"].append(listing_key)

    target_currency = next(iter(account_currencies)) if len(account_currencies) == 1 else "GBP"
    fx_currencies = sorted(c for c in currencies if c != target_currency)
    earliest_date = min(earliest_dates) if earliest_dates else None
    return {
        "symbols": list(symbols.values()),
        "fx_currencies": fx_currencies,
        "target_currency": target_currency,
        "earliest_date": earliest_date,
        "skipped_unresolved_count": len(skipped_unresolved),
    }


def _is_fresh(observed_at, now_utc, max_age):
    if not observed_at:
        return False
    try:
        obs = datetime.fromisoformat(observed_at)
        if obs.tzinfo is None:
            obs = obs.replace(tzinfo=UTC)
        return (now_utc - obs) < max_age
    except ValueError:
        return False


def sync_market_data(store, *, cache=None, config=None, fx_adapter=None, equity_adapter=None,
                     account_ids=None, now=None, eodhd_token=None):
    """Run one bounded, incremental, cache-aware market-data sync pass.

    Never throws on provider failures — returns structured status & categorical error counts
    so Trading 212 portfolio tracking continues unaffected.
    """
    now_utc = now if now is not None else datetime.now(UTC)
    cfg = _validated_config(config) if config is not None else load_market_config(store.path)
    if not cfg["enabled"] or cfg["provider"] == "none":
        return {
            "status": "disabled",
            "provider": cfg["provider"],
            "fx_status": "skipped",
            "symbols_total": 0,
            "symbols_updated": 0,
            "symbols_cached": 0,
            "symbols_failed": 0,
            "symbols_skipped_unresolved": 0,
            "errors": [],
        }

    cache = cache if cache is not None else MarketDataCache(market_cache_path(store.path))
    provider = cfg["provider"]
    targets = collect_sync_targets(store, account_ids=account_ids, provider=provider)

    end_day = now_utc.date().isoformat()
    default_start = (now_utc.date() - timedelta(days=cfg["lookback_days"])).isoformat()
    if targets["earliest_date"]:
        # Pull a 7-day buffer before the earliest portfolio observation/order so prev close is covered
        buffered = (date.fromisoformat(targets["earliest_date"]) - timedelta(days=7)).isoformat()
        start_day = min(buffered, default_start)
    else:
        start_day = default_start

    errors = []
    fx_status = "skipped"
    if cfg["ecb_fx_enabled"] and targets["fx_currencies"]:
        try:
            fx = fx_adapter if fx_adapter is not None else EcbFxAdapter(cache)
            fx_res = fx.sync_rates(
                targets["fx_currencies"], start_day, end_day, target_currency=targets["target_currency"],
            )
            fx_status = fx_res.get("status", "fetched")
        except MarketDataError as err:
            fx_status = "failed"
            errors.append(f"fx:{err}")
        except Exception:
            fx_status = "failed"
            errors.append("fx:unexpected_error")

    # Equity & ETF provider sync ONLY when explicitly opted-in for portfolio-derived symbols
    symbols_total = len(targets["symbols"])
    symbols_updated = 0
    symbols_cached = 0
    symbols_failed = 0
    rate_limited = False

    if provider in {"yahoo_finance", "eodhd"} and cfg["portfolio_symbols_enabled"] and symbols_total > 0:
        adapter = equity_adapter
        if adapter is None:
            if provider == "yahoo_finance":
                adapter = YahooFinanceMarketAdapter(cache)
            elif provider == "eodhd":
                token = eodhd_token or os.environ.get("INVESTING_OS_EODHD_TOKEN")
                if token:
                    adapter = EodhdMarketAdapter(cache, token)
                else:
                    errors.append("equity:missing_market_api_token")

        if adapter is not None:
            quote_ttl = timedelta(minutes=cfg["quote_freshness_minutes"])
            meta_ttl = timedelta(days=cfg["metadata_freshness_days"])
            for target in targets["symbols"][: cfg["max_symbols_per_run"]]:
                # Store under verified ticker (lookup key checked by both daily_analytics & live_reconstruction)
                cache_key = target["verified_ticker"]
                sym = target["provider_symbol"]
                ccy = target["quote_currency"]
                exch = target["exchange"]
                try:
                    did_fetch = False
                    daily_res = adapter.sync_daily_prices(
                        cache_key, sym, start_day, end_day, quote_currency=ccy, exchange=exch,
                    )
                    if daily_res.get("status") == "fetched":
                        did_fetch = True
                    if hasattr(adapter, "sync_splits") and provider == "eodhd":
                        split_res = adapter.sync_splits(cache_key, sym, start_day, end_day)
                        if split_res.get("status") == "fetched":
                            did_fetch = True

                    existing_quote = cache.get_quote(cache_key, source=adapter.provider)
                    quote_cov = cache.coverage(adapter.provider, f"quote:{cache_key}:{sym}")
                    quote_fresh = (
                        (existing_quote and _is_fresh(existing_quote.get("observed_at"), now_utc, quote_ttl))
                        or (quote_cov and _is_fresh(quote_cov.get("last_fetched_at"), now_utc, quote_ttl))
                    )
                    if not quote_fresh:
                        if hasattr(adapter, "fetch_quote"):
                            adapter.fetch_quote(cache_key, sym, quote_currency=ccy, exchange=exch)
                            cache.record_coverage(
                                adapter.provider, f"quote:{cache_key}:{sym}", end_day, end_day,
                                status="ready", note=f"quote:{sym}",
                            )
                            did_fetch = True

                    if cfg["include_intraday"] and hasattr(adapter, "sync_intraday_prices"):
                        existing_intra = cache.intraday_prices(cache_key, session_date=end_day)
                        latest_intra_ts = existing_intra[-1]["observed_at"] if existing_intra else None
                        intra_cov = cache.coverage(adapter.provider, f"intraday:{cache_key}:{sym}")
                        intra_fresh = (
                            _is_fresh(latest_intra_ts, now_utc, quote_ttl)
                            or (intra_cov and _is_fresh(intra_cov.get("last_fetched_at"), now_utc, quote_ttl))
                        )
                        if not intra_fresh:
                            intra_res = adapter.sync_intraday_prices(
                                cache_key, sym, period="1d", interval="5m", quote_currency=ccy, exchange=exch,
                            )
                            cache.record_coverage(
                                adapter.provider, f"intraday:{cache_key}:{sym}", end_day, end_day,
                                status="ready", note=f"intraday:{sym}",
                            )
                            if intra_res.get("status") == "fetched":
                                did_fetch = True

                    if cfg["include_metadata"] and hasattr(adapter, "fetch_metadata"):
                        existing_meta = cache.get_metadata(cache_key, source=adapter.provider)
                        if not (existing_meta and _is_fresh(existing_meta.get("observed_at"), now_utc, meta_ttl)):
                            adapter.fetch_metadata(cache_key, sym, quote_currency=ccy, exchange=exch)
                            did_fetch = True

                    if did_fetch:
                        symbols_updated += 1
                    else:
                        symbols_cached += 1
                except MarketDataError as err:
                    symbols_failed += 1
                    code = str(err)
                    errors.append(f"symbol:{code}")
                    if code in {"market_quota_exhausted", "yfinance_not_installed", "market_authorization_failed"}:
                        rate_limited = code == "market_quota_exhausted"
                        break
                except Exception:
                    symbols_failed += 1
                    errors.append("symbol:unexpected_error")

    overall_status = "ready"
    if rate_limited:
        overall_status = "partial_rate_limited"
    elif errors and (symbols_updated > 0 or symbols_cached > 0 or fx_status in {"fetched", "cached"}):
        overall_status = "partial"
    elif errors:
        overall_status = "failed"

    return {
        "status": overall_status,
        "provider": provider,
        "fx_status": fx_status,
        "symbols_total": symbols_total,
        "symbols_updated": symbols_updated,
        "symbols_cached": symbols_cached,
        "symbols_failed": symbols_failed,
        "symbols_skipped_unresolved": targets["skipped_unresolved_count"],
        "errors": errors[:10],
    }
