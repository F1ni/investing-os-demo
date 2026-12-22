"""Deterministic daily share movements, holding daily P&L, and Today's Movers."""

from datetime import UTC, datetime
from decimal import Decimal, localcontext

from .instruments import describe_listing
from .market_calendar import canonical_exchange, normalize_quote_to_major, session_status
from .market_data import split_factor_between


ZERO = Decimal(0)
HUNDRED = Decimal(100)
RAW_PRICE_CONVENTIONS = frozenset({"raw_unadjusted", "raw_ohlc_with_adjusted_close", "split_adjusted"})


def _dec(value):
    return Decimal(str(value)) if value is not None else None


def _listing_keys(holding, identity):
    """Candidate lookup keys for the local market-data cache."""
    keys = []
    for candidate in (
        holding.get("listing_id"),
        holding.get("ticker"),
        (identity or {}).get("ticker"),
        holding.get("isin"),
    ):
        if candidate and candidate not in keys:
            keys.append(candidate)
    return keys


def _resolve_market_inputs(cache, holding, identity, exchange, session_date):
    """Look up quote, previous close, corporate actions, and genuine intraday points from cache."""
    if cache is None:
        return None, None, [], []
    keys = _listing_keys(holding, identity)
    quote = None
    prev_bar = None
    actions = []
    intraday = []
    for key in keys:
        if quote is None:
            quote = cache.get_quote(key)
        if prev_bar is None:
            prev_bar = cache.latest_close_before(key, session_date)
        if not actions:
            actions = cache.corporate_actions(key, action_type="split")
        if not intraday:
            intraday = cache.intraday_prices(key, session_date=session_date)
    return quote, prev_bar, actions, intraday


def _implied_fx_rate(holding, latest_price_major):
    """Derive broker-implied GBP-per-major-unit FX rate from current GBP wallet valuation."""
    quote_unit = holding.get("quote_currency")
    val_currency = holding.get("broker_value_currency")
    if val_currency != "GBP":
        if quote_unit in {"GBP", "GBp", "GBX"}:
            return Decimal(1), "identity"
        return None, None
    if quote_unit in {"GBP", "GBp", "GBX"}:
        return Decimal(1), "identity"
    qty = _dec(holding.get("quantity"))
    val = _dec(holding.get("broker_value"))
    if qty is not None and qty > 0 and latest_price_major is not None and latest_price_major > 0 and val is not None and val >= 0:
        with localcontext() as ctx:
            ctx.prec = 40
            return val / (qty * latest_price_major), "broker_implied_fx"
    return None, None


def _intraday_fills_for_holding(holding, orders, session_date, exchange):
    """Select fills for this holding that executed on session_date in the exchange's local calendar."""
    if not orders:
        return []
    target_id = holding.get("listing_id")
    target_ticker = holding.get("ticker")
    matched = []
    for order in orders:
        if order.get("stream") != "orders":
            continue
        same_security = (
            (target_id and order.get("listing_id") == target_id)
            or (target_ticker and order.get("ticker") == target_ticker)
        )
        if not same_security:
            continue
        occ = order.get("occurred_at")
        if not occ:
            continue
        if len(occ) == 10:
            order_day = occ
        else:
            status = session_status(exchange, occ, quote_currency=holding.get("quote_currency"))
            order_day = status["local_date"]
        if order_day == session_date:
            matched.append(order)
    return matched


def _sparkline_svg_points(intraday_rows, width=72, height=22):
    """Build normalized SVG polyline coordinate string only from genuine intraday points."""
    if len(intraday_rows) < 2:
        return None
    prices = [float(Decimal(row["price"])) for row in intraday_rows]
    low, high = min(prices), max(prices)
    span = high - low
    step = width / (len(prices) - 1)
    coords = []
    for idx, price in enumerate(prices):
        x = round(idx * step, 1)
        if span == 0:
            y = round(height / 2, 1)
        else:
            y = round(height - 2 - ((price - low) / span) * (height - 4), 1)
        coords.append(f"{x},{y}")
    return " ".join(coords)


def holding_daily_movement(holding, snapshot, *, cache=None, orders=None, orders_complete=False, now_utc=None):
    """Compute native share movement and GBP daily holding P&L with explicit methodology tags."""
    identity = describe_listing(holding)
    listing = (identity or {}).get("listing")
    quote_currency = holding.get("quote_currency") or "GBP"
    exchange = canonical_exchange(listing.exchange if listing else None, quote_currency=quote_currency)
    ref_time = now_utc or (snapshot.get("observed_at") if snapshot else None) or datetime.now(UTC)
    cal = session_status(exchange, ref_time, quote_currency=quote_currency)
    session_date = cal["latest_session_date"]

    quote, prev_bar, actions, intraday = _resolve_market_inputs(cache, holding, identity, exchange, session_date)

    # Latest share price: prefer broker observation unless market quote is newer/only source
    broker_price = _dec(holding.get("quote"))
    broker_time = snapshot.get("observed_at") if snapshot else None
    quote_price = _dec(quote["latest_price"]) if quote and quote.get("latest_price") is not None else None
    quote_time = quote["observed_at"] if quote else None

    if broker_price is not None and (quote_price is None or (broker_time and (not quote_time or broker_time >= quote_time))):
        latest_price = broker_price
        price_observed_at = broker_time
        price_source = "trading212_broker"
        freshness = "previous_session_close" if cal["is_previous_session_context"] else "broker_observed"
        is_delayed = False
        delay_minutes = None
    elif quote_price is not None:
        latest_price = quote_price
        price_observed_at = quote_time
        price_source = quote["source"]
        freshness = "previous_session_close" if cal["is_previous_session_context"] else quote["freshness"]
        is_delayed = bool(quote.get("is_delayed", True))
        delay_minutes = quote.get("delay_minutes")
    else:
        latest_price = None
        price_observed_at = None
        price_source = None
        freshness = "unavailable"
        is_delayed = False
        delay_minutes = None

    # Previous regular-session close
    prev_close_raw = None
    prev_close_date = None
    prev_close_source = None
    prev_close_convention = "raw_unadjusted"
    prev_close_observed_date = None
    incompatible_prev_bar = False
    quote_matches_session = (
        quote is not None
        and quote.get("previous_close") is not None
        and (quote.get("session_date") is None or quote.get("session_date") == session_date)
    )
    if quote_matches_session:
        prev_close_raw = _dec(quote["previous_close"])
        prev_close_date = quote.get("previous_close_date") or cal["previous_session_date"]
        prev_close_source = quote["source"]
        prev_close_convention = "split_adjusted" if quote.get("source") == "yahoo_finance" else "raw_unadjusted"
        prev_close_observed_date = (quote.get("observed_at") or session_date)[:10]
    elif prev_bar is not None:
        if prev_bar.get("adjustment_convention") not in RAW_PRICE_CONVENTIONS:
            incompatible_prev_bar = True
        else:
            prev_close_raw = _dec(prev_bar["close"])
            prev_close_date = prev_bar["session_date"]
            prev_close_source = prev_bar["source"]
            prev_close_convention = prev_bar.get("adjustment_convention") or "raw_unadjusted"
            prev_close_observed_date = (prev_bar.get("observed_at") or prev_close_date)[:10]

    result = {
        "status": "unavailable",
        "reason": None,
        "exchange": exchange,
        "session_state": cal["state"],
        "session_date": session_date,
        "is_previous_session": cal["is_previous_session_context"],
        "quote_currency": quote_currency,
        "latest_price": latest_price,
        "previous_close_raw": prev_close_raw,
        "previous_close": None,
        "previous_close_date": prev_close_date,
        "previous_close_source": prev_close_source,
        "split_factor": Decimal(1),
        "price_observed_at": price_observed_at,
        "price_source": price_source,
        "freshness": freshness,
        "is_delayed": is_delayed,
        "delay_minutes": delay_minutes,
        "daily_change_native": None,
        "daily_change_pct": None,
        "daily_pnl_gbp": None,
        "daily_price_effect_gbp": None,
        "daily_fx_effect_gbp": None,
        "pnl_method": "unavailable",
        "is_estimate": False,
        "intraday_trades_count": 0,
        "sparkline_points": _sparkline_svg_points(intraday),
        "intraday_count": len(intraday),
    }

    if latest_price is None:
        result["reason"] = "missing_latest_price"
        return result
    if incompatible_prev_bar:
        result["reason"] = "incompatible_adjustment_convention"
        return result
    if prev_close_raw is None or prev_close_raw <= 0:
        result["reason"] = "missing_previous_close"
        return result

    split_factor = split_factor_between(actions, prev_close_date, session_date) if prev_close_date else Decimal(1)
    if prev_close_convention == "split_adjusted" and prev_close_observed_date:
        # Restore splits strictly after session_date if the bar was fetched after a later split,
        # and apply any splits between prev_close_observed_date and session_date.
        unapplied_split_factor = split_factor_between(actions, max(prev_close_date or "", prev_close_observed_date), session_date)
        future_split_factor = split_factor_between(actions, session_date, prev_close_observed_date)
    else:
        unapplied_split_factor = split_factor
        future_split_factor = Decimal(1)
    with localcontext() as ctx:
        ctx.prec = 40
        prev_close_adj = (prev_close_raw * future_split_factor) / unapplied_split_factor
        daily_change_native = latest_price - prev_close_adj
        daily_change_pct = (daily_change_native / prev_close_adj) * HUNDRED

    result.update(
        status="ready",
        previous_close=prev_close_adj,
        split_factor=split_factor,
        daily_change_native=daily_change_native,
        daily_change_pct=daily_change_pct,
    )

    # Now compute holding-level GBP daily P&L
    qty_end = _dec(holding.get("quantity"))
    using_broker_price = price_source == "trading212_broker"
    val_end_gbp = (
        _dec(holding.get("broker_value"))
        if using_broker_price and holding.get("broker_value_currency") == "GBP"
        else None
    )
    if qty_end is None or qty_end < 0:
        return result

    latest_major, major_ccy = normalize_quote_to_major(latest_price, quote_currency)
    prev_adj_major, _ = normalize_quote_to_major(prev_close_adj, quote_currency)
    prev_raw_major, _ = normalize_quote_to_major(prev_close_raw, quote_currency)

    fx_now, fx_now_src = (
        _implied_fx_rate(holding, latest_major)
        if using_broker_price or major_ccy == "GBP"
        else (None, None)
    )
    if fx_now is None and cache is not None:
        cached_now = cache.fx_rate(major_ccy, "GBP", session_date, carry_backward_days=5)
        if cached_now is not None:
            fx_now = _dec(cached_now["target_per_source"])
            fx_now_src = cached_now["source"]
    # When quote_price came from cache while broker_price was missing, fall back to broker FX only if no cached FX
    if fx_now is None and broker_price is None:
        fx_now, fx_now_src = _implied_fx_rate(holding, latest_major)

    fx_prev = None
    if major_ccy == "GBP":
        fx_prev = Decimal(1)
    elif cache is not None and prev_close_date:
        cached_prev = cache.fx_rate(major_ccy, "GBP", prev_close_date, carry_backward_days=5)
        if cached_prev is not None:
            fx_prev = _dec(cached_prev["target_per_source"])

    if val_end_gbp is None and fx_now is not None:
        with localcontext() as ctx:
            ctx.prec = 40
            val_end_gbp = qty_end * latest_major * fx_now

    intraday_fills = _intraday_fills_for_holding(holding, orders, session_date, exchange) if orders is not None else []
    result["intraday_trades_count"] = len(intraday_fills)

    # Attempt exact actual daily holding P&L if we have complete order context, prev FX, and GBP valuation
    if orders_complete and fx_prev is not None and fx_now is not None and val_end_gbp is not None:
        all_gbp_fills = all(
            fill.get("currency") == "GBP"
            and fill.get("amount") is not None
            and fill.get("quantity") is not None
            and fill.get("side") in {"BUY", "SELL"}
            for fill in intraday_fills
        )
        if all_gbp_fills:
            with localcontext() as ctx:
                ctx.prec = 40
                delta_qty = sum(
                    (_dec(fill["quantity"]) if fill.get("side") == "BUY" else -_dec(fill["quantity"]))
                    for fill in intraday_fills
                ) if intraday_fills else ZERO
                qty_open_post_split = qty_end - delta_qty
                if qty_open_post_split >= 0:
                    val_open_gbp = qty_open_post_split * prev_adj_major * fx_prev
                    trade_cash_gbp = sum((_dec(fill["amount"]) for fill in intraday_fills), ZERO)
                    daily_pnl_gbp = val_end_gbp - val_open_gbp + trade_cash_gbp
                    result.update(
                        daily_pnl_gbp=daily_pnl_gbp,
                        pnl_method="actual_daily_pnl",
                        is_estimate=False,
                    )
                    if not intraday_fills:
                        if major_ccy == "GBP":
                            price_eff = daily_pnl_gbp
                            fx_eff = ZERO
                        else:
                            price_eff = qty_end * (latest_major - prev_adj_major) * fx_prev
                            fx_eff = daily_pnl_gbp - price_eff
                        result.update(
                            daily_price_effect_gbp=price_eff,
                            daily_fx_effect_gbp=fx_eff,
                        )
                    return result

    # Fallback: current-quantity price-impact estimate, clearly labelled as an estimate
    if fx_now is not None:
        with localcontext() as ctx:
            ctx.prec = 40
            est_impact = qty_end * (latest_major - prev_adj_major) * fx_now
        result.update(
            daily_pnl_gbp=est_impact,
            daily_price_effect_gbp=est_impact,
            daily_fx_effect_gbp=None,
            pnl_method="estimated_current_qty_impact",
            is_estimate=True,
        )
    return result


def todays_movers(positions, *, limit=4):
    """Build Today's Movers (top gainers, top decliners, and largest GBP monetary contributors)."""
    with_pct = [row for row in positions if (row.get("daily") or {}).get("daily_change_pct") is not None]
    with_gbp = [row for row in positions if (row.get("daily") or {}).get("daily_pnl_gbp") is not None]

    gainers = sorted(
        (row for row in with_pct if row["daily"]["daily_change_pct"] > 0),
        key=lambda row: (-row["daily"]["daily_change_pct"], (row.get("ticker") or "")),
    )[:limit]
    decliners = sorted(
        (row for row in with_pct if row["daily"]["daily_change_pct"] < 0),
        key=lambda row: (row["daily"]["daily_change_pct"], (row.get("ticker") or "")),
    )[:limit]
    monetary = sorted(
        with_gbp,
        key=lambda row: (-abs(row["daily"]["daily_pnl_gbp"]), (row.get("ticker") or "")),
    )[:limit]

    total_positions = len(positions)
    covered_pnl = len(with_gbp)
    any_estimate = any(row["daily"].get("is_estimate") for row in with_gbp)
    any_prev_session = any(row["daily"].get("is_previous_session") for row in with_pct)
    any_delayed = any(row["daily"].get("is_delayed") for row in with_pct)

    total_daily_pnl_gbp = None
    pnl_status = "unavailable"
    if with_gbp:
        total_daily_pnl_gbp = sum((row["daily"]["daily_pnl_gbp"] for row in with_gbp), ZERO)
        if covered_pnl == total_positions:
            pnl_status = "estimated" if any_estimate else "actual"
        else:
            pnl_status = "partial_estimated" if any_estimate else "partial"

    return {
        "status": "ready" if with_pct else "unavailable",
        "gainers": gainers,
        "decliners": decliners,
        "monetary": monetary,
        "covered_count": len(with_pct),
        "pnl_covered_count": covered_pnl,
        "total_count": total_positions,
        "total_daily_pnl_gbp": total_daily_pnl_gbp,
        "pnl_status": pnl_status,
        "any_estimate": any_estimate,
        "any_previous_session": any_prev_session,
        "any_delayed": any_delayed,
    }
