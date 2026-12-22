"""Read attributed ECB daily FX observations for exact-date valuation."""

import csv
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
import re


SOURCE = "Source: ECB statistics"
SERIES_DIMENSIONS = {
    "FREQ": "D", "CURRENCY_DENOM": "EUR", "EXR_TYPE": "SP00", "EXR_SUFFIX": "A",
}
REQUIRED_FIELDS = {*SERIES_DIMENSIONS, "CURRENCY", "TIME_PERIOD", "OBS_VALUE"}
CURRENCY_CODE = re.compile(r"[A-Z]{3}")
VALID_RATE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,15})?")
MAX_OBSERVATIONS = 500_000


def read_reference_rates(stream):
    """Load a bounded ECB EXR SDMX-CSV export. Gaps remain absent."""
    reader = csv.DictReader(stream)
    if (not reader.fieldnames or not REQUIRED_FIELDS.issubset(reader.fieldnames)
            or len(reader.fieldnames) != len(set(reader.fieldnames))):
        raise ValueError("Expected ECB daily exchange rate CSV columns.")
    rates = {}
    try:
        for index, row in enumerate(reader):
            if index >= MAX_OBSERVATIONS or None in row or None in row.values():
                raise ValueError("Exchange rate CSV has invalid or too many rows.")
            if any(row[key] != value for key, value in SERIES_DIMENSIONS.items()):
                raise ValueError("Expected ECB daily EUR reference rate series.")
            code, day, value = row["CURRENCY"], row["TIME_PERIOD"], row["OBS_VALUE"]
            if not CURRENCY_CODE.fullmatch(code) or code == "EUR" or date.fromisoformat(day).isoformat() != day:
                raise ValueError("Exchange rate observation has an invalid currency or date.")
            if value == "":
                continue
            if not VALID_RATE.fullmatch(value) or Decimal(value) <= 0:
                raise ValueError("Exchange rate observation has an invalid rate.")
            key = (code, day)
            if key in rates:
                raise ValueError("Exchange rate CSV contains a duplicate date and currency.")
            rates[key] = value
    except (csv.Error, InvalidOperation):
        raise ValueError("Could not read the ECB exchange rate CSV.") from None
    return rates


def reference_rate(rates, source_currency, target_currency, observation_date):
    """Return a labelled reference rate with the original source inputs."""
    if not all(CURRENCY_CODE.fullmatch(code) for code in (source_currency, target_currency)):
        raise ValueError("Use three-letter currency codes.")
    if date.fromisoformat(observation_date).isoformat() != observation_date:
        raise ValueError("Use an exact ISO observation date.")
    source = "1" if source_currency == "EUR" else rates.get((source_currency, observation_date))
    target = "1" if target_currency == "EUR" else rates.get((target_currency, observation_date))
    result = {
        "status": "unavailable", "reason": "missing_reference_observation",
        "provider": SOURCE, "method": "ecb_daily_reference_cross_rate_v1",
        "date": observation_date, "source_currency": source_currency,
        "target_currency": target_currency, "target_per_source": None,
        "source_units_per_eur": source, "target_units_per_eur": target,
    }
    if source is not None and target is not None:
        with localcontext() as context:
            context.prec = 34
            rate = Decimal(target) / Decimal(source)
        result.update(status="ready", reason=None, target_per_source=str(rate))
    return result
