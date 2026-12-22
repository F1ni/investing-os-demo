"""Reconstruct historical holdings, cash, GBP valuations and flow-adjusted performance."""

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
import math

from .instruments import describe_listing
from .market_calendar import canonical_exchange, is_trading_day, normalize_quote_to_major
from .market_data import split_factor_between
from .performance import HUNDRED, ONE, ZERO, drawdown, metric, unitised_index, xirr
from .periods import trailing_start


QTY_TOLERANCE = Decimal("0.00001")
CASH_TOLERANCE = Decimal("0.05")
VALUATION_RECON_TOLERANCE = Decimal("2.00")
EXTERNAL_FLOW_KINDS = frozenset({"DEPOSIT", "WITHDRAW", "TRANSFER"})
INCOME_CASH_KINDS = frozenset({"INTEREST_ON_FREE_CASH", "LENDING_INTEREST"})
RAW_PRICE_CONVENTIONS = frozenset({"raw_unadjusted", "raw_ohlc_with_adjusted_close", "split_adjusted"})


def _dec(value):
    return Decimal(str(value)) if value is not None else ZERO


def _day(timestamp):
    if len(timestamp) == 10:
        return timestamp
    return datetime.fromisoformat(timestamp).astimezone(UTC).date().isoformat()


def _snapshot_cash(snapshot):
    return sum(_dec(snapshot.get(k)) for k in ("available_cash", "in_pies", "reserved_cash"))


def _listing_keys(item):
    identity = describe_listing(item)
    keys = []
    for candidate in (
        item.get("listing_id"),
        item.get("ticker"),
        (identity or {}).get("ticker"),
        item.get("isin"),
    ):
        if candidate and candidate not in keys:
            keys.append(candidate)
    return keys


def _reconcile_positions(computed_qty, snapshot_holdings):
    """Compare reconstructed share quantities against an accepted broker snapshot."""
    observed = {}
    for item in snapshot_holdings:
        key = item.get("listing_id") or item.get("ticker")
        observed[key] = _dec(item.get("quantity"))
    mismatches = []
    for key in sorted(set(computed_qty) | set(observed)):
        calc = computed_qty.get(key, ZERO)
        obs = observed.get(key, ZERO)
        if abs(calc - obs) > QTY_TOLERANCE:
            mismatches.append({
                "listing_key": key,
                "reconstructed_qty": format(calc, "f"),
                "observed_qty": format(obs, "f"),
                "difference": format(calc - obs, "f"),
            })
    return mismatches


def _load_splits(cache, holding_meta):
    """Gather cached split actions keyed by effective_date -> list of (listing_key, ratio)."""
    by_date = defaultdict(list)
    if cache is None:
        return by_date
    for listing_key, meta in holding_meta.items():
        actions = []
        for candidate in _listing_keys(meta):
            actions = cache.corporate_actions(candidate, action_type="split")
            if actions:
                break
        for action in actions:
            with localcontext() as ctx:
                ctx.prec = 40
                ratio = Decimal(action["ratio_numerator"]) / Decimal(action["ratio_denominator"])
            by_date[action["effective_date"]].append((listing_key, ratio))
    return by_date


def _apply_event_to_state(event, quantities, cash_by_ccy, holding_meta, account_currency):
    """Apply a single normalized order, dividend, or cash transaction to mutable state."""
    stream = event.get("stream")
    ccy = event.get("currency") or account_currency
    amt = _dec(event.get("amount"))
    if stream == "orders":
        key = event.get("listing_id") or event.get("ticker")
        if key:
            holding_meta.setdefault(key, {
                "listing_id": event.get("listing_id"),
                "ticker": event.get("ticker"),
                "isin": event.get("isin"),
                "name": event.get("name"),
                "quote_currency": event.get("quote_currency") or account_currency,
            })
            qty = _dec(event.get("quantity"))
            if event.get("side") == "BUY":
                quantities[key] += qty
            elif event.get("side") == "SELL":
                quantities[key] -= qty
                if abs(quantities[key]) <= QTY_TOLERANCE:
                    quantities[key] = ZERO
        cash_by_ccy[ccy] += amt
    elif stream == "dividends":
        cash_by_ccy[ccy] += amt
    elif stream == "transactions":
        cash_by_ccy[ccy] += amt


def _try_forward_reconcile(opening_qty, opening_cash, start_cutoff, events, snapshots, splits_by_date,
                           holding_meta, account_currency):
    """Roll state forward from opening_qty/opening_cash and check against snapshots after start_cutoff."""
    qty = defaultdict(lambda: ZERO, opening_qty)
    cash = defaultdict(lambda: ZERO, opening_cash)
    meta = {k: dict(v) for k, v in holding_meta.items()}

    ordered_snaps = [s for s in snapshots if s["observed_at"] > start_cutoff]
    ordered_events = sorted(
        (e for e in events if e["occurred_at"] > start_cutoff),
        key=lambda e: (e["occurred_at"], 0 if e["stream"] == "transactions" else 1 if e["stream"] == "orders" else 2),
    )

    ev_idx = 0
    applied_split_dates = set()
    issues = []

    for snap in ordered_snaps:
        snap_ts = snap["observed_at"]
        snap_day = _day(snap_ts)
        # Apply events chronologically up to snap_ts, interleaving splits on their effective dates
        while ev_idx < len(ordered_events) and ordered_events[ev_idx]["occurred_at"] <= snap_ts:
            ev = ordered_events[ev_idx]
            ev_day = _day(ev["occurred_at"])
            for s_day in sorted(d for d in splits_by_date if d <= ev_day and d not in applied_split_dates):
                if s_day > _day(start_cutoff):
                    for key, ratio in splits_by_date[s_day]:
                        if qty[key] > 0:
                            qty[key] *= ratio
                applied_split_dates.add(s_day)
            _apply_event_to_state(ev, qty, cash, meta, account_currency)
            ev_idx += 1
        # Apply any splits up to snap_day
        for s_day in sorted(d for d in splits_by_date if d <= snap_day and d not in applied_split_dates):
            if s_day > _day(start_cutoff):
                for key, ratio in splits_by_date[s_day]:
                    if qty[key] > 0:
                        qty[key] *= ratio
            applied_split_dates.add(s_day)

        pos_mismatches = _reconcile_positions(qty, snap.get("holdings", ()))
        obs_cash = _snapshot_cash(snap)
        calc_cash = cash.get(account_currency, ZERO)
        cash_diff = calc_cash - obs_cash
        if pos_mismatches or abs(cash_diff) > CASH_TOLERANCE:
            issues.append({
                "snapshot_observed_at": snap_ts,
                "position_mismatches": pos_mismatches,
                "cash_difference": format(cash_diff, "f"),
                "reconstructed_cash": format(calc_cash, "f"),
                "observed_cash": format(obs_cash, "f"),
            })
    return len(issues) == 0, issues


def _daily_price_compatible(cache, meta, day):
    """Fetch a split-compatible closing price on or before day (max 5 calendar days carry across closures).

    For ``split_adjusted`` bars (e.g. Yahoo Finance ``auto_adjust=False``), restores the
    contemporaneous as-traded close by multiplying by cached splits strictly after
    ``bar["session_date"]`` up to the bar's observation date so unadjusted historical share
    quantities reconcile with zero split distortion. Dividend-adjusted-only bars are rejected.
    """
    if cache is None:
        return None
    for key in _listing_keys(meta):
        bar = cache.latest_close_on_or_before(key, day)
        if bar is None:
            continue
        convention = bar.get("adjustment_convention")
        if convention not in RAW_PRICE_CONVENTIONS:
            return {"status": "incompatible_adjustment_convention", "bar": bar}
        age_days = (date.fromisoformat(day) - date.fromisoformat(bar["session_date"])).days
        if age_days > 5:
            continue
        effective_bar = dict(bar)
        actions = []
        for candidate in _listing_keys(meta):
            actions = cache.corporate_actions(candidate, action_type="split")
            if actions:
                break
        if convention == "split_adjusted":
            obs_date = (bar.get("observed_at") or day)[:10]
            # Normalize split_adjusted bar directly onto `day`'s share basis (handles both pre-split
            # days and carried-forward closes across a split date).
            future_factor = split_factor_between(actions, day, obs_date)
            unapplied_factor = split_factor_between(actions, max(bar["session_date"], obs_date), day)
            if future_factor != 1 or unapplied_factor != 1:
                with localcontext() as ctx:
                    ctx.prec = 40
                    effective_bar["close"] = format((Decimal(str(bar["close"])) * future_factor) / unapplied_factor, "f")
        elif bar["session_date"] < day:
            # Carried-forward raw close must be adjusted forward if a split occurred between session_date and day
            carry_split = split_factor_between(actions, bar["session_date"], day)
            if carry_split != 1:
                with localcontext() as ctx:
                    ctx.prec = 40
                    effective_bar["close"] = format(Decimal(str(bar["close"])) / carry_split, "f")
        return {"status": "ok", "bar": effective_bar, "carried_from_date": bar["session_date"] if age_days > 0 else None}
    return None


def _reconstruct_daily_series(account, snapshots, events, cache, *, opening_mode, opening_qty, opening_cash,
                              window_start_day, window_start_ts, splits_by_date, holding_meta):
    """Build daily reconstructed holdings, cash, GBP value, external flows, and snapshot reconciliations."""
    account_currency = snapshots[-1]["currency"]
    end_day = _day(snapshots[-1]["observed_at"])
    snap_by_day = {}
    for snap in snapshots:
        snap_by_day[_day(snap["observed_at"])] = snap

    events_by_day = defaultdict(list)
    for ev in events:
        if ev["occurred_at"] > window_start_ts:
            events_by_day[_day(ev["occurred_at"])].append(ev)

    qty = defaultdict(lambda: ZERO, opening_qty)
    cash = defaultdict(lambda: ZERO, opening_cash)
    meta = {k: dict(v) for k, v in holding_meta.items()}

    # Track economic buckets across the verified window
    cumulative_deposits = ZERO
    cumulative_withdrawals = ZERO
    cumulative_transfers = ZERO
    cumulative_dividends = ZERO
    cumulative_interest = ZERO
    cumulative_fees = ZERO
    cumulative_realised = ZERO

    daily_points = []
    daily_external_flows = {}
    post_valuation_flows = {}
    reconciliation_checks = []
    missing_valuation_days = []

    def _apply_batch(batch):
        nonlocal cumulative_deposits, cumulative_withdrawals, cumulative_transfers
        nonlocal cumulative_dividends, cumulative_interest, cumulative_fees, cumulative_realised
        ext = ZERO
        for ev in batch:
            _apply_event_to_state(ev, qty, cash, meta, account_currency)
            amt = _dec(ev.get("amount"))
            ccy = ev.get("currency") or account_currency
            if ccy == account_currency:
                if ev["stream"] == "transactions":
                    kind = ev.get("kind")
                    if kind == "DEPOSIT":
                        cumulative_deposits += amt
                        ext += amt
                    elif kind == "WITHDRAW":
                        cumulative_withdrawals += amt
                        ext += amt
                    elif kind == "TRANSFER":
                        cumulative_transfers += amt
                        ext += amt
                    elif kind in INCOME_CASH_KINDS:
                        cumulative_interest += amt
                    elif kind == "FEE":
                        cumulative_fees += amt
                elif ev["stream"] == "dividends":
                    cumulative_dividends += amt
                elif ev["stream"] == "orders":
                    if ev.get("broker_realised_pnl") is not None:
                        cumulative_realised += _dec(ev["broker_realised_pnl"])
                    for chg in ev.get("charge_observations", ()):
                        if chg.get("currency") == account_currency:
                            cumulative_fees += -abs(_dec(chg.get("amount")))
        return ext

    cursor = date.fromisoformat(window_start_day)
    last_date = date.fromisoformat(end_day)
    first_day = True

    while cursor <= last_date:
        day_str = cursor.isoformat()
        day_events = sorted(
            events_by_day.get(day_str, ()),
            key=lambda e: (e["occurred_at"], 0 if e["stream"] == "transactions" else 1 if e["stream"] == "orders" else 2),
        )

        # Apply splits on effective_date (skipping splits before/on opening snapshot if anchored there)
        if not (first_day and opening_mode == "opening_snapshot"):
            for key, ratio in splits_by_date.get(day_str, ()):
                if qty[key] > 0:
                    qty[key] *= ratio

        snap = snap_by_day.get(day_str)
        if snap is not None:
            pre_events = [e for e in day_events if e["occurred_at"] <= snap["observed_at"]]
            post_events = [e for e in day_events if e["occurred_at"] > snap["observed_at"]]
        else:
            pre_events = day_events
            post_events = []

        pre_external = _apply_batch(pre_events)
        if pre_external != 0:
            daily_external_flows[cursor] = pre_external

        # Check if this date is a weekend or non-trading day without events/snapshot
        active_positions = {k: v for k, v in qty.items() if v > QTY_TOLERANCE}
        is_weekday = cursor.weekday() < 5
        should_emit = snap is not None or is_weekday or bool(day_events)

        if should_emit:
            reconstructed_inv = ZERO
            reconstructed_ok = True
            missing_reasons = []
            holding_marks = {}

            for key, q in active_positions.items():
                m = meta.get(key, {"listing_id": key, "ticker": key, "quote_currency": account_currency})
                price_info = _daily_price_compatible(cache, m, day_str)
                if price_info is None or price_info["status"] != "ok":
                    reconstructed_ok = False
                    reason = price_info["status"] if price_info else f"missing_price:{m.get('ticker') or key}"
                    missing_reasons.append(reason)
                    continue
                bar = price_info["bar"]
                major_price, major_ccy = normalize_quote_to_major(bar["close"], bar["quote_currency"])
                fx_row = cache.fx_rate(major_ccy, account_currency, day_str, carry_backward_days=5) if cache else (
                    {"target_per_source": "1"} if major_ccy == account_currency else None
                )
                if fx_row is None:
                    reconstructed_ok = False
                    missing_reasons.append(f"missing_fx:{major_ccy}->{account_currency}")
                    continue
                with localcontext() as ctx:
                    ctx.prec = 40
                    val = q * major_price * Decimal(fx_row["target_per_source"])
                reconstructed_inv += val
                holding_marks[key] = {
                    "quantity": q,
                    "price": Decimal(bar["close"]),
                    "quote_currency": bar["quote_currency"],
                    "fx_rate": Decimal(fx_row["target_per_source"]),
                    "value": val,
                }

            cash_val = cash.get(account_currency, ZERO)
            reconstructed_total = (reconstructed_inv + cash_val) if reconstructed_ok else None
            observed_total = _dec(snap["total_value"]) if snap is not None else None

            if snap is not None and reconstructed_total is not None:
                residual = reconstructed_total - observed_total
                reconciliation_checks.append({
                    "date": day_str,
                    "observed_value": observed_total,
                    "reconstructed_value": reconstructed_total,
                    "residual": residual,
                    "within_tolerance": abs(residual) <= VALUATION_RECON_TOLERANCE,
                })

            # Preserve broker observation as primary when a broker snapshot exists on this day;
            # otherwise use reconstructed value if all held positions priced cleanly.
            if snap is not None:
                valuation_origin = "broker_observed"
                chosen_value = observed_total
                chosen_inv = _dec(snap["investment_value"])
                chosen_cash = _snapshot_cash(snap)
            elif reconstructed_total is not None:
                valuation_origin = "reconstructed"
                chosen_value = reconstructed_total
                chosen_inv = reconstructed_inv
                chosen_cash = cash_val
            else:
                valuation_origin = "missing"
                chosen_value = None
                chosen_inv = None
                chosen_cash = cash_val
                missing_valuation_days.append({"date": day_str, "reasons": missing_reasons})

            net_contrib = cumulative_deposits + cumulative_withdrawals + cumulative_transfers
            daily_points.append({
                "date": day_str,
                "observed_at": snap["observed_at"] if snap is not None else None,
                "valuation_origin": valuation_origin,
                "total_value": chosen_value,
                "investment_value": chosen_inv,
                "cash_value": chosen_cash,
                "observed_value": observed_total,
                "reconstructed_value": reconstructed_total,
                "external_flow": pre_external,
                "cumulative_net_contributions": net_contrib,
                "missing_reasons": missing_reasons,
                "holdings_count": len(active_positions),
            })

        if post_events:
            post_external = _apply_batch(post_events)
            if post_external != 0:
                post_valuation_flows[cursor] = post_external

        cursor += timedelta(days=1)
        first_day = False

    return {
        "points": daily_points,
        "external_flows_by_date": daily_external_flows,
        "post_valuation_flows_by_date": post_valuation_flows,
        "reconciliation_checks": reconciliation_checks,
        "missing_valuation_days": missing_valuation_days,
        "totals": {
            "deposits": cumulative_deposits,
            "withdrawals": cumulative_withdrawals,
            "transfers": cumulative_transfers,
            "net_contributions": cumulative_deposits + cumulative_withdrawals + cumulative_transfers,
            "dividends": cumulative_dividends,
            "interest": cumulative_interest,
            "fees": cumulative_fees,
            "realised_pnl": cumulative_realised,
        },
    }


def _linked_wealth_index(values, pre_flows, post_flows):
    """Chain subperiod returns with explicit pre-valuation and post-valuation external flows."""
    flow_dates = sorted(set(pre_flows) | set(post_flows))
    missing = [at.isoformat() for at in flow_dates if values.get(at) is None]
    if missing:
        return [], "missing_valuation_on_external_flow_date", missing
    if not post_flows:
        return unitised_index(values, pre_flows)
    index = HUNDRED
    points = []
    previous_date = None
    previous_value = None
    for at, value in sorted(values.items()):
        if value is None:
            continue
        if previous_value is None:
            if value <= 0:
                return [], "nonpositive_opening_value", []
        else:
            base = previous_value + post_flows.get(previous_date, ZERO)
            if base <= 0 or index <= 0:
                return [], "nonpositive_interval_opening_value", []
            adjusted = value - pre_flows.get(at, ZERO)
            if adjusted < 0:
                return [], "negative_flow_adjusted_value", []
            index *= adjusted / base
        points.append((at, index))
        previous_date = at
        previous_value = value
    return points, None, []


def compute_window_metrics(points, external_flows_by_date, *, post_valuation_flows=None, start_date=None,
                           end_date=None, is_inception_verified=False, totals=None, benchmark_series=None):
    """Compute cash-flow-adjusted gain, TWR, wealth index, XIRR, drawdown, and volatility."""
    filtered = [
        p for p in points
        if (start_date is None or p["date"] >= start_date)
        and (end_date is None or p["date"] <= end_date)
    ]
    valid = [p for p in filtered if p["total_value"] is not None]
    result = {
        "status": "unavailable",
        "start_date": valid[0]["date"] if valid else None,
        "end_date": valid[-1]["date"] if valid else None,
        "is_inception_verified": is_inception_verified,
        "point_count": len(valid),
        "missing_point_count": len(filtered) - len(valid),
        "opening_value": valid[0]["total_value"] if valid else None,
        "ending_value": valid[-1]["total_value"] if valid else None,
        "net_contributions": None,
        "investment_gain": None,
        "investment_return_pct": None,
        "twr_pct": metric(reason="insufficient_valuation_points"),
        "xirr_pct": metric(reason="insufficient_valuation_points"),
        "max_drawdown_pct": metric(reason="insufficient_valuation_points"),
        "volatility_annualised_pct": metric(reason="insufficient_return_observations"),
        "wealth_index": [],
        "benchmark": None,
        "totals": totals or {},
    }
    if len(valid) < 2:
        return result

    first_day = date.fromisoformat(valid[0]["date"])
    last_day = date.fromisoformat(valid[-1]["date"])
    opening = valid[0]["total_value"]
    ending = valid[-1]["total_value"]

    # Pre-valuation external flows strictly AFTER opening date through ending date,
    # plus post-valuation flows from opening date up to (but excluding) ending date.
    window_pre_flows = {
        d: amt for d, amt in external_flows_by_date.items()
        if first_day < d <= last_day and amt != 0
    }
    window_post_flows = {
        d: amt for d, amt in (post_valuation_flows or {}).items()
        if first_day <= d < last_day and amt != 0
    }
    net_contrib = sum(window_pre_flows.values(), ZERO) + sum(window_post_flows.values(), ZERO)
    with localcontext() as ctx:
        ctx.prec = 40
        investment_gain = ending - opening - net_contrib

    values_map = {date.fromisoformat(p["date"]): p["total_value"] for p in valid}
    # Ensure flow dates have valuations
    index_pts, twr_reason, missing_marks = _linked_wealth_index(values_map, window_pre_flows, window_post_flows)
    flow_timing_assumed = bool(window_pre_flows or window_post_flows)

    if twr_reason is None and len(index_pts) >= 2:
        twr_val = index_pts[-1][1] - HUNDRED
        twr_m = metric(
            twr_val,
            status="qualified" if flow_timing_assumed else "available",
            reason="end_of_day_flow_timing_assumption" if flow_timing_assumed else None,
        )
        loss, peak, trough = drawdown(index_pts)
        # Check whether valuation coverage is dense (trading days) vs sparse snapshots
        expected_weekdays = sum(
            1 for offset in range((last_day - first_day).days + 1)
            if (first_day + timedelta(days=offset)).weekday() < 5
        )
        dense_coverage = len(index_pts) >= max(2, int(expected_weekdays * 0.85))
        dd_m = metric(
            loss,
            status="available" if (dense_coverage and not flow_timing_assumed) else "qualified",
            reason=None if dense_coverage else "sampled_valuation_dates_only",
            peak_date=peak,
            trough_date=trough,
            dense_coverage=dense_coverage,
        )
        # Annualised daily volatility (sample std dev of daily returns * sqrt(252))
        daily_rets = []
        for (d0, v0), (d1, v1) in zip(index_pts, index_pts[1:]):
            gap = (d1 - d0).days
            if 1 <= gap <= 4 and v0 > 0:
                daily_rets.append(float((v1 / v0) - ONE))
        if len(daily_rets) >= 5:
            mean = sum(daily_rets) / len(daily_rets)
            variance = sum((r - mean) ** 2 for r in daily_rets) / (len(daily_rets) - 1)
            vol_pct = Decimal(str(math.sqrt(variance) * math.sqrt(252) * 100))
            vol_m = metric(
                vol_pct,
                status="available" if dense_coverage else "qualified",
                reason=None if dense_coverage else "sampled_return_intervals",
                sample_count=len(daily_rets),
                annualisation_factor="sqrt(252)",
            )
        else:
            vol_m = metric(reason="insufficient_daily_return_samples", sample_count=len(daily_rets))
        wealth_index = [
            {"date": d.isoformat(), "index": v, "return_pct": v - HUNDRED}
            for d, v in index_pts
        ]
    else:
        twr_m = metric(reason=twr_reason or "insufficient_valuation_points", missing_valuation_dates=missing_marks)
        dd_m = metric(reason=twr_reason or "insufficient_valuation_points")
        vol_m = metric(reason=twr_reason or "insufficient_return_observations")
        wealth_index = []

    investor_flows = [(first_day, -opening), (last_day, ending)]
    investor_flows.extend((d, -amt) for d, amt in window_pre_flows.items())
    investor_flows.extend((d, -amt) for d, amt in window_post_flows.items())
    xirr_m = xirr(investor_flows)

    # Optional benchmark comparison if aligned dates exist
    benchmark_out = None
    if benchmark_series and isinstance(benchmark_series, dict):
        obs = {row["date"]: Decimal(str(row["level"])) for row in benchmark_series.get("observations", ())}
        s_str, e_str = valid[0]["date"], valid[-1]["date"]
        if s_str in obs and e_str in obs and obs[s_str] > 0:
            bench_ret = (obs[e_str] / obs[s_str] - ONE) * HUNDRED
            excess = (Decimal(twr_m["value"]) - bench_ret) if twr_m["value"] is not None else None
            benchmark_out = {
                "status": "ready",
                "label": benchmark_series.get("label", "Benchmark"),
                "return_pct": bench_ret,
                "excess_return_pct": excess,
            }

    result.update(
        status="ready",
        net_contributions=net_contrib,
        investment_gain=investment_gain,
        investment_return_pct=Decimal(twr_m["value"]) if twr_m["value"] is not None else None,
        twr_pct=twr_m,
        xirr_pct=xirr_m,
        max_drawdown_pct=dd_m,
        volatility_annualised_pct=vol_m,
        wealth_index=wealth_index,
        benchmark=benchmark_out,
    )
    return result


def reconstruct_account(account, snapshots, events, cache=None, *, history_truncated=False):
    """Reconstruct one account's historical valuations and verify reconciliation against broker snapshots."""
    ordered_snaps = sorted(snapshots, key=lambda s: (s["observed_at"], s["revision"]))
    base = {
        "account_id": account["id"],
        "display_name": account["display_name"],
        "status": "empty",
        "currency": None,
        "window_origin": None,
        "is_inception_verified": False,
        "verified_start_date": None,
        "verified_end_date": None,
        "reconciled": False,
        "reconciliation_issues": [],
        "reconciliation_checks": [],
        "missing_valuation_days": [],
        "points": [],
        "external_flows_by_date": {},
        "post_valuation_flows_by_date": {},
        "totals": {},
        "limitations": [],
    }
    if not ordered_snaps:
        base["limitations"].append("No accepted broker snapshots saved yet.")
        return base

    currencies = {s["currency"] for s in ordered_snaps}
    if len(currencies) > 1:
        base["status"] = "mixed_currency"
        base["limitations"].append("Account snapshots span multiple account currencies.")
        return base
    currency = ordered_snaps[-1]["currency"]
    base["currency"] = currency
    holdings_unreconciled = any(
        (snap.get("reconciliation") or {}).get("status") == "holdings_unreconciled" for snap in ordered_snaps
    )

    # Build listing metadata map from snapshots + events
    holding_meta = {}
    for snap in ordered_snaps:
        for h in snap.get("holdings", ()):
            key = h.get("listing_id") or h.get("ticker")
            if key:
                holding_meta[key] = {
                    "listing_id": h.get("listing_id"),
                    "ticker": h.get("ticker"),
                    "isin": h.get("isin"),
                    "name": h.get("name"),
                    "quote_currency": h.get("quote_currency") or currency,
                }
    for ev in events:
        if ev.get("stream") == "orders":
            key = ev.get("listing_id") or ev.get("ticker")
            if key:
                holding_meta.setdefault(key, {
                    "listing_id": ev.get("listing_id"),
                    "ticker": ev.get("ticker"),
                    "isin": ev.get("isin"),
                    "name": ev.get("name"),
                    "quote_currency": ev.get("quote_currency") or currency,
                })

    splits_by_date = _load_splits(cache, holding_meta)

    # Attempt 1: Verify complete inception history from zero balances
    inception_ok = False
    inception_issues = []
    if events and not history_truncated and not holdings_unreconciled:
        inception_ok, inception_issues = _try_forward_reconcile(
            {}, {currency: ZERO}, "0001-01-01T00:00:00+00:00",
            events, ordered_snaps, splits_by_date, holding_meta, currency,
        )

    if inception_ok:
        earliest_ev_day = min(_day(e["occurred_at"]) for e in events)
        earliest_snap_day = _day(ordered_snaps[0]["observed_at"])
        start_day = min(earliest_ev_day, earliest_snap_day)
        series = _reconstruct_daily_series(
            account, ordered_snaps, events, cache,
            opening_mode="verified_inception",
            opening_qty={},
            opening_cash={currency: ZERO},
            window_start_day=start_day,
            window_start_ts="0001-01-01T00:00:00+00:00",
            splits_by_date=splits_by_date,
            holding_meta=holding_meta,
        )
        base.update(
            status="ready",
            window_origin="verified_inception",
            is_inception_verified=True,
            verified_start_date=start_day,
            verified_end_date=_day(ordered_snaps[-1]["observed_at"]),
            reconciled=True,
            reconciliation_checks=series["reconciliation_checks"],
            missing_valuation_days=series["missing_valuation_days"],
            points=series["points"],
            external_flows_by_date=series["external_flows_by_date"],
            post_valuation_flows_by_date=series["post_valuation_flows_by_date"],
            totals=series["totals"],
        )
        if series["missing_valuation_days"]:
            base["limitations"].append(
                f"{len(series['missing_valuation_days'])} historical day(s) lacked cached raw prices or FX rates."
            )
        return base

    # Attempt 2: Anchor at earliest accepted broker snapshot and reconcile forward
    first_snap = ordered_snaps[0]
    anchor_qty = {
        (h.get("listing_id") or h.get("ticker")): _dec(h.get("quantity"))
        for h in first_snap.get("holdings", ())
        if (h.get("listing_id") or h.get("ticker"))
    }
    anchor_cash = {currency: _snapshot_cash(first_snap)}
    if holdings_unreconciled:
        anchor_ok, anchor_issues = False, [{"reason": "holdings_unreconciled"}]
    else:
        anchor_ok, anchor_issues = _try_forward_reconcile(
            anchor_qty, anchor_cash, first_snap["observed_at"],
            events, ordered_snaps, splits_by_date, holding_meta, currency,
        )

    if anchor_ok:
        start_day = _day(first_snap["observed_at"])
        series = _reconstruct_daily_series(
            account, ordered_snaps, events, cache,
            opening_mode="opening_snapshot",
            opening_qty=anchor_qty,
            opening_cash=anchor_cash,
            window_start_day=start_day,
            window_start_ts=first_snap["observed_at"],
            splits_by_date=splits_by_date,
            holding_meta=holding_meta,
        )
        limitations = ["Opening history prior to the earliest saved broker snapshot is unverified; MAX reflects the verified reporting window rather than since inception."]
        if series["missing_valuation_days"]:
            limitations.append(
                f"{len(series['missing_valuation_days'])} historical day(s) lacked cached raw prices or FX rates."
            )
        base.update(
            status="ready",
            window_origin="opening_snapshot",
            is_inception_verified=False,
            verified_start_date=start_day,
            verified_end_date=_day(ordered_snaps[-1]["observed_at"]),
            reconciled=True,
            reconciliation_checks=series["reconciliation_checks"],
            missing_valuation_days=series["missing_valuation_days"],
            points=series["points"],
            external_flows_by_date=series["external_flows_by_date"],
            post_valuation_flows_by_date=series["post_valuation_flows_by_date"],
            totals=series["totals"],
            limitations=limitations,
        )
        return base

    # Fallback: Unreconciled between snapshots -> preserve broker observations only, never fabricate!
    obs_points = []
    for snap in ordered_snaps:
        obs_points.append({
            "date": _day(snap["observed_at"]),
            "observed_at": snap["observed_at"],
            "valuation_origin": "broker_observed",
            "total_value": _dec(snap["total_value"]),
            "investment_value": _dec(snap["investment_value"]),
            "cash_value": _snapshot_cash(snap),
            "observed_value": _dec(snap["total_value"]),
            "reconstructed_value": None,
            "external_flow": ZERO,
            "cumulative_net_contributions": None,
            "missing_reasons": [],
            "holdings_count": len(snap.get("holdings", ())),
        })
    base.update(
        status="unreconciled",
        window_origin="broker_snapshots_only",
        is_inception_verified=False,
        verified_start_date=_day(ordered_snaps[0]["observed_at"]),
        verified_end_date=_day(ordered_snaps[-1]["observed_at"]),
        reconciled=False,
        reconciliation_issues=anchor_issues or inception_issues,
        points=obs_points,
        limitations=(["Broker investment totals differ from the sum of holdings in the selected history. Only raw broker observations are shown."]
                     if holdings_unreconciled else [
            "Saved activity did not reconcile against broker snapshots (for example due to an unrecorded split, merger, or incomplete history). Only raw broker observations are shown.",
        ]),
    )
    return base


def reconstruct_portfolio(accounts, histories, activities, cache=None, *, activity_limit=1000):
    """Reconstruct individual or combined portfolio history with compatible dates and currency."""
    if not accounts:
        return {"status": "empty", "currency": None, "combined": False, "accounts": [],
                "points": [], "external_flows_by_date": {}, "is_inception_verified": False,
                "window_origin": None, "limitations": ["No portfolios selected."]}

    per_account = []
    for acc in accounts:
        snaps = histories.get(acc["id"], ())
        evs = activities.get(acc["id"], ())
        truncated = len(evs) >= activity_limit
        per_account.append(reconstruct_account(acc, snaps, evs, cache=cache, history_truncated=truncated))

    if len(per_account) == 1:
        single = per_account[0]
        return {**single, "combined": False, "accounts": per_account}

    # Combined portfolio requires same currency and common valid dates across ALL selected accounts
    currencies = {r["currency"] for r in per_account if r["currency"] is not None}
    if any(r["status"] == "empty" for r in per_account):
        return {
            "status": "incomplete", "currency": next(iter(currencies), None), "combined": True,
            "accounts": per_account, "points": [], "external_flows_by_date": {},
            "is_inception_verified": False, "window_origin": None,
            "limitations": ["Combined history requires saved observations for every selected portfolio."],
        }
    if len(currencies) != 1:
        return {
            "status": "mixed_currency", "currency": None, "combined": True,
            "accounts": per_account, "points": [], "external_flows_by_date": {},
            "is_inception_verified": False, "window_origin": None,
            "limitations": ["Combined history requires all selected portfolios to share one account currency."],
        }

    currency = next(iter(currencies))
    all_reconciled = all(r["reconciled"] for r in per_account)
    all_inception = all(r["is_inception_verified"] for r in per_account)

    # Align on exact common dates where every account has a non-missing point
    by_day_per_acc = [{p["date"]: p for p in r["points"] if p["total_value"] is not None} for r in per_account]
    common_days = sorted(set.intersection(*(set(m.keys()) for m in by_day_per_acc))) if by_day_per_acc else []
    if not common_days:
        return {
            "status": "no_matching_observations", "currency": currency, "combined": True,
            "accounts": per_account, "points": [], "external_flows_by_date": {},
            "is_inception_verified": False, "window_origin": None,
            "limitations": ["Selected portfolios share no common valuation dates."],
        }

    combined_points = []
    combined_flows = {}
    combined_post_flows = {}
    first_common = common_days[0]
    last_common = common_days[-1]
    cum_net = ZERO

    # Aggregate ALL external flows across the combined window, including dates where one account
    # lacked a valuation so unitised_index can honestly detect missing_valuation_on_external_flow_date.
    raw_flows_by_day = defaultdict(list)
    raw_post_by_day = defaultdict(list)
    for r in per_account:
        for d, amt in r["external_flows_by_date"].items():
            d_str = d.isoformat()
            if first_common < d_str <= last_common:
                raw_flows_by_day[d].append(amt)
        for d, amt in r.get("post_valuation_flows_by_date", {}).items():
            d_str = d.isoformat()
            if first_common <= d_str < last_common:
                raw_post_by_day[d].append(amt)

    for d, amts in raw_flows_by_day.items():
        net = sum(amts, ZERO)
        if net != 0:
            combined_flows[d] = net
    for d, amts in raw_post_by_day.items():
        net = sum(amts, ZERO)
        if net != 0:
            combined_post_flows[d] = net

    for day_str in common_days:
        d = date.fromisoformat(day_str)
        day_pts = [m[day_str] for m in by_day_per_acc]
        total_val = sum((p["total_value"] for p in day_pts), ZERO)
        inv_val = sum((p["investment_value"] for p in day_pts if p["investment_value"] is not None), ZERO)
        cash_val = sum((p["cash_value"] for p in day_pts if p["cash_value"] is not None), ZERO)
        day_flow = combined_flows.get(d, ZERO)
        if day_flow != 0:
            cum_net += day_flow
        origins = {p["valuation_origin"] for p in day_pts}
        origin = "broker_observed" if origins == {"broker_observed"} else "reconstructed"
        combined_points.append({
            "date": day_str,
            "observed_at": None,
            "valuation_origin": origin,
            "total_value": total_val,
            "investment_value": inv_val,
            "cash_value": cash_val,
            "observed_value": total_val if origin == "broker_observed" else None,
            "reconstructed_value": total_val if origin == "reconstructed" else None,
            "external_flow": day_flow,
            "cumulative_net_contributions": cum_net if all_reconciled else None,
            "missing_reasons": [],
            "holdings_count": sum(p["holdings_count"] for p in day_pts),
        })
        if d in combined_post_flows:
            cum_net += combined_post_flows[d]

    limitations = []
    for r in per_account:
        for lim in r["limitations"]:
            if lim not in limitations:
                limitations.append(lim)

    combined_totals = {}
    if all_reconciled:
        for field in ("deposits", "withdrawals", "transfers", "net_contributions",
                      "dividends", "interest", "fees", "realised_pnl"):
            combined_totals[field] = sum((r["totals"].get(field, ZERO) for r in per_account), ZERO)

    return {
        "status": "ready" if all_reconciled else "unreconciled",
        "currency": currency,
        "combined": True,
        "accounts": per_account,
        "window_origin": "verified_inception" if all_inception else ("opening_snapshot" if all_reconciled else "broker_snapshots_only"),
        "is_inception_verified": all_inception,
        "verified_start_date": first_common,
        "verified_end_date": last_common,
        "reconciled": all_reconciled,
        "reconciliation_issues": [iss for r in per_account for iss in r["reconciliation_issues"]],
        "reconciliation_checks": [chk for r in per_account for chk in r["reconciliation_checks"]],
        "missing_valuation_days": [],
        "points": combined_points,
        "external_flows_by_date": combined_flows,
        "post_valuation_flows_by_date": combined_post_flows,
        "totals": combined_totals,
        "limitations": limitations,
    }


def _intraday_portfolio_series(accounts, histories, cache):
    """Build genuine 1D intraday points from same-day broker snapshots or cached intraday prices."""
    if not accounts:
        return None
    latest_snaps = {}
    latest_days = []
    for acc in accounts:
        snaps = histories.get(acc["id"], ())
        if not snaps:
            return None
        latest_snap = max(snaps, key=lambda s: (s["observed_at"], s.get("revision", 0)))
        latest_snaps[acc["id"]] = latest_snap
        latest_days.append(_day(latest_snap["observed_at"]))
    if len(set(latest_days)) != 1:
        return None
    session_day = latest_days[0]
    currencies = {latest_snaps[acc["id"]]["currency"] for acc in accounts}
    if len(currencies) != 1:
        return None
    currency = next(iter(currencies))

    # Option 1: Genuine intraday price bars cached for all held positions on session_day (single or combined)
    if cache is not None:
        all_holdings = []
        total_cash = ZERO
        for acc in accounts:
            latest_snap = latest_snaps[acc["id"]]
            total_cash += _snapshot_cash(latest_snap)
            all_holdings.extend(latest_snap.get("holdings", ()))
        if all_holdings:
            bars_by_holding = []
            for h in all_holdings:
                bars = []
                for key in _listing_keys(h):
                    bars = cache.intraday_prices(key, session_date=session_day)
                    if bars:
                        break
                bars_by_holding.append((h, {b["observed_at"]: b for b in bars}))
            if all(len(m) >= 2 for _, m in bars_by_holding):
                common_times = sorted(set.intersection(*(set(m.keys()) for _, m in bars_by_holding)))
                if len(common_times) >= 2:
                    pts = []
                    for ts in common_times:
                        inv_total = ZERO
                        ok = True
                        for h, bmap in bars_by_holding:
                            bar = bmap[ts]
                            major_price, major_ccy = normalize_quote_to_major(bar["price"], bar["quote_currency"])
                            fx_row = cache.fx_rate(major_ccy, currency, session_day, carry_backward_days=5)
                            if fx_row is None:
                                ok = False
                                break
                            with localcontext() as ctx:
                                ctx.prec = 40
                                inv_total += _dec(h["quantity"]) * major_price * Decimal(fx_row["target_per_source"])
                        if ok:
                            pts.append({
                                "date": session_day,
                                "observed_at": ts,
                                "valuation_origin": "reconstructed_intraday",
                                "total_value": inv_total + total_cash,
                                "investment_value": inv_total,
                                "cash_value": total_cash,
                                "external_flow": ZERO,
                                "cumulative_net_contributions": None,
                                "return_pct": None,
                            })
                    if len(pts) >= 2:
                        base_val = pts[0]["total_value"]
                        if base_val > 0:
                            for p in pts:
                                with localcontext() as ctx:
                                    ctx.prec = 40
                                    p["return_pct"] = (p["total_value"] / base_val - ONE) * HUNDRED
                        return {"status": "ready", "currency": currency, "session_date": session_day,
                                "points": pts, "series_style": "line", "source": "cached_intraday_bars"}

    # Option 2: Multiple actual broker snapshots observed during session_day (single account)
    if len(accounts) == 1:
        same_day = sorted(
            (s for s in histories[accounts[0]["id"]] if _day(s["observed_at"]) == session_day),
            key=lambda s: s["observed_at"],
        )
        pts = []
        for s in same_day:
            pts.append({
                "date": session_day,
                "observed_at": s["observed_at"],
                "valuation_origin": "broker_observed",
                "total_value": _dec(s["total_value"]),
                "investment_value": _dec(s["investment_value"]),
                "cash_value": _snapshot_cash(s),
                "external_flow": ZERO,
                "cumulative_net_contributions": None,
                "return_pct": None,
            })
        if len(pts) >= 2:
            return {"status": "ready", "currency": currency, "session_date": session_day,
                    "points": pts, "series_style": "scatter", "source": "broker_intraday_snapshots"}
        if len(pts) == 1:
            return {"status": "intraday_unavailable", "currency": currency, "session_date": session_day,
                    "points": pts, "series_style": "scatter", "source": "single_broker_snapshot"}
    return {"status": "intraday_unavailable", "currency": currency, "session_date": session_day,
            "points": [], "series_style": "scatter", "source": "none"}


def portfolio_chart_model(accounts, histories, activities, cache=None, *, range_code="max", mode="value",
                          show_contributions=False, activity_limit=1000):
    """Unified read model for the Trading 212-style 1D/1W/1M/3M/YTD/MAX overview & performance chart."""
    norm_range = "max" if range_code in {"all", "max", ""} else range_code
    if norm_range not in {"1d", "1w", "1m", "3m", "ytd", "1y", "max"}:
        raise ValueError("Choose a supported chart range (1D, 1W, 1M, 3M, YTD, MAX).")
    norm_mode = mode if mode in {"value", "performance"} else "value"

    recon = reconstruct_portfolio(accounts, histories, activities, cache=cache, activity_limit=activity_limit)
    out = {
        "range": norm_range,
        "mode": norm_mode,
        "show_contributions": bool(show_contributions),
        "status": recon["status"],
        "currency": recon["currency"],
        "combined": recon["combined"],
        "reconciled": recon.get("reconciled", False),
        "window_origin": recon.get("window_origin"),
        "is_inception_verified": recon.get("is_inception_verified", False),
        "series_style": "scatter",
        "points": [],
        "start_value": None,
        "end_value": None,
        "raw_value_change": None,
        "investment_gain": None,
        "investment_return_pct": None,
        "net_contributions": None,
        "metrics": None,
        "reconstruction": recon,
        "coverage_label": "",
        "limitations": list(recon.get("limitations", ())),
    }

    if norm_range == "1d":
        intra = _intraday_portfolio_series(accounts, histories, cache)
        if intra is None or not intra["points"]:
            out["status"] = "intraday_unavailable"
            out["coverage_label"] = "Intraday data unavailable for this selection."
            return out
        pts = intra["points"]
        out.update(
            status=intra["status"],
            currency=intra["currency"],
            points=pts,
            series_style=intra["series_style"],
            start_value=pts[0]["total_value"],
            end_value=pts[-1]["total_value"],
            raw_value_change=(pts[-1]["total_value"] - pts[0]["total_value"]) if len(pts) >= 2 else None,
        )
        if intra["source"] == "cached_intraday_bars" and len(pts) >= 2:
            out["investment_gain"] = pts[-1]["total_value"] - pts[0]["total_value"]
            out["investment_return_pct"] = pts[-1]["return_pct"]
            out["coverage_label"] = f"Intraday reconstructed ({intra['session_date']})"
        elif len(pts) >= 2:
            out["coverage_label"] = f"Observed intraday snapshots ({intra['session_date']}) · includes any intraday flows"
        else:
            out["coverage_label"] = f"Intraday history unavailable ({intra['session_date']}) · showing single saved observation"
        return out

    all_points = recon.get("points", [])
    if not all_points:
        out["coverage_label"] = "No comparable valuation history available."
        return out

    valid_all = [p for p in all_points if p["total_value"] is not None]
    if not valid_all:
        out["status"] = "empty"
        out["coverage_label"] = "Valuation inputs missing for this period."
        return out

    latest_day = valid_all[-1]["date"]
    start_day = None if norm_range == "max" else trailing_start(latest_day, norm_range)
    selected = [p for p in all_points if start_day is None or p["date"] >= start_day]
    valid_sel = [p for p in selected if p["total_value"] is not None]

    # If the trailing range starts after all observations except 1, keep the single point honestly
    if not valid_sel:
        out["status"] = "no_matching_observations"
        out["coverage_label"] = "No observations fall inside the selected range."
        return out

    # Compute flow-adjusted window metrics only when reconciled
    win_metrics = None
    wealth_by_date = {}
    if recon.get("reconciled") and len(valid_sel) >= 2:
        win_metrics = compute_window_metrics(
            selected, recon.get("external_flows_by_date", {}),
            post_valuation_flows=recon.get("post_valuation_flows_by_date", {}),
            start_date=valid_sel[0]["date"], end_date=valid_sel[-1]["date"],
            is_inception_verified=recon["is_inception_verified"] and (start_day is None),
            totals=recon.get("totals"),
        )
        wealth_by_date = {w["date"]: w["return_pct"] for w in win_metrics.get("wealth_index", ())}

    # Attach range-relative return_pct to each plotted point
    chart_points = []
    for p in selected:
        chart_points.append({**p, "return_pct": wealth_by_date.get(p["date"])})

    # Determine dense line vs sparse scatter honestly
    if len(valid_sel) >= 2:
        span_days = (date.fromisoformat(valid_sel[-1]["date"]) - date.fromisoformat(valid_sel[0]["date"])).days
        expected_weekdays = max(1, sum(
            1 for off in range(span_days + 1)
            if (date.fromisoformat(valid_sel[0]["date"]) + timedelta(days=off)).weekday() < 5
        ))
        dense = len(valid_sel) >= max(3, int(expected_weekdays * 0.75))
    else:
        dense = False

    raw_change = (valid_sel[-1]["total_value"] - valid_sel[0]["total_value"]) if len(valid_sel) >= 2 else None
    if norm_range == "max":
        if recon.get("is_inception_verified"):
            cov = f"Verified since inception ({valid_sel[0]['date']} – {valid_sel[-1]['date']})"
        elif recon.get("reconciled"):
            cov = f"Maximum verified window ({valid_sel[0]['date']} – {valid_sel[-1]['date']}, opening history unverified)"
        else:
            cov = f"Observed broker snapshots ({valid_sel[0]['date']} – {valid_sel[-1]['date']})"
    else:
        origin_tag = "Reconciled history" if recon.get("reconciled") else "Observed broker snapshots"
        cov = f"{origin_tag} ({valid_sel[0]['date']} – {valid_sel[-1]['date']})"

    out.update(
        status="ready" if len(valid_sel) >= 2 else "single_observation",
        points=chart_points,
        series_style="line" if dense else "scatter",
        start_value=valid_sel[0]["total_value"],
        end_value=valid_sel[-1]["total_value"],
        raw_value_change=raw_change,
        investment_gain=win_metrics["investment_gain"] if win_metrics and win_metrics["status"] == "ready" else None,
        investment_return_pct=win_metrics["investment_return_pct"] if win_metrics and win_metrics["status"] == "ready" else None,
        net_contributions=win_metrics["net_contributions"] if win_metrics and win_metrics["status"] == "ready" else None,
        metrics=win_metrics,
        coverage_label=cov,
    )
    return out


def holding_performance_breakdown(positions, activities, *, currency=None, start_date=None, end_date=None):
    """Enrich open positions with window dividends, FX impact, and total return contribution."""
    dividends_by_key = defaultdict(lambda: ZERO)
    for acc_events in (activities or {}).values():
        for ev in acc_events:
            if ev.get("stream") != "dividends":
                continue
            if currency and ev.get("currency") != currency:
                continue
            ev_day = _day(ev["occurred_at"])
            if start_date and ev_day < start_date:
                continue
            if end_date and ev_day > end_date:
                continue
            key = ev.get("listing_id") or ev.get("ticker")
            if key:
                dividends_by_key[key] += _dec(ev.get("amount"))

    total_cost = ZERO
    cost_complete = bool(positions)
    fx_impacts = []
    rows = []
    for pos in positions:
        key = pos.get("listing_id") or pos.get("ticker")
        div_amt = dividends_by_key.get(key, ZERO)
        cost = _dec(pos.get("broker_cost")) if pos.get("broker_cost") is not None else None
        unreal = _dec(pos.get("broker_unrealised_pnl")) if pos.get("broker_unrealised_pnl") is not None else None
        fx_imp = _dec(pos.get("broker_fx_impact")) if pos.get("broker_fx_impact") is not None else None
        if cost is None or cost <= 0 or (currency and pos.get("broker_value_currency") != currency):
            cost_complete = False
        else:
            total_cost += cost
        if fx_imp is not None and (not currency or pos.get("broker_value_currency") == currency):
            fx_impacts.append(fx_imp)
        total_pnl_incl_div = (unreal + div_amt) if unreal is not None else None
        rows.append({
            **pos,
            "window_dividends": div_amt,
            "fx_impact": fx_imp,
            "total_pnl_incl_div": total_pnl_incl_div,
            "contribution_pct": None,
        })

    if cost_complete and total_cost > 0:
        for row in rows:
            if row["total_pnl_incl_div"] is not None:
                with localcontext() as ctx:
                    ctx.prec = 40
                    row["contribution_pct"] = (row["total_pnl_incl_div"] / total_cost) * HUNDRED

    total_fx_impact = sum(fx_impacts, ZERO) if fx_impacts else None
    fx_covered_count = len(fx_impacts)
    return {
        "rows": rows,
        "total_fx_impact": total_fx_impact,
        "fx_covered_count": fx_covered_count,
        "total_positions": len(positions),
    }


def holding_period_returns(positions, cache, *, range_code="1m", as_of_date=None):
    """Compute split-compatible native stock price changes for held positions over a trailing range.

    Uses cached daily closing prices and adjusts raw closes for any splits between start and end
    so stock-price movements are never distorted by splits. Returns unavailable when cache lacks
    compatible bars.
    """
    norm_range = range_code if range_code in {"1w", "1m", "3m", "ytd", "1y", "max"} else "1m"
    results = []
    for pos in positions:
        entry = {
            "canonical_key": pos.get("canonical_key"),
            "ticker": pos.get("ticker"),
            "isin": pos.get("isin"),
            "name": pos.get("name"),
            "identity": pos.get("identity"),
            "quote_currency": pos.get("quote_currency"),
            "range": norm_range,
            "status": "unavailable",
            "start_date": None,
            "end_date": None,
            "start_price": None,
            "end_price": None,
            "price_change_native": None,
            "price_change_pct": None,
            "adjustment_convention": None,
            "source": None,
        }
        if cache is None:
            results.append(entry)
            continue
        bars = []
        actions = []
        for key in _listing_keys(pos):
            if not bars:
                raw_bars = cache.daily_prices(key)
                compat = [b for b in raw_bars if b.get("adjustment_convention") in RAW_PRICE_CONVENTIONS]
                if compat:
                    bars = compat
            if not actions:
                actions = cache.corporate_actions(key, action_type="split")
        if as_of_date and bars:
            bars = [b for b in bars if b["session_date"] <= as_of_date]
        if len(bars) < 2:
            results.append(entry)
            continue
        end_bar = bars[-1]
        end_day = end_bar["session_date"]
        start_cutoff = None if norm_range == "max" else trailing_start(end_day, norm_range)
        window_bars = [b for b in bars if start_cutoff is None or b["session_date"] >= start_cutoff]
        if len(window_bars) < 2:
            results.append(entry)
            continue
        start_bar = window_bars[0]
        start_p = Decimal(start_bar["close"])
        end_p = Decimal(end_bar["close"])
        # Normalize both start_p and end_p onto the end_date share basis across raw or split_adjusted bars
        start_conv = start_bar.get("adjustment_convention")
        end_conv = end_bar.get("adjustment_convention")
        if start_conv == "split_adjusted":
            start_obs = (start_bar.get("observed_at") or start_bar["session_date"])[:10]
            sf_start = split_factor_between(actions, max(start_bar["session_date"], start_obs), end_day)
            # If start_bar was observed AFTER end_day, undo splits strictly after end_day
            sf_future_start = split_factor_between(actions, end_day, start_obs)
            with localcontext() as ctx:
                ctx.prec = 40
                start_p = (start_p * sf_future_start) / sf_start
        else:
            sf_start = split_factor_between(actions, start_bar["session_date"], end_day)
            with localcontext() as ctx:
                ctx.prec = 40
                start_p = start_p / sf_start
        if end_conv == "split_adjusted":
            end_obs = (end_bar.get("observed_at") or end_day)[:10]
            sf_future_end = split_factor_between(actions, end_day, end_obs)
            with localcontext() as ctx:
                ctx.prec = 40
                end_p = end_p * sf_future_end
        if start_p <= 0:
            results.append(entry)
            continue
        with localcontext() as ctx:
            ctx.prec = 40
            delta = end_p - start_p
            pct = (delta / start_p) * HUNDRED
        entry.update(
            status="ready",
            start_date=start_bar["session_date"],
            end_date=end_bar["session_date"],
            start_price=start_p,
            end_price=end_p,
            price_change_native=delta,
            price_change_pct=pct,
            adjustment_convention=end_bar.get("adjustment_convention"),
            source=end_bar.get("source"),
        )
        results.append(entry)
    return results

