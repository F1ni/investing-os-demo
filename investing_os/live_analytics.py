"""Dashboard read models over accepted broker observations and saved activity."""

from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext

from .instruments import describe_listing
from .live_store import exact_sum


TOTAL_FIELDS = (
    "total_value", "investment_value", "available_cash", "in_pies", "reserved_cash",
    "broker_cost", "broker_realised_pnl", "broker_unrealised_pnl",
)
CASH_FIELDS = ("available_cash", "in_pies", "reserved_cash")
DIMENSIONS = ("issuer", "sector", "headquarters", "quote_currency", "asset_type")
UNKNOWN = ("unknown", "Unknown")
ACTIVITY_CATEGORIES = {
    "BUY": "purchase", "SELL": "sale", "DEPOSIT": "deposit", "WITHDRAW": "withdrawal",
    "FEE": "fee", "TRANSFER": "transfer", "INTEREST_ON_FREE_CASH": "interest", "LENDING_INTEREST": "interest",
}
UNAVAILABLE_PERFORMANCE = {
    "net_contributions": "reconciled_external_flows_required",
    "investment_gain": "reconciled_external_flows_required",
    "time_weighted_return": "reconciled_external_flows_and_flow_valuations_required",
    "money_weighted_return": "reconciled_external_flows_required",
    "benchmark": "comparable_benchmark_required",
    "contribution": "reconciled_positions_and_external_flows_required",
}


def _amount(value):
    return Decimal(value) if value is not None else None


def _known_sum(values):
    values = tuple(values)
    return exact_sum(values) if all(value is not None for value in values) else None


def _percent(amount, basis):
    if amount is not None and basis is not None and basis > 0:
        with localcontext() as context:
            context.prec = 40
            return amount * 100 / basis
    return None


def _cash(snapshot):
    return _known_sum(snapshot.get(key) for key in CASH_FIELDS)


def _observed_day(timestamp):
    return datetime.fromisoformat(timestamp).astimezone(UTC).date().isoformat()


def _observation(account, snapshot):
    return {"account_id": account["id"], "display_name": account["display_name"],
            "observed_at": snapshot["observed_at"], "currency": snapshot["currency"]}


def _covered(accounts):
    return [(account, account["snapshot"]) for account in accounts if account.get("snapshot") is not None]


def _position_fx_sum(snapshots, currency):
    """Sum broker-reported open-position FX impact across snapshots sharing currency."""
    values = []
    total_positions = 0
    for snapshot in snapshots:
        for holding in snapshot.get("holdings", ()):
            total_positions += 1
            fx_val = _amount(holding.get("broker_fx_impact"))
            if fx_val is not None and holding.get("broker_value_currency") == currency:
                values.append(fx_val)
    return (exact_sum(values) if values else None), len(values), total_positions


def _snapshot_basis(snapshot):
    """Return (cost, unrealised_pnl) using summary fields or compatible open positions."""
    cost = _amount(snapshot.get("broker_cost"))
    unreal = _amount(snapshot.get("broker_unrealised_pnl"))
    if cost is not None and unreal is not None:
        return cost, unreal, "broker_summary"
    holdings = snapshot.get("holdings") or []
    currency = snapshot.get("currency")
    if holdings and all(
        h.get("broker_value_currency") == currency
        and _amount(h.get("broker_cost")) is not None
        and _amount(h.get("broker_unrealised_pnl")) is not None
        for h in holdings
    ):
        return (
            exact_sum(_amount(h["broker_cost"]) for h in holdings),
            exact_sum(_amount(h["broker_unrealised_pnl"]) for h in holdings),
            "summed_positions",
        )
    return cost, unreal, None


def overview_summary(accounts):
    """Sum compatible saved balances and distinguish a covered-account subtotal."""
    covered = _covered(accounts)
    observations = [_observation(account, snapshot) for account, snapshot in covered]
    currencies = {item["currency"] for item in observations}
    result = {
        "status": "empty", "currency": None, "covered_accounts": len(covered), "total_accounts": len(accounts),
        "observations": observations, **dict.fromkeys(TOTAL_FIELDS), "total_cash": None, "basis_return_pct": None,
        "partial_broker_cost": None, "partial_broker_unrealised_pnl": None, "partial_basis_return_pct": None,
        "basis_covered_accounts": 0, "basis_coverage": "unavailable",
        "broker_fx_impact": None, "fx_covered_positions": 0, "total_positions": 0,
    }
    if not covered:
        return result
    if len(currencies) > 1:
        return {**result, "status": "mixed_currency"}
    timestamps = {item["observed_at"] for item in observations}
    snapshots = [snapshot for _, snapshot in covered]
    currency = next(iter(currencies))
    status = "asynchronous" if len(timestamps) > 1 else "broker_observed"
    if len(covered) < len(accounts):
        status = "covered_subtotal"
    fx_total, fx_covered, total_positions = _position_fx_sum(snapshots, currency)
    result.update(
        status=status, currency=currency,
        total_cash=_known_sum(_cash(snapshot) for snapshot in snapshots),
        broker_fx_impact=fx_total, fx_covered_positions=fx_covered, total_positions=total_positions,
    )
    for field in TOTAL_FIELDS:
        result[field] = _known_sum(snapshot.get(field) for snapshot in snapshots)

    # Track compatible open-position cost basis across covered accounts
    compatible_costs = []
    compatible_unreal = []
    for snapshot in snapshots:
        s_cost, s_unreal, _ = _snapshot_basis(snapshot)
        if s_cost is not None and s_unreal is not None and (
            s_cost > 0 or (s_cost == 0 and _amount(snapshot.get("investment_value")) == 0 and s_unreal == 0)
        ):
            compatible_costs.append(s_cost)
            compatible_unreal.append(s_unreal)

    result["basis_covered_accounts"] = len(compatible_costs)
    if len(compatible_costs) == len(snapshots) and all(_comparable_basis(snapshot) for snapshot in snapshots):
        total_cost = exact_sum(compatible_costs)
        total_unreal = exact_sum(compatible_unreal)
        if result["broker_cost"] is None:
            result["broker_cost"] = total_cost
        if result["broker_unrealised_pnl"] is None:
            result["broker_unrealised_pnl"] = total_unreal
        result["basis_return_pct"] = _percent(result["broker_unrealised_pnl"], result["broker_cost"])
        result["basis_coverage"] = "complete" if result["basis_return_pct"] is not None else "unavailable"
    elif compatible_costs:
        p_cost = exact_sum(compatible_costs)
        p_unreal = exact_sum(compatible_unreal)
        result["partial_broker_cost"] = p_cost
        result["partial_broker_unrealised_pnl"] = p_unreal
        result["partial_basis_return_pct"] = _percent(p_unreal, p_cost)
        result["basis_coverage"] = "partial" if result["partial_basis_return_pct"] is not None else "unavailable"
    return result


def _comparable_basis(snapshot):
    cost, unreal, _ = _snapshot_basis(snapshot)
    return cost is not None and unreal is not None and (cost > 0 or (
        cost == 0 and _amount(snapshot.get("investment_value")) == 0 and unreal == 0
    ))


def account_summaries(accounts):
    """Build per-portfolio summary cards with value, unrealised P&L, return %, cash, and freshness."""
    summaries = []
    for account in accounts:
        snapshot = account.get("snapshot")
        if snapshot is None:
            summaries.append({
                "id": account["id"],
                "display_name": account["display_name"],
                "connected": account.get("connected", True),
                "live_enabled": account.get("live_enabled", False),
                "status": account.get("status", "idle"),
                "last_attempt_at": account.get("last_attempt_at"),
                "last_success_at": account.get("last_success_at"),
                "error_code": account.get("error_code"),
                "pending_refresh": account.get("pending_refresh", False),
                "has_snapshot": False,
                "observed_at": None,
                "currency": None,
                "total_value": None,
                "investment_value": None,
                "available_cash": None,
                "total_cash": None,
                "broker_cost": None,
                "broker_unrealised_pnl": None,
                "broker_realised_pnl": None,
                "basis_return_pct": None,
                "broker_fx_impact": None,
                "fx_covered_positions": 0,
                "holdings_count": 0,
                "basis_source": None,
            })
            continue
        currency = snapshot.get("currency")
        cost, unreal, basis_source = _snapshot_basis(snapshot)
        basis_return = _percent(unreal, cost) if _comparable_basis(snapshot) else None
        fx_total, fx_covered, holdings_count = _position_fx_sum([snapshot], currency)
        summaries.append({
            "id": account["id"],
            "display_name": account["display_name"],
            "connected": account.get("connected", True),
            "live_enabled": account.get("live_enabled", False),
            "status": account.get("status", "idle"),
            "last_attempt_at": account.get("last_attempt_at"),
            "last_success_at": account.get("last_success_at"),
            "error_code": account.get("error_code"),
            "pending_refresh": account.get("pending_refresh", False),
            "has_snapshot": True,
            "observed_at": snapshot.get("observed_at"),
            "currency": currency,
            "total_value": _amount(snapshot.get("total_value")),
            "investment_value": _amount(snapshot.get("investment_value")),
            "available_cash": _amount(snapshot.get("available_cash")),
            "total_cash": _cash(snapshot),
            "broker_cost": cost,
            "broker_unrealised_pnl": unreal,
            "broker_realised_pnl": _amount(snapshot.get("broker_realised_pnl")),
            "basis_return_pct": basis_return,
            "broker_fx_impact": fx_total,
            "fx_covered_positions": fx_covered,
            "holdings_count": holdings_count,
            "basis_source": basis_source,
        })
    return summaries


def holding_canonical_key(holding, identity=None):
    """Return a strict listing identity key that never merges different share classes or venues."""
    if identity is None:
        identity = describe_listing(holding)
    if identity and identity.get("status") == "verified" and identity.get("listing") is not None:
        listing = identity["listing"]
        return f"{listing.ticker.lower()}-{listing.isin.lower()}-{listing.currency.lower()}"
    listing_id = holding.get("listing_id")
    if listing_id:
        return str(listing_id)
    ticker = (holding.get("ticker") or "unknown").strip().lower()
    isin = (holding.get("isin") or "noisin").strip().lower()
    ccy = (holding.get("quote_currency") or "unknown").strip().lower()
    return f"broker-{ticker}-{isin}-{ccy}"


def consolidated_holdings(accounts, *, daily_resolver=None, research_by_issuer=None):
    """Aggregate overlapping holdings across accounts using verified listing identities only.

    Different share classes (e.g., GOOG vs GOOGL), different venues, or distinct quote units
    remain strictly separate. Combined unrealised return uses total unrealised profit divided
    by total compatible open-position cost basis rather than averaging percentages.
    """
    covered = _covered(accounts)
    if not covered:
        return []
    currencies = {snapshot.get("currency") for _, snapshot in covered}
    common_currency = next(iter(currencies)) if len(currencies) == 1 else None
    combined_total = (
        exact_sum(_amount(snapshot["total_value"]) for _, snapshot in covered)
        if common_currency and all(_amount(snapshot.get("total_value")) is not None for _, snapshot in covered)
        else None
    )

    groups = {}
    for account, snapshot in covered:
        for holding in snapshot.get("holdings", ()):
            detail = holding_details(holding, snapshot)
            identity = detail["identity"]
            key = holding_canonical_key(holding, identity)
            val_ccy = holding.get("broker_value_currency")
            # Keep incompatible valuation currencies separate if a multi-currency account set is passed
            bucket_key = (key, val_ccy)
            daily = daily_resolver(account, snapshot, holding) if daily_resolver else None
            leg = {
                "account_id": account["id"],
                "account_name": account["display_name"],
                "observed_at": snapshot.get("observed_at"),
                "listing_id": holding.get("listing_id"),
                "ticker": holding.get("ticker"),
                "quantity": _amount(holding.get("quantity")),
                "quote": _amount(holding.get("quote")),
                "quote_currency": holding.get("quote_currency"),
                "average_price_paid": _amount(holding.get("average_price_paid")),
                "broker_value": _amount(holding.get("broker_value")),
                "broker_value_currency": val_ccy,
                "broker_cost": _amount(holding.get("broker_cost")),
                "broker_unrealised_pnl": _amount(holding.get("broker_unrealised_pnl")),
                "broker_fx_impact": _amount(holding.get("broker_fx_impact")),
                "basis_return_pct": detail["basis_return_pct"],
                "weight_pct": detail["weight_pct"],
                "daily": daily,
            }
            if bucket_key not in groups:
                groups[bucket_key] = {
                    "canonical_key": key,
                    "sample": holding,
                    "identity": identity,
                    "broker_value_currency": val_ccy,
                    "legs": [],
                }
            groups[bucket_key]["legs"].append(leg)

    consolidated = []
    for bucket in groups.values():
        sample = bucket["sample"]
        identity = bucket["identity"]
        legs = bucket["legs"]
        val_ccy = bucket["broker_value_currency"]

        quantities = [leg["quantity"] for leg in legs]
        total_qty = exact_sum(quantities) if all(q is not None for q in quantities) else None
        values = [leg["broker_value"] for leg in legs]
        total_value = exact_sum(values) if all(v is not None for v in values) else None

        # Weighted average purchase price in native quote currency when all legs share quote_currency
        quote_currencies = {leg["quote_currency"] for leg in legs}
        same_quote_ccy = len(quote_currencies) == 1
        weighted_avg_price = None
        if (same_quote_ccy and total_qty is not None and total_qty > 0
                and all(leg["average_price_paid"] is not None and leg["quantity"] is not None for leg in legs)):
            with localcontext() as ctx:
                ctx.prec = 40
                weighted_avg_price = sum(
                    (leg["quantity"] * leg["average_price_paid"] for leg in legs), Decimal(0)
                ) / total_qty

        # Compatible open-position cost basis and unrealised P&L
        costs = [leg["broker_cost"] for leg in legs]
        unreals = [leg["broker_unrealised_pnl"] for leg in legs]
        all_basis = all(c is not None and c > 0 for c in costs) and all(u is not None for u in unreals)
        partial_legs = [leg for leg in legs if leg["broker_cost"] is not None and leg["broker_cost"] > 0 and leg["broker_unrealised_pnl"] is not None]
        if all_basis:
            total_cost = exact_sum(costs)
            total_unreal = exact_sum(unreals)
            basis_return_pct = _percent(total_unreal, total_cost)
            basis_status = "complete"
        elif partial_legs:
            total_cost = exact_sum(leg["broker_cost"] for leg in partial_legs)
            total_unreal = exact_sum(leg["broker_unrealised_pnl"] for leg in partial_legs)
            basis_return_pct = _percent(total_unreal, total_cost)
            basis_status = "partial"
        else:
            total_cost = exact_sum(costs) if all(c is not None for c in costs) else None
            total_unreal = exact_sum(unreals) if all(u is not None for u in unreals) else None
            basis_return_pct = None
            basis_status = "unavailable"

        fx_legs = [leg["broker_fx_impact"] for leg in legs if leg["broker_fx_impact"] is not None]
        total_fx = exact_sum(fx_legs) if fx_legs else None

        # Latest quote across legs (prefer most recently observed)
        latest_leg = max(legs, key=lambda l: l["observed_at"] or "")
        weight_pct = (
            _percent(total_value, combined_total)
            if common_currency == val_ccy and combined_total is not None and combined_total > 0 and total_value is not None and total_value >= 0
            else (legs[0]["weight_pct"] if len(legs) == 1 else None)
        )

        # Combine daily analytics across legs without duplicating share-price movement
        merged_daily = _merge_daily_legs(legs)

        listing = (identity or {}).get("listing")
        research_url = None
        research_title = None
        if listing and research_by_issuer:
            report = research_by_issuer.get(listing.issuer)
            if report:
                research_url = f"/research/{report['company']}/{report['id']}"
                research_title = report["title"]

        consolidated.append({
            "canonical_key": bucket["canonical_key"],
            "listing_id": sample.get("listing_id"),
            "ticker": sample.get("ticker"),
            "isin": sample.get("isin"),
            "name": sample.get("name"),
            "quote_currency": sample.get("quote_currency"),
            "identity": identity,
            "quantity": total_qty,
            "quote": latest_leg["quote"],
            "quote_observed_at": latest_leg["observed_at"] if latest_leg["quote"] is not None else None,
            "average_price_paid": weighted_avg_price,
            "broker_value": total_value,
            "broker_value_currency": val_ccy,
            "broker_cost": total_cost,
            "broker_unrealised_pnl": total_unreal,
            "broker_fx_impact": total_fx,
            "fx_covered_accounts": len(fx_legs),
            "basis_return_pct": basis_return_pct,
            "basis_status": basis_status,
            "weight_pct": weight_pct,
            "account_count": len(legs),
            "account_name": legs[0]["account_name"] if len(legs) == 1 else f"{len(legs)} portfolios",
            "accounts": sorted(legs, key=lambda l: (l["broker_value"].copy_negate() if l["broker_value"] is not None else Decimal(0), l["account_name"].casefold())),
            "daily": merged_daily,
            "research_url": research_url,
            "research_title": research_title,
        })
    return consolidated


def _merge_daily_legs(legs):
    """Combine per-account daily analytics for the same instrument into one consolidated daily dict."""
    valid = [leg["daily"] for leg in legs if leg.get("daily") is not None]
    if not valid:
        return None
    if len(valid) == 1:
        merged = dict(valid[0])
        if len(legs) > 1 and merged.get("daily_pnl_gbp") is not None:
            merged["is_estimate"] = True
            merged["pnl_method"] = "estimated_current_qty_impact"
        return merged
    primary = max(valid, key=lambda d: (d.get("status") == "ready", d.get("price_observed_at") or ""))
    merged = dict(primary)
    pnl_legs = [d for d in valid if d.get("daily_pnl_gbp") is not None]
    session_dates = {d.get("session_date") for d in pnl_legs if d.get("session_date")}
    if len(session_dates) > 1:
        # Never sum daily P&L across different trading session dates
        merged["daily_pnl_gbp"] = None
        merged["daily_price_effect_gbp"] = None
        merged["daily_fx_effect_gbp"] = None
        merged["pnl_method"] = "asynchronous_sessions"
        merged["is_estimate"] = True
        return merged
    if pnl_legs:
        merged["daily_pnl_gbp"] = exact_sum(d["daily_pnl_gbp"] for d in pnl_legs)
        merged["is_estimate"] = any(d.get("is_estimate") for d in pnl_legs) or len(pnl_legs) < len(legs)
        merged["pnl_method"] = (
            "estimated_current_qty_impact" if merged["is_estimate"] else "actual_daily_pnl"
        )
        price_effs = [d["daily_price_effect_gbp"] for d in pnl_legs if d.get("daily_price_effect_gbp") is not None]
        fx_effs = [d["daily_fx_effect_gbp"] for d in pnl_legs if d.get("daily_fx_effect_gbp") is not None]
        merged["daily_price_effect_gbp"] = exact_sum(price_effs) if len(price_effs) == len(pnl_legs) else None
        merged["daily_fx_effect_gbp"] = exact_sum(fx_effs) if len(fx_effs) == len(pnl_legs) else None
        merged["intraday_trades_count"] = sum(d.get("intraday_trades_count", 0) for d in valid)
    return merged


def holding_details(holding, snapshot):
    """Annotate a saved holding with verified labels and account-currency ratios."""
    identity = describe_listing(holding)
    value = _amount(holding.get("broker_value"))
    same_currency = holding.get("broker_value_currency") == snapshot.get("currency")
    return {
        **holding, "identity": identity,
        "canonical_key": holding_canonical_key(holding, identity),
        "basis_return_pct": (_percent(_amount(holding.get("broker_unrealised_pnl")),
                                      _amount(holding.get("broker_cost"))) if same_currency else None),
        "weight_pct": (_percent(value, _amount(snapshot.get("total_value")))
                       if same_currency and value is not None and value >= 0 else None),
    }


def _listing_group(record, identity):
    label = (identity["name"] if identity and identity.get("name") else record.get("name") or record.get("ticker") or "Unknown")
    return record.get("listing_id") or f"broker:{record.get('ticker', '')}", label


def _listing_meta(record, identity):
    key = holding_canonical_key(record, identity)
    if identity and identity["status"] in {"verified", "historical"}:
        return {"ticker": identity["ticker"], "identity_status": identity["status"], "is_cash": False, "canonical_key": key}
    return {"ticker": record.get("ticker"), "identity_status": "unresolved", "is_cash": False, "canonical_key": key}


def _issuer_group(record, identity):
    if identity and identity["status"] == "historical":
        return _listing_group(record, identity)
    listing = identity["listing"] if identity else None
    if listing:
        return listing.issuer, listing.name.split(" Class ", 1)[0]
    return UNKNOWN


def _classified(value):
    return (value.casefold(), value) if value else UNKNOWN


def _quote_currency(currency):
    return _classified("GBP" if currency in {"GBp", "GBX"} else currency)


def _holding_groups(holding, identity):
    listing = identity["listing"] if identity else None
    return {
        "holdings": _listing_group(holding, identity), "issuer": _issuer_group(holding, identity),
        "sector": _classified(listing.sector) if listing else UNKNOWN,
        "headquarters": _classified(listing.headquarters) if listing else UNKNOWN,
        "quote_currency": _quote_currency(holding.get("quote_currency")),
        "asset_type": _classified(listing.asset_type) if listing else UNKNOWN,
    }


def _weighted_rows(groups, basis, meta=None):
    rows = []
    for (key, label), values in groups.items():
        row = {"key": key, "label": label, "value": exact_sum(values)}
        row["weight_pct"] = _percent(row["value"], basis)
        if meta and key in meta:
            row.update(meta[key])
        rows.append(row)
    return sorted(rows, key=lambda row: (row.get("is_cash", False), row["value"].copy_negate(), row["label"].casefold(), row["key"]))


def allocation_summary(accounts, *, include_cash=False):
    """Weight direct holdings, with optional cash in the account currency."""
    result = {"status": "empty", "reason": None, "currency": None, "date": None, "basis": None, "include_cash": include_cash,
              "investment_value": None, "cash_value": None, "total_value": None,
              "dimensions": {key: [] for key in DIMENSIONS}, "holdings": [], "investment_cash": []}
    covered = _covered(accounts)
    if not covered:
        return result
    if len(covered) != len(accounts):
        return {**result, "status": "incomplete"}
    currencies = {snapshot["currency"] for _, snapshot in covered}
    if len(currencies) != 1:
        return {**result, "status": "mixed_currency"}
    days = {_observed_day(snapshot["observed_at"]) for _, snapshot in covered}
    if len(days) != 1:
        return {**result, "status": "different_dates"}
    currency = next(iter(currencies))
    holdings = [holding for _, snapshot in covered for holding in snapshot["holdings"]]
    cash = _known_sum(_cash(snapshot) for _, snapshot in covered)
    result.update(currency=currency, date=next(iter(days)))
    if any(holding["broker_value_currency"] != currency for holding in holdings):
        return {**result, "status": "invalid_basis", "reason": "holding_currency_mismatch"}
    values = [Decimal(holding["broker_value"]) for holding in holdings]
    if any(value < 0 for value in values):
        return {**result, "status": "invalid_basis", "reason": "negative_holding_value"}
    if include_cash and (cash is None or cash < 0):
        reason = "cash_unavailable" if cash is None else "negative_cash"
        return {**result, "status": "invalid_basis", "reason": reason}
    investment_value = exact_sum(values)
    total_value = exact_sum((investment_value, cash)) if cash is not None and cash >= 0 else None
    result.update(investment_value=investment_value, cash_value=cash, total_value=total_value)
    basis = total_value if include_cash else investment_value
    if cash is not None and cash >= 0:
        cash_basis = total_value
        if cash_basis > 0:
            result["investment_cash"] = _weighted_rows({("investments", "Investments"): [investment_value],
                                                         ("cash", "Cash"): [cash]}, cash_basis)
    if basis is None or basis <= 0:
        return {**result, "status": "invalid_basis", "reason": "no_positive_value"}
    groups = {key: defaultdict(list) for key in (*DIMENSIONS, "holdings")}
    holding_meta = {}
    verified_group_key = {}
    for holding, value in zip(holdings, values):
        identity = describe_listing(holding)
        listing_key, listing_label = _listing_group(holding, identity)
        if identity and identity.get("status") == "verified":
            canonical = holding_canonical_key(holding, identity)
            listing_key = verified_group_key.setdefault(canonical, listing_key)
        holding_meta.setdefault(listing_key, _listing_meta(holding, identity))
        for dimension, group in _holding_groups(holding, identity).items():
            if dimension == "holdings":
                group = (listing_key, listing_label)
            groups[dimension][group].append(value)
    if include_cash and cash:
        groups["holdings"][("cash", "Cash")].append(cash)
        holding_meta["cash"] = {"ticker": None, "identity_status": "cash", "is_cash": True}
        for dimension in DIMENSIONS:
            label = "Cash (currency breakdown unavailable)" if dimension == "quote_currency" else "Cash"
            groups[dimension][("cash", label)].append(cash)
    return {
        **result, "status": "ready", "basis": basis,
        "dimensions": {key: _weighted_rows(groups[key], basis) for key in DIMENSIONS},
        "holdings": _weighted_rows(groups["holdings"], basis, holding_meta),
    }


def compact_allocation_rows(rows, basis, *, other_label, limit=6):
    """Summarise positions while preserving the basis and explicit coverage rows."""
    separate = {"cash", UNKNOWN[0]}
    positions = [row for row in rows if row["key"] not in separate]
    if len(positions) <= limit:
        return rows
    other_value = exact_sum(row["value"] for row in positions[limit:])
    return [
        *positions[:limit],
        {"label": other_label, "value": other_value, "weight_pct": _percent(other_value, basis)},
        *(row for row in rows if row["key"] in separate),
    ]


def classification_coverage(rows, invested_value):
    """Share of invested value with a known classification, excluding cash."""
    known_value = exact_sum(row["value"] for row in rows if row["key"] not in {"cash", UNKNOWN[0]})
    return _percent(known_value, invested_value)


def _date_range(start, end):
    for boundary in (start, end):
        if boundary is not None and date.fromisoformat(boundary).isoformat() != boundary:
            raise ValueError("Use YYYY-MM-DD for dates.")
    if start and end and start > end:
        raise ValueError("The start date must be on or before the end date.")
    return start or "0001-01-01", end or "9999-12-31"


def _history_point(observations):
    snapshot = observations[0][1]
    latest = max(item["observed_at"] for _, item in observations)
    return {
        "date": _observed_day(latest), "observed_at": latest if len(observations) == 1 else None,
        "currency": snapshot["currency"], "total_value": exact_sum(item["total_value"] for _, item in observations),
        "observations": [_observation(account, item) for account, item in observations],
    }


def observed_history(accounts, histories, *, start=None, end=None):
    """Select saved points and combine only complete same-UTC-day observations."""
    first, last = _date_range(start, end)
    result = {"status": "empty", "currency": None, "points": [], "value_change": None,
              "unavailable": UNAVAILABLE_PERFORMANCE.copy(), "combined": len(accounts) > 1,
              "excluded_days": {"incomplete": 0, "mixed_currency": 0}}
    if not accounts:
        return result
    per_day = defaultdict(dict)
    points = []
    for account in accounts:
        for snapshot in histories.get(account["id"], ()):
            timestamp = snapshot["observed_at"]
            day = _observed_day(timestamp)
            if not first <= day <= last:
                continue
            if len(accounts) == 1:
                points.append(_history_point([(account, snapshot)]))
                continue
            previous = per_day[day].get(account["id"])
            if previous is None or timestamp > previous[1]["observed_at"]:
                per_day[day][account["id"]] = (account, snapshot)
    excluded = result["excluded_days"]
    for observations in per_day.values():
        if len(observations) != len(accounts):
            excluded["incomplete"] += 1
            continue
        if len({snapshot["currency"] for _, snapshot in observations.values()}) > 1:
            excluded["mixed_currency"] += 1
            continue
        points.append(_history_point(list(observations.values())))
    if not points:
        status = "mixed_currency" if excluded["mixed_currency"] else "no_matching_observations" if per_day else "empty"
        return {**result, "status": status}
    if len({point["currency"] for point in points}) > 1:
        return {**result, "status": "mixed_currency"}
    points.sort(key=lambda point: (point["date"], point["observed_at"] or ""))
    with localcontext() as context:
        context.prec = 256
        change = points[-1]["total_value"] - points[0]["total_value"] if len(points) > 1 else None
    return {**result, "status": "ready" if len(points) > 1 else "single_observation",
            "currency": points[0]["currency"], "points": points, "value_change": change}


def _activity_day(timestamp):
    return timestamp if len(timestamp) == 10 else _observed_day(timestamp)


def _activities(accounts, activities, start, end):
    first, last = _date_range(start, end)
    for account in accounts:
        for item in activities.get(account["id"], ()):
            if first <= _activity_day(item["occurred_at"]) <= last:
                identity = describe_listing(item)
                key = item.get("side") if item["stream"] == "orders" else item["kind"]
                category = "dividend" if item["stream"] == "dividends" else ACTIVITY_CATEGORIES.get(key, "other")
                yield {**item, "account_id": account["id"], "account_name": account["display_name"],
                       "category": category, "identity": identity}


def _activity_issuer(item):
    group = _issuer_group(item, item["identity"])
    return _listing_group(item, item["identity"]) if group == UNKNOWN else group


def _period_totals(rows, length):
    totals = defaultdict(list)
    for item in rows:
        totals[_activity_day(item["occurred_at"])[:length]].append(item["amount"])
    return [{"period": period, "amount": exact_sum(values)} for period, values in sorted(totals.items())]


def dividend_summary(accounts, activities, *, start=None, end=None):
    """Report signed saved dividend amounts by payment date and payment currency."""
    groups = defaultdict(list)
    for item in _activities(accounts, activities, start, end):
        if item["category"] == "dividend":
            groups[item["currency"]].append(item)
    results = []
    for currency, rows in sorted(groups.items()):
        issuers = defaultdict(list)
        for item in rows:
            issuers[_activity_issuer(item)].append(item["amount"])
        results.append({
            "currency": currency, "total": exact_sum(item["amount"] for item in rows),
            "monthly": _period_totals(rows, 7), "annual": _period_totals(rows, 4),
            "issuers": [{"key": key, "label": label, "amount": exact_sum(values)}
                        for (key, label), values in sorted(issuers.items(), key=lambda entry: entry[0][1].casefold())],
            "transactions": sorted(rows, key=lambda item: item["occurred_at"], reverse=True),
        })
    return results


def activity_page(accounts, activities, *, start=None, end=None, search="", company="", category="",
                  sort="newest", page=1, page_size=25):
    """Filter and paginate the caller's bounded collection of saved activity."""
    if sort not in {"newest", "oldest", "company"} or type(page) is not int or page < 1:
        raise ValueError("Choose a valid sort order and page.")
    if type(page_size) is not int or not 1 <= page_size <= 100:
        raise ValueError("Choose a page size from 1 to 100.")
    rows = list(_activities(accounts, activities, start, end))
    companies = dict(_activity_issuer(row) for row in rows if row["identity"])
    categories = sorted({row["category"] for row in rows})
    if company:
        rows = [row for row in rows if row["identity"] and _activity_issuer(row)[0] == company]
    if category:
        rows = [row for row in rows if row["category"] == category]
    if search.strip():
        rows = [row for row in rows if _matches_activity(row, search.strip().casefold())]
    rows.sort(key=lambda row: row["occurred_at"], reverse=sort != "oldest")
    if sort == "company":
        rows.sort(key=lambda row: _activity_issuer(row)[1].casefold() if row["identity"] else "")
    page_count = max(1, (len(rows) + page_size - 1) // page_size)
    page = min(page, page_count)
    offset = (page - 1) * page_size
    return {
        "items": rows[offset:offset + page_size], "total": len(rows), "page": page, "page_count": page_count,
        "companies": [{"key": key, "label": label}
                      for key, label in sorted(companies.items(), key=lambda pair: pair[1].casefold())],
        "categories": categories,
    }


def _matches_activity(row, search):
    identity = row["identity"] or {}
    fields = (row["account_name"], row["category"], row["kind"], row["currency"],
              identity.get("name", ""), identity.get("ticker", ""), row.get("ticker") or "")
    return any(search in value.casefold() for value in fields)
