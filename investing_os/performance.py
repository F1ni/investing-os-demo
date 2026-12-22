"""Compute scoped GBP performance from committed synthetic snapshots and events."""

from collections import defaultdict
from contextlib import closing
from datetime import date
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from math import gcd
from pathlib import Path

from .fixture import iso_date
from .portfolio import InvalidPortfolioScope, build_view, decimal_text
from .store import read_database, reconcile

METHOD_VERSION = 1
ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
CALCULATION_CONTEXT = Context(prec=50)
ROOT_CONTEXT = Context(prec=72)
RATE_MIN = Decimal("-0.9999")
RATE_MAX = Decimal("1000")
ACTUAL_DAYS = Decimal(365)
ROOT_RESIDUAL_LIMIT = Decimal("1e-12")
STATIONARY_ZERO_LIMIT = Decimal("1e-45")
ROOT_BRACKET_WIDTH = Decimal("1e-36")
MULTISIGN_SEARCH_LIMIT = 128
FLOW_KINDS = {"deposit", "withdrawal", "transfer"}
EVENT_IDENTITY_FIELDS = (
    "account_id", "id", "date", "sequence", "kind", "cash_currency", "cash", "instrument_id",
    "quantity", "split_multiplier", "transfer_id", "related_trade_id",
)
METHOD = {
    "currency": "GBP",
    "flow_window": "after_opening_snapshot_through_ending_snapshot",
    "twr": "linked_snapshot_values_with_end_of_day_flows",
    "drawdown": "daily_calendar_coverage_required",
    "xirr": "annualised_actual_days_over_365",
    "xirr_short_period": "annualised_result_flagged_for_periods_under_365_days",
    "xirr_search_rate_fraction": ("-0.9999", "1000"),
    "benchmark": "no_eligible_benchmark_observations",
}


def metric(value=None, *, status=None, reason=None, **details):
    return {
        "value": decimal_text(value), "status": status or ("available" if value is not None else "unavailable"),
        "reason": reason, **details,
    }


class UncertainRoot(ValueError):
    """The stationary value is too close to zero to classify numerically."""


def scaled_coefficients(terms):
    scale = max(abs(amount) for _, amount in terms)
    coefficients = []
    for days, amount in terms:
        scaled = amount / scale
        coefficients.append((days, Decimal(scaled.numerator) / Decimal(scaled.denominator)))
    return coefficients


def possible_root_residual(terms, rate):
    powers = [-days * rate for days, _ in terms]
    largest = max(powers)
    discounted = [amount * (power - largest).exp() for power, (_, amount) in zip(powers, terms)]
    return sum(discounted, ZERO) / sum(map(abs, discounted), ZERO)


def sign_changes(terms):
    return sum((left[1] > 0) != (right[1] > 0) for left, right in zip(terms, terms[1:]))


def bisect_root(terms, left, right, left_residual):
    while right - left > ROOT_BRACKET_WIDTH:
        middle = (left + right) / 2
        residual = possible_root_residual(terms, middle)
        if residual == 0:
            return middle
        if (residual > 0) == (left_residual > 0):
            left, left_residual = middle, residual
        else:
            right = middle
    return (left + right) / 2


def certified_zero(terms, rate):
    # The original day offsets are integers. Factoring out their greatest common
    # divisor makes the NPV a polynomial in a discount factor. An exact rational
    # zero certifies a repeated root without assuming a tiny residual is zero.
    period = gcd(*(days for days, _ in terms))
    if terms[-1][0] // period > 1024:
        return False
    discount = (-period * rate).exp()
    candidate = Fraction(discount).limit_denominator(1_000_000)
    approximation = Decimal(candidate.numerator) / Decimal(candidate.denominator)
    if abs(approximation - discount) > Decimal("1e-29"):
        return False
    return sum(amount * candidate ** (days // period) for days, amount in terms) == 0


def isolate_roots(terms, lower, upper):
    changes = sign_changes(terms)
    if not changes:
        return []
    # Factor the first exponential out. It is positive everywhere, so the sign and
    # roots stay the same. The factored function's derivative has one fewer term.
    offset = terms[0][0]
    factored = [(days - offset, amount) for days, amount in terms]
    if changes == 1:
        boundaries = [lower, upper]
    else:
        derivative = [(days, -days * amount) for days, amount in factored[1:]]
        boundaries = [lower, *isolate_roots(derivative, lower, upper), upper]
    unique = sorted(set(boundaries))
    scaled = scaled_coefficients(factored)
    residues = [possible_root_residual(scaled, boundary) for boundary in unique]
    roots = []
    for index, (boundary, residue) in enumerate(zip(unique, residues)):
        if abs(residue) <= STATIONARY_ZERO_LIMIT:
            if not certified_zero(factored, boundary):
                raise UncertainRoot
            roots.append(boundary)
            residues[index] = ZERO
    for left, right, first, second in zip(unique, unique[1:], residues, residues[1:]):
        if first and second and (first > 0) != (second > 0):
            roots.append(bisect_root(scaled, left, right, first))
    return sorted(roots)


def xirr(cash_flows):
    """Find ACT/365 annual rates in the declared domain from investor-signed cash flows."""
    by_date = defaultdict(Fraction)
    for at, cash in cash_flows:
        by_date[at] += Fraction(cash)
    if len(by_date) < 2:
        return metric(reason="xirr_needs_distinct_dates", roots_pct=[])
    details = {"annualised": True, "short_period": (max(by_date) - min(by_date)).days < 365}
    nonzero = [(at, cash) for at, cash in sorted(by_date.items()) if cash]
    if not nonzero:
        return metric(status="indeterminate", reason="all_net_cash_flows_are_zero", roots_pct=[], **details)
    first = nonzero[0][0]
    terms = [((at - first).days, cash) for at, cash in nonzero]
    if not sign_changes(terms):
        return metric(status="no_admissible_root", reason="cash_flows_do_not_change_sign", roots_pct=[], **details)
    if len(terms) > MULTISIGN_SEARCH_LIMIT and sign_changes(terms) > 1:
        return metric(status="search_limited", reason="nonconventional_flow_count_exceeds_search_limit", roots_pct=[], **details)
    with localcontext(ROOT_CONTEXT):
        lower, upper = [(ONE + limit).ln() / ACTUAL_DAYS for limit in (RATE_MIN, RATE_MAX)]
        try:
            roots = isolate_roots(terms, lower, upper)
        except UncertainRoot:
            return metric(status="numerically_ambiguous", reason="stationary_npv_too_close_to_zero", roots_pct=[], **details)
        scaled = scaled_coefficients(terms)
        residuals = [abs(possible_root_residual(scaled, root)) for root in roots]
        rates_pct = [((root * ACTUAL_DAYS).exp() - ONE) * HUNDRED for root in roots]
    if not roots:
        return metric(status="not_found_in_search_domain", reason="no_root_in_declared_rate_domain", roots_pct=[], **details)
    if max(residuals) > ROOT_RESIDUAL_LIMIT:
        return metric(status="numerical_failure", reason="root_residual_exceeds_tolerance", roots_pct=[], **details)
    root_details = {
        "roots_pct": [decimal_text(rate) for rate in rates_pct],
        "relative_npv_residuals": [str(residual) for residual in residuals],
        **details,
    }
    if len(roots) != 1:
        return metric(status="ambiguous", reason="multiple_rates_in_search_domain", **root_details)
    return metric(rates_pct[0], **root_details)


def unitised_index(values, net_flows):
    """Link observed values with a declared end-of-day convention for flow dates."""
    missing = [at.isoformat() for at in sorted(net_flows) if values.get(at) is None]
    if missing:
        return [], "missing_valuation_on_external_flow_date", missing
    index = HUNDRED
    points = []
    previous_value = None
    for at, value in sorted(values.items()):
        if value is None:
            continue
        if previous_value is None:
            if value <= 0:
                return [], "nonpositive_opening_value", []
        else:
            if previous_value <= 0 or index <= 0:
                return [], "nonpositive_interval_opening_value", []
            adjusted = value - net_flows.get(at, ZERO)
            if adjusted < 0:
                return [], "negative_flow_adjusted_value", []
            index *= adjusted / previous_value
        points.append((at, index))
        previous_value = value
    return points, None, []


def drawdown(index):
    """Return the worst observed peak-to-trough loss as a positive percentage."""
    peak_at, peak_value = index[0]
    highest_loss = ZERO
    start, end = peak_at, peak_at
    for at, value in index:
        if value > peak_value:
            peak_at, peak_value = at, value
        loss = (peak_value - value) / peak_value * HUNDRED
        if loss > highest_loss:
            highest_loss, start, end = loss, peak_at, at
    return highest_loss, start.isoformat(), end.isoformat()


def snapshot_scope(database, snapshot, account_id):
    checks = reconcile(database, snapshot)
    scoped = [row for row in checks["accounts"] if account_id is None or row["account"] == account_id]
    accounts = [{"id": row["account"], "label": row["label"]} for row in scoped]
    return accounts, bool(scoped) and all(row["reconciled"] for row in scoped)


def same_event_history(earlier, ending, cutoff):
    def identities(events):
        return {tuple(event[key] for key in EVENT_IDENTITY_FIELDS) for event in events if event["date"] <= cutoff}

    return identities(earlier) == identities(ending)


def committed_flow_rate(database, snapshot, currency, *, has_dated_rates):
    if has_dated_rates:
        dated = database.execute(
            "SELECT gbp_per_unit FROM dated_fx_rate WHERE revision = ? AND date = ? AND currency = ?",
            (snapshot["revision"], snapshot["as_of"], currency),
        ).fetchone()
        if dated is not None:
            return Decimal(dated["gbp_per_unit"]), "committed_dated_fx_rate"
    closing_mark = database.execute(
        "SELECT gbp_per_unit FROM fx_rate WHERE revision = ? AND currency = ?",
        (snapshot["revision"], currency),
    ).fetchone()
    if closing_mark is not None:
        return Decimal(closing_mark["gbp_per_unit"]), "committed_snapshot_fx_rate"
    return None, None


def scope_flows(transactions, date_to_snapshot, database, start, *, combined):
    transaction_rows = []
    has_dated_rates = database.execute("PRAGMA user_version").fetchone()[0] >= 2
    for event in transactions:
        at = event["date"]
        if at <= start or event["kind"] not in FLOW_KINDS:
            continue
        gbp = event["cash_gbp"]
        rate, source = event["gbp_per_unit"], event["fx_source"]
        if gbp is None and at in date_to_snapshot:
            observed_rate, source = committed_flow_rate(
                database, date_to_snapshot[at], event["cash_currency"], has_dated_rates=has_dated_rates
            )
            if observed_rate is not None:
                rate = decimal_text(observed_rate)
                gbp = decimal_text(Decimal(event["cash"]) * observed_rate)
        included = not (combined and event["kind"] == "transfer")
        transaction_rows.append({
            "id": event["id"], "account_id": event["account_id"], "date": at, "kind": event["kind"],
            "currency": event["cash_currency"], "amount_native": event["cash"], "amount_gbp": gbp,
            "gbp_per_unit": rate, "fx_source": source, "transfer_id": event["transfer_id"],
            "included_in_scope_flow": included, "reason": "missing_transaction_date_fx" if gbp is None else None,
        })
    return transaction_rows


def aggregate_flows(rows):
    buckets = {
        "deposits": [], "withdrawals": [], "net_external": [], "transfers_in": [],
        "transfers_out": [], "net_transfers": [], "net_scope": [],
    }
    by_date = defaultdict(Decimal)
    missing_dates = set()
    for row in rows:
        kind = row["kind"]
        if kind == "deposit":
            keys = ("deposits", "net_external")
        elif kind == "withdrawal":
            keys = ("withdrawals", "net_external")
        else:
            direction = "transfers_in" if Decimal(row["amount_native"]) > 0 else "transfers_out"
            keys = (direction, "net_transfers")
        for key in keys:
            buckets[key].append(row)
        if row["included_in_scope_flow"]:
            buckets["net_scope"].append(row)
            at = date.fromisoformat(row["date"])
            if row["amount_gbp"] is None:
                missing_dates.add(row["date"])
            else:
                by_date[at] += Decimal(row["amount_gbp"])
    totals = {}
    for bucket, entries in buckets.items():
        native = defaultdict(Decimal)
        gbp = ZERO
        missing = False
        for row in entries:
            native[row["currency"]] += Decimal(row["amount_native"])
            if row["amount_gbp"] is None:
                missing = True
            else:
                gbp += Decimal(row["amount_gbp"])
        if bucket == "net_transfers" and entries and all(not row["included_in_scope_flow"] for row in entries):
            missing, gbp = False, ZERO
        totals[bucket] = {
            "native": {currency: decimal_text(value) for currency, value in sorted(native.items())},
            "gbp": None if missing else decimal_text(gbp),
            "reason": "missing_transaction_date_fx" if missing else None,
        }
    return totals, by_date, sorted(missing_dates)


def build_metrics(values, by_date, missing_dates, history_issue):
    benchmark = metric(reason=METHOD["benchmark"])
    keys = ("investment_gain_gbp", "twr_pct", "xirr_pct", "max_drawdown_pct", "sampled_max_drawdown_pct")
    first, last = min(values), max(values)
    opening, closing_value = values[first], values[last]
    common_reason = history_issue
    if common_reason is None:
        if first == last:
            common_reason = "insufficient_committed_snapshots"
        elif opening is None or closing_value is None:
            common_reason = "missing_boundary_valuation"
        elif missing_dates:
            common_reason = "missing_external_flow_fx"
    if common_reason:
        return {**{key: metric(reason=common_reason) for key in keys}, "benchmark_return_pct": benchmark}, []

    gain = closing_value - opening - sum(by_date.values(), ZERO)
    investor_flows = [(first, -opening), (last, closing_value)]
    investor_flows.extend((at, -amount) for at, amount in by_date.items())
    figures = {"investment_gain_gbp": metric(gain), "xirr_pct": xirr(investor_flows), "benchmark_return_pct": benchmark}
    index, twr_reason, missing_marks = unitised_index(values, by_date)
    if twr_reason:
        figures.update({key: metric(reason=twr_reason, missing_valuation_dates=missing_marks) for key in keys[1:] if key != "xirr_pct"})
        return figures, []
    time_weighted = index[-1][1] - HUNDRED
    flow_timing_assumed = bool(by_date)
    figures["twr_pct"] = metric(
        time_weighted, status="qualified" if flow_timing_assumed else "available",
        reason="end_of_day_flow_timing_assumption" if flow_timing_assumed else None,
    )
    loss, peak, trough = drawdown(index)
    complete = len(index) == (last - first).days + 1
    figures["sampled_max_drawdown_pct"] = metric(
        loss, status="qualified" if not complete or flow_timing_assumed else "available",
        reason="committed_valuation_dates_only" if not complete else figures["twr_pct"]["reason"],
        peak_date=peak, trough_date=trough,
    )
    figures["max_drawdown_pct"] = (
        figures["sampled_max_drawdown_pct"] if complete else metric(reason="incomplete_daily_valuation_coverage")
    )
    return figures, [{"date": at.isoformat(), "index": decimal_text(level)} for at, level in index]


def performance_summary(path, account_id=None, *, start=None, end=None):
    """Compare exact committed dates, using the latest committed correction per date."""
    try:
        if start is not None:
            iso_date(start)
        if end is not None:
            iso_date(end)
    except ValueError as error:
        raise InvalidPortfolioScope(str(error)) from None
    if start is not None and end is not None and start > end:
        raise InvalidPortfolioScope("Start date must not follow the end date.")
    result = {
        "status": "empty", "data_class": "synthetic", "method_version": METHOD_VERSION, "method": dict(METHOD),
        "scope": {"type": "combined" if account_id is None else "account", "account_id": account_id, "accounts": []},
        "window": {"start": start, "end": end, "available_as_of_dates": [], "days": None},
        "valuations": [], "flow_transactions": [], "flows": {}, "metrics": {}, "wealth_index": [],
        "unavailable": {"window": "no_committed_snapshot"},
    }
    path = Path(path).resolve()
    if not path.is_file() or not path.stat().st_size:
        return result
    with closing(read_database(path)) as database, localcontext(CALCULATION_CONTEXT):
        database.execute("BEGIN")
        by_date = {}
        for row in database.execute("SELECT * FROM snapshot ORDER BY as_of, revision DESC"):
            by_date.setdefault(row["as_of"], row)
        if not by_date:
            return result
        first = start if start is not None else min(by_date)
        last = end if end is not None else max(by_date)
        result["window"].update(start=first, end=last, available_as_of_dates=list(by_date))
        if first not in by_date or last not in by_date or first > last:
            return {**result, "status": "unavailable", "unavailable": {"window": "no_committed_snapshot_for_boundary"}}
        result["window"]["days"] = (date.fromisoformat(last) - date.fromisoformat(first)).days
        ending_accounts, ending_reconciled = snapshot_scope(database, by_date[last], account_id)
        if account_id is not None and not ending_accounts:
            raise InvalidPortfolioScope("Unknown synthetic account for the ending snapshot.")
        result["scope"]["accounts"] = ending_accounts
        ending_ids = {item["id"] for item in ending_accounts}
        ending_view = build_view(database, by_date[last]["revision"], account_id, last) if ending_reconciled else None
        ending_transactions = ending_view["transactions"] if ending_view is not None else []
        values = {}
        history_issue = None
        for cutoff, snapshot in by_date.items():
            if not first <= cutoff <= last:
                continue
            if cutoff == last:
                accounts, reconciled = ending_accounts, ending_reconciled
            else:
                accounts, reconciled = snapshot_scope(database, snapshot, account_id)
            value = None
            reason = None
            if {item["id"] for item in accounts} != ending_ids:
                reason = "inconsistent_account_scope"
                history_issue = history_issue or reason
            elif not reconciled:
                reason = "unreconciled_snapshot"
                history_issue = history_issue or reason
            else:
                view = ending_view if cutoff == last else build_view(database, snapshot["revision"], account_id, cutoff)
                total = view["totals"]
                value = total["total_value_gbp"]
                reason = total["unavailable"].get("total_value_gbp")
                if ending_view is not None and not same_event_history(view["transactions"], ending_transactions, cutoff):
                    history_issue = history_issue or "revisions_disagree_on_earlier_events"
            result["valuations"].append({"date": cutoff, "revision": snapshot["revision"], "value_gbp": value, "reason": reason})
            values[date.fromisoformat(cutoff)] = Decimal(value) if value is not None else None
        rows = scope_flows(ending_transactions, by_date, database, first, combined=account_id is None)
        flows, net_flows, missing_dates = aggregate_flows(rows)
        figures, index = build_metrics(values, net_flows, missing_dates, history_issue)
        unavailable = {}
        if missing_dates:
            unavailable["flow_fx_dates"] = missing_dates
        if history_issue is not None:
            unavailable["history"] = history_issue
        result.update({
            "status": "ready", "flow_transactions": rows, "flows": flows if ending_reconciled else {}, "metrics": figures,
            "wealth_index": index, "unavailable": unavailable,
        })
        return result
