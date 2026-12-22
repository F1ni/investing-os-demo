"""Expose synthetic analysis and watchlist views without opening the owner store."""

import sqlite3

from fastapi import Request
from fastapi.responses import HTMLResponse

from .analysis_report import DEMO_WATCHLIST, analysis_summary
from .portfolio import InvalidPortfolioScope, portfolio_summary


def register_workspace_routes(app, templates, path):
    @app.get("/watchlist", response_class=HTMLResponse)
    def watchlist(request: Request):
        try:
            result = portfolio_summary(path)
        except (OSError, sqlite3.Error, ValueError):
            result = {"as_of": None}
        marked = {row["instrument_id"]: row for row in result.get("holdings", [])}
        return templates.TemplateResponse(request=request, name="watchlist.html", context={
            "active_page": "watchlist", "items": DEMO_WATCHLIST, "marked": marked, "as_of": result["as_of"],
        })

    @app.get("/analysis", response_class=HTMLResponse)
    def analysis(request: Request, account: str = "", as_of: str = ""):
        context = {"active_page": "analysis", "selected_account": account, "selected_date": as_of}
        response_status = 200
        try:
            current = portfolio_summary(path, account or None, as_of=as_of or None)
            context.update(accounts=current["available_accounts"], dates=current["available_as_of_dates"])
            result = analysis_summary(path, account or None, as_of=as_of or None)
        except InvalidPortfolioScope:
            result = {"status": "unavailable"}
            context["message"] = "Choose an available account and an exact snapshot date."
            response_status = 400
        except (OSError, sqlite3.Error, ValueError):
            result = {"status": "unavailable"}
            context["message"] = "The local fixture database is unavailable."
            response_status = 503
        return templates.TemplateResponse(request=request, name="analysis.html",
                                          context={**context, "result": result}, status_code=response_status)
