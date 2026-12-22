"""Prepare owner-local dashboard views using saved observations."""

from datetime import date
from decimal import Decimal, localcontext
from urllib.parse import urlencode

from .daily_analytics import holding_daily_movement, todays_movers
from .live_analytics import (
    account_summaries, activity_page, allocation_summary, classification_coverage, compact_allocation_rows,
    consolidated_holdings, dividend_summary,
    holding_canonical_key, holding_details, observed_history, overview_summary,
)
from .live_reconstruction import holding_performance_breakdown, portfolio_chart_model
from .market_data import MarketDataCache, market_cache_path
from .periods import trailing_start
from .research import research_index


HISTORY_LIMIT = 100
ACTIVITY_LIMIT = 1000
TRANSACTION_PAGE_SIZE = 12
PROMINENT_CLASSIFICATION_COVERAGE = 75
ALLOCATION_UNAVAILABLE = {
    "empty": "There is no saved Trading 212 snapshot for this selection.",
    "incomplete": "Allocation needs saved values for each selected portfolio.",
    "different_dates": "Allocation needs observations from the same UTC date.",
    "mixed_currency": "Allocation needs comparable account currencies.",
    "holding_currency_mismatch": "A saved holding value uses a different currency from its portfolio.",
    "negative_holding_value": "A saved holding has a negative value. Allocation requires nonnegative holding values.",
    "cash_unavailable": "Cash is unavailable in the selected snapshots.",
    "negative_cash": "The saved net cash balance is negative and cannot be shown as a slice.",
    "no_positive_value": "The selected snapshots have no positive value to allocate.",
}
CLASSIFICATION_BREAKDOWNS = (
    ("issuer", "Issuer allocation", "risk-issuer"),
    ("quote_currency", "Trading currency", "risk-currency"),
    ("sector", "Sector", "risk-sector"),
    ("headquarters", "Company headquarters", "risk-geography"),
    ("asset_type", "Asset type", "risk-asset-type"),
)
STOCK_RANGES = (("1d", "1D"), ("1w", "1W"), ("1m", "1M"), ("3m", "3M"), ("ytd", "YTD"), ("1y", "1Y"), ("max", "MAX"))
HOLDING_SORTS = (
    ("value", "Market value"),
    ("daily_pct", "Daily % movement"),
    ("daily_pnl", "Daily gain/loss (£)"),
    ("total_return", "Unrealised return %"),
    ("gain", "Unrealised gain (£)"),
    ("name", "Name"),
)
MOVER_SORTS = (
    ("movers", "Top movers"),
    ("daily_pct", "Daily %"),
    ("daily_pnl", "Daily £ impact"),
    ("total_return", "Unrealised return %"),
    ("value", "Holding value"),
)
ACTIVITY_SORTS = (("newest", "Newest first"), ("oldest", "Oldest first"), ("company", "Company"))
FILTER_NAMES = ("q", "company", "type", "from", "to", "sort", "p", "details", "range", "cash", "sector", "mode", "contrib", "msort")


def view_filters(params):
    return {name: params[name] for name in FILTER_NAMES if params.get(name) and len(params[name]) <= 120}


def portfolio_url(path, account, as_of, filters):
    def link(**changes):
        params = {"account": account, "as_of": as_of, **filters, **changes}
        query = urlencode({key: value for key, value in params.items() if value is not None and value != ""})
        return f"{path}?{query}" if query else path
    return link


def saved_rows(store, accounts, *, limit, stream=None, history=False, start=None, end=None):
    return {
        account["id"]: (
            store.history(account["id"], limit=limit, through_revision=account["snapshot"]["revision"])
            if history else
            store.activity(account["id"], limit=limit, through_revision=account["snapshot"]["revision"],
                           stream=stream, occurred_from=start, occurred_to=end)
        )
        for account in accounts if account["snapshot"] is not None
    }


def _market_cache(store):
    cache_file = market_cache_path(store.path)
    return MarketDataCache(cache_file) if cache_file.exists() else None


def _research_by_issuer(research_root):
    issuers = {}
    for report in research_index(research_root):
        for issuer in report["issuer_evidence"]:
            issuers.setdefault(issuer, report)
    return issuers


def holdings_view(accounts, research_root, filters, *, holdings_page, cache=None, orders_by_account=None,
                  orders_complete_by_account=None, consolidate=True):
    orders_by_account = orders_by_account or {}
    orders_complete_by_account = orders_complete_by_account or {}
    research_by_issuer = _research_by_issuer(research_root) if holdings_page else None

    if consolidate:
        def resolve_daily(account, snapshot, holding):
            return holding_daily_movement(
                holding, snapshot, cache=cache,
                orders=orders_by_account.get(account["id"]),
                orders_complete=orders_complete_by_account.get(account["id"], False),
            )
        positions = consolidated_holdings(
            accounts, daily_resolver=resolve_daily, research_by_issuer=research_by_issuer,
        )
    else:
        positions = []
        for account in accounts:
            if account["snapshot"] is None:
                continue
            acc_orders = orders_by_account.get(account["id"])
            acc_complete = orders_complete_by_account.get(account["id"], False)
            for holding in account["snapshot"]["holdings"]:
                detail = holding_details(holding, account["snapshot"])
                daily = holding_daily_movement(
                    holding, account["snapshot"], cache=cache,
                    orders=acc_orders, orders_complete=acc_complete,
                )
                positions.append({**detail, "account_name": account["display_name"], "daily": daily})
        if research_by_issuer:
            for row in positions:
                listing = (row["identity"] or {}).get("listing")
                report = research_by_issuer.get(listing.issuer) if listing else None
                if report:
                    row["research_url"] = f"/research/{report['company']}/{report['id']}"
                    row["research_title"] = report["title"]

    available_sectors = sorted({
        listing.sector for row in positions if (listing := (row["identity"] or {}).get("listing")) and listing.sector
    })
    query = filters.get("q", "").strip().casefold()
    sector = filters.get("sector")
    if holdings_page and query:
        positions = [row for row in positions if query in " ".join((
            row.get("ticker") or "", row.get("name") or "", (row["identity"] or {}).get("ticker") or "",
            (row["identity"] or {}).get("name") or "",
        )).casefold()]
    if holdings_page and sector:
        positions = [row for row in positions if sector == (
            listing.sector if (listing := (row["identity"] or {}).get("listing")) and listing.sector else "Unknown"
        )]
    sort = filters.get("sort", "value") if holdings_page else "value"
    positions = sort_positions(positions, sort)
    return positions, available_sectors


def sort_positions(positions, sort):
    rows = list(positions)
    if sort == "name":
        rows.sort(key=lambda row: ((row["identity"] or {}).get("name") or row.get("ticker") or "").casefold())
    elif sort == "daily_pct":
        rows.sort(key=lambda row: (
            (row.get("daily") or {}).get("daily_change_pct") is None,
            Decimal((row.get("daily") or {}).get("daily_change_pct") or "0").copy_negate(),
            (row.get("ticker") or "").casefold(),
        ))
    elif sort == "daily_pnl":
        rows.sort(key=lambda row: (
            (row.get("daily") or {}).get("daily_pnl_gbp") is None,
            Decimal((row.get("daily") or {}).get("daily_pnl_gbp") or "0").copy_negate(),
            (row.get("ticker") or "").casefold(),
        ))
    elif sort == "total_return":
        rows.sort(key=lambda row: (
            row.get("basis_return_pct") is None,
            Decimal(row.get("basis_return_pct") or "0").copy_negate(),
            (row.get("ticker") or "").casefold(),
        ))
    else:
        field = "broker_unrealised_pnl" if sort == "gain" else "broker_value"

        def ranking(row):
            value = row.get(field)
            return row.get("broker_value_currency") or "", value is None, Decimal(value or "0").copy_negate()
        rows.sort(key=ranking)
    return rows


def dashboard_allocation(accounts, *, include_cash):
    allocation = allocation_summary(accounts, include_cash=include_cash)
    if allocation["status"] == "ready":
        unreconciled = any(
            ((account.get("snapshot") or {}).get("reconciliation") or {}).get("status") == "holdings_unreconciled"
            for account in accounts
        )
        return allocation, ("Allocation uses the sum of displayed holdings. The broker investment total differs."
                            if unreconciled else None)

    reason = allocation["reason"] or allocation["status"]
    notice = ALLOCATION_UNAVAILABLE[reason]
    if reason in {"cash_unavailable", "negative_cash"}:
        investments = allocation_summary(accounts)
        if investments["status"] == "ready":
            return investments, f"{notice} Showing investments only."
    if not include_cash and reason == "no_positive_value" and (allocation["cash_value"] or 0) > 0:
        notice = "No open investments in this selection. Switch to Include cash to view the cash balance."
    return allocation, notice


def portfolio_details(store, accounts, page, filters, research_root, *, all_connected_accounts=None):
    context = {}
    cache = _market_cache(store)
    card_source = all_connected_accounts if all_connected_accounts is not None else accounts
    context["account_cards"] = account_summaries(card_source)
    context["holdings_unreconciled"] = any(
        ((account.get("snapshot") or {}).get("reconciliation") or {}).get("status") == "holdings_unreconciled"
        for account in accounts
    )
    context["ribbon_summary"] = overview_summary(card_source) if card_source else None
    if page == "overview":
        context["mover_sorts"] = MOVER_SORTS
    if page in {"overview", "performance"}:
        histories = saved_rows(store, accounts, history=True, limit=HISTORY_LIMIT)
        all_activities = saved_rows(store, accounts, limit=ACTIVITY_LIMIT)
        period = filters.get("range", "max")
        if period not in {"1d", "1w", "1m", "3m", "ytd", "1y", "max", "all"}:
            raise ValueError("Choose an available observation range.")
        mode = filters.get("mode", "value")
        if mode not in {"value", "performance"}:
            raise ValueError("Choose an available chart mode.")
        show_contrib = filters.get("contrib") == "yes"
        chart = portfolio_chart_model(
            accounts, histories, all_activities, cache=cache,
            range_code=period, mode=mode, show_contributions=show_contrib, activity_limit=ACTIVITY_LIMIT,
        )
        latest = max((rows[0]["observed_at"][:10] for rows in histories.values() if rows), default=None)
        obs_start = trailing_start(latest, period) if latest and period not in {"all", "max", "1d"} else None
        context.update(
            metrics=overview_summary(accounts),
            value_history=observed_history(accounts, histories, start=obs_start),
            chart=chart,
            history_limited=any(len(rows) == HISTORY_LIMIT for rows in histories.values()),
        )
    if page in {"overview", "risk"}:
        include_cash = (filters.get("cash", "yes") != "no") if page == "overview" else (filters.get("cash") == "yes")
        allocation, notice = dashboard_allocation(accounts, include_cash=include_cash)
        context.update(allocation=allocation, allocation_notice=notice)
        context["holding_allocation_rows"] = compact_allocation_rows(
            allocation["holdings"], allocation["basis"], other_label="Other holdings",
        )
        if page == "risk" and allocation["status"] == "ready" and allocation["investment_value"] > 0:
            context.update(risk_breakdowns=[], low_coverage_breakdowns=[])
            for dimension, title, section_id in CLASSIFICATION_BREAKDOWNS:
                rows = allocation["dimensions"][dimension]
                coverage = classification_coverage(rows, allocation["investment_value"])
                breakdown = {"dimension": dimension, "title": title, "id": section_id, "coverage": coverage}
                if coverage >= PROMINENT_CLASSIFICATION_COVERAGE:
                    context["risk_breakdowns"].append(breakdown)
                else:
                    context["low_coverage_breakdowns"].append(breakdown)
            context["issuer_allocation_rows"] = compact_allocation_rows(
                allocation["dimensions"]["issuer"], allocation["basis"], other_label="Other issuers",
            )
    if page in {"overview", "holdings", "performance"}:
        orders_by_account = saved_rows(store, accounts, stream="orders", limit=ACTIVITY_LIMIT) if cache is not None else {}
        orders_complete = {acc_id: len(rows) < ACTIVITY_LIMIT for acc_id, rows in orders_by_account.items()}
        positions, sectors = holdings_view(
            accounts, research_root, filters, holdings_page=page == "holdings",
            cache=cache, orders_by_account=orders_by_account, orders_complete_by_account=orders_complete,
            consolidate=page in {"overview", "holdings"},
        )
        context.update(positions=positions, sectors=sectors, sorts=HOLDING_SORTS,
                       mixed_position_currency=len({row["broker_value_currency"] for row in positions}) > 1)
        if page == "overview":
            movers = todays_movers(positions)
            msort = filters.get("msort", "movers")
            if msort not in {"movers", "daily_pct", "daily_pnl", "total_return", "value"}:
                msort = "movers"
            movers["active_sort"] = msort
            if msort != "movers":
                movers["ranked_rows"] = sort_positions(positions, msort)[:8]
            context["movers"] = movers
        if page == "performance":
            chart_obj = context.get("chart") or {}
            win_m = chart_obj.get("metrics") or {}
            context["holding_performance"] = holding_performance_breakdown(
                positions,
                all_activities,
                currency=chart_obj.get("currency"),
                start_date=win_m.get("start_date"),
                end_date=win_m.get("end_date"),
            )
    if page in {"overview", "transactions", "dividends"}:
        limit = 25 if page == "overview" else ACTIVITY_LIMIT
        stream = "dividends" if page == "dividends" else None
        start = filters.get("from")
        end = filters.get("to")
        activities = saved_rows(store, accounts, stream=stream, limit=limit, start=start, end=end)
        if page == "overview":
            dividends = dividend_summary(accounts, saved_rows(store, accounts, stream="dividends", limit=3))
            recent = sorted((item for group in dividends for item in group["transactions"]),
                            key=lambda item: item["occurred_at"], reverse=True)
            context.update(dividends=dividends, recent_dividends=recent[:3])
        if page == "dividends":
            context["dividends"] = dividend_summary(accounts, activities, start=start, end=end)
        else:
            context["activity"] = activity_page(
                accounts, activities, start=start, end=end, search=filters.get("q", ""),
                company=filters.get("company", ""), category=filters.get("type", ""),
                sort=filters.get("sort", "newest"), page=int(filters.get("p", 1)),
                page_size=TRANSACTION_PAGE_SIZE if page == "transactions" else 25,
            )
        if page == "transactions":
            activity = context["activity"]
            offset = (activity["page"] - 1) * TRANSACTION_PAGE_SIZE
            context.update(
                activity_first=offset + 1,
                activity_last=offset + len(activity["items"]),
                activity_details=filters.get("details") == "yes",
                advanced_activity_filters=any(filters.get(key) for key in ("company", "from", "to"))
                or filters.get("sort", "newest") != "newest",
            )
        if page in {"transactions", "dividends"}:
            context.update(activity_limited=any(len(rows) == limit for rows in activities.values()), sorts=ACTIVITY_SORTS)
    return context


def _stock_price_chart(cache, holding, range_code="1y"):
    """Build historical daily or 1D intraday public price series for an instrument detail page."""
    norm_range = range_code if range_code in {"1d", "1w", "1m", "3m", "ytd", "1y", "max"} else "1y"
    out = {
        "range": norm_range,
        "status": "unavailable",
        "currency": holding.get("quote_currency") or "GBP",
        "points": [],
        "start_price": None,
        "end_price": None,
        "price_change": None,
        "price_change_pct": None,
        "source": None,
        "adjustment_convention": None,
        "coverage_label": "No cached price history available yet.",
    }
    if cache is None:
        return out

    identity = holding.get("identity") or {}
    candidate_keys = []
    for k in (holding.get("listing_id"), identity.get("ticker"), holding.get("ticker"), holding.get("isin")):
        if k and k not in candidate_keys:
            candidate_keys.append(k)

    if norm_range == "1d":
        intraday = []
        for key in candidate_keys:
            rows = cache.intraday_prices(key)
            if rows:
                latest_day = rows[-1]["observed_at"][:10]
                intraday = [r for r in rows if r["observed_at"][:10] == latest_day]
                break
        if len(intraday) < 2:
            out["status"] = "intraday_unavailable"
            out["coverage_label"] = "1D intraday price bars are unavailable in the local market cache."
            return out
        pts = [
            {
                "date": r["observed_at"],
                "price": Decimal(r["price"]),
                "origin": r["source"],
            }
            for r in intraday
        ]
        start_p, end_p = pts[0]["price"], pts[-1]["price"]
        with localcontext() as ctx:
            ctx.prec = 40
            delta = end_p - start_p
            pct = (delta / start_p) * Decimal(100) if start_p > 0 else None
        out.update(
            status="ready",
            currency=intraday[0]["quote_currency"],
            points=pts,
            start_price=start_p,
            end_price=end_p,
            price_change=delta,
            price_change_pct=pct,
            source=intraday[0]["source"],
            coverage_label=f"Intraday bars ({intraday[0]['observed_at'][:10]}, {intraday[0]['source']})",
        )
        return out

    bars = []
    for key in candidate_keys:
        rows = cache.daily_prices(key)
        if rows:
            bars = rows
            break
    if not bars:
        return out

    latest_day = bars[-1]["session_date"]
    start_day = None if norm_range == "max" else trailing_start(latest_day, norm_range)
    selected = [b for b in bars if start_day is None or b["session_date"] >= start_day]
    if not selected:
        selected = bars[-1:]
    pts = [
        {
            "date": b["session_date"],
            "price": Decimal(b["close"]),
            "origin": f"{b['source']} ({b['adjustment_convention']})",
        }
        for b in selected
    ]
    start_p, end_p = pts[0]["price"], pts[-1]["price"]
    delta = (end_p - start_p) if len(pts) >= 2 else None
    pct = None
    if delta is not None and start_p > 0:
        with localcontext() as ctx:
            ctx.prec = 40
            pct = (delta / start_p) * Decimal(100)
    out.update(
        status="ready" if len(pts) >= 2 else "single_observation",
        currency=selected[-1]["quote_currency"],
        points=pts,
        start_price=start_p,
        end_price=end_p,
        price_change=delta,
        price_change_pct=pct,
        source=selected[-1]["source"],
        adjustment_convention=selected[-1]["adjustment_convention"],
        coverage_label=f"{selected[0]['session_date']} – {selected[-1]['session_date']} ({selected[-1]['source']}, {selected[-1]['adjustment_convention'].replace('_', ' ')})",
    )
    return out


def _matches_instrument_key(record, target_key):
    if not record or not target_key:
        return False
    canonical = holding_canonical_key(record)
    return target_key in {canonical, record.get("listing_id"), record.get("ticker")}


def instrument_detail_view(store, all_accounts, selected_account_id, listing_key, *, range_code="1y",
                           research_root=None):
    """Build combined and per-account read model for an individual stock detail page."""
    cache = _market_cache(store)
    orders_all = saved_rows(store, all_accounts, stream="orders", limit=ACTIVITY_LIMIT)
    orders_complete = {acc_id: len(rows) < ACTIVITY_LIMIT for acc_id, rows in orders_all.items()}

    def resolve_daily(account, snapshot, holding):
        return holding_daily_movement(
            holding, snapshot, cache=cache,
            orders=orders_all.get(account["id"]),
            orders_complete=orders_complete.get(account["id"], False),
        )

    all_consolidated = consolidated_holdings(all_accounts, daily_resolver=resolve_daily)
    combined_match = next(
        (row for row in all_consolidated if listing_key in {row["canonical_key"], row.get("listing_id"), row.get("ticker")}),
        None,
    )
    if combined_match is None:
        return None

    holding_accounts = [
        acc for acc in all_accounts
        if any(leg["account_id"] == acc["id"] for leg in combined_match["accounts"])
    ]
    if selected_account_id:
        scoped_accounts = [acc for acc in holding_accounts if acc["id"] == selected_account_id]
        if not scoped_accounts:
            scoped_accounts = holding_accounts
            selected_account_id = ""
    else:
        scoped_accounts = holding_accounts

    if selected_account_id:
        scoped_consolidated = consolidated_holdings(scoped_accounts, daily_resolver=resolve_daily)
        position = next(
            (row for row in scoped_consolidated if row["canonical_key"] == combined_match["canonical_key"]),
            combined_match,
        )
    else:
        position = combined_match

    # Filter historical orders (purchases/sales) and received dividends for this exact listing
    target_listing_ids = {leg["listing_id"] for leg in combined_match["accounts"] if leg.get("listing_id")}
    target_key = combined_match["canonical_key"]

    def _event_matches(ev):
        if ev.get("listing_id") and ev["listing_id"] in target_listing_ids:
            return True
        return _matches_instrument_key(ev, target_key)

    scoped_orders = []
    scoped_dividends = []
    dividends_by_currency = {}
    for acc in scoped_accounts:
        snap = acc.get("snapshot")
        if not snap:
            continue
        for ev in orders_all.get(acc["id"], ()):
            if _event_matches(ev):
                scoped_orders.append({**ev, "account_id": acc["id"], "account_name": acc["display_name"]})
        divs = store.activity(acc["id"], limit=ACTIVITY_LIMIT, through_revision=snap["revision"], stream="dividends")
        for ev in divs:
            if _event_matches(ev):
                scoped_dividends.append({**ev, "account_id": acc["id"], "account_name": acc["display_name"]})
                ccy = ev.get("currency") or "GBP"
                dividends_by_currency[ccy] = dividends_by_currency.get(ccy, Decimal(0)) + Decimal(ev["amount"])

    scoped_orders.sort(key=lambda r: r["occurred_at"], reverse=True)
    scoped_dividends.sort(key=lambda r: r["occurred_at"], reverse=True)

    # Cached optional public company metadata
    metadata = None
    if cache is not None:
        ident = position.get("identity") or {}
        for k in (position.get("listing_id"), ident.get("ticker"), position.get("ticker")):
            if k:
                metadata = cache.get_metadata(k)
                if metadata:
                    break

    # Verified company research reports (never triggers new AI research!)
    identity = position.get("identity") or {}
    listing = identity.get("listing")
    reports = []
    if listing and research_root is not None:
        reports = [
            {
                **r,
                "url": f"/research/{r['company']}/{r['id']}",
            }
            for r in research_index(research_root, issuer=listing.issuer)
        ]

    stock_chart = _stock_price_chart(cache, position, range_code=range_code)

    return {
        "canonical_key": target_key,
        "position": position,
        "combined_position": combined_match,
        "holding_accounts": [
            {"id": acc["id"], "display_name": acc["display_name"]}
            for acc in holding_accounts
        ],
        "selected_account": selected_account_id,
        "stock_chart": stock_chart,
        "stock_ranges": STOCK_RANGES,
        "metadata": metadata,
        "orders": scoped_orders,
        "dividends": scoped_dividends,
        "dividend_totals": sorted(dividends_by_currency.items()),
        "reports": reports,
        "has_verified_issuer": listing is not None,
    }
