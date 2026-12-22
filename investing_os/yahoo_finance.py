"""Optional Yahoo Finance (yfinance) market-data adapter with strict split/currency provenance.

IMPORTANT DATA-USE NOTICE:
Yahoo Finance does not offer an official public API; ``yfinance`` is an unofficial community
library accessing Yahoo Finance's public web endpoints. Yahoo's Terms of Service restrict
unauthorized automated collection and redistribution. This adapter is therefore **disabled by
default** and must only be activated by the local owner where the intended use is permitted.
It never transmits account balances, quantities, cost basis, account identifiers, or credentials.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import math
import time as _time

from .instruments import describe_listing
from .market_calendar import canonical_exchange
from .market_data import MarketDataError, SYMBOL_PATTERN


YAHOO_EXCHANGE_MAP = {
    "NMS": "NASDAQ",
    "NGM": "NASDAQ",
    "NCM": "NASDAQ",
    "NAS": "NASDAQ",
    "NASDAQ": "NASDAQ",
    "NYQ": "NYSE",
    "NYSE": "NYSE",
    "ASE": "NYSE",
    "PCX": "NYSE",
    "BTS": "NYSE",
    "LSE": "LSE",
    "LON": "LSE",
    "IOB": "LSE",
}

INTERVAL_MINUTES = {
    "1m": 1,
    "2m": 2,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "1h": 60,
}

# Verified Trading 212 listing symbol overrides (exact ticker + ISIN + quote currency -> Yahoo symbol)
VERIFIED_YAHOO_SYMBOLS = {
    ("GOOG_US_EQ", "US02079K1079", "USD"): "GOOG",
    ("GOOGL_US_EQ", "US02079K3059", "USD"): "GOOGL",
    ("AVGO_US_EQ", "US11135F1012", "USD"): "AVGO",
    ("GRAB_US_EQ", "KYG4124C1096", "USD"): "GRAB",
    ("RKLB_US_EQ", "US7731211089", "USD"): "RKLB",
}


def yahoo_symbol_for_listing(record):
    """Map a verified broker listing to its exact Yahoo Finance symbol without guessing.

    Returns None for unverified or ambiguous listings so distinct share classes,
    cross-listed venues, and historical tickers are never conflated.
    """
    if not isinstance(record, dict):
        return None
    ticker = record.get("ticker")
    isin = record.get("isin")
    quote_ccy = record.get("quote_currency")
    direct = VERIFIED_YAHOO_SYMBOLS.get((ticker, isin, quote_ccy))
    if direct:
        return direct
    identity = describe_listing(record)
    if not identity or identity.get("status") != "verified":
        return None
    listing = identity.get("listing")
    if listing is None:
        return None
    exch = canonical_exchange(listing.exchange, quote_currency=listing.currency)
    clean_ticker = listing.ticker.replace(".", "-") if exch in {"NASDAQ", "NYSE", "US"} else listing.ticker
    if exch == "LSE":
        return clean_ticker if clean_ticker.endswith(".L") else f"{clean_ticker}.L"
    if exch in {"NASDAQ", "NYSE", "US"}:
        return clean_ticker
    return None


def _clean_decimal(value):
    """Convert a scalar (float, int, Decimal, numpy scalar) to finite Decimal or None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _normalize_yahoo_currency(raw_currency, expected_currency=None):
    """Normalize Yahoo currency strings while preserving GBp/GBX vs GBP distinction."""
    if not raw_currency or not isinstance(raw_currency, str):
        return expected_currency
    cleaned = raw_currency.strip()
    if cleaned in {"GBp", "GBX", "GBx"}:
        unit = "GBp"
    else:
        unit = cleaned.upper()
    if expected_currency:
        exp_pence = expected_currency in {"GBp", "GBX"}
        got_pence = unit in {"GBp", "GBX"}
        exp_major = "GBP" if exp_pence else expected_currency.upper()
        got_major = "GBP" if got_pence else unit.upper()
        if exp_pence != got_pence or exp_major != got_major:
            raise MarketDataError("quote_currency_mismatch")
    return unit


def _normalize_yahoo_exchange(raw_exchange, quote_currency=None):
    if isinstance(raw_exchange, str) and raw_exchange.strip():
        mapped = YAHOO_EXCHANGE_MAP.get(raw_exchange.strip().upper())
        if mapped:
            return mapped
    return canonical_exchange(raw_exchange, quote_currency=quote_currency)


def _split_ratio_parts(raw_ratio):
    """Convert a positive split float/Decimal (e.g. 4.0, 0.1, 1.5) to exact rational (num, den)."""
    dec = _clean_decimal(raw_ratio)
    if dec is None or dec <= 0 or dec == 1:
        return None
    frac = Fraction(dec).limit_denominator(1000)
    if frac.numerator <= 0 or frac.denominator <= 0:
        return None
    return str(frac.numerator), str(frac.denominator)


def _row_timestamp_utc(raw_index):
    """Convert a pandas Timestamp, datetime, date, or ISO string to (iso_date, utc_iso_timestamp)."""
    if hasattr(raw_index, "to_pydatetime"):
        dt = raw_index.to_pydatetime()
    elif isinstance(raw_index, datetime):
        dt = raw_index
    elif isinstance(raw_index, date):
        return raw_index.isoformat(), f"{raw_index.isoformat()}T00:00:00+00:00"
    elif isinstance(raw_index, str):
        if len(raw_index) == 10:
            day = date.fromisoformat(raw_index).isoformat()
            return day, f"{day}T00:00:00+00:00"
        dt = datetime.fromisoformat(raw_index.replace("Z", "+00:00"))
    else:
        raise MarketDataError("invalid_market_date")
    if dt.tzinfo is None:
        dt_utc = dt.replace(tzinfo=UTC)
    else:
        dt_utc = dt.astimezone(UTC)
    return dt.date().isoformat(), dt_utc.isoformat(timespec="seconds")


def _iter_history_records(frame):
    """Normalize either a pandas DataFrame or a list[dict] (mocked tests) into (timestamp, dict) pairs."""
    if frame is None:
        return []
    if isinstance(frame, list):
        records = []
        for item in frame:
            if not isinstance(item, dict):
                continue
            ts = item.get("Date") or item.get("Datetime") or item.get("date") or item.get("timestamp")
            if ts is not None:
                records.append((ts, item))
        return records
    # pandas DataFrame duck-typing without importing pandas directly
    if hasattr(frame, "empty") and hasattr(frame, "iterrows"):
        if frame.empty:
            return []
        return [(idx, row.to_dict()) for idx, row in frame.iterrows()]
    raise MarketDataError("invalid_market_schema")


def _default_ticker_factory(symbol):
    try:
        import yfinance as yf
    except ModuleNotFoundError:
        raise MarketDataError("yfinance_not_installed") from None
    return yf.Ticker(symbol)


def _classify_provider_error(exc):
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "ratelimit" in name or "429" in text or "too many requests" in text:
        return "market_quota_exhausted"
    if "timeout" in name or "timeout" in text or "connection" in name or "connection" in text:
        return "market_transport_failed"
    return "market_provider_error"


class YahooFinanceMarketAdapter:
    """Modular, optional Yahoo Finance adapter compatible with MarketDataCache.

    Key data-quality guarantees:
    - Calls ``history(..., auto_adjust=False, actions=True)`` and explicitly stores daily closes
      as ``adjustment_convention="split_adjusted"`` (never mislabelling them as raw unadjusted,
      because Yahoo's chart endpoint split-adjusts OHLC even when ``auto_adjust=False``).
    - Persists exact rational stock-split ratios into ``corporate_action`` and cash dividends
      into ``dividend_action`` from the same bounded request.
    - Preserves ``GBp``/``GBX`` vs ``GBP`` unit distinctions and rejects 100x currency mismatches.
    - Flags quotes ``is_delayed=True`` so delayed quotes are never misrepresented as real-time.
    - Uses ``fetch_coverage`` / ``missing_windows`` to avoid duplicate historical downloads.
    """

    provider = "yahoo_finance"

    def __init__(self, cache, *, ticker_factory=_default_ticker_factory, max_retries=2,
                 retry_backoff_seconds=1.5, sleep=_time.sleep):
        self.cache = cache
        self._ticker_factory = ticker_factory
        self._max_retries = max(0, int(max_retries))
        self._retry_backoff = float(retry_backoff_seconds)
        self._sleep = sleep

    @staticmethod
    def _checked_symbol(symbol):
        if not isinstance(symbol, str) or not SYMBOL_PATTERN.fullmatch(symbol.strip()):
            raise MarketDataError("invalid_provider_symbol")
        return symbol.strip()

    def _call_with_retry(self, fn):
        last_code = "market_provider_error"
        for attempt in range(self._max_retries + 1):
            try:
                return fn()
            except MarketDataError:
                raise
            except Exception as exc:
                last_code = _classify_provider_error(exc)
                if attempt < self._max_retries and last_code in {"market_quota_exhausted", "market_transport_failed"}:
                    self._sleep(self._retry_backoff * (2 ** attempt))
                    continue
                raise MarketDataError(last_code) from None
        raise MarketDataError(last_code)

    def _ticker_meta(self, ticker_obj, expected_currency=None, expected_exchange=None):
        """Read currency and exchange defensively from fast_info or info."""
        raw_ccy = None
        raw_exch = None
        fast = getattr(ticker_obj, "fast_info", None)
        if fast is not None:
            try:
                raw_ccy = fast.get("currency") if hasattr(fast, "get") else getattr(fast, "currency", None)
                raw_exch = fast.get("exchange") if hasattr(fast, "get") else getattr(fast, "exchange", None)
            except Exception:
                pass
        if not raw_ccy or not raw_exch:
            info = getattr(ticker_obj, "info", None)
            if isinstance(info, dict):
                raw_ccy = raw_ccy or info.get("currency")
                raw_exch = raw_exch or info.get("exchange")
        quote_ccy = _normalize_yahoo_currency(raw_ccy, expected_currency=expected_currency)
        if not quote_ccy:
            raise MarketDataError("missing_quote_currency")
        exchange = _normalize_yahoo_exchange(raw_exch or expected_exchange, quote_currency=quote_ccy)
        return quote_ccy, exchange

    def sync_daily_prices(self, listing_key, provider_symbol, start_date, end_date, *,
                          quote_currency=None, exchange=None):
        """Incrementally sync split-adjusted daily bars, splits, and dividends for uncached windows."""
        symbol = self._checked_symbol(provider_symbol)
        resource_key = f"eod:{listing_key}:{symbol}"
        windows = self.cache.missing_windows(self.provider, resource_key, start_date, end_date)
        if not windows:
            return {"status": "cached", "fetched_windows": 0, "stored_rows": 0, "stored_splits": 0, "stored_dividends": 0}

        ticker_obj = self._call_with_retry(lambda: self._ticker_factory(symbol))
        resolved_ccy, resolved_exch = self._ticker_meta(
            ticker_obj, expected_currency=quote_currency, expected_exchange=exchange,
        )

        stored_rows = 0
        stored_splits = 0
        stored_divs = 0
        now_iso = datetime.now(UTC).isoformat(timespec="seconds")

        for win_start, win_end in windows:
            # Yahoo Finance `end` is exclusive; add one day so end_date is included
            exclusive_end = (date.fromisoformat(win_end) + timedelta(days=1)).isoformat()
            frame = self._call_with_retry(
                lambda ws=win_start, we=exclusive_end: ticker_obj.history(
                    start=ws, end=we, interval="1d", auto_adjust=False, actions=True,
                )
            )
            records = _iter_history_records(frame)
            price_rows = []
            split_rows = []
            div_rows = []
            for raw_ts, item in records:
                try:
                    day_str, _ = _row_timestamp_utc(raw_ts)
                except (ValueError, MarketDataError):
                    continue
                if day_str < win_start or day_str > win_end:
                    continue
                close_dec = _clean_decimal(item.get("Close"))
                if close_dec is not None and close_dec > 0:
                    adj_dec = _clean_decimal(item.get("Adj Close"))
                    price_rows.append({
                        "listing_key": listing_key,
                        "session_date": day_str,
                        "source": self.provider,
                        "quote_currency": resolved_ccy,
                        "exchange": resolved_exch,
                        # Explicit: Yahoo auto_adjust=False OHLC is split-adjusted, NOT raw as-traded!
                        "adjustment_convention": "split_adjusted",
                        "open": _clean_decimal(item.get("Open")),
                        "high": _clean_decimal(item.get("High")),
                        "low": _clean_decimal(item.get("Low")),
                        "close": close_dec,
                        "adjusted_close": adj_dec if (adj_dec is not None and adj_dec > 0) else None,
                        "volume": _clean_decimal(item.get("Volume")),
                        "observed_at": now_iso,
                        "coverage_note": f"yahoo_finance:{symbol}:split_adjusted_as_of={now_iso[:10]}",
                    })
                split_parts = _split_ratio_parts(item.get("Stock Splits"))
                if split_parts is not None:
                    split_rows.append({
                        "listing_key": listing_key,
                        "effective_date": day_str,
                        "action_type": "split",
                        "ratio_numerator": split_parts[0],
                        "ratio_denominator": split_parts[1],
                        "source": self.provider,
                        "observed_at": now_iso,
                        "note": f"yahoo_finance:{symbol}",
                    })
                div_dec = _clean_decimal(item.get("Dividends"))
                if div_dec is not None and div_dec > 0:
                    div_rows.append({
                        "listing_key": listing_key,
                        "ex_date": day_str,
                        "amount": div_dec,
                        "currency": resolved_ccy,
                        "source": self.provider,
                        "observed_at": now_iso,
                        "note": f"yahoo_finance:{symbol}",
                    })

            stored_rows += self.cache.put_daily_prices(price_rows)
            stored_splits += self.cache.put_corporate_actions(split_rows)
            stored_divs += self.cache.put_dividends(div_rows)
            self.cache.record_coverage(
                self.provider, resource_key, win_start, win_end,
                status="ready" if price_rows else "empty",
                note=f"yahoo_finance:{symbol}:rows={len(price_rows)}",
            )

        return {
            "status": "fetched" if stored_rows else "empty",
            "fetched_windows": len(windows),
            "stored_rows": stored_rows,
            "stored_splits": stored_splits,
            "stored_dividends": stored_divs,
        }

    def sync_intraday_prices(self, listing_key, provider_symbol, *, period="1d", interval="5m",
                             quote_currency=None, exchange=None):
        """Fetch recent genuine intraday bars (never fabricating points if unavailable)."""
        symbol = self._checked_symbol(provider_symbol)
        if interval not in INTERVAL_MINUTES:
            raise MarketDataError("unsupported_intraday_interval")
        ticker_obj = self._call_with_retry(lambda: self._ticker_factory(symbol))
        resolved_ccy, resolved_exch = self._ticker_meta(
            ticker_obj, expected_currency=quote_currency, expected_exchange=exchange,
        )
        frame = self._call_with_retry(
            lambda: ticker_obj.history(period=period, interval=interval, auto_adjust=False, actions=False)
        )
        records = _iter_history_records(frame)
        rows = []
        for raw_ts, item in records:
            try:
                _, utc_iso = _row_timestamp_utc(raw_ts)
            except (ValueError, MarketDataError):
                continue
            price_dec = _clean_decimal(item.get("Close"))
            if price_dec is None or price_dec <= 0:
                continue
            rows.append({
                "listing_key": listing_key,
                "observed_at": utc_iso,
                "source": self.provider,
                "quote_currency": resolved_ccy,
                "exchange": resolved_exch,
                "price": price_dec,
                "interval_minutes": INTERVAL_MINUTES[interval],
                "coverage_note": f"yahoo_finance:{symbol}:{interval}",
            })
        stored = self.cache.put_intraday_prices(rows)
        return {"status": "fetched" if stored else "empty", "stored_rows": stored}

    def fetch_quote(self, listing_key, provider_symbol, *, quote_currency=None, exchange=None):
        """Fetch latest available price and previous regular-session close (explicitly marked delayed)."""
        symbol = self._checked_symbol(provider_symbol)
        ticker_obj = self._call_with_retry(lambda: self._ticker_factory(symbol))
        resolved_ccy, resolved_exch = self._ticker_meta(
            ticker_obj, expected_currency=quote_currency, expected_exchange=exchange,
        )
        fast = getattr(ticker_obj, "fast_info", None)
        info = getattr(ticker_obj, "info", None) if isinstance(getattr(ticker_obj, "info", None), dict) else {}

        def _get_val(fast_key, info_key):
            val = None
            if fast is not None:
                try:
                    val = fast.get(fast_key) if hasattr(fast, "get") else getattr(fast, fast_key, None)
                except Exception:
                    val = None
            if val is None and info:
                val = info.get(info_key)
            return _clean_decimal(val)

        latest = _get_val("last_price", "regularMarketPrice")
        prev_close = _get_val("regular_market_previous_close", "regularMarketPreviousClose")
        if prev_close is None:
            prev_close = _get_val("previous_close", "previousClose")
        if latest is None and prev_close is None:
            raise MarketDataError("empty_market_response")

        raw_ts = info.get("regularMarketTime") if info else None
        if isinstance(raw_ts, (int, float)) and raw_ts > 0:
            obs_dt = datetime.fromtimestamp(int(raw_ts), tz=UTC)
            observed_at = obs_dt.isoformat(timespec="seconds")
            session_date = obs_dt.date().isoformat()
        else:
            now_dt = datetime.now(UTC)
            observed_at = now_dt.isoformat(timespec="seconds")
            session_date = now_dt.date().isoformat()

        delay_min = info.get("exchangeDataDelayedBy") if info else None
        if not isinstance(delay_min, int) or delay_min < 0:
            delay_min = 15

        self.cache.put_quote({
            "listing_key": listing_key,
            "source": self.provider,
            "observed_at": observed_at,
            "quote_currency": resolved_ccy,
            "exchange": resolved_exch,
            "latest_price": latest if (latest is not None and latest > 0) else None,
            "previous_close": prev_close if (prev_close is not None and prev_close > 0) else None,
            "session_date": session_date,
            "freshness": f"delayed_{delay_min}m" if delay_min > 0 else "yahoo_observed",
            "is_delayed": True,
            "delay_minutes": delay_min,
            "coverage_note": f"yahoo_finance:{symbol}",
        })
        return self.cache.get_quote(listing_key, source=self.provider)

    def fetch_metadata(self, listing_key, provider_symbol, *, quote_currency=None, exchange=None):
        """Fetch optional public company/ETF metadata into the local market cache."""
        symbol = self._checked_symbol(provider_symbol)
        ticker_obj = self._call_with_retry(lambda: self._ticker_factory(symbol))
        info = self._call_with_retry(lambda: getattr(ticker_obj, "info", None))
        if not isinstance(info, dict) or not info:
            raise MarketDataError("empty_market_response")
        resolved_ccy = _normalize_yahoo_currency(info.get("currency"), expected_currency=quote_currency)
        resolved_exch = _normalize_yahoo_exchange(info.get("exchange") or exchange, quote_currency=resolved_ccy)
        self.cache.put_metadata({
            "listing_key": listing_key,
            "source": self.provider,
            "provider_symbol": symbol,
            "name": info.get("longName") or info.get("shortName"),
            "exchange": resolved_exch,
            "quote_currency": resolved_ccy,
            "asset_type": info.get("quoteType"),
            "sector": info.get("sector"),
            "industry": info.get("industry"),
            "country": info.get("country"),
            "market_cap": _clean_decimal(info.get("marketCap")),
            "fifty_two_week_high": _clean_decimal(info.get("fiftyTwoWeekHigh")),
            "fifty_two_week_low": _clean_decimal(info.get("fiftyTwoWeekLow")),
            "dividend_yield": _clean_decimal(info.get("dividendYield")),
            "pe_ratio": _clean_decimal(info.get("trailingPE")),
            "summary": info.get("longBusinessSummary"),
        })
        return self.cache.get_metadata(listing_key, source=self.provider)
