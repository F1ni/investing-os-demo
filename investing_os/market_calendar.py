"""Exchange session calendars, time zones, and quote-unit helpers."""

from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


EXCHANGES = {
    "NASDAQ": {"tz": "America/New_York", "open": time(9, 30), "close": time(16, 0), "country": "US"},
    "NYSE": {"tz": "America/New_York", "open": time(9, 30), "close": time(16, 0), "country": "US"},
    "US": {"tz": "America/New_York", "open": time(9, 30), "close": time(16, 0), "country": "US"},
    "LSE": {"tz": "Europe/London", "open": time(8, 0), "close": time(16, 30), "country": "UK"},
    "LONDON": {"tz": "Europe/London", "open": time(8, 0), "close": time(16, 30), "country": "UK"},
    "UK": {"tz": "Europe/London", "open": time(8, 0), "close": time(16, 30), "country": "UK"},
}

EXCHANGE_ALIASES = {
    "nasdaq": "NASDAQ",
    "nyse": "NYSE",
    "us": "US",
    "lse": "LSE",
    "london": "LSE",
    "london stock exchange": "LSE",
    "uk": "UK",
    "xlon": "LSE",
    "xnas": "NASDAQ",
    "xnys": "NYSE",
}

PENCE_UNITS = frozenset({"GBp", "GBX"})


def canonical_exchange(exchange, *, quote_currency=None):
    """Map an exchange name or MIC to a known calendar, falling back by quote unit."""
    if isinstance(exchange, str) and exchange.strip():
        resolved = EXCHANGE_ALIASES.get(exchange.strip().casefold())
        if resolved:
            return resolved
    if quote_currency in {"GBp", "GBX", "GBP"}:
        return "LSE"
    if quote_currency == "USD":
        return "NASDAQ"
    return "LSE"


def _easter_sunday(year):
    """Anonymous Gregorian Easter algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = ((h + el - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year, month, weekday, n):
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year, month, weekday):
    next_month = date(year + (month == 12), (month % 12) + 1, 1)
    last = next_month - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_us(day):
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _observed_uk_monday(day):
    if day.weekday() == 5:
        return day + timedelta(days=2)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def market_holidays(country, year):
    """Return standard scheduled full-day market closures for US or UK exchanges."""
    easter = _easter_sunday(year)
    good_friday = easter - timedelta(days=2)
    if country == "US":
        holidays = {
            _observed_us(date(year, 1, 1)),
            _nth_weekday(year, 1, 0, 3),  # MLK Day
            _nth_weekday(year, 2, 0, 3),  # Presidents Day
            good_friday,
            _last_weekday(year, 5, 0),    # Memorial Day
            _observed_us(date(year, 6, 19)) if year >= 2022 else None,  # Juneteenth
            _observed_us(date(year, 7, 4)),   # Independence Day
            _nth_weekday(year, 9, 0, 1),      # Labor Day
            _nth_weekday(year, 11, 3, 4),     # Thanksgiving
            _observed_us(date(year, 12, 25)), # Christmas
        }
        return {day for day in holidays if day is not None and day.year == year}
    if country == "UK":
        christmas = date(year, 12, 25)
        boxing = date(year, 12, 26)
        if christmas.weekday() == 5:  # Sat -> Mon & Tue
            xmas_obs = {date(year, 12, 27), date(year, 12, 28)}
        elif christmas.weekday() == 6:  # Sun -> Mon & Tue
            xmas_obs = {date(year, 12, 26), date(year, 12, 27)}
        elif boxing.weekday() == 5:  # Christmas Fri, Boxing Sat -> Fri & Mon
            xmas_obs = {christmas, date(year, 12, 28)}
        else:
            xmas_obs = {christmas, boxing}
        return {
            _observed_uk_monday(date(year, 1, 1)),
            good_friday,
            easter + timedelta(days=1),       # Easter Monday
            _nth_weekday(year, 5, 0, 1),      # Early May bank holiday
            _last_weekday(year, 5, 0),        # Spring bank holiday
            _last_weekday(year, 8, 0),        # Summer bank holiday
            *xmas_obs,
        }
    return set()


def is_trading_day(exchange, day):
    if isinstance(day, str):
        day = date.fromisoformat(day)
    if day.weekday() >= 5:
        return False
    spec = EXCHANGES[canonical_exchange(exchange)]
    return day not in market_holidays(spec["country"], day.year)


def previous_trading_day(exchange, day):
    if isinstance(day, str):
        day = date.fromisoformat(day)
    cursor = day - timedelta(days=1)
    while not is_trading_day(exchange, cursor):
        cursor -= timedelta(days=1)
    return cursor


def _to_exchange_local(now_utc, tz_name):
    """Convert a UTC timestamp to exchange local time with zero-dependency Windows fallback."""
    utc_dt = now_utc.astimezone(UTC)
    try:
        return utc_dt.astimezone(ZoneInfo(tz_name))
    except ZoneInfoNotFoundError:
        year = utc_dt.year
        if tz_name == "Europe/London":
            dst_start = datetime.combine(_last_weekday(year, 3, 6), time(1, 0), tzinfo=UTC)
            dst_end = datetime.combine(_last_weekday(year, 10, 6), time(1, 0), tzinfo=UTC)
            offset = timedelta(hours=1) if dst_start <= utc_dt < dst_end else timedelta(0)
            return utc_dt.astimezone(timezone(offset))
        if tz_name == "America/New_York":
            dst_start = datetime.combine(_nth_weekday(year, 3, 6, 2), time(7, 0), tzinfo=UTC)
            dst_end = datetime.combine(_nth_weekday(year, 11, 6, 1), time(6, 0), tzinfo=UTC)
            offset = timedelta(hours=-4) if dst_start <= utc_dt < dst_end else timedelta(hours=-5)
            return utc_dt.astimezone(timezone(offset))
        return utc_dt


def session_status(exchange, now_utc=None, *, quote_currency=None):
    """Describe the regular session state and expected session dates for an exchange."""
    if now_utc is None:
        now_utc = datetime.now(UTC)
    elif isinstance(now_utc, str):
        now_utc = datetime.fromisoformat(now_utc)
    if now_utc.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")
    code = canonical_exchange(exchange, quote_currency=quote_currency)
    spec = EXCHANGES[code]
    local_now = _to_exchange_local(now_utc, spec["tz"])
    local_day = local_now.date()
    local_time = local_now.time()
    holidays = market_holidays(spec["country"], local_day.year)
    if local_day.weekday() >= 5:
        state = "weekend"
        latest_session = previous_trading_day(code, local_day)
        prev_session = previous_trading_day(code, latest_session)
    elif local_day in holidays:
        state = "holiday"
        latest_session = previous_trading_day(code, local_day)
        prev_session = previous_trading_day(code, latest_session)
    elif local_time < spec["open"]:
        state = "pre_market"
        latest_session = previous_trading_day(code, local_day)
        prev_session = previous_trading_day(code, latest_session)
    elif local_time <= spec["close"]:
        state = "open"
        latest_session = local_day
        prev_session = previous_trading_day(code, local_day)
    else:
        state = "after_hours"
        latest_session = local_day
        prev_session = previous_trading_day(code, local_day)
    return {
        "exchange": code,
        "timezone": spec["tz"],
        "state": state,
        "is_market_open": state == "open",
        "is_previous_session_context": state in {"weekend", "holiday", "pre_market"},
        "local_date": local_day.isoformat(),
        "latest_session_date": latest_session.isoformat(),
        "previous_session_date": prev_session.isoformat(),
    }


def normalize_quote_to_major(price, quote_currency):
    """Convert GBp/GBX pence quotes to GBP major currency while keeping exact Decimal precision."""
    if price is None:
        return None, quote_currency
    amount = Decimal(str(price))
    if quote_currency in PENCE_UNITS:
        with localcontext() as ctx:
            ctx.prec = 40
            return amount / Decimal(100), "GBP"
    return amount, quote_currency
