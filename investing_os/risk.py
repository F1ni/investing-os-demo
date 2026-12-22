"""Direct synthetic portfolio exposures and calculations on explicit risk inputs."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Context, Decimal, localcontext

from .fixture import IDENTIFIER, amount, iso_date, label, validate_match
from .performance import performance_summary
from .portfolio import HUNDRED, ZERO, InvalidPortfolioScope, decimal_text, portfolio_summary


METHOD_VERSION = 1
TOP_HOLDINGS = 5
MIN_MONTHLY_OBSERVATIONS = 3
UNKNOWN = ("unknown", "Unknown")
CASH = ("cash", "Cash")
CLASS_FIELDS = {"issuer_id", "issuer", "sector", "domicile", "asset_type"}
DEMO_CLASSIFICATIONS = {
    ("sample-uk", "Synthetic UK Equity", "GBP"): {
        "issuer_id": "sample-uk", "issuer": "Synthetic UK Equity", "domicile": "United Kingdom", "asset_type": "Equity",
    },
    ("sample-us", "Synthetic US Equity", "USD"): {
        "issuer_id": "sample-us", "issuer": "Synthetic US Equity", "domicile": "United States", "asset_type": "Equity",
    },
}
BASES = {
    "issuer": "Direct holdings grouped by classified issuer ID. Cash is shown separately.",
    "sector": "Direct holding sector. Cash is shown separately and fund constituents are excluded.",
    "geography": "Issuer domicile proxy. Cash is shown separately and revenue geography is excluded.",
    "currency": "Listing quote currency and cash balance currency, valued in GBP at the snapshot rates.",
    "asset_type": "Direct instrument type, including cash. Fund constituents are excluded.",
}


@dataclass(frozen=True)
class Exposure:
    key: str
    label: str
    value: Decimal | None
    currency: str
    classification: dict | None

    def bucket(self, dimension):
        if dimension == "currency":
            return self.currency, self.currency
        if self.classification is None:
            return CASH
        if dimension == "issuer":
            issuer = self.classification.get("issuer_id")
            return UNKNOWN if issuer is None else (issuer, self.classification.get("issuer", issuer))
        field = "domicile" if dimension == "geography" else dimension
        value = self.classification.get(field)
        return UNKNOWN if value is None else (value, value)


def validated_classifications(classifications):
    if not isinstance(classifications, dict):
        raise ValueError("Synthetic classifications must be keyed by instrument ID.")
    issuer_labels = {}
    for instrument, fields in classifications.items():
        validate_match(instrument, IDENTIFIER, "classification instrument ID")
        if not isinstance(fields, dict) or not fields.keys() <= CLASS_FIELDS:
            raise ValueError("Invalid synthetic classification fields.")
        for field, value in fields.items():
            label(value)
            if value != value.strip() or value.casefold() in {"cash", "unknown"}:
                raise ValueError("Use a distinct classification label or omit that field.")
        issuer = fields.get("issuer_id")
        if issuer is not None:
            validate_match(issuer, IDENTIFIER, "issuer ID")
            issuer_label = fields.get("issuer")
            if issuer_label is not None and issuer_labels.setdefault(issuer, issuer_label) != issuer_label:
                raise ValueError("Listings of the same issuer must use a consistent issuer label.")
        elif "issuer" in fields:
            raise ValueError("An issuer label requires an issuer ID.")
    resolved = {instrument: dict(fields) for instrument, fields in classifications.items()}
    for fields in resolved.values():
        issuer = fields.get("issuer_id")
        if issuer in issuer_labels:
            fields["issuer"] = issuer_labels[issuer]
    return resolved


def fraction(value, divisor):
    return None if value is None or divisor is None or divisor <= ZERO else value * HUNDRED / divisor


def sum_values(rows):
    return None if any(row.value is None for row in rows) else sum((row.value for row in rows), ZERO)


def optional_decimal(value):
    return None if value is None else Decimal(value)


def direct_exposures(entries, denominator, source, *, denominator_reason=None):
    holdings = [entry for entry in entries if entry.classification is not None]
    cash = sum_values([entry for entry in entries if entry.classification is None])
    absolute_exposure = None if denominator is None else sum((abs(entry.value) for entry in entries), ZERO)
    allocations = {}
    for dimension, basis in BASES.items():
        grouped = defaultdict(list, {UNKNOWN: []})
        if dimension != "currency":
            grouped[CASH] = []
        for entry in entries:
            grouped[entry.bucket(dimension)].append(entry)
        rows = []
        classified = []
        for (key, name), group in grouped.items():
            value = sum_values(group)
            if key != UNKNOWN[0] and (key != CASH[0] or dimension == "asset_type"):
                classified.extend(group)
            row = {
                "key": key, "label": name, "value_gbp": decimal_text(value),
                "valued_subtotal_gbp": decimal_text(sum((item.value for item in group if item.value is not None), ZERO)),
                "weight_pct": decimal_text(fraction(value, denominator)),
                "unvalued_entries": sum(item.value is None for item in group),
            }
            if dimension == "currency":
                row["holdings_gbp"] = decimal_text(sum_values([item for item in group if item.classification is not None]))
                row["cash_gbp"] = decimal_text(sum_values([item for item in group if item.classification is None]))
            rows.append(row)
        rows.sort(key=lambda row: (row["key"] in {UNKNOWN[0], CASH[0]},
                                   -Decimal(row["valued_subtotal_gbp"]), row["key"]))
        coverage = None if absolute_exposure is None else fraction(
            sum((abs(entry.value) for entry in classified), ZERO), absolute_exposure,
        )
        allocations[dimension] = {
            "rows": rows, "source": "synthetic_snapshot" if dimension == "currency" else source,
            "basis": basis, "coverage_pct": decimal_text(coverage),
            "coverage_basis": "Share of absolute GBP exposure, including cash in the denominator.",
            "coverage_unavailable_reason": None if coverage is not None else denominator_reason or "zero_exposure",
        }

    top = []
    if denominator is not None and denominator > ZERO:
        top = sorted(holdings, key=lambda row: (-row.value, row.key))[:TOP_HOLDINGS]
    ranked = [{"instrument_id": row.key, "label": row.label, "value_gbp": decimal_text(row.value),
               "weight_pct": decimal_text(fraction(row.value, denominator))} for row in top]
    concentration = {
        "largest_holding": ranked[0] if ranked else None,
        "top_holdings": ranked,
        "top_holdings_weight_pct": decimal_text(fraction(sum((row.value for row in top), ZERO), denominator)),
        "top_limit": TOP_HOLDINGS,
        "basis": "Direct listings ranked by GBP value. Weights use portfolio value including cash.",
        "unavailable_reason": denominator_reason if denominator is None or denominator <= ZERO else None,
    }
    return {
        "denominator_gbp": decimal_text(denominator), "cash_gbp": decimal_text(cash),
        "cash_weight_pct": decimal_text(fraction(cash, denominator)),
        "allocations": allocations, "concentration": concentration,
    }


def hypothetical_exposures(entries, baseline, hypothetical, source, scope):
    if not isinstance(hypothetical, dict) or hypothetical.keys() != {"instrument_id", "amount_gbp"}:
        raise ValueError("Specify a hypothetical instrument ID and GBP amount.")
    instrument = hypothetical["instrument_id"]
    validate_match(instrument, IDENTIFIER, "hypothetical instrument ID")
    change = amount(hypothetical["amount_gbp"])
    if change <= ZERO:
        raise ValueError("The hypothetical GBP amount must be positive.")
    denominator = optional_decimal(baseline["denominator_gbp"])
    if denominator is None or denominator <= ZERO:
        raise ValueError("The hypothetical requires a complete, positive baseline valuation.")
    target = next((row for row in entries if row.classification is not None and row.key == instrument), None)
    if target is None:
        raise ValueError("The hypothetical instrument must be an existing holding in the selected scope.")
    available = next((row.value for row in entries if row.classification is None and row.currency == "GBP"), ZERO)
    if available < change:
        raise ValueError("The hypothetical GBP amount exceeds available GBP cash in the selected scope.")

    adjusted = []
    for row in entries:
        value = row.value
        if row is target:
            value += change
        if row.classification is None and row.currency == "GBP":
            value -= change
        adjusted.append(Exposure(row.key, row.label, value, row.currency, row.classification))
    after = direct_exposures(adjusted, denominator, source)
    allocation_changes = {}
    for dimension, allocation in after["allocations"].items():
        weights = {row["key"]: Decimal(row["weight_pct"]) for row in baseline["allocations"][dimension]["rows"]}
        allocation_changes[dimension] = [
            {"key": row["key"], "label": row["label"],
             "weight_change_pp": decimal_text(Decimal(row["weight_pct"]) - weights[row["key"]])}
            for row in allocation["rows"] if Decimal(row["weight_pct"]) != weights[row["key"]]
        ]
    return {
        "status": "ready", "input": {"instrument_id": instrument, "amount_gbp": decimal_text(change)},
        "assumptions": {
            "funding_currency": "GBP", "cash_scope": scope,
            "valuation": "Uses the baseline snapshot prices and FX with no fees or price impact.",
            "foreign_currency": "A non-GBP holding is funded by converting GBP cash at the baseline FX rate.",
            "combined_scope": "Combined scope treats GBP cash as a single pool for the calculation.",
        },
        "before": baseline, "after": after,
        "changes": {
            "cash_gbp": decimal_text(-change),
            "cash_weight_pp": decimal_text(fraction(-change, denominator)),
            "top_holdings_weight_pp": decimal_text(Decimal(after["concentration"]["top_holdings_weight_pct"])
                                                   - Decimal(baseline["concentration"]["top_holdings_weight_pct"])),
            "allocations": allocation_changes,
        },
    }


def risk_summary(path, account_id=None, *, as_of=None, classifications=None, hypothetical=None, compare_account=None):
    """Use the exact committed fixture marks and scope selected by the portfolio reader."""
    if classifications is not None:
        classifications = validated_classifications(classifications)
    if compare_account is not None:
        try:
            validate_match(compare_account, IDENTIFIER, "comparison account ID")
        except ValueError as error:
            raise InvalidPortfolioScope(str(error)) from None
        if compare_account == account_id:
            raise InvalidPortfolioScope("The comparison account must differ from the selected scope.")
    portfolio = portfolio_summary(path, account_id, as_of=as_of)
    if compare_account is not None and [row["id"] for row in portfolio["scope"]["accounts"]] == [compare_account]:
        raise InvalidPortfolioScope("The comparison account must differ from the selected scope.")
    metadata = {field: portfolio[field] for field in (
        "status", "data_class", "scope", "revision", "as_of", "requested_as_of", "available_as_of_dates",
        "reconciled", "freshness", "unavailable",
    )}
    result = {
        **metadata, "method_version": METHOD_VERSION,
        "denominator_basis": "Net GBP marked value of direct holdings and all cash balances in the selected scope.",
        "denominator_gbp": None, "valued_subtotal_gbp": None, "cash_gbp": None, "cash_weight_pct": None,
        "allocations": {}, "concentration": None, "hypothetical": None,
        "historical_risk": {
            "status": "unavailable", "reason": "no_eligible_regular_gbp_return_series",
            "basis": "Volatility and correlation require regularly sampled GBP returns over documented intervals.",
            "correlation": comparison_details(compare_account),
        },
        "etf_look_through": {
            "status": "unavailable", "reason": "no_dated_comparable_fund_constituent_weights",
            "basis": "Look-through and overlap require comparable dated fund constituent weights and issuer identifiers.",
        },
    }
    if portfolio["status"] != "ready":
        if hypothetical is not None:
            raise ValueError("The hypothetical requires a reconciled baseline snapshot.")
        return result

    entries = []
    for row in portfolio["holdings"]:
        instrument = row["instrument_id"]
        if classifications is None:
            known = DEMO_CLASSIFICATIONS.get((instrument, row["name"], row["quote_unit"]), {})
        else:
            known = classifications.get(instrument, {})
        entries.append(Exposure(instrument, row["name"], optional_decimal(row["value_gbp"]), row["quote_currency"], known))
    entries.extend(Exposure(row["currency"], row["currency"], optional_decimal(row["value_gbp"]), row["currency"], None)
                   for row in portfolio["cash"])
    totals = portfolio["totals"]
    denominator = optional_decimal(totals["total_value_gbp"])
    reason = totals["unavailable"].get("total_value_gbp") if denominator is None else None
    if denominator is not None and denominator <= ZERO:
        reason = "nonpositive_denominator"
    source = "bundled_synthetic_classifications" if classifications is None else "provided_synthetic_classifications"
    with localcontext(Context(prec=60)):
        baseline = direct_exposures(entries, denominator, source, denominator_reason=reason)
        result.update(baseline)
        result["valued_subtotal_gbp"] = totals["valued_subtotal_gbp"]
        if reason:
            result["unavailable"] = {"weights": reason}
            if denominator is None:
                result["status"] = "partial" if totals["valued_subtotal_gbp"] is not None else "unavailable"
        if hypothetical is not None:
            result["hypothetical"] = hypothetical_exposures(entries, baseline, hypothetical, source, result["scope"]["type"])
    result["historical_risk"] = monthly_portfolio_risk(path, account_id, result, compare_account)
    return result


def comparison_details(compare_account, intervals=(), *, reason="no_paired_eligible_gbp_return_series"):
    return {
        **interval_coverage(intervals, ()), "status": "unavailable", "reason": reason,
        "compare_account": compare_account, "pearson": None, "qualifications": [],
    }


def monthly_portfolio_risk(path, account_id, snapshot, compare_account):
    as_of = date.fromisoformat(snapshot["as_of"])
    result = {
        "status": "unavailable", "reason": "no_eligible_regular_gbp_return_series",
        "basis": "Flow-adjusted GBP returns between consecutive committed calendar month-ends.",
        "frequency": "calendar month", "periods_per_year": 12,
        "min_observations": MIN_MONTHLY_OBSERVATIONS,
        "as_of": snapshot["as_of"], "revision": snapshot["revision"],
        "window": None, "annualised_volatility_pct": None, "qualifications": [],
        "correlation": comparison_details(compare_account),
    }
    if monthrange(as_of.year, as_of.month)[1] != as_of.day:
        return result

    available = set(snapshot["available_as_of_dates"])
    month_ends = [as_of.isoformat()]
    cursor = as_of
    while cursor > date(1, 1, 31):
        cursor = cursor.replace(day=1) - timedelta(days=1)
        if cursor.isoformat() not in available:
            break
        month_ends.append(cursor.isoformat())
    month_ends.reverse()
    intervals = tuple(zip(month_ends, month_ends[1:]))
    result["window"] = {
        "start": month_ends[0], "end": month_ends[-1], "expected_observations": len(intervals),
        "eligible_observations": None, "coverage_pct": None,
    }
    if len(intervals) < MIN_MONTHLY_OBSERVATIONS:
        if compare_account is not None:
            result["correlation"] = comparison_details(compare_account, intervals, reason="insufficient_matched_observations")
        return {**result, "reason": "insufficient_consecutive_month_end_valuations"}

    returns, revisions, timing, reason = monthly_returns(path, account_id, month_ends, intervals, snapshot["revision"])
    if reason is not None:
        if returns:
            result["window"] = interval_coverage(returns, [key for key, value in returns.items() if value is not None])
        if compare_account is not None:
            result["correlation"] = comparison_details(compare_account, intervals, reason=reason)
        return {**result, "reason": reason}

    secondary = None
    compare_timing = None
    if compare_account is not None:
        try:
            secondary, comparison_revisions, compare_timing, compare_reason = monthly_returns(
                path, compare_account, month_ends, intervals, snapshot["revision"],
            )
        except InvalidPortfolioScope:
            compare_reason = "comparison_account_unavailable_at_snapshot"
        else:
            if compare_reason is None and revisions != comparison_revisions:
                compare_reason = "historical_risk_snapshot_revision_mismatch"
        if compare_reason is not None:
            details = comparison_details(compare_account, intervals, reason=compare_reason)
            if compare_reason == "incomplete_month_end_valuations":
                paired = [interval for interval in intervals if secondary[interval] is not None]
                details.update(interval_coverage(intervals, paired))
            result["correlation"] = details
            secondary = None

    stats = historical_risk(returns, secondary, periods_per_year=12, min_observations=MIN_MONTHLY_OBSERVATIONS,
                            frequency="calendar month")
    qualifications = monthly_qualifications(len(returns), timing)
    coverage = stats["correlation"]
    if coverage is not None:
        pair_qualifications = monthly_qualifications(coverage["eligible_observations"], timing or compare_timing)
        if account_id is None:
            pair_qualifications.append("comparison_account_included_in_combined_scope")
        if pair_qualifications and coverage["status"] == "ready":
            coverage["status"] = "qualified"
        result["correlation"] = {**coverage, "compare_account": compare_account, "qualifications": pair_qualifications}
    return {
        **result, "status": "qualified" if qualifications else "ready", "reason": None,
        "annualised_volatility_pct": stats["left"]["annualised_volatility_pct"], "qualifications": qualifications,
        "window": interval_coverage(returns, returns),
    }


def monthly_qualifications(sample_size, timing):
    qualifications = []
    if sample_size < 12:
        qualifications.append("fewer_than_twelve_monthly_observations")
    if timing is not None:
        qualifications.append(timing)
    return qualifications


def monthly_returns(path, account_id, month_ends, intervals, revision):
    history = performance_summary(path, account_id, start=month_ends[0], end=month_ends[-1])
    revisions = {row["date"]: row["revision"] for row in history["valuations"]}
    if revisions.get(month_ends[-1]) != revision:
        return {}, revisions, None, "historical_risk_snapshot_revision_mismatch"
    timing = history["metrics"]["twr_pct"]["reason"]
    if not history["wealth_index"]:
        return {}, revisions, None, timing
    levels = {row["date"]: Decimal(row["index"]) for row in history["wealth_index"]}
    returns = {}
    with localcontext(Context(prec=60)):
        for start, end in intervals:
            left, right = levels.get(start), levels.get(end)
            returns[start, end] = right / left - 1 if left and right is not None else None
    if any(value is None for value in returns.values()):
        return returns, revisions, timing, "incomplete_month_end_valuations"
    return returns, revisions, timing, None


def return_intervals(series):
    if not isinstance(series, dict):
        raise ValueError("GBP returns must be keyed by (start date, end date) intervals.")
    observations = {}
    for interval, value in series.items():
        if not isinstance(interval, tuple) or len(interval) != 2 or iso_date(interval[0]) >= iso_date(interval[1]):
            raise ValueError("Invalid GBP return interval.")
        if value is None:
            observations[interval] = None
            continue
        value = value if isinstance(value, Decimal) else amount(str(value))
        if not value.is_finite() or value < -1:
            raise ValueError("A simple GBP return cannot be below -100%.")
        observations[interval] = value
    intervals = sorted(observations)
    if any(first[1] > second[0] for first, second in zip(intervals, intervals[1:])):
        raise ValueError("GBP return intervals must not overlap within a series.")
    return observations


def interval_coverage(expected, eligible):
    return {
        "start": min((interval[0] for interval in expected), default=None),
        "end": max((interval[1] for interval in expected), default=None),
        "expected_observations": len(expected), "eligible_observations": len(eligible),
        "coverage_pct": decimal_text(fraction(Decimal(len(eligible)), Decimal(len(expected)))),
    }


def deviations(values):
    mean = sum(values, ZERO) / len(values)
    return [value - mean for value in values]


def volatility(observations, annualisation, minimum):
    eligible = {interval: value for interval, value in observations.items() if value is not None}
    result = {
        **interval_coverage(observations, eligible), "status": "unavailable",
        "annualised_volatility_pct": None, "reason": "insufficient_observations",
    }
    if len(eligible) >= minimum:
        squared = sum((value * value for value in deviations(list(eligible.values()))), ZERO)
        result.update(status="ready", reason=None,
                      annualised_volatility_pct=decimal_text((squared * annualisation / (len(eligible) - 1)).sqrt() * HUNDRED))
    return result


def historical_risk(left, right=None, *, periods_per_year=252, min_observations=2, frequency="trading day"):
    """Calculate risk on simple GBP returns from one regularly sampled frequency.

    Pass expected intervals as keys, including missing observations with a None
    value. Gaps may represent market closures. The caller establishes eligible
    sessions and adjusts portfolio returns for external flows before calling.
    Matching requires identical start and end dates.
    """
    if (type(periods_per_year) is not int or periods_per_year <= 0
            or type(min_observations) is not int or min_observations < 2):
        raise ValueError("Use a positive periods-per-year factor and at least two observations.")
    label(frequency)
    primary = return_intervals(left)
    secondary = None if right is None else return_intervals(right)
    with localcontext(Context(prec=60)):
        result = {
            "basis": "Simple GBP returns at the supplied sampling frequency. Correlation uses identical return intervals.",
            "frequency": frequency, "periods_per_year": periods_per_year, "min_observations": min_observations,
            "left": volatility(primary, periods_per_year, min_observations), "right": None, "correlation": None,
        }
        if secondary is None:
            return result
        result["right"] = volatility(secondary, periods_per_year, min_observations)
        matched = sorted(interval for interval in primary.keys() & secondary.keys()
                         if primary[interval] is not None and secondary[interval] is not None)
        result["correlation"] = correlation(primary, secondary, matched, min_observations)
        return result


def correlation(primary, secondary, matched, minimum):
    result = {
        **interval_coverage(primary.keys() | secondary.keys(), matched),
        "status": "unavailable", "pearson": None, "reason": "insufficient_matched_observations",
    }
    if len(matched) < minimum:
        return result
    xs = deviations([primary[interval] for interval in matched])
    ys = deviations([secondary[interval] for interval in matched])
    squared = sum((x * x for x in xs), ZERO) * sum((y * y for y in ys), ZERO)
    if not squared:
        return {**result, "reason": "constant_paired_series"}
    pearson = sum((x * y for x, y in zip(xs, ys)), ZERO) / squared.sqrt()
    pearson = min(Decimal(1), max(Decimal(-1), pearson))
    return {**result, "status": "ready", "pearson": decimal_text(pearson), "reason": None}


def fund_weights(fund):
    if (not isinstance(fund, dict) or not {"as_of", "weight_basis", "constituents"} <= fund.keys()
            or not fund.keys() <= {"as_of", "weight_basis", "constituents", "cash_pct", "unidentified_pct"}
            or not isinstance(fund["constituents"], dict)):
        raise ValueError("Specify a fund date, weight basis and constituent weights keyed by canonical issuer ID.")
    iso_date(fund["as_of"])
    label(fund["weight_basis"])
    constituents = {}
    for issuer, weight in fund["constituents"].items():
        validate_match(issuer, IDENTIFIER, "constituent issuer ID")
        if issuer in {"cash", "unknown"}:
            raise ValueError("Enter cash and unidentified exposure separately from known issuer weights.")
        constituents[issuer] = amount(str(weight))
    cash = amount(str(fund.get("cash_pct", "0")))
    unidentified = amount(str(fund.get("unidentified_pct", "0")))
    coverage = sum(constituents.values(), ZERO)
    residual = HUNDRED - coverage - cash - unidentified
    if any(weight < ZERO for weight in (*constituents.values(), cash, unidentified, residual)):
        raise ValueError("Fund weights must be nonnegative percentages that add up to at most 100%.")
    return constituents, coverage, cash, unidentified, residual


def fund_look_through(fund, portfolio_weight_pct):
    """Weight eligible unlevered net-asset exposures by their direct portfolio weight.

    Use stable lower-case canonical issuer IDs for known direct securities. Keep
    derivative, nested fund and unresolved constituent exposure unidentified.
    """
    if fund is None:
        return {"status": "unavailable", "reason": "missing_fund_constituent_weights"}
    weight = amount(str(portfolio_weight_pct))
    if not ZERO <= weight <= HUNDRED:
        raise ValueError("An eligible portfolio fund weight must be between 0% and 100%.")
    constituents, coverage, cash, unidentified, residual = fund_weights(fund)
    metadata = {"as_of": fund["as_of"], "weight_basis": fund["weight_basis"]}
    if fund["weight_basis"] != "net_assets":
        return {**metadata, "status": "unavailable", "reason": "unsupported_fund_weight_basis"}
    def exposure(value):
        return decimal_text(weight * value / HUNDRED)

    return {
        **metadata, "status": "ready" if coverage == HUNDRED else "partial", "reason": None,
        "portfolio_fund_weight_pct": decimal_text(weight), "identified_coverage_pct": decimal_text(coverage),
        "portfolio_identified_weight_pct": exposure(coverage),
        "portfolio_issuer_weights_pct": {key: exposure(value) for key, value in sorted(constituents.items())},
        "portfolio_cash_pct": exposure(cash), "portfolio_unidentified_pct": exposure(unidentified),
        "portfolio_residual_pct": exposure(residual),
        "basis": "Constituent weights are a separate view of the fund's direct portfolio weight.",
    }


def fund_overlap(left, right):
    """Sum lesser weights for shared known issuers on compatible net-asset bases."""
    result = {
        "status": "unavailable", "known_overlap_pct": None, "lower_bound": None,
        "left_identified_coverage_pct": None, "right_identified_coverage_pct": None,
    }
    if left is None or right is None:
        return {**result, "reason": "missing_fund_constituent_weights"}
    first, coverage_left, _, unidentified_left, residual_left = fund_weights(left)
    second, coverage_right, _, unidentified_right, residual_right = fund_weights(right)
    result.update(left_identified_coverage_pct=decimal_text(coverage_left),
                  right_identified_coverage_pct=decimal_text(coverage_right))
    if left["as_of"] != right["as_of"] or left["weight_basis"] != "net_assets" or right["weight_basis"] != "net_assets":
        return {**result, "reason": "incompatible_constituent_dates_or_weight_bases"}
    if not coverage_left or not coverage_right:
        return {**result, "reason": "no_identified_constituent_weights"}
    partial = bool(unidentified_left or unidentified_right or residual_left or residual_right)
    overlap = sum((min(first[key], second[key]) for key in first.keys() & second.keys()), ZERO)
    return {
        **result, "as_of": left["as_of"], "weight_basis": "net_assets", "reason": None,
        "status": "partial" if partial else "ready", "known_overlap_pct": decimal_text(overlap),
        "lower_bound": partial, "basis": "Shared identified issuer overlap in percentage of fund net assets, excluding cash.",
    }
