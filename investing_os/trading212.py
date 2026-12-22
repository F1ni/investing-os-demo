"""Trading 212 observation contracts and pure validation for local processing."""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import re


PREFIX = "/api/v0/equity"
SUMMARY = f"{PREFIX}/account/summary"
POSITIONS = f"{PREFIX}/positions"
ORDERS = f"{PREFIX}/history/orders"
DIVIDENDS = f"{PREFIX}/history/dividends"
TRANSACTIONS = f"{PREFIX}/history/transactions"
HTTP_ENDPOINTS = {
    SUMMARY: "account_summary",
    POSITIONS: "positions",
    ORDERS: "order_history",
    DIVIDENDS: "dividend_history",
    TRANSACTIONS: "cash_transactions",
}
TRANSACTION_TYPES = {
    "WITHDRAW", "DEPOSIT", "FEE", "TRANSFER", "INTEREST_ON_FREE_CASH", "LENDING_INTEREST",
}


class Trading212ReadError(ValueError):
    """A categorical failure. Messages contain no payload, URL or identifier."""

    def __init__(self, code, *, http_status=None, route=None):
        super().__init__(code)
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 999 else None
        self.endpoint = HTTP_ENDPOINTS.get(route) if self.http_status is not None else None


@dataclass(frozen=True, repr=False)
class Trading212Snapshot:
    summary: dict
    positions: tuple
    fills: tuple
    dividends: tuple
    transactions: tuple
    history_start: dict = field(default_factory=dict)
    broker_account_identity: str | None = None


def text_field(value, pattern=None):
    if (not isinstance(value, str) or not value or len(value) > 512
            or not value.isprintable() or (pattern and not re.fullmatch(pattern, value))):
        raise ValueError
    return value


def currency(value):
    return text_field(value, r"[A-Z]{3}")


def listing_currency(value):
    return "GBp" if value == "GBp" else currency(value)


def money(value):
    if type(value) not in {int, Decimal}:
        raise ValueError
    result = Decimal(value)
    if not result.is_finite() or abs(result.adjusted()) > 100:
        raise ValueError
    return result


def nonnegative_money(value):
    result = money(value)
    if result < 0:
        raise ValueError
    return result


def positive_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError
    return value


def broker_identity_digest(source_id):
    return sha256(f"investing-os:trading212:{positive_id(source_id)}".encode()).hexdigest()


def timestamp(value):
    text_field(value, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})")
    datetime.fromisoformat(value)
    return value


def iso_date_or_timestamp(value):
    # The paidOn and chargedAt fields can carry date-only observations.
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        datetime.fromisoformat(value)
        return value
    return timestamp(value)


def fields(record, *, optional=(), **validators):
    if not isinstance(record, dict):
        raise ValueError
    return {
        key: None if key in optional and record.get(key) is None else validate(record[key])
        for key, validate in validators.items()
    }


def instrument(record):
    data = fields(record, ticker=text_field, isin=text_field, currency=listing_currency)
    if record.get("name") is not None:
        data["name"] = text_field(record["name"])
    return data


def summary(record):
    return fields(
        record, currency=currency, totalValue=money,
        cash=lambda cash: fields(cash, availableToTrade=money, inPies=money, reservedForOrders=money),
        investments=lambda investments: fields(
            investments, optional=("totalCost", "realizedProfitLoss", "unrealizedProfitLoss"),
            currentValue=money, totalCost=money, realizedProfitLoss=money, unrealizedProfitLoss=money,
        ),
    )


def position(record):
    return fields(
        record, optional=("currentPrice", "averagePricePaid"), instrument=instrument,
        quantity=nonnegative_money, currentPrice=nonnegative_money, averagePricePaid=nonnegative_money,
        walletImpact=lambda impact: fields(
            impact, optional=("totalCost", "unrealizedProfitLoss", "fxImpact"),
            currency=currency, currentValue=money, totalCost=money, unrealizedProfitLoss=money, fxImpact=money,
        ),
    )


def charge(record):
    item = fields(record, name=text_field, currency=currency, quantity=money)
    if record.get("chargedAt") is not None:
        item["chargedAt"] = iso_date_or_timestamp(record["chargedAt"])
    return item


def fill(record):
    order = fields(record["order"], id=positive_id, side=lambda side: text_field(side, r"BUY|SELL"),
                   instrument=instrument, status=text_field)
    execution = record.get("fill")
    if execution is None:
        if order["status"] in {"FILLED", "PARTIALLY_FILLED"}:
            raise ValueError
        return None
    booked = fields(execution, id=positive_id, filledAt=timestamp, type=text_field, quantity=money, price=money)
    wallet = fields(execution["walletImpact"], currency=currency, netValue=money)
    for key in ("fxRate", "realisedProfitLoss"):
        value = execution["walletImpact"].get(key)
        wallet[key] = money(value) if value is not None else None
    taxes = execution["walletImpact"].get("taxes")
    if not isinstance(taxes, list):
        raise ValueError
    wallet["taxes"] = tuple(charge(tax) for tax in taxes)
    return {**booked, "orderId": order["id"], "side": order["side"], "instrument": order["instrument"],
            "walletImpact": wallet}


def dividend(record):
    return fields(record, reference=text_field, paidOn=iso_date_or_timestamp, amount=money,
                  currency=currency, grossAmountPerShare=money, instrument=instrument, type=text_field)


def transaction(record):
    entry = fields(record, reference=text_field, dateTime=timestamp, amount=money, currency=currency,
                   type=text_field)
    if entry["type"] not in TRANSACTION_TYPES:
        raise ValueError
    return entry


def project(validate, record):
    try:
        return validate(record)
    except (KeyError, ValueError, TypeError, AttributeError):
        raise Trading212ReadError("invalid_schema") from None
