"""Display performance, exposure and income through deterministic read models."""

import sqlite3

from fastapi import Request
from fastapi.responses import HTMLResponse

from .attribution import attribution_summary
from .fixture import bundled_benchmark
from .performance import performance_summary
from .periods import PERIODS, trailing_start
from .portfolio import InvalidPortfolioScope, portfolio_summary
from .risk import risk_summary

PERFORMANCE_LABELS = {
    "investment_gain_gbp": "Investment gain after cash flows",
    "twr_pct": "Time-weighted return",
    "xirr_pct": "Money-weighted return (annualised)",
    "max_drawdown_pct": "Daily maximum drawdown",
    "sampled_max_drawdown_pct": "Maximum drawdown between saved snapshots",
    "benchmark_return_pct": "Synthetic benchmark return",
}
RISK_LABELS = {
    "issuer": "Issuer", "sector": "Sector", "geography": "Issuer domicile",
    "currency": "Quote and cash currency", "asset_type": "Asset type",
}
REASONS = {
    "end_of_day_flow_timing_assumption": "Estimates flow timing at the end of the day.",
    "no_eligible_benchmark_observations": "No comparable benchmark series was provided.",
    "incomplete_daily_valuation_coverage": "There are gaps in the daily valuation history.",
    "committed_valuation_dates_only": "Uses saved snapshots and can miss losses between them.",
    "insufficient_committed_snapshots": "At least two reconciled snapshots are needed.",
    "no_committed_snapshot_for_boundary": "There is no saved snapshot on a requested boundary date.",
    "missing_external_flow_fx": "A cash flow lacks a matching currency rate.",
    "no_eligible_regular_gbp_return_series": "Eligible snapshots are needed at regular intervals.",
    "no_dated_comparable_fund_constituent_weights": "No comparable dated fund constituent weights are available.",
    "no_paired_eligible_gbp_return_series": "Select another account with comparable return dates.",
    "missing_boundary_valuation": "A boundary snapshot lacks a complete GBP valuation.",
}


def explain(reason):
    return REASONS.get(reason, "Required data are unavailable for this measure." if reason else "")


def request_view(path, account, as_of):
    current = portfolio_summary(path, account or None, as_of=as_of or None)
    return {
        "accounts": current["available_accounts"], "dates": current["available_as_of_dates"],
        "selected_account": account, "selected_date": as_of,
    }, current


def register_analytics_routes(app, templates, path):
    templates.env.filters["analytics_reason"] = explain

    def render(request, page, callback):
        try:
            context = callback()
            status = 200
        except InvalidPortfolioScope as error:
            context, status = {"message": str(error)}, 400
        except ValueError as error:
            context, status = {"message": str(error)}, 422
        except (OSError, sqlite3.Error):
            context, status = {"message": "The local fixture database is unavailable."}, 503
        return templates.TemplateResponse(
            request=request, name=f"{page}.html",
            context={"active_page": page, **context}, status_code=status,
        )

    @app.get("/performance", response_class=HTMLResponse)
    def performance(request: Request, account: str = "", start: str = "", end: str = "", period: str = ""):
        def view():
            context, current = request_view(path, account, end)
            if period and period not in PERIODS:
                raise InvalidPortfolioScope("Choose a supported reporting range.")
            if period and start:
                raise InvalidPortfolioScope("Choose a start date or a trailing range.")
            ending = end or current["as_of"]
            starting = start or None
            if period and ending:
                starting = trailing_start(ending, period)
            result = performance_summary(path, account or None, start=starting, end=ending)
            comparison = attribution_summary(path, account or None, start=starting, end=ending,
                                             benchmark=bundled_benchmark(), _performance=result)
            return {
                **context, "result": result, "attribution": comparison, "labels": PERFORMANCE_LABELS,
                "periods": PERIODS, "selected_period": period, "selected_start": start,
            }
        return render(request, "performance", view)

    @app.get("/risk", response_class=HTMLResponse)
    def risk(request: Request, account: str = "", as_of: str = "", holding: str = "",
             amount_gbp: str = "", compare_account: str = ""):
        def view():
            context, current = request_view(path, account, as_of)
            if bool(holding) != bool(amount_gbp):
                raise InvalidPortfolioScope("Choose a holding and enter a GBP amount for the hypothetical.")
            hypothetical = {"instrument_id": holding, "amount_gbp": amount_gbp} if holding else None
            result = risk_summary(path, account or None, as_of=as_of or None,
                                  hypothetical=hypothetical, compare_account=compare_account or None)
            return {
                **context, "result": result, "labels": RISK_LABELS,
                "holdings": current.get("holdings", []), "compare_account": compare_account,
                "holding": holding, "amount_gbp": amount_gbp,
            }
        return render(request, "risk", view)

    @app.get("/dividends", response_class=HTMLResponse)
    def dividends(request: Request, account: str = "", as_of: str = ""):
        def view():
            context, result = request_view(path, account, as_of)
            rows = [row for row in result.get("transactions", []) if row["kind"] == "dividend"]
            return {**context, "result": result, "dividend_rows": rows}
        return render(request, "dividends", view)
