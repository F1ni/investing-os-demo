"""Translate trailing period selections into exact snapshot boundaries."""

from calendar import monthrange
from datetime import date, timedelta

PERIODS = {
    "1d": "One day", "1w": "One week", "1m": "One month", "3m": "Three months",
    "ytd": "Year to date", "1y": "One year", "max": "Maximum verified history",
}


def trailing_start(end, period):
    last = date.fromisoformat(end)
    if period == "ytd":
        return date(last.year, 1, 1).isoformat()
    if period in {"1d", "1w"}:
        days = 1 if period == "1d" else 7
        if last.toordinal() <= days:
            raise ValueError("The period predates the supported date range.")
        return (last - timedelta(days=days)).isoformat()
    months_back = {"1m": 1, "3m": 3, "1y": 12}[period]
    year, month = divmod(last.year * 12 + last.month - 1 - months_back, 12)
    month += 1
    if year < 1:
        raise ValueError("The period predates the supported date range.")
    month_end = monthrange(year, month)[1]
    day = month_end if last.day == monthrange(last.year, last.month)[1] else min(last.day, month_end)
    return date(year, month, day).isoformat()
