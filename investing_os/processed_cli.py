"""Grant-scoped portfolio outputs for approved model recipients."""

import argparse
from datetime import UTC, date, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys

from .daily_analytics import holding_daily_movement, todays_movers
from .instruments import describe_listing
from .live_analytics import (
    account_summaries, allocation_summary, consolidated_holdings, observed_history, overview_summary,
)
from .live_reconstruction import holding_period_returns, portfolio_chart_model
from .live_store import ACCOUNT_ID, AccountStoreError, LiveStore, checked_name, exact_sum
from .market_data import MarketDataCache, market_cache_path
from .paths import external_path, private_database_path
from .research import RESEARCH_ROOT, research_index


RECIPIENTS = {"codex", "antigravity"}
SECTIONS = {"balances", "holdings", "activity", "performance", "allocation", "gains", "daily"}
RANGES = ("1d", "1w", "1m", "3m", "ytd", "1y", "max")
MAX_GRANT_BYTES = 32_768
BALANCE_FIELDS = ("source", "observed_at", "currency", "total_value", "investment_value", "available_cash",
                  "in_pies", "reserved_cash", "coverage")
RECONCILIATION_FIELDS = ("status", "scope", "summary_residual", "holdings_residual")
HOLDING_FIELDS = ("isin", "name", "quote_currency", "quantity", "quote", "broker_value",
                  "broker_value_currency", "broker_cost", "broker_unrealised_pnl", "broker_fx_impact")
ACTIVITY_FIELDS = ("stream", "kind", "occurred_at", "currency", "amount", "isin", "name",
                   "quote_currency", "quantity", "quote", "side", "gross_per_share", "broker_fx_rate",
                   "broker_realised_pnl")
CHARGE_FIELDS = ("kind", "currency", "amount", "occurred_at")
VALUE_HISTORY_FIELDS = ("observed_at", "currency", "total_value")
BROKER_GAIN_FIELDS = ("currency", "broker_realised_pnl", "broker_unrealised_pnl")


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate grant keys.")
    return result


def authorize(grant_path, recipient, accounts, sections, today, *, select_by_name=False):
    """Validate explicit selection and field grants before opening the private store."""
    if recipient not in RECIPIENTS or not sections or not sections <= SECTIONS:
        raise ValueError("Invalid processed-data scope.")
    if accounts is not None and (not accounts or len(accounts) != len(set(accounts))
                                 or not all(ACCOUNT_ID.fullmatch(account) for account in accounts)):
        raise ValueError("Invalid processed-data scope.")
    supplied = grant_path.expanduser()
    if (supplied.suffix != ".json" or supplied.is_symlink() or supplied.is_junction()
            or not supplied.is_file()):
        raise ValueError("An external grant JSON file is required.")
    path = external_path(supplied)
    if os.name != "nt" and (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077):
        raise ValueError("The grant must be owner-only.")
    with path.open("rb") as source:
        raw = source.read(MAX_GRANT_BYTES + 1)
    if len(raw) > MAX_GRANT_BYTES:
        raise ValueError("The grant exceeds the supported size.")
    grant = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)
    if (not isinstance(grant, dict)
            or set(grant) != {"schema_version", "recipient", "purpose", "approved_until", "accounts"}
            or type(grant["schema_version"]) is not int or grant["schema_version"] != 1
            or grant["recipient"] != recipient or grant["purpose"] != "portfolio_education"
            or not isinstance(grant["approved_until"], str)
            or not isinstance(grant["accounts"], dict)):
        raise ValueError("Invalid processed-data grant.")
    expires = date.fromisoformat(grant["approved_until"])
    if expires.isoformat() != grant["approved_until"] or expires < today:
        raise ValueError("The grant has expired or has an invalid date.")
    if accounts is None:
        if select_by_name:
            accounts = tuple(
                account for account, allowed in grant["accounts"].items()
                if isinstance(allowed, list) and all(isinstance(section, str) for section in allowed)
                and sections <= set(allowed) <= SECTIONS
            )
        elif len(grant["accounts"]) != 1:
            raise ValueError("Select an approved account or use a grant for exactly one account.")
        else:
            accounts = tuple(grant["accounts"])
    if not accounts:
        raise ValueError("No accounts grant all requested fields.")
    for account in accounts:
        allowed = grant["accounts"].get(account)
        if (not ACCOUNT_ID.fullmatch(account) or not isinstance(allowed, list)
                or not all(isinstance(section, str) for section in allowed)
                or not sections <= set(allowed) <= SECTIONS):
            raise ValueError("Account fields have not been granted to this recipient.")
    return accounts


def select_portfolios(store, account_ids, names):
    requested = tuple(checked_name(name) for name in names)
    if len(set(requested)) != len(requested):
        raise ValueError("Select each portfolio once.")
    matches = {name: [] for name in requested}
    for account_id in account_ids:
        try:
            account = store.get_account(account_id)
        except AccountStoreError as error:
            if str(error) != "account_not_found":
                raise
            continue
        name = account["display_name"]
        if account["connected"] and name in matches:
            matches[name].append(account_id)
    if any(len(ids) != 1 for ids in matches.values()):
        raise ValueError("A requested portfolio is unavailable or ambiguous.")
    return tuple(matches[name][0] for name in requested)


def project(row, keys):
    return {key: row.get(key) for key in keys}


def public_security(record):
    identity = describe_listing(record)
    if identity is None:
        return {}
    status = identity["status"]
    if status == "unresolved":
        name = record.get("name")
        return {"identity_status": status, "name": name if name != record.get("ticker") else None}
    result = {"identity_status": status, "name": identity["name"], "ticker": identity["ticker"]}
    if status == "historical":
        successor = identity["successor"]
        result["successor"] = {"name": successor.name, "ticker": successor.ticker,
                               "effective_date": identity["effective_date"], "source": identity["source"]}
    else:
        listing = identity["listing"]
        result.update(issuer=listing.issuer, exchange=listing.exchange, sector=listing.sector,
                      sources=list(listing.sources))
    return result


def combined_balances(snapshots):
    """Add comparable broker-reported totals with explicit coverage and times."""
    if not snapshots or any(snapshot is None for snapshot in snapshots):
        return {"status": "unavailable", "reason": "missing_account_snapshot"}
    currency = {row["currency"] for row in snapshots}
    if (len(currency) != 1 or None in currency
            or any(row["total_value"] is None for row in snapshots)):
        return {"status": "unavailable", "reason": "incompatible_or_missing_valuation"}
    total = exact_sum(row["total_value"] for row in snapshots)
    return {
        "status": "qualified", "reason": "latest_individual_broker_observations",
        "currency": currency.pop(), "total_value": format(total, "f"),
        "earliest_observed_at": min(row["observed_at"] for row in snapshots),
        "latest_observed_at": max(row["observed_at"] for row in snapshots),
    }


def processed_allocation(accounts, limit):
    allocation = allocation_summary(accounts)
    return {
        "status": allocation["status"], "currency": allocation["currency"], "date": allocation["date"],
        "includes_cash": False, "scope": "direct_holdings",
        "basis": format(allocation["basis"], "f") if allocation["basis"] is not None else None,
        "dimensions": {
            dimension: {
                "truncated": len(rows) > limit,
                "groups": [{"label": item["label"], "value": format(item["value"], "f"),
                            "weight_pct": format(item["weight_pct"], "f")} for item in rows[:limit]],
            }
            for dimension, rows in allocation["dimensions"].items()
        },
    }


def saved_value_comparison(accounts, histories):
    history = observed_history(accounts, histories)
    points = history["points"]
    return {
        "status": history["status"], "scope": "unadjusted_saved_values", "currency": history["currency"],
        "value_change": format(history["value_change"], "f") if history["value_change"] is not None else None,
        "first_observed_date": points[0]["date"] if points else None,
        "last_observed_date": points[-1]["date"] if points else None,
        "observation_count": len(points),
    }


def _fmt_dec(value):
    return format(value, "f") if value is not None else None


def _market_cache_for_store(store):
    raw_path = getattr(store, "path", None)
    if isinstance(raw_path, (str, Path)):
        cache_file = market_cache_path(raw_path)
        if cache_file.exists():
            return MarketDataCache(cache_file)
    return None


def _safe_activities(store, account_id, snapshot, *, stream=None, limit=1000):
    if not snapshot or "revision" not in snapshot:
        return [], False
    try:
        kwargs = {"through_revision": snapshot["revision"], "limit": limit}
        if stream is not None:
            kwargs["stream"] = stream
        rows = store.activity(account_id, **kwargs)
    except Exception:
        return [], False
    if not isinstance(rows, list):
        return [], False
    return rows, len(rows) < limit


def _public_daily_entry(holding, daily):
    return {
        **public_security(holding),
        "isin": holding.get("isin"),
        "quote_currency": holding.get("quote_currency"),
        "latest_price": _fmt_dec(daily["latest_price"]),
        "previous_close": _fmt_dec(daily["previous_close"]),
        "previous_close_date": daily["previous_close_date"],
        "daily_change_native": _fmt_dec(daily["daily_change_native"]),
        "daily_change_pct": _fmt_dec(daily["daily_change_pct"]),
        "daily_pnl_gbp": _fmt_dec(daily["daily_pnl_gbp"]),
        "daily_price_effect_gbp": _fmt_dec(daily["daily_price_effect_gbp"]),
        "daily_fx_effect_gbp": _fmt_dec(daily["daily_fx_effect_gbp"]),
        "pnl_method": daily["pnl_method"],
        "is_estimate": daily["is_estimate"],
        "is_previous_session": daily["is_previous_session"],
        "is_delayed": daily["is_delayed"],
        "freshness": daily["freshness"],
        "price_observed_at": daily["price_observed_at"],
    }


def _processed_daily(positions, limit):
    movers = todays_movers(positions, limit=min(limit, 5))
    return {
        "status": movers["status"],
        "total_daily_pnl_gbp": _fmt_dec(movers["total_daily_pnl_gbp"]),
        "pnl_status": movers["pnl_status"],
        "covered_count": movers["covered_count"],
        "pnl_covered_count": movers["pnl_covered_count"],
        "total_count": movers["total_count"],
        "any_estimate": movers["any_estimate"],
        "any_previous_session": movers["any_previous_session"],
        "any_delayed": movers["any_delayed"],
        "gainers": [_public_daily_entry(item, item["daily"]) for item in movers["gainers"]],
        "decliners": [_public_daily_entry(item, item["daily"]) for item in movers["decliners"]],
        "largest_gbp_impact": [_public_daily_entry(item, item["daily"]) for item in movers["monetary"]],
        "holdings": [_public_daily_entry(item, item["daily"]) for item in positions[:limit]],
    }


def _verified_performance_payload(chart):
    if not chart or not chart.get("reconciled"):
        return None
    m = chart.get("metrics")
    if not m or m.get("status") != "ready":
        return None
    totals = (chart.get("reconstruction") or {}).get("totals") or {}
    return {
        "range": chart["range"],
        "currency": chart["currency"],
        "window_origin": chart["window_origin"],
        "is_inception_verified": chart["is_inception_verified"],
        "start_date": m["start_date"],
        "end_date": m["end_date"],
        "point_count": m["point_count"],
        "opening_value": _fmt_dec(m["opening_value"]),
        "ending_value": _fmt_dec(m["ending_value"]),
        "net_contributions": _fmt_dec(m["net_contributions"]),
        "investment_gain": _fmt_dec(m["investment_gain"]),
        "twr_pct": m["twr_pct"],
        "xirr_pct": m["xirr_pct"],
        "max_drawdown_pct": m["max_drawdown_pct"],
        "volatility_annualised_pct": m["volatility_annualised_pct"],
        "dividends": _fmt_dec(totals.get("dividends")),
        "interest": _fmt_dec(totals.get("interest")),
        "fees": _fmt_dec(totals.get("fees")),
        "realised_pnl": _fmt_dec(totals.get("realised_pnl")),
        "coverage_label": chart["coverage_label"],
        "limitations": chart["limitations"],
    }


def _research_links_for_holding(holding, research_root):
    identity = describe_listing(holding)
    listing = (identity or {}).get("listing")
    if not listing or research_root is None:
        return []
    reports = research_index(research_root, issuer=listing.issuer)
    out = []
    for rep in reports:
        md_rel = f"research/{rep['company']}/{rep['id']}.md"
        html_rel = f"research/{rep['company']}/{rep['id']}.html" if rep["html_companion_status"] == "present" else None
        out.append({
            "company": rep["company"],
            "id": rep["id"],
            "title": rep["title"],
            "research_date": rep["research_date"] or rep["file_date"],
            "reporting_period": rep["reporting_period"],
            "dashboard_url": f"/research/{rep['company']}/{rep['id']}",
            "markdown_path": md_rel,
            "html_path": html_rel,
        })
    return out


def _matches_company_query(holding, query):
    if not query:
        return True
    q = query.strip().casefold()
    pub = public_security(holding)
    fields = (
        pub.get("name") or "",
        pub.get("ticker") or "",
        pub.get("issuer") or "",
        holding.get("isin") or "",
    )
    return any(q in field.casefold() for field in fields)


def _public_consolidated_entry(row, research_root):
    reports = _research_links_for_holding(row, research_root)
    return {
        **public_security(row),
        "isin": row.get("isin"),
        "quote_currency": row.get("quote_currency"),
        "quantity": _fmt_dec(row.get("quantity")),
        "quote": _fmt_dec(row.get("quote")),
        "average_price_paid": _fmt_dec(row.get("average_price_paid")),
        "broker_value": _fmt_dec(row.get("broker_value")),
        "broker_value_currency": row.get("broker_value_currency"),
        "broker_cost": _fmt_dec(row.get("broker_cost")),
        "broker_unrealised_pnl": _fmt_dec(row.get("broker_unrealised_pnl")),
        "basis_return_pct": _fmt_dec(row.get("basis_return_pct")),
        "basis_status": row.get("basis_status"),
        "broker_fx_impact": _fmt_dec(row.get("broker_fx_impact")),
        "weight_pct": _fmt_dec(row.get("weight_pct")),
        "account_count": row.get("account_count", 1),
        "accounts": [
            {
                "display_name": leg["account_name"],
                "quantity": _fmt_dec(leg.get("quantity")),
                "average_price_paid": _fmt_dec(leg.get("average_price_paid")),
                "broker_value": _fmt_dec(leg.get("broker_value")),
                "broker_cost": _fmt_dec(leg.get("broker_cost")),
                "broker_unrealised_pnl": _fmt_dec(leg.get("broker_unrealised_pnl")),
                "basis_return_pct": _fmt_dec(leg.get("basis_return_pct")),
                "broker_fx_impact": _fmt_dec(leg.get("broker_fx_impact")),
            }
            for leg in row.get("accounts", ())
        ],
        "has_research": bool(reports),
        "research_reports": reports,
    }


def _gains_summary(accounts, limit):
    """Build broker-reported unrealised/realised P&L, top gain contributors, and FX impact summary."""
    summary = overview_summary(accounts)
    consolidated = consolidated_holdings(accounts)
    with_pnl = [r for r in consolidated if r.get("broker_unrealised_pnl") is not None]
    with_pnl.sort(key=lambda r: (-r["broker_unrealised_pnl"], (r.get("isin") or "")))
    total_unreal = summary.get("broker_unrealised_pnl")
    contributors = []
    for row in with_pnl[:limit]:
        share = None
        if (summary["status"] != "mixed_currency"
                and total_unreal is not None and total_unreal > 0
                and row.get("basis_status") == "complete"):
            share = format(row["broker_unrealised_pnl"] * Decimal(100) / total_unreal, "f")
        contributors.append({
            **public_security(row),
            "isin": row.get("isin"),
            "broker_value_currency": row.get("broker_value_currency"),
            "broker_cost": _fmt_dec(row.get("broker_cost")),
            "broker_value": _fmt_dec(row.get("broker_value")),
            "broker_unrealised_pnl": _fmt_dec(row.get("broker_unrealised_pnl")),
            "basis_return_pct": _fmt_dec(row.get("basis_return_pct")),
            "share_of_total_unrealised_pct": share,
            "broker_fx_impact": _fmt_dec(row.get("broker_fx_impact")),
        })

    fx_rows = [r for r in consolidated if r.get("broker_fx_impact") is not None]
    fx_rows.sort(key=lambda r: (-abs(r["broker_fx_impact"]), (r.get("isin") or "")))
    fx_summary = {
        "currency": summary.get("currency"),
        "total_broker_fx_impact": _fmt_dec(summary.get("broker_fx_impact")),
        "fx_covered_positions": summary.get("fx_covered_positions", 0),
        "total_positions": summary.get("total_positions", 0),
        "holdings": [
            {
                **public_security(r),
                "isin": r.get("isin"),
                "quote_currency": r.get("quote_currency"),
                "broker_value_currency": r.get("broker_value_currency"),
                "broker_fx_impact": _fmt_dec(r.get("broker_fx_impact")),
                "broker_unrealised_pnl": _fmt_dec(r.get("broker_unrealised_pnl")),
            }
            for r in fx_rows[:limit]
        ],
    }

    return {
        "source": "trading212_broker_reported",
        "status": summary["status"],
        "currency": summary["currency"],
        "broker_cost": _fmt_dec(summary["broker_cost"]),
        "broker_unrealised_pnl": _fmt_dec(summary["broker_unrealised_pnl"]),
        "basis_return_pct": _fmt_dec(summary["basis_return_pct"]),
        "basis_coverage": summary["basis_coverage"],
        "partial_broker_cost": _fmt_dec(summary["partial_broker_cost"]),
        "partial_broker_unrealised_pnl": _fmt_dec(summary["partial_broker_unrealised_pnl"]),
        "partial_basis_return_pct": _fmt_dec(summary["partial_basis_return_pct"]),
        "broker_realised_pnl": _fmt_dec(summary["broker_realised_pnl"]),
        "broker_fx_impact": _fmt_dec(summary["broker_fx_impact"]),
        "top_unrealised_contributors": contributors,
        "fx_impact_summary": fx_summary,
    }


def _period_movements_payload(positions, cache, range_code, *, min_drop_pct=None, limit=25):
    if range_code not in {"1w", "1m", "3m", "ytd", "1y", "max"}:
        return None
    raw = holding_period_returns(positions, cache, range_code=range_code)
    ready = [r for r in raw if r["status"] == "ready"]
    ready.sort(key=lambda r: (r["price_change_pct"], (r.get("isin") or "")))

    def _fmt_row(r):
        return {
            **public_security(r),
            "isin": r.get("isin"),
            "quote_currency": r.get("quote_currency"),
            "start_date": r["start_date"],
            "end_date": r["end_date"],
            "start_price": _fmt_dec(r["start_price"]),
            "end_price": _fmt_dec(r["end_price"]),
            "price_change_native": _fmt_dec(r["price_change_native"]),
            "price_change_pct": _fmt_dec(r["price_change_pct"]),
            "adjustment_convention": r["adjustment_convention"],
            "source": r["source"],
        }

    out = {
        "range": range_code,
        "status": "ready" if ready else "unavailable",
        "covered_count": len(ready),
        "total_count": len(raw),
        "holdings": [_fmt_row(r) for r in ready[:limit]],
    }
    if min_drop_pct is not None:
        threshold = -abs(Decimal(str(min_drop_pct)))
        drops = [r for r in ready if r["price_change_pct"] <= threshold]
        out["min_drop_pct"] = format(abs(Decimal(str(min_drop_pct))), "f")
        out["matching_drops"] = [_fmt_row(r) for r in drops[:limit]]
    return out


def read_processed(store, account_ids, sections, limit, *, range_code="max", company=None,
                   min_drop_pct=None, research_root=RESEARCH_ROOT):
    """Query each granted account explicitly and expose allowlisted fields only."""
    accounts = []
    selected = []
    balances = []
    histories = {}
    all_activities = {}
    orders_by_account = {}
    orders_complete_by_account = {}
    cache = _market_cache_for_store(store)
    for account_id in account_ids:
        scope = store.portfolio(account_id)
        if len(scope["accounts"]) != 1 or scope["accounts"][0]["id"] != account_id:
            raise ValueError("Approved account unavailable.")
        account = scope["accounts"][0]
        if not account["connected"]:
            raise ValueError("Approved account is disconnected.")
        selected.append(account)
        snapshot = account["snapshot"]
        row = {"display_name": account["display_name"],
               "snapshot_status": "available" if snapshot else "unavailable",
               "observed_at": snapshot["observed_at"] if snapshot else None}
        if "balances" in sections:
            balance = project(snapshot, BALANCE_FIELDS) if snapshot else None
            if balance is not None:
                balance["reconciliation"] = project(snapshot["reconciliation"], RECONCILIATION_FIELDS)
            balances.append(balance)
            row["balances"] = balance
        if "holdings" in sections:
            raw_holdings = [
                h for h in (snapshot["holdings"] if snapshot else ())
                if _matches_company_query(h, company)
            ]
            row["holdings"] = [
                {
                    **project(holding, HOLDING_FIELDS),
                    **public_security(holding),
                    "research_reports": _research_links_for_holding(holding, research_root),
                }
                for holding in raw_holdings[:limit]
            ]
            row["holdings_truncated"] = len(raw_holdings) > limit
            row["holdings_observed_at"] = snapshot["observed_at"] if snapshot else None
        if "daily" in sections:
            acc_orders, orders_complete = (
                _safe_activities(store, account_id, snapshot, stream="orders", limit=1000)
                if cache else ([], False)
            )
            orders_by_account[account_id] = acc_orders
            orders_complete_by_account[account_id] = orders_complete
            daily_positions = [
                {
                    **holding,
                    "daily": holding_daily_movement(
                        holding, snapshot, cache=cache, orders=acc_orders, orders_complete=orders_complete,
                    ),
                }
                for holding in (snapshot.get("holdings", ()) if snapshot else ())
            ]
            daily_payload = _processed_daily(daily_positions, limit)
            period_mv = _period_movements_payload(daily_positions, cache, range_code, min_drop_pct=min_drop_pct, limit=limit)
            if period_mv is not None:
                daily_payload["period_movements"] = period_mv
            row["daily"] = daily_payload
        if "activity" in sections:
            events = store.activity(account_id, through_revision=snapshot["revision"], limit=limit) if snapshot else []
            row["activity"] = [
                {**project(event, ACTIVITY_FIELDS), **public_security(event),
                 "charge_observations": [project(charge, CHARGE_FIELDS)
                                         for charge in event.get("charge_observations", ())]}
                for event in events
            ]
            row["activity_limit"] = limit
        if "performance" in sections:
            history = store.history(account_id, through_revision=snapshot["revision"], limit=limit) if snapshot else []
            histories[account_id] = history
            reconstructible = bool(history and all("holdings" in mark and "available_cash" in mark for mark in history))
            acc_events = _safe_activities(store, account_id, snapshot, limit=1000)[0] if reconstructible else []
            all_activities[account_id] = acc_events
            verified_perf = None
            limitations = []
            if reconstructible:
                chart = portfolio_chart_model(
                    [account], {account_id: history}, {account_id: acc_events},
                    cache=cache, range_code=range_code, activity_limit=1000,
                )
                verified_perf = _verified_performance_payload(chart)
                limitations = chart.get("limitations", [])
            perf_payload = {
                "status": "ready" if verified_perf is not None else "unavailable",
                "reason": None if verified_perf is not None else "historical_valuations_and_flow_reconciliation_required",
                "sample_limit": limit,
                "saved_values": [project(mark, VALUE_HISTORY_FIELDS) for mark in history],
                "observed_value_change": saved_value_comparison([account], histories),
            }
            if verified_perf is not None:
                perf_payload["verified_performance"] = verified_perf
            elif limitations:
                perf_payload["limitations"] = limitations
            row["performance"] = perf_payload
        if "allocation" in sections:
            row["allocation"] = processed_allocation([account], limit)
        if "gains" in sections:
            gains = project(snapshot or {}, BROKER_GAIN_FIELDS)
            acc_card = account_summaries([account])[0]
            acc_gains_detail = _gains_summary([account], limit)
            row["gains"] = {
                **gains,
                "broker_cost": _fmt_dec(acc_card["broker_cost"]),
                "basis_return_pct": _fmt_dec(acc_card["basis_return_pct"]),
                "broker_fx_impact": _fmt_dec(acc_card["broker_fx_impact"]),
                "top_unrealised_contributors": acc_gains_detail["top_unrealised_contributors"],
                "fx_impact_summary": acc_gains_detail["fx_impact_summary"],
                "source": "trading212_broker_reported",
                "status": "available" if any(gains[field] is not None for field in BROKER_GAIN_FIELDS[1:])
                else "unavailable",
            }
        accounts.append(row)
    result = {"status": "ready", "schema_version": 1, "data_class": "private_processed",
              "sections": sorted(sections), "accounts": accounts}
    if "balances" in sections and len(accounts) > 1:
        result["combined_balance"] = combined_balances(balances)
    if "holdings" in sections and (len(accounts) > 1 or company):
        cons = consolidated_holdings(selected)
        if company:
            cons = [r for r in cons if _matches_company_query(r, company)]
        result["consolidated_holdings"] = [_public_consolidated_entry(r, research_root) for r in cons[:limit]]
    if "gains" in sections and len(accounts) > 1:
        result["combined_gains"] = _gains_summary(selected, limit)
    if "daily" in sections and len(accounts) > 1:
        def _daily_for(account, snapshot, holding):
            return holding_daily_movement(
                holding, snapshot, cache=cache,
                orders=orders_by_account.get(account["id"]),
                orders_complete=orders_complete_by_account.get(account["id"], False),
            )
        cons_daily = consolidated_holdings(selected, daily_resolver=_daily_for)
        comb_daily = _processed_daily(cons_daily, limit)
        period_mv = _period_movements_payload(cons_daily, cache, range_code, min_drop_pct=min_drop_pct, limit=limit)
        if period_mv is not None:
            comb_daily["period_movements"] = period_mv
        result["combined_daily"] = comb_daily
    if "performance" in sections and len(accounts) > 1:
        result["combined_observed_value_change"] = saved_value_comparison(selected, histories)
        reconstructible_all = all(
            histories.get(acc["id"]) and all("holdings" in m and "available_cash" in m for m in histories[acc["id"]])
            for acc in selected
        )
        if reconstructible_all:
            comb_chart = portfolio_chart_model(
                selected, histories, all_activities, cache=cache, range_code=range_code, activity_limit=1000,
            )
            comb_verified = _verified_performance_payload(comb_chart)
            if comb_verified is not None:
                result["combined_verified_performance"] = comb_verified
    if "allocation" in sections and len(accounts) > 1:
        result["combined_allocation"] = processed_allocation(selected, limit)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--grant", type=Path, help="Owner grant JSON. Defaults to grant-RECIPIENT.json beside the private database.")
    parser.add_argument("--recipient", choices=sorted(RECIPIENTS), required=True)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--account", action="append", help="Approved local account ID. Repeat to select more than one.")
    selection.add_argument("--portfolio", action="append", help="Exact approved portfolio name. Repeat for a comparison.")
    parser.add_argument("--section", choices=sorted(SECTIONS), action="append", required=True)
    parser.add_argument("--range", choices=RANGES, default="max", help="Performance or price movement period (1d, 1w, 1m, 3m, ytd, 1y, max).")
    parser.add_argument("--company", help="Optional company name, verified ticker, issuer, or ISIN filter for holdings.")
    parser.add_argument("--min-drop-pct", type=float, help="Optional positive percentage drop threshold (e.g. 10 for a 10%% drop) over --range.")
    parser.add_argument("--limit", type=int, choices=range(1, 101), metavar="1..100", default=25)
    args = parser.parse_args()
    try:
        sections = set(args.section)
        database = private_database_path(args.data_dir)
        grant = args.grant if args.grant is not None else database.with_name(f"grant-{args.recipient}.json")
        accounts = authorize(grant, args.recipient, args.account, sections, datetime.now(UTC).date(),
                             select_by_name=args.portfolio is not None)
        store = LiveStore(database)
        if args.portfolio:
            accounts = select_portfolios(store, accounts, args.portfolio)
        result = read_processed(
            store, accounts, sections, args.limit, range_code=args.range,
            company=args.company, min_drop_pct=args.min_drop_pct,
        )
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, ArithmeticError):
        print(json.dumps({"status": "error", "message": "Grant, account scope or private observations unavailable."}),
              file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
