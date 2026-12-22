"""Modular market-data cache and bounded provider adapters (ECB FX, EODHD, local bundles)."""

from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request

from .ecb import SOURCE as ECB_SOURCE, read_reference_rates, reference_rate
from .market_calendar import canonical_exchange
from .paths import external_path


APPLICATION_ID = 0x494F534D  # "IOSM"
SCHEMA_VERSION = 2
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
ALLOWED_ORIGINS = frozenset({
    "https://data-api.ecb.europa.eu",
    "https://eodhd.com",
})
CURRENCY_CODE = re.compile(r"[A-Z]{3}")
QUOTE_UNIT = re.compile(r"(?:[A-Z]{3}|GBp|GBX)")
SYMBOL_PATTERN = re.compile(r"[\^A-Za-z0-9._=-]{1,40}")

SCHEMA = (
    """CREATE TABLE daily_price (
        listing_key TEXT NOT NULL,
        session_date TEXT NOT NULL,
        source TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        exchange TEXT NOT NULL,
        adjustment_convention TEXT NOT NULL,
        open TEXT,
        high TEXT,
        low TEXT,
        close TEXT NOT NULL,
        adjusted_close TEXT,
        volume TEXT,
        observed_at TEXT NOT NULL,
        coverage_note TEXT,
        PRIMARY KEY(listing_key, session_date, source)
    ) STRICT""",
    """CREATE INDEX idx_daily_price_lookup
       ON daily_price(listing_key, session_date DESC)""",
    """CREATE TABLE quote_observation (
        listing_key TEXT NOT NULL,
        source TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        exchange TEXT NOT NULL,
        latest_price TEXT,
        previous_close TEXT,
        previous_close_date TEXT,
        session_date TEXT,
        freshness TEXT NOT NULL,
        is_delayed INTEGER NOT NULL DEFAULT 1 CHECK(is_delayed IN (0, 1)),
        delay_minutes INTEGER,
        coverage_note TEXT,
        PRIMARY KEY(listing_key, source)
    ) STRICT""",
    """CREATE TABLE intraday_price (
        listing_key TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        source TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        exchange TEXT NOT NULL,
        price TEXT NOT NULL,
        interval_minutes INTEGER,
        coverage_note TEXT,
        PRIMARY KEY(listing_key, observed_at, source)
    ) STRICT""",
    """CREATE INDEX idx_intraday_lookup
       ON intraday_price(listing_key, observed_at DESC)""",
    """CREATE TABLE corporate_action (
        listing_key TEXT NOT NULL,
        effective_date TEXT NOT NULL,
        action_type TEXT NOT NULL,
        ratio_numerator TEXT NOT NULL,
        ratio_denominator TEXT NOT NULL,
        source TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        note TEXT,
        PRIMARY KEY(listing_key, effective_date, action_type, source)
    ) STRICT""",
    """CREATE TABLE fx_rate (
        source_currency TEXT NOT NULL,
        target_currency TEXT NOT NULL,
        observation_date TEXT NOT NULL,
        source TEXT NOT NULL,
        target_per_source TEXT NOT NULL,
        source_units_per_eur TEXT,
        target_units_per_eur TEXT,
        observed_at TEXT NOT NULL,
        PRIMARY KEY(source_currency, target_currency, observation_date, source)
    ) STRICT""",
    """CREATE INDEX idx_fx_rate_lookup
       ON fx_rate(source_currency, target_currency, observation_date DESC)""",
    """CREATE TABLE fetch_coverage (
        provider TEXT NOT NULL,
        resource_key TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        last_fetched_at TEXT NOT NULL,
        status TEXT NOT NULL,
        note TEXT,
        PRIMARY KEY(provider, resource_key)
    ) STRICT""",
)

V2_MIGRATION = (
    """CREATE TABLE IF NOT EXISTS instrument_metadata (
        listing_key TEXT NOT NULL,
        source TEXT NOT NULL,
        provider_symbol TEXT,
        name TEXT,
        exchange TEXT,
        quote_currency TEXT,
        asset_type TEXT,
        sector TEXT,
        industry TEXT,
        country TEXT,
        market_cap TEXT,
        fifty_two_week_high TEXT,
        fifty_two_week_low TEXT,
        dividend_yield TEXT,
        pe_ratio TEXT,
        summary TEXT,
        observed_at TEXT NOT NULL,
        PRIMARY KEY(listing_key, source)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS dividend_action (
        listing_key TEXT NOT NULL,
        ex_date TEXT NOT NULL,
        amount TEXT NOT NULL,
        currency TEXT NOT NULL,
        source TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        note TEXT,
        PRIMARY KEY(listing_key, ex_date, source)
    ) STRICT""",
    """CREATE INDEX IF NOT EXISTS idx_dividend_action_lookup
       ON dividend_action(listing_key, ex_date DESC)""",
)


class MarketDataError(ValueError):
    """A safe, categorical market-data error without credentials or raw responses."""


def _utc_now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def _iso_date(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise MarketDataError("invalid_market_date")
    return value


def _decimal_str(value, *, positive=False, allow_none=False):
    if value is None:
        if allow_none:
            return None
        raise MarketDataError("missing_numeric_value")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise MarketDataError("invalid_numeric_value") from None
    if not dec.is_finite() or (positive and dec <= 0):
        raise MarketDataError("invalid_numeric_value")
    if dec == 0:
        return "0"
    text = format(dec, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _quote_unit(value):
    if not isinstance(value, str) or not QUOTE_UNIT.fullmatch(value):
        raise MarketDataError("invalid_quote_currency")
    return value


def _currency(value):
    if not isinstance(value, str) or not CURRENCY_CODE.fullmatch(value):
        raise MarketDataError("invalid_currency")
    return value


def market_cache_path(private_db_path):
    """Return the sibling market-data cache SQLite path next to the private account store."""
    return Path(private_db_path).with_name("market_data.sqlite3")


def _default_http_get(url, headers=None, timeout=15):
    """Bounded HTTPS-only GET without redirects to allowlisted market-data origins."""
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if parts.scheme != "https" or origin not in ALLOWED_ORIGINS:
        raise MarketDataError("origin_not_allowed")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            raise MarketDataError("redirect_rejected")

    opener = urllib.request.build_opener(NoRedirect())
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "InvestingOS-MarketData/1.0", **(headers or {})},
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise MarketDataError("response_too_large")
            return status, body.decode("utf-8-sig", errors="strict")
    except MarketDataError:
        raise
    except urllib.error.HTTPError as error:
        return error.code, ""
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError):
        raise MarketDataError("market_transport_failed") from None


def _compatible_schema(database, *, create=False, migrate=False):
    identity = (
        database.execute("PRAGMA application_id").fetchone()[0],
        database.execute("PRAGMA user_version").fetchone()[0],
    )
    if identity == (APPLICATION_ID, SCHEMA_VERSION):
        return
    if identity == (APPLICATION_ID, 1):
        if not migrate:
            return
        for statement in V2_MIGRATION:
            database.execute(statement)
        database.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return
    if create and identity == (0, 0) and not database.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        for statement in (*SCHEMA, *V2_MIGRATION):
            database.execute(statement)
        database.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        database.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return
    raise MarketDataError("unsupported_market_cache")


def _table_exists(database, table_name):
    return database.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone() is not None


class MarketDataCache:
    """Local SQLite cache for daily prices, quotes, intraday bars, corporate actions, and FX."""

    def __init__(self, path):
        self.path = external_path(Path(path).expanduser())

    @contextmanager
    def _database(self, *, write=False, create=False):
        try:
            if create and not self.path.exists():
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(fd)
            mode = "rw" if write else "ro"
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)) as database, database:
                database.row_factory = sqlite3.Row
                database.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                _compatible_schema(database, create=create, migrate=write)
                yield database
        except MarketDataError:
            raise
        except (OSError, sqlite3.Error):
            raise MarketDataError("market_cache_unavailable") from None

    def put_daily_prices(self, rows):
        """Upsert validated daily closing price rows."""
        if not rows:
            return 0
        now = _utc_now()
        with self._database(write=True, create=True) as db:
            count = 0
            for row in rows:
                listing_key = str(row["listing_key"]).strip()
                if not listing_key:
                    raise MarketDataError("invalid_listing_key")
                session_date = _iso_date(row["session_date"])
                source = str(row["source"]).strip()
                quote_currency = _quote_unit(row["quote_currency"])
                exchange = canonical_exchange(row.get("exchange"), quote_currency=quote_currency)
                convention = str(row.get("adjustment_convention") or "raw_unadjusted").strip()
                close = _decimal_str(row["close"], positive=True)
                db.execute(
                    """INSERT INTO daily_price (
                           listing_key, session_date, source, quote_currency, exchange,
                           adjustment_convention, open, high, low, close, adjusted_close,
                           volume, observed_at, coverage_note
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(listing_key, session_date, source) DO UPDATE SET
                           quote_currency = excluded.quote_currency,
                           exchange = excluded.exchange,
                           adjustment_convention = excluded.adjustment_convention,
                           open = excluded.open,
                           high = excluded.high,
                           low = excluded.low,
                           close = excluded.close,
                           adjusted_close = excluded.adjusted_close,
                           volume = excluded.volume,
                           observed_at = excluded.observed_at,
                           coverage_note = excluded.coverage_note""",
                    (
                        listing_key, session_date, source, quote_currency, exchange, convention,
                        _decimal_str(row.get("open"), allow_none=True),
                        _decimal_str(row.get("high"), allow_none=True),
                        _decimal_str(row.get("low"), allow_none=True),
                        close,
                        _decimal_str(row.get("adjusted_close"), positive=True, allow_none=True),
                        _decimal_str(row.get("volume"), allow_none=True),
                        row.get("observed_at") or now,
                        row.get("coverage_note"),
                    ),
                )
                count += 1
            return count

    def daily_prices(self, listing_key, *, start_date=None, end_date=None, source=None):
        """Return cached daily prices sorted ascending by session_date."""
        if not self.path.exists():
            return []
        if start_date is not None:
            _iso_date(start_date)
        if end_date is not None:
            _iso_date(end_date)
        with self._database() as db:
            rows = db.execute(
                """SELECT * FROM daily_price
                   WHERE listing_key = ?
                     AND (? IS NULL OR session_date >= ?)
                     AND (? IS NULL OR session_date <= ?)
                     AND (? IS NULL OR source = ?)
                   ORDER BY session_date ASC, observed_at DESC""",
                (listing_key, start_date, start_date, end_date, end_date, source, source),
            ).fetchall()
        # If multiple sources exist for the same date, keep the most recently observed
        deduped = {}
        for row in rows:
            deduped.setdefault(row["session_date"], dict(row))
        return [deduped[day] for day in sorted(deduped)]

    def latest_close_before(self, listing_key, before_date):
        """Return the latest cached daily close strictly before before_date."""
        if not self.path.exists():
            return None
        _iso_date(before_date)
        with self._database() as db:
            row = db.execute(
                """SELECT * FROM daily_price
                   WHERE listing_key = ? AND session_date < ?
                   ORDER BY session_date DESC, observed_at DESC LIMIT 1""",
                (listing_key, before_date),
            ).fetchone()
            return dict(row) if row else None

    def latest_close_on_or_before(self, listing_key, as_of_date):
        """Return the latest cached daily close on or before as_of_date."""
        if not self.path.exists():
            return None
        _iso_date(as_of_date)
        with self._database() as db:
            row = db.execute(
                """SELECT * FROM daily_price
                   WHERE listing_key = ? AND session_date <= ?
                   ORDER BY session_date DESC, observed_at DESC LIMIT 1""",
                (listing_key, as_of_date),
            ).fetchone()
            return dict(row) if row else None

    def put_quote(self, row):
        """Upsert a latest/previous-close quote observation."""
        now = _utc_now()
        listing_key = str(row["listing_key"]).strip()
        if not listing_key:
            raise MarketDataError("invalid_listing_key")
        source = str(row["source"]).strip()
        quote_currency = _quote_unit(row["quote_currency"])
        exchange = canonical_exchange(row.get("exchange"), quote_currency=quote_currency)
        with self._database(write=True, create=True) as db:
            db.execute(
                """INSERT INTO quote_observation (
                       listing_key, source, observed_at, quote_currency, exchange,
                       latest_price, previous_close, previous_close_date, session_date,
                       freshness, is_delayed, delay_minutes, coverage_note
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(listing_key, source) DO UPDATE SET
                       observed_at = excluded.observed_at,
                       quote_currency = excluded.quote_currency,
                       exchange = excluded.exchange,
                       latest_price = excluded.latest_price,
                       previous_close = excluded.previous_close,
                       previous_close_date = excluded.previous_close_date,
                       session_date = excluded.session_date,
                       freshness = excluded.freshness,
                       is_delayed = excluded.is_delayed,
                       delay_minutes = excluded.delay_minutes,
                       coverage_note = excluded.coverage_note""",
                (
                    listing_key, source, row.get("observed_at") or now, quote_currency, exchange,
                    _decimal_str(row.get("latest_price"), positive=True, allow_none=True),
                    _decimal_str(row.get("previous_close"), positive=True, allow_none=True),
                    _iso_date(row["previous_close_date"]) if row.get("previous_close_date") else None,
                    _iso_date(row["session_date"]) if row.get("session_date") else None,
                    str(row.get("freshness") or "delayed").strip(),
                    1 if row.get("is_delayed", True) else 0,
                    row.get("delay_minutes"),
                    row.get("coverage_note"),
                ),
            )

    def get_quote(self, listing_key, *, source=None):
        """Return the most recently observed quote for listing_key."""
        if not self.path.exists():
            return None
        with self._database() as db:
            row = db.execute(
                """SELECT * FROM quote_observation
                   WHERE listing_key = ? AND (? IS NULL OR source = ?)
                   ORDER BY observed_at DESC LIMIT 1""",
                (listing_key, source, source),
            ).fetchone()
            return dict(row) if row else None

    def put_intraday_prices(self, rows):
        """Upsert real intraday price points."""
        if not rows:
            return 0
        with self._database(write=True, create=True) as db:
            count = 0
            for row in rows:
                listing_key = str(row["listing_key"]).strip()
                source = str(row["source"]).strip()
                quote_currency = _quote_unit(row["quote_currency"])
                exchange = canonical_exchange(row.get("exchange"), quote_currency=quote_currency)
                observed_at = str(row["observed_at"]).strip()
                datetime.fromisoformat(observed_at)
                price = _decimal_str(row["price"], positive=True)
                db.execute(
                    """INSERT INTO intraday_price (
                           listing_key, observed_at, source, quote_currency, exchange,
                           price, interval_minutes, coverage_note
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(listing_key, observed_at, source) DO UPDATE SET
                           price = excluded.price,
                           interval_minutes = excluded.interval_minutes,
                           coverage_note = excluded.coverage_note""",
                    (
                        listing_key, observed_at, source, quote_currency, exchange,
                        price, row.get("interval_minutes"), row.get("coverage_note"),
                    ),
                )
                count += 1
            return count

    def intraday_prices(self, listing_key, *, session_date=None):
        """Return real intraday price points for listing_key, optionally filtered by UTC date."""
        if not self.path.exists():
            return []
        if session_date is not None:
            _iso_date(session_date)
        with self._database() as db:
            rows = db.execute(
                """SELECT * FROM intraday_price
                   WHERE listing_key = ?
                     AND (? IS NULL OR substr(observed_at, 1, 10) = ?)
                   ORDER BY observed_at ASC""",
                (listing_key, session_date, session_date),
            ).fetchall()
            return [dict(row) for row in rows]

    def put_corporate_actions(self, rows):
        """Upsert stock split and corporate action records with exact rational ratios."""
        if not rows:
            return 0
        now = _utc_now()
        with self._database(write=True, create=True) as db:
            count = 0
            for row in rows:
                listing_key = str(row["listing_key"]).strip()
                effective_date = _iso_date(row["effective_date"])
                action_type = str(row.get("action_type") or "split").strip()
                num = _decimal_str(row["ratio_numerator"], positive=True)
                den = _decimal_str(row["ratio_denominator"], positive=True)
                source = str(row["source"]).strip()
                db.execute(
                    """INSERT INTO corporate_action (
                           listing_key, effective_date, action_type,
                           ratio_numerator, ratio_denominator, source, observed_at, note
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(listing_key, effective_date, action_type, source) DO UPDATE SET
                           ratio_numerator = excluded.ratio_numerator,
                           ratio_denominator = excluded.ratio_denominator,
                           observed_at = excluded.observed_at,
                           note = excluded.note""",
                    (listing_key, effective_date, action_type, num, den, source,
                     row.get("observed_at") or now, row.get("note")),
                )
                count += 1
            return count

    def corporate_actions(self, listing_key, *, start_date=None, end_date=None, action_type="split"):
        if not self.path.exists():
            return []
        with self._database() as db:
            rows = db.execute(
                """SELECT * FROM corporate_action
                   WHERE listing_key = ?
                     AND (? IS NULL OR action_type = ?)
                     AND (? IS NULL OR effective_date >= ?)
                     AND (? IS NULL OR effective_date <= ?)
                   ORDER BY effective_date ASC""",
                (listing_key, action_type, action_type, start_date, start_date, end_date, end_date),
            ).fetchall()
            return [dict(row) for row in rows]

    def put_fx_rates(self, rows):
        """Upsert dated FX observations."""
        if not rows:
            return 0
        now = _utc_now()
        with self._database(write=True, create=True) as db:
            count = 0
            for row in rows:
                src = _currency(row["source_currency"])
                tgt = _currency(row["target_currency"])
                obs_date = _iso_date(row["observation_date"])
                rate = _decimal_str(row["target_per_source"], positive=True)
                source = str(row["source"]).strip()
                db.execute(
                    """INSERT INTO fx_rate (
                           source_currency, target_currency, observation_date, source,
                           target_per_source, source_units_per_eur, target_units_per_eur, observed_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(source_currency, target_currency, observation_date, source) DO UPDATE SET
                           target_per_source = excluded.target_per_source,
                           source_units_per_eur = excluded.source_units_per_eur,
                           target_units_per_eur = excluded.target_units_per_eur,
                           observed_at = excluded.observed_at""",
                    (
                        src, tgt, obs_date, source, rate,
                        _decimal_str(row.get("source_units_per_eur"), positive=True, allow_none=True),
                        _decimal_str(row.get("target_units_per_eur"), positive=True, allow_none=True),
                        row.get("observed_at") or now,
                    ),
                )
                count += 1
            return count

    def fx_rate(self, source_currency, target_currency, observation_date, *, carry_backward_days=0):
        """Return an exact-date FX rate, or optionally carry forward the last fixing up to N days."""
        src = _currency("GBP" if source_currency in {"GBp", "GBX"} else source_currency)
        tgt = _currency(target_currency)
        _iso_date(observation_date)
        if src == tgt:
            return {
                "source_currency": src, "target_currency": tgt, "observation_date": observation_date,
                "source": "identity", "target_per_source": "1", "carried_from_date": None,
            }
        if not self.path.exists():
            return None
        earliest = (date.fromisoformat(observation_date) - timedelta(days=carry_backward_days)).isoformat()
        with self._database() as db:
            row = db.execute(
                """SELECT * FROM fx_rate
                   WHERE source_currency = ? AND target_currency = ?
                     AND observation_date <= ? AND observation_date >= ?
                   ORDER BY observation_date DESC, observed_at DESC LIMIT 1""",
                (src, tgt, observation_date, earliest),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["carried_from_date"] = row["observation_date"] if row["observation_date"] != observation_date else None
            return result

    def coverage(self, provider, resource_key):
        if not self.path.exists():
            return None
        with self._database() as db:
            row = db.execute(
                "SELECT * FROM fetch_coverage WHERE provider = ? AND resource_key = ?",
                (provider, resource_key),
            ).fetchone()
            return dict(row) if row else None

    def record_coverage(self, provider, resource_key, start_date, end_date, *, status="ready", note=None):
        _iso_date(start_date)
        _iso_date(end_date)
        now = _utc_now()
        with self._database(write=True, create=True) as db:
            existing = db.execute(
                "SELECT start_date, end_date FROM fetch_coverage WHERE provider = ? AND resource_key = ?",
                (provider, resource_key),
            ).fetchone()
            merged_start = min(existing["start_date"], start_date) if existing else start_date
            merged_end = max(existing["end_date"], end_date) if existing else end_date
            db.execute(
                """INSERT INTO fetch_coverage (
                       provider, resource_key, start_date, end_date, last_fetched_at, status, note
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(provider, resource_key) DO UPDATE SET
                       start_date = excluded.start_date,
                       end_date = excluded.end_date,
                       last_fetched_at = excluded.last_fetched_at,
                       status = excluded.status,
                       note = excluded.note""",
                (provider, resource_key, merged_start, merged_end, now, status, note),
            )

    def missing_windows(self, provider, resource_key, start_date, end_date):
        """Return date intervals not yet covered in the local cache to avoid duplicate downloads."""
        _iso_date(start_date)
        _iso_date(end_date)
        if start_date > end_date:
            return []
        cov = self.coverage(provider, resource_key)
        if cov is None or cov["status"] != "ready":
            return [(start_date, end_date)]
        windows = []
        if start_date < cov["start_date"]:
            prior_end = (date.fromisoformat(cov["start_date"]) - timedelta(days=1)).isoformat()
            if start_date <= prior_end:
                windows.append((start_date, prior_end))
        if end_date > cov["end_date"]:
            next_start = (date.fromisoformat(cov["end_date"]) + timedelta(days=1)).isoformat()
            if next_start <= end_date:
                windows.append((next_start, end_date))
        return windows

    def put_metadata(self, row):
        """Upsert public company/instrument metadata in the local market cache."""
        now = _utc_now()
        listing_key = str(row["listing_key"]).strip()
        source = str(row["source"]).strip()
        if not listing_key or not source:
            raise MarketDataError("invalid_metadata_key")
        quote_ccy = _quote_unit(row["quote_currency"]) if row.get("quote_currency") else None
        exchange = canonical_exchange(row.get("exchange"), quote_currency=quote_ccy) if (row.get("exchange") or quote_ccy) else None
        summary = row.get("summary")
        if isinstance(summary, str):
            summary = summary.strip()[:1200] or None
        else:
            summary = None
        with self._database(write=True, create=True) as db:
            db.execute(
                """INSERT INTO instrument_metadata (
                       listing_key, source, provider_symbol, name, exchange, quote_currency,
                       asset_type, sector, industry, country, market_cap,
                       fifty_two_week_high, fifty_two_week_low, dividend_yield, pe_ratio,
                       summary, observed_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(listing_key, source) DO UPDATE SET
                       provider_symbol = excluded.provider_symbol,
                       name = excluded.name,
                       exchange = excluded.exchange,
                       quote_currency = excluded.quote_currency,
                       asset_type = excluded.asset_type,
                       sector = excluded.sector,
                       industry = excluded.industry,
                       country = excluded.country,
                       market_cap = excluded.market_cap,
                       fifty_two_week_high = excluded.fifty_two_week_high,
                       fifty_two_week_low = excluded.fifty_two_week_low,
                       dividend_yield = excluded.dividend_yield,
                       pe_ratio = excluded.pe_ratio,
                       summary = excluded.summary,
                       observed_at = excluded.observed_at""",
                (
                    listing_key, source, row.get("provider_symbol"), row.get("name"), exchange, quote_ccy,
                    row.get("asset_type"), row.get("sector"), row.get("industry"), row.get("country"),
                    _decimal_str(row.get("market_cap"), allow_none=True),
                    _decimal_str(row.get("fifty_two_week_high"), positive=True, allow_none=True),
                    _decimal_str(row.get("fifty_two_week_low"), positive=True, allow_none=True),
                    _decimal_str(row.get("dividend_yield"), allow_none=True),
                    _decimal_str(row.get("pe_ratio"), allow_none=True),
                    summary, row.get("observed_at") or now,
                ),
            )

    def get_metadata(self, listing_key, *, source=None):
        """Return the most recently observed public metadata for listing_key."""
        if not self.path.exists():
            return None
        with self._database() as db:
            if not _table_exists(db, "instrument_metadata"):
                return None
            row = db.execute(
                """SELECT * FROM instrument_metadata
                   WHERE listing_key = ? AND (? IS NULL OR source = ?)
                   ORDER BY observed_at DESC LIMIT 1""",
                (listing_key, source, source),
            ).fetchone()
            return dict(row) if row else None

    def put_dividends(self, rows):
        """Upsert public historical dividend distribution observations."""
        if not rows:
            return 0
        now = _utc_now()
        with self._database(write=True, create=True) as db:
            count = 0
            for row in rows:
                listing_key = str(row["listing_key"]).strip()
                ex_date = _iso_date(row["ex_date"])
                amount = _decimal_str(row["amount"], positive=True)
                ccy = _quote_unit(row["currency"])
                source = str(row["source"]).strip()
                db.execute(
                    """INSERT INTO dividend_action (
                           listing_key, ex_date, amount, currency, source, observed_at, note
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(listing_key, ex_date, source) DO UPDATE SET
                           amount = excluded.amount,
                           currency = excluded.currency,
                           observed_at = excluded.observed_at,
                           note = excluded.note""",
                    (listing_key, ex_date, amount, ccy, source, row.get("observed_at") or now, row.get("note")),
                )
                count += 1
            return count

    def dividends(self, listing_key, *, start_date=None, end_date=None):
        if not self.path.exists():
            return []
        with self._database() as db:
            if not _table_exists(db, "dividend_action"):
                return []
            rows = db.execute(
                """SELECT * FROM dividend_action
                   WHERE listing_key = ?
                     AND (? IS NULL OR ex_date >= ?)
                     AND (? IS NULL OR ex_date <= ?)
                   ORDER BY ex_date ASC""",
                (listing_key, start_date, start_date, end_date, end_date),
            ).fetchall()
            return [dict(row) for row in rows]

    def cache_summary(self):
        """Return non-sensitive diagnostic counts and latest fetch timestamps for the local cache."""
        if not self.path.exists():
            return {"exists": False, "counts": {}, "coverage": []}
        with self._database() as db:
            counts = {}
            for table in ("daily_price", "quote_observation", "intraday_price",
                          "corporate_action", "fx_rate", "instrument_metadata", "dividend_action"):
                if _table_exists(db, table):
                    counts[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                else:
                    counts[table] = 0
            cov = [
                dict(row)
                for row in db.execute(
                    "SELECT provider, resource_key, start_date, end_date, last_fetched_at, status, note "
                    "FROM fetch_coverage ORDER BY last_fetched_at DESC LIMIT 25"
                ).fetchall()
            ]
        return {"exists": True, "counts": counts, "coverage": cov}


def split_factor_between(actions, from_date, to_date):
    """Multiply split ratios with from_date < effective_date <= to_date."""
    factor = Decimal(1)
    with localcontext() as ctx:
        ctx.prec = 40
        for action in actions:
            if action.get("action_type", "split") != "split":
                continue
            eff = action["effective_date"]
            if from_date < eff <= to_date:
                factor *= Decimal(action["ratio_numerator"]) / Decimal(action["ratio_denominator"])
    return factor


class EcbFxAdapter:
    """Bounded, cached adapter reusing ECB EXR SDMX-CSV daily reference rates."""

    provider = "ecb_exr"
    base_url = "https://data-api.ecb.europa.eu/service/data/EXR"

    def __init__(self, cache, *, http_get=_default_http_get):
        self.cache = cache
        self.http_get = http_get

    def sync_rates(self, currencies, start_date, end_date, *, target_currency="GBP"):
        """Fetch only uncached ECB daily EUR reference rates and store target_currency crosses."""
        target = _currency(target_currency)
        sources = sorted({_currency(code) for code in currencies if _currency(code) != target})
        if not sources:
            return {"status": "skipped", "fetched_windows": 0, "stored_rates": 0}
        ecb_codes = sorted({code for code in (*sources, target) if code != "EUR"})
        resource_key = f"D.{'+'.join(ecb_codes)}.EUR->{target}"
        windows = self.cache.missing_windows(self.provider, resource_key, start_date, end_date)
        if not windows:
            return {"status": "cached", "fetched_windows": 0, "stored_rates": 0}
        stored = 0
        for win_start, win_end in windows:
            series = "+".join(ecb_codes)
            query = urllib.parse.urlencode({
                "format": "csvdata", "startPeriod": win_start, "endPeriod": win_end,
            })
            url = f"{self.base_url}/D.{series}.EUR.SP00.A?{query}"
            status, body = self.http_get(url, headers={"Accept": "text/csv"})
            if status == 404:
                self.cache.record_coverage(self.provider, resource_key, win_start, win_end,
                                           status="ready", note="no_ecb_observations_in_window")
                continue
            if status != 200:
                raise MarketDataError("ecb_http_error")
            rates = read_reference_rates(io.StringIO(body))
            dates = sorted({day for _, day in rates})
            rows = []
            for obs_date in dates:
                for src in sources:
                    cross = reference_rate(rates, src, target, obs_date)
                    if cross["status"] == "ready":
                        rows.append({
                            "source_currency": src,
                            "target_currency": target,
                            "observation_date": obs_date,
                            "source": ECB_SOURCE,
                            "target_per_source": cross["target_per_source"],
                            "source_units_per_eur": cross["source_units_per_eur"],
                            "target_units_per_eur": cross["target_units_per_eur"],
                        })
            stored += self.cache.put_fx_rates(rows)
            self.cache.record_coverage(self.provider, resource_key, win_start, win_end,
                                       status="ready", note="ecb_daily_reference_cross_rate_v1")
        return {"status": "fetched", "fetched_windows": len(windows), "stored_rates": stored}


class EodhdMarketAdapter:
    """Optional owner-configured EODHD adapter with strict caching and raw/adjusted provenance."""

    provider = "eodhd"
    base_url = "https://eodhd.com/api"

    def __init__(self, cache, api_token, *, http_get=_default_http_get):
        if not isinstance(api_token, str) or not api_token.strip():
            raise MarketDataError("missing_market_api_token")
        self.cache = cache
        self._api_token = api_token.strip()
        self.http_get = http_get

    @staticmethod
    def _checked_symbol(symbol):
        if not isinstance(symbol, str) or not SYMBOL_PATTERN.fullmatch(symbol):
            raise MarketDataError("invalid_provider_symbol")
        return symbol

    def sync_daily_prices(self, listing_key, provider_symbol, start_date, end_date, *, quote_currency, exchange):
        symbol = self._checked_symbol(provider_symbol)
        quote_currency = _quote_unit(quote_currency)
        exchange = canonical_exchange(exchange, quote_currency=quote_currency)
        resource_key = f"eod:{listing_key}:{symbol}"
        windows = self.cache.missing_windows(self.provider, resource_key, start_date, end_date)
        if not windows:
            return {"status": "cached", "fetched_windows": 0, "stored_rows": 0}
        stored = 0
        for win_start, win_end in windows:
            query = urllib.parse.urlencode({
                "from": win_start, "to": win_end, "period": "d", "fmt": "json", "api_token": self._api_token,
            })
            url = f"{self.base_url}/eod/{symbol}?{query}"
            status, body = self.http_get(url)
            if status in {401, 403}:
                raise MarketDataError("market_authorization_failed")
            if status == 429:
                raise MarketDataError("market_quota_exhausted")
            if status != 200:
                raise MarketDataError("market_http_error")
            try:
                payload = json.loads(body, parse_float=Decimal)
            except ValueError:
                raise MarketDataError("invalid_market_json") from None
            if not isinstance(payload, list):
                raise MarketDataError("invalid_market_schema")
            rows = []
            for item in payload:
                if not isinstance(item, dict) or "date" not in item or item.get("close") is None:
                    continue
                rows.append({
                    "listing_key": listing_key,
                    "session_date": item["date"],
                    "source": "eodhd",
                    "quote_currency": quote_currency,
                    "exchange": exchange,
                    "adjustment_convention": "raw_ohlc_with_adjusted_close",
                    "open": item.get("open"),
                    "high": item.get("high"),
                    "low": item.get("low"),
                    "close": item["close"],
                    "adjusted_close": item.get("adjusted_close"),
                    "volume": item.get("volume"),
                    "coverage_note": f"eodhd:{symbol}",
                })
            stored += self.cache.put_daily_prices(rows)
            self.cache.record_coverage(self.provider, resource_key, win_start, win_end,
                                       status="ready", note=f"eodhd:{symbol}")
        return {"status": "fetched", "fetched_windows": len(windows), "stored_rows": stored}

    def sync_splits(self, listing_key, provider_symbol, start_date, end_date):
        symbol = self._checked_symbol(provider_symbol)
        resource_key = f"splits:{listing_key}:{symbol}"
        windows = self.cache.missing_windows(self.provider, resource_key, start_date, end_date)
        if not windows:
            return {"status": "cached", "fetched_windows": 0, "stored_rows": 0}
        stored = 0
        for win_start, win_end in windows:
            query = urllib.parse.urlencode({
                "from": win_start, "to": win_end, "fmt": "json", "api_token": self._api_token,
            })
            url = f"{self.base_url}/splits/{symbol}?{query}"
            status, body = self.http_get(url)
            if status in {401, 403}:
                raise MarketDataError("market_authorization_failed")
            if status == 429:
                raise MarketDataError("market_quota_exhausted")
            if status != 200:
                raise MarketDataError("market_http_error")
            try:
                payload = json.loads(body)
            except ValueError:
                raise MarketDataError("invalid_market_json") from None
            if not isinstance(payload, list):
                raise MarketDataError("invalid_market_schema")
            rows = []
            for item in payload:
                if not isinstance(item, dict) or "date" not in item or "split" not in item:
                    continue
                parts = str(item["split"]).split("/")
                if len(parts) != 2:
                    continue
                rows.append({
                    "listing_key": listing_key,
                    "effective_date": item["date"],
                    "action_type": "split",
                    "ratio_numerator": parts[0].strip(),
                    "ratio_denominator": parts[1].strip(),
                    "source": "eodhd",
                    "note": f"eodhd:{symbol}",
                })
            stored += self.cache.put_corporate_actions(rows)
            self.cache.record_coverage(self.provider, resource_key, win_start, win_end,
                                       status="ready", note=f"eodhd_splits:{symbol}")
        return {"status": "fetched", "fetched_windows": len(windows), "stored_rows": stored}

    def fetch_quote(self, listing_key, provider_symbol, *, quote_currency, exchange):
        symbol = self._checked_symbol(provider_symbol)
        quote_currency = _quote_unit(quote_currency)
        exchange = canonical_exchange(exchange, quote_currency=quote_currency)
        query = urllib.parse.urlencode({"fmt": "json", "api_token": self._api_token})
        url = f"{self.base_url}/real-time/{symbol}?{query}"
        status, body = self.http_get(url)
        if status in {401, 403}:
            raise MarketDataError("market_authorization_failed")
        if status == 429:
            raise MarketDataError("market_quota_exhausted")
        if status != 200:
            raise MarketDataError("market_http_error")
        try:
            payload = json.loads(body, parse_float=Decimal)
        except ValueError:
            raise MarketDataError("invalid_market_json") from None
        if not isinstance(payload, dict):
            raise MarketDataError("invalid_market_schema")
        raw_ts = payload.get("timestamp")
        if isinstance(raw_ts, (int, Decimal)) and int(raw_ts) > 0:
            obs_dt = datetime.fromtimestamp(int(raw_ts), tz=UTC)
            observed_at = obs_dt.isoformat(timespec="seconds")
            session_date = obs_dt.date().isoformat()
        else:
            observed_at = _utc_now()
            session_date = None
        close = payload.get("close")
        prev = payload.get("previousClose")
        row = {
            "listing_key": listing_key,
            "source": "eodhd",
            "observed_at": observed_at,
            "quote_currency": quote_currency,
            "exchange": exchange,
            "latest_price": None if close in (None, "NA") else close,
            "previous_close": None if prev in (None, "NA") else prev,
            "session_date": session_date,
            "freshness": "delayed_15m",
            "is_delayed": True,
            "delay_minutes": 15,
            "coverage_note": f"eodhd:{symbol}",
        }
        self.cache.put_quote(row)
        return self.cache.get_quote(listing_key, source="eodhd")


def import_market_bundle(cache, bundle):
    """Import a local JSON market bundle (prices, quotes, intraday, splits, fx, metadata, dividends) into cache."""
    if not isinstance(bundle, dict):
        raise MarketDataError("invalid_market_bundle")
    counts = {
        "daily_prices": cache.put_daily_prices(bundle.get("daily_prices", ())),
        "quotes": 0,
        "intraday_prices": cache.put_intraday_prices(bundle.get("intraday_prices", ())),
        "corporate_actions": cache.put_corporate_actions(bundle.get("corporate_actions", ())),
        "fx_rates": cache.put_fx_rates(bundle.get("fx_rates", ())),
        "dividends": cache.put_dividends(bundle.get("dividends", ())),
        "metadata": 0,
    }
    for quote in bundle.get("quotes", ()):
        cache.put_quote(quote)
        counts["quotes"] += 1
    for meta in bundle.get("metadata", ()):
        cache.put_metadata(meta)
        counts["metadata"] += 1
    return counts
