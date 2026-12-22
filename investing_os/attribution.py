"""Attribute synthetic GBP investment gain to evidence in a committed period."""

from collections import defaultdict
from contextlib import closing
from decimal import Decimal, localcontext
from pathlib import Path

from .fixture import amount, iso_date
from .performance import (
    CALCULATION_CONTEXT, FLOW_KINDS, HUNDRED, ONE, ZERO, committed_flow_rate, metric, performance_summary,
)
from .portfolio import InvalidPortfolioScope, POSITION_EVENTS, decimal_text, portfolio_summary
from .store import read_database

METHOD_VERSION = 1
METHOD = {
    "currency": "GBP",
    "event_window": "after_opening_snapshot_through_ending_snapshot",
    "holding_contribution": "ending_mark_less_opening_mark_plus_signed_gross_trade_cash_dividends_and_linked_fees",
    "price_currency_interaction": "opening_fx_for_price_change_ending_native_value_for_currency_effect",
    "holding_return": "unchanged_continuously_held_positions_only_cash_dividends_without_reinvestment",
    "dividends": "paid_cash_as_recorded_converted_at_payment_date_fx",
    "cash_fx": "currency_mark_change_less_transaction_date_value_of_all_cash_postings",
    "transfers": "matched_internal_pairs_cancel_in_combined_scope",
    "residual": "portfolio_investment_gain_less_independently_supported_components",
    "benchmark": "exact_common_boundaries_gbp_total_return_levels_excess_in_percentage_points",
}
BENCHMARK_CONVENTIONS = {"gross_total_return", "net_total_return"}


def number(value):
    return Decimal(value) if value is not None else None


def total(values):
    result = ZERO
    for value in values:
        if value is None:
            return None
        result += value
    return result


def posted_amount(entries, field="cash_gbp"):
    return total(number(event[field]) for event in entries)


def benchmark_comparison(series, window, portfolio_twr):
    result = {"portfolio_twr_pct": portfolio_twr, "boundaries": []}
    reason = "no_eligible_benchmark_observations"
    value = None
    if series is not None:
        reason = "invalid_benchmark_series"
        if isinstance(series, dict):
            result.update({key: series.get(key) for key in ("label", "source", "currency", "return_convention")})
            try:
                levels = benchmark_levels(series)
            except (KeyError, ValueError, TypeError):
                pass
            else:
                first, last = window["start"], window["end"]
                if series["currency"] != "GBP" or series["return_convention"] not in BENCHMARK_CONVENTIONS:
                    reason = "benchmark_requires_gbp_total_return"
                elif not window["days"]:
                    reason = "no_comparison_window"
                elif first not in levels or last not in levels:
                    reason = "missing_benchmark_boundary_observation"
                else:
                    result["boundaries"] = [{"date": at, "level": decimal_text(levels[at])} for at in (first, last)]
                    value = (levels[last] / levels[first] - ONE) * HUNDRED
                    reason = None
    result["return_pct"] = metric(value, reason=reason)
    if value is None:
        excess = metric(reason=reason)
    elif portfolio_twr["value"] is None:
        excess = metric(reason=portfolio_twr["reason"])
    else:
        excess = metric(number(portfolio_twr["value"]) - value, status=portfolio_twr["status"], reason=portfolio_twr["reason"])
    result["excess_return_pct"] = excess
    return result


def benchmark_levels(series):
    if any(not isinstance(series[key], str) or not series[key].strip()
           for key in ("label", "source", "currency", "return_convention")):
        raise ValueError("Benchmark needs label, source, currency and return convention.")
    if not isinstance(series["observations"], list):
        raise ValueError("Benchmark observations must be an array.")
    levels = {}
    for observation in series["observations"]:
        at, level = iso_date(observation["date"]), amount(observation["level"])
        if level <= 0 or at in levels:
            raise ValueError("Benchmark levels must be positive with unique dates.")
        levels[at] = level
    return levels


class EventFx:
    """Use rates from the ending ledger or the pinned revision on a posting date."""

    def __init__(self, database, valuations):
        self.database = database
        self.snapshots = {row["date"]: {"revision": row["revision"], "as_of": row["date"]} for row in valuations}
        self.has_dated_rates = database.execute("PRAGMA user_version").fetchone()[0] >= 2
        self.committed_rates = {}
        self.dated_rates = {}
        if self.has_dated_rates:
            for row in database.execute("SELECT date, currency, gbp_per_unit FROM dated_fx_rate WHERE revision = ?",
                                        (valuations[-1]["revision"],)):
                self.dated_rates[row["date"], row["currency"]] = Decimal(row["gbp_per_unit"])

    def rate(self, at, currency):
        if currency == "GBP":
            return ONE, "identity"
        key = at, currency
        if key in self.dated_rates:
            return self.dated_rates[key], "dated_fx_rate"
        if at not in self.snapshots:
            return None, None
        if key not in self.committed_rates:
            self.committed_rates[key] = committed_flow_rate(
                self.database, self.snapshots[at], currency, has_dated_rates=self.has_dated_rates,
            )
        return self.committed_rates[key]

    def posting(self, event):
        if event["cash_gbp"] is not None:
            return event
        rate, source = self.rate(event["date"], event["cash_currency"])
        if rate is None:
            return event
        return {**event, "cash_gbp": decimal_text(number(event["cash"]) * rate),
                "gbp_per_unit": decimal_text(rate), "fx_source": source, "unavailable": {}}


def cash_attribution(currency, opening, ending, entries):
    first = mark_value(opening, "value_gbp")
    last = mark_value(ending, "value_gbp")
    postings = posted_amount(entries)
    native_postings = posted_amount(entries, "cash")
    opening_native = mark_value(opening, "amount")
    ending_native = mark_value(ending, "amount")
    reason = None
    effect = None
    if ending_native - opening_native != native_postings:
        reason = "cash_postings_do_not_match_boundary_balances"
    elif first is None or last is None:
        reason = "missing_cash_boundary_fx"
    elif postings is None:
        reason = "missing_transaction_date_fx"
    else:
        effect = last - first - postings
    return {
        "currency": currency, "opening_amount": decimal_text(opening_native), "ending_amount": decimal_text(ending_native),
        "opening_value_gbp": decimal_text(first), "ending_value_gbp": decimal_text(last),
        "postings_native": decimal_text(native_postings), "postings_gbp": decimal_text(postings),
        "currency_effect_gbp": decimal_text(effect), "reason": reason,
    }


def mark_value(holding, key):
    return number(holding[key]) if holding else ZERO


def period_events(events, first, fx, combined):
    trades = {(event["account_id"], event["id"]): event for event in events if event["kind"] in {"buy", "sell"}}
    postings = []
    for raw in events:
        if raw["date"] <= first or (combined and raw["kind"] == "transfer"):
            continue
        event = fx.posting(raw)
        trade = trades.get((event["account_id"], event["related_trade_id"]))
        if trade is not None:
            event = {**event, "instrument_id": trade["instrument_id"], "instrument_name": trade["instrument_name"]}
        postings.append({**event, "external_to_scope": event["kind"] in FLOW_KINDS})
    return postings


def native_dividend(event, currency, fx):
    if event["cash_currency"] == currency:
        return number(event["cash"])
    rate, _ = fx.rate(event["date"], currency)
    if rate is not None and event["cash_gbp"] is not None:
        return number(event["cash_gbp"]) / rate
    return None


def holding_returns(opening, ending, position_events, dividends, fx):
    fields = ("price_effect_gbp", "currency_effect_gbp", "price_return_pct_native", "price_return_pct_gbp",
              "total_return_pct_native", "total_return_pct_gbp")
    values = dict.fromkeys(fields)
    reason = None
    if not opening or not ending:
        reason = "position_not_held_at_both_boundaries"
    elif position_events or opening["quantity"] != ending["quantity"]:
        reason = "position_changed_during_period"
    elif opening["quote_currency"] != ending["quote_currency"]:
        reason = "instrument_quote_currency_changed"
    if reason:
        return values, dict.fromkeys(fields, reason)

    first_native, last_native = (number(holding["value_native"]) for holding in (opening, ending))
    first_gbp, last_gbp = (number(holding["value_gbp"]) for holding in (opening, ending))
    if first_native is None or last_native is None:
        return values, dict.fromkeys(fields, "missing_holding_boundary_price")

    native_income = total(native_dividend(event, ending["quote_currency"], fx) for event in dividends)
    gbp_income = posted_amount(dividends)
    unavailable = {}
    for unit, first, last, income in (("native", first_native, last_native, native_income),
                                      ("gbp", first_gbp, last_gbp, gbp_income)):
        price_key, total_key = f"price_return_pct_{unit}", f"total_return_pct_{unit}"
        if first is None or last is None:
            unavailable.update(dict.fromkeys((price_key, total_key), "missing_holding_boundary_fx"))
            continue
        values[price_key] = (last - first) / first * HUNDRED
        if income is None:
            unavailable[total_key] = "missing_dividend_date_fx"
        else:
            values[total_key] = (last - first + income) / first * HUNDRED
    if first_gbp is not None and last_gbp is not None:
        values["price_effect_gbp"] = (last_native - first_native) * number(opening["gbp_per_unit"])
        values["currency_effect_gbp"] = last_native * (number(ending["gbp_per_unit"]) - number(opening["gbp_per_unit"]))
    else:
        unavailable.update(dict.fromkeys(fields[:2], "missing_holding_boundary_fx"))
    return values, unavailable


def holding_attribution(instrument, opening, ending, entries, fx):
    first, last = (mark_value(holding, "value_gbp") for holding in (opening, ending))
    position_events = [event for event in entries if event["kind"] in POSITION_EVENTS]
    dividends = [event for event in entries if event["kind"] == "dividend"]
    fees = [event for event in entries if event["kind"] == "fee"]
    trade_cash = posted_amount(position_events)
    income = posted_amount(dividends)
    costs = posted_amount(fees)
    returns, unavailable = holding_returns(opening, ending, position_events, dividends, fx)
    movement = None
    if first is None or last is None:
        unavailable["mark_and_trade_gain_gbp"] = "missing_holding_boundary_mark"
    elif trade_cash is None:
        unavailable["mark_and_trade_gain_gbp"] = "missing_trade_date_fx"
    else:
        movement = last - first + trade_cash
    if income is None:
        unavailable["dividends_gbp"] = "missing_dividend_date_fx"
    if costs is None:
        unavailable["linked_fees_gbp"] = "missing_fee_date_fx"
    contribution = total((movement, income, costs))
    if contribution is None:
        unavailable["contribution_gbp"] = "missing_holding_contribution_input"
    outstanding = (
        movement if returns["price_effect_gbp"] is None
        else movement - returns["price_effect_gbp"] - returns["currency_effect_gbp"]
    )
    name = (ending or opening or {"name": entries[-1]["instrument_name"]})["name"]
    amounts = {
        "opening_value_gbp": first, "ending_value_gbp": last, "gross_trade_cash_gbp": trade_cash,
        "mark_and_trade_gain_gbp": movement, "dividends_gbp": income, "linked_fees_gbp": costs,
        "contribution_gbp": contribution, "unallocated_movement_gbp": outstanding, **returns,
    }
    mark_fields = ("quantity", "quote_currency", "quote_unit", "quote", "gbp_per_unit", "value_native", "value_gbp")
    opening_mark, ending_mark = ({key: mark[key] for key in mark_fields} if mark else None for mark in (opening, ending))
    return {"instrument_id": instrument, "name": name, "unavailable": unavailable,
            "opening_mark": opening_mark, "ending_mark": ending_mark,
            **{key: decimal_text(value) for key, value in amounts.items()}}


def component_totals(holdings, cash, events):
    cash_income_and_fees = {
        "dividends": [event for event in events if event["kind"] == "dividend"],
        "linked_fees": [event for event in events if event["kind"] == "fee" and event["related_trade_id"]],
        "standalone_fees": [event for event in events if event["kind"] == "fee" and not event["related_trade_id"]],
    }
    amounts = {
        "holding_contribution_gbp": total(number(row["contribution_gbp"]) for row in holdings),
        "cash_currency_effect_gbp": total(number(row["currency_effect_gbp"]) for row in cash),
    }
    # Use known postings even when a missing sibling posting blocks a complete bucket.
    components = [number(row["mark_and_trade_gain_gbp"]) for row in holdings]
    components.extend(number(row["currency_effect_gbp"]) for row in cash)
    for key, entries in cash_income_and_fees.items():
        values = [number(event["cash_gbp"]) for event in entries]
        amounts[f"{key}_gbp"] = total(values)
        amounts[f"known_{key}_gbp"] = sum((value for value in values if value is not None), ZERO)
        components.extend(values)
    amounts["fees_gbp"] = total((amounts["linked_fees_gbp"], amounts["standalone_fees_gbp"]))
    return amounts, components


def check_reconciliation(gain, components):
    known = sum((value for value in components if value is not None), ZERO)
    residual = number(gain["value"]) - known if gain["value"] is not None else None
    status, reason = "reconciled", None
    if residual is None:
        status, reason = "unavailable", gain["reason"]
    elif None in components:
        status, reason = "partial", "missing_attribution_inputs"
    elif residual:
        status, reason = "mismatch", "attributed_components_do_not_match_investment_gain"
    return {"status": status, "reason": reason, "investment_gain_gbp": gain["value"],
            "known_components_gbp": decimal_text(known), "residual_gbp": decimal_text(residual)}


def attribution_summary(path, account_id=None, *, start=None, end=None, benchmark=None, _performance=None):
    """Return GBP attribution and a same-boundary synthetic benchmark comparison."""
    path = Path(path).resolve()
    performance = _performance if _performance is not None else performance_summary(
        path, account_id, start=start, end=end,
    )
    window = performance["window"]
    reason = performance["unavailable"].get("window", "no_comparison_window")
    gain = performance["metrics"].get("investment_gain_gbp", metric(reason=reason))
    twr = performance["metrics"].get("twr_pct", metric(reason=reason))
    with localcontext(CALCULATION_CONTEXT):
        comparison = benchmark_comparison(benchmark, window, twr)
        result = {
            "status": performance["status"], "data_class": "synthetic", "method_version": METHOD_VERSION,
            "method": dict(METHOD), "scope": performance["scope"], "window": window, "benchmark": comparison,
            "holdings": [], "cash": [], "transactions": [], "totals": {}, "unavailable": {},
            "reconciliation": {"status": "unavailable", "reason": gain["reason"], "investment_gain_gbp": gain["value"],
                               "known_components_gbp": None, "residual_gbp": None},
        }
        if performance["status"] != "ready" or window["start"] == window["end"] or "history" in performance["unavailable"]:
            if performance["status"] == "ready":
                result["status"] = "unavailable"
            result["unavailable"]["attribution"] = gain["reason"]
            return result
        valuations = performance["valuations"]
        try:
            opening = portfolio_summary(path, account_id, as_of=window["start"])
            ending = portfolio_summary(path, account_id, as_of=window["end"])
        except InvalidPortfolioScope:
            return unavailable_snapshot(result)
        if any(view["status"] != "ready" or view["revision"] != valuation["revision"]
               for view, valuation in zip((opening, ending), (valuations[0], valuations[-1]))):
            return unavailable_snapshot(result)
        first_holdings, last_holdings = ({row["instrument_id"]: row for row in view["holdings"]} for view in (opening, ending))
        first_cash, last_cash = ({row["currency"]: row for row in view["cash"]} for view in (opening, ending))
        with closing(read_database(path)) as database:
            fx = EventFx(database, valuations)
            events = period_events(ending["transactions"], window["start"], fx, account_id is None)
            holding_events, cash_events = defaultdict(list), defaultdict(list)
            for event in events:
                if event["instrument_id"]:
                    holding_events[event["instrument_id"]].append(event)
                if number(event["cash"]):
                    cash_events[event["cash_currency"]].append(event)
            holdings = [holding_attribution(key, first_holdings.get(key), last_holdings.get(key), holding_events[key], fx)
                        for key in sorted(first_holdings.keys() | last_holdings.keys() | holding_events.keys())]
        cash = [cash_attribution(key, first_cash.get(key), last_cash.get(key), cash_events[key])
                for key in sorted(first_cash.keys() | last_cash.keys() | cash_events.keys())]
        amounts, components = component_totals(holdings, cash, events)
        reconciliation = check_reconciliation(gain, components)
        statuses = {"reconciled": "ready", "partial": "partial", "unavailable": "partial", "mismatch": "unavailable"}
        result.update(status=statuses[reconciliation["status"]], holdings=holdings, cash=cash, transactions=events,
                      totals={key: decimal_text(value) for key, value in amounts.items()}, reconciliation=reconciliation)
        if reconciliation["reason"]:
            result["unavailable"]["reconciliation"] = reconciliation["reason"]
        return result


def unavailable_snapshot(result):
    reason = "boundary_snapshot_changed_during_attribution"
    result.update(status="unavailable", unavailable={"attribution": reason})
    result["reconciliation"]["reason"] = reason
    return result
