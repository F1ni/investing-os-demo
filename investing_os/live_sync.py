"""Map validated broker observations and publish one private account at a time."""

from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import re

from .live_store import AccountStoreError, STREAMS, encoded, utc_now, utc_stamp
from .reconciliation import residual_within_rounding
from .trading212 import (
    HTTP_ENDPOINTS, Trading212ReadError, Trading212Snapshot, currency, listing_currency, money, text_field,
)

SAFE_ERRORS = frozenset({
    "account_disconnected", "account_lock_unavailable", "account_not_found", "authorization_config_unavailable",
    "authorization_failed", "broker_account_already_configured", "broker_account_mismatch", "broker_binding_rejected",
    "broker_identity_changed", "broker_identity_invalid", "cash_components_mismatch",
    "clock_moved_backwards", "conflicting_duplicate", "credential_config_unavailable",
    "invalid_account_id", "invalid_checkpoint", "invalid_cursor", "invalid_page", "invalid_quota_header",
    "invalid_response", "invalid_schema", "live_not_authorized", "page_budget_exceeded",
    "position_currency_mismatch", "position_values_mismatch", "private_database_unavailable",
    "private_database_requires_owner_permissions", "private_path_link", "quota_exhausted", "quota_wait_exceeds_budget", "redirect_rejected",
    "refresh_attempt_changed", "refresh_attempt_unavailable", "route_not_allowed", "scheduled_refresh_not_authorized",
    "tls_verification_failed", "transient_failure", "unexpected_status",
    "unsupported_private_database",
})
COVERAGE_LIMITS = (
    "broker_capture_time_unknown",
    "native_cash_breakdown_unavailable",
    "opening_lots_and_ledger_completeness_unverified",
    "cash_posting_overlap_unverified",
    "local_performance_unavailable",
    "listing_venue_and_issuer_unverified",
)


def decimal_text(value):
    amount = money(value)
    if len(amount.as_tuple().digits) > 80:
        raise ValueError
    if amount == 0:
        return "0"
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def optional_amount(record, field):
    value = record.get(field)
    return decimal_text(value) if value is not None else None


def observed_time(value):
    text_field(value)
    when = datetime.fromisoformat(value)
    return value if len(value) == 10 else utc_stamp(when)


def broker_listing(instrument):
    ticker = text_field(instrument["ticker"])
    isin = text_field(instrument["isin"])
    unit = listing_currency(instrument["currency"])
    listing_id = sha256(encoded(["trading212", ticker, isin, unit]).encode()).hexdigest()
    return {
        "listing_id": listing_id, "ticker": ticker, "isin": isin,
        "name": text_field(instrument.get("name") or ticker), "quote_currency": unit,
    }


def broker_holding(record):
    valuation = record["walletImpact"]
    return {
        **broker_listing(record["instrument"]), "quantity": decimal_text(record["quantity"]),
        "quote": optional_amount(record, "currentPrice"), "average_price_paid": optional_amount(record, "averagePricePaid"),
        "broker_value": decimal_text(valuation["currentValue"]), "broker_value_currency": currency(valuation["currency"]),
        "broker_cost": optional_amount(valuation, "totalCost"),
        "broker_unrealised_pnl": optional_amount(valuation, "unrealizedProfitLoss"),
        "broker_fx_impact": optional_amount(valuation, "fxImpact"),
    }


def check_residual(reported, observed, count, failure_code):
    # Each displayed component and the reported total may round by half a minor unit.
    # Use a conservative, absolute two-decimal assumption until the demo is authorised.
    residual, within_rounding = residual_within_rounding(reported, observed, count)
    if not within_rounding:
        raise AccountStoreError(failure_code)
    return decimal_text(residual)


def account_observation(snapshot, started_at):
    summary = snapshot.summary
    cash = summary["cash"]
    investments = summary["investments"]
    primary = currency(summary["currency"])
    totals = {
        "total_value": decimal_text(summary["totalValue"]), "investment_value": decimal_text(investments["currentValue"]),
        "available_cash": decimal_text(cash["availableToTrade"]), "in_pies": decimal_text(cash["inPies"]),
        "reserved_cash": decimal_text(cash["reservedForOrders"]), "broker_cost": optional_amount(investments, "totalCost"),
        "broker_realised_pnl": optional_amount(investments, "realizedProfitLoss"),
        "broker_unrealised_pnl": optional_amount(investments, "unrealizedProfitLoss"),
    }
    holdings = sorted((broker_holding(item) for item in snapshot.positions), key=lambda item: item["listing_id"])
    if len({holding["listing_id"] for holding in holdings}) != len(holdings):
        raise AccountStoreError("conflicting_duplicate")
    if any(holding["broker_value_currency"] != primary for holding in holdings):
        raise AccountStoreError("position_currency_mismatch")
    summary_fields = ("investment_value", "available_cash", "in_pies", "reserved_cash")
    summary_gap = check_residual(totals["total_value"], (totals[key] for key in summary_fields), len(summary_fields),
                                 "cash_components_mismatch")
    positions_residual, positions_match = residual_within_rounding(
        totals["investment_value"], (item["broker_value"] for item in holdings), len(holdings),
    )
    return {
        **totals, "source": "trading212", "collection_started_at": utc_stamp(started_at),
        "currency": primary, "holdings": holdings, "coverage": list(COVERAGE_LIMITS),
        "reconciliation": {
            "status": "observations_checked" if positions_match else "holdings_unreconciled",
            "scope": "broker_current_values", "summary_residual": summary_gap,
            "holdings_residual": decimal_text(positions_residual),
        },
    }


def charge_observation(record):
    return {
        "kind": text_field(record["name"]), "currency": currency(record["currency"]),
        "amount": decimal_text(record["quantity"]),
        "occurred_at": observed_time(record["chargedAt"]) if record.get("chargedAt") else None,
    }


def fill_activity(record):
    wallet = record["walletImpact"]
    return {
        **broker_listing(record["instrument"]), "side": text_field(record["side"], r"BUY|SELL"),
        "kind": text_field(record["type"]), "occurred_at": observed_time(record["filledAt"]),
        "currency": currency(wallet["currency"]), "amount": decimal_text(wallet["netValue"]),
        "quantity": decimal_text(record["quantity"]), "quote": decimal_text(record["price"]),
        "broker_fx_rate": optional_amount(wallet, "fxRate"),
        "broker_realised_pnl": optional_amount(wallet, "realisedProfitLoss"),
        "charge_observations": sorted((charge_observation(item) for item in wallet["taxes"]), key=encoded),
    }


def dividend_activity(record):
    return {
        **broker_listing(record["instrument"]), "kind": text_field(record["type"]),
        "occurred_at": observed_time(record["paidOn"]), "currency": currency(record["currency"]),
        "amount": decimal_text(record["amount"]), "gross_per_share": decimal_text(record["grossAmountPerShare"]),
    }


def cash_activity(record):
    return {
        "kind": text_field(record["type"]), "occurred_at": observed_time(record["dateTime"]),
        "currency": currency(record["currency"]), "amount": decimal_text(record["amount"]),
    }


def activity_stream(rows, stream, identity_field, project):
    events = {}
    for row in rows:
        identity = row[identity_field]
        if type(identity) is not int:
            text_field(identity)
        key = sha256(encoded([stream, identity]).encode()).hexdigest()
        item = {**project(row), "stream": stream}
        if key in events and events[key] != item:
            raise AccountStoreError("conflicting_duplicate")
        events[key] = item
    return tuple(events.items())


def normalize(snapshot, now):
    if not isinstance(snapshot, Trading212Snapshot):
        raise AccountStoreError("invalid_schema")
    try:
        observation = account_observation(snapshot, now)
        streams = {
            "orders": activity_stream(snapshot.fills, "orders", "id", fill_activity),
            "dividends": activity_stream(snapshot.dividends, "dividends", "reference", dividend_activity),
            "transactions": activity_stream(snapshot.transactions, "transactions", "reference", cash_activity),
        }
        history_start = {key: observed_time(value) if value is not None else None
                         for key, value in snapshot.history_start.items()}
        if history_start.keys() - set(STREAMS):
            raise ValueError
    except AccountStoreError:
        raise
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        raise AccountStoreError("invalid_schema") from None
    return observation, streams, history_start


def http_failure_details(error_code):
    """Decode the optional safe HTTP fields stored with a refresh error code."""
    if not isinstance(error_code, str):
        return None
    match = re.fullmatch(r"([a-z_]+):([1-9][0-9]{2}):([a-z_]+)", error_code)
    if not match:
        return None
    code, status, endpoint = match.groups()
    if code in SAFE_ERRORS and endpoint in HTTP_ENDPOINTS.values():
        return code, int(status), endpoint
    return None


def safe_error(error):
    if not isinstance(error, (AccountStoreError, Trading212ReadError)):
        return "sync_failed"
    code = str(error)
    if code not in SAFE_ERRORS:
        return "sync_failed"
    if isinstance(error, Trading212ReadError) and error.endpoint:
        diagnostic = f"{code}:{error.http_status}:{error.endpoint}"
        if http_failure_details(diagnostic):
            return diagnostic
    return code


def refresh_account(store, account_id, reader_factory, *, scheduled=False, pending_only=False,
                    full_history=False, now=utc_now):
    """An injected reader is invoked only after claiming an enabled local account."""
    result = {"account_id": account_id}
    try:
        with store.account_lock(account_id) as locked:
            if not locked:
                return {**result, "status": "busy", "code": "refresh_in_progress"}
            started = now()
            skip, claim = store.start_attempt(account_id, started, scheduled=scheduled, pending_only=pending_only)
            if claim is None:
                return {**result, "status": "skipped", "code": skip}
            token, request_seq, checkpoints = claim
            try:
                reader = reader_factory(account_id)
                snapshot = reader.read_snapshot(checkpoints=None if full_history else checkpoints)
                observation, streams, history_start = normalize(snapshot, started)
                revision = store.publish(
                    account_id, token, request_seq, now=now(), observation=observation,
                    streams=streams, history_start=history_start, identity=snapshot.broker_account_identity,
                )
            except Exception as error:
                code = safe_error(error)
                if not store.finish_failure(account_id, token, request_seq, code):
                    return {**result, "status": "skipped", "code": "connection_changed"}
                return {**result, "status": "error", "code": code}
            if revision is None:
                return {**result, "status": "skipped", "code": "connection_changed"}
            return {**result, "status": "updated", "revision": revision}
    except (AccountStoreError, OSError) as error:
        return {**result, "status": "error", "code": safe_error(error)}


def refresh_accounts(store, reader_factory, *, scheduled=False, pending_only=False, full_history=False, now=utc_now):
    return [
        refresh_account(store, account["id"], reader_factory, scheduled=scheduled, pending_only=pending_only,
                        full_history=full_history, now=now)
        for account in store.list_accounts(include_disconnected=False)
    ]
