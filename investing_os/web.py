"""Serve the local dashboard and its separate fixture test app."""

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .analytics_web import register_analytics_routes
from .portfolio import InvalidPortfolioScope, portfolio_summary
from .research import RESEARCH_ROOT
from .research_web import register_research_routes
from .sync_journal import journal_state
from .workspace_web import register_workspace_routes

ROOT = Path(__file__).resolve().parent
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
CURRENCY_SYMBOLS = {"GBP": "£", "USD": "$", "EUR": "€"}


def format_money(value, currency="GBP"):
    if value is None:
        return "Unavailable"
    amount = Decimal(value)
    if currency in {"GBp", "GBX"}:
        return f"{format_quantity(value)} {currency}"
    prefix = CURRENCY_SYMBOLS.get(currency, f"{currency} ")
    sign = "−" if amount < 0 else ""
    return f"{sign}{prefix}{abs(amount):,.2f}"


def format_signed_money(value, currency="GBP"):
    if value is None:
        return "Unavailable"
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return "Unavailable"
    sign = "+" if amount > 0 else ("−" if amount < 0 else "")
    if currency in {"GBp", "GBX"}:
        return f"{sign}{format_quantity(abs(amount))} {currency}"
    prefix = CURRENCY_SYMBOLS.get(currency, f"{currency} ")
    return f"{sign}{prefix}{abs(amount):,.2f}"


def format_quantity(value):
    if value is None:
        return "—"
    amount = f"{Decimal(value):,f}"
    return amount.rstrip("0").rstrip(".") if "." in amount else amount


def format_pct(value):
    if value is None:
        return "Unavailable"
    return f"{Decimal(value):,.2f}%"


def format_signed_pct(value):
    if value is None:
        return "Unavailable"
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return "Unavailable"
    sign = "+" if amount > 0 else ("−" if amount < 0 else "")
    return f"{sign}{abs(amount):,.2f}%"


def movement_class(value):
    if value is None:
        return "is-neutral"
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return "is-neutral"
    if amount > 0:
        return "is-positive"
    if amount < 0:
        return "is-negative"
    return "is-neutral"


def movement_arrow(value):
    if value is None:
        return ""
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return ""
    if amount > 0:
        return "↗"
    if amount < 0:
        return "↘"
    return ""


def badge_label(row):
    """Return a clean 1-5 character ticker badge label with zero external dependencies."""
    if isinstance(row, str):
        raw = row
    elif isinstance(row, dict):
        ident = row.get("identity") or {}
        raw = ident.get("ticker") or row.get("ticker") or ident.get("name") or row.get("name") or ""
    else:
        raw = str(row or "")
    token = raw.strip().upper()
    if "_" in token:
        token = token.split("_", 1)[0]
    if "." in token:
        token = token.split(".", 1)[0]
    clean = "".join(ch for ch in token if ch.isalnum())
    return clean[:5] or "—"


def badge_tone(row):
    """Deterministically map a security label to a CSS token index (0..7)."""
    label = badge_label(row)
    return str(sum(ord(ch) * (idx + 1) for idx, ch in enumerate(label)) % 8)


def format_date(value):
    return date.fromisoformat(value).strftime("%d %b %Y").lstrip("0") if value else "—"


def format_timestamp(value):
    if not value:
        return "—"
    if len(value) == 10:
        return format_date(value)
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() == timedelta(0):
        return parsed.strftime("%d %b %Y, %H:%M UTC").lstrip("0")
    return parsed.isoformat(sep=" ", timespec="minutes")


def explain_unavailable(reason):
    return {
        "missing_snapshot_fx": "Snapshot FX rate unavailable",
        "missing_snapshot_price": "Snapshot price unavailable",
        "missing_transaction_date_fx": "Transaction-date FX unavailable",
        "nonpositive_denominator": "A positive basis is required",
    }.get(reason)


def allocation_rows(summary):
    """Give the chart and table the same values from the read model."""
    cash = summary["totals"]["cash_gbp"]
    rows = [
        {"label": item["name"], "value": item["value_gbp"], "weight": item["weight_pct"]}
        for item in summary["holdings"]
    ]
    if summary["cash"]:
        rows.insert(0, {"label": "Cash", "value": cash, "weight": summary["totals"].get("cash_weight_pct")})
    return rows


class DashboardHeaders:
    """Apply local dashboard policy and preserve stricter report policies."""

    def __init__(self, app, *, allow_local_fetch=False):
        self.app = app
        self.csp = f"{CSP}; connect-src 'self'" if allow_local_fetch else CSP

    async def __call__(self, scope, receive, send):
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers.setdefault("Content-Security-Policy", self.csp)
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
            await send(message)

        await self.app(scope, receive, send_with_headers)


def dashboard_shell(fixture_mode, *, lifespan=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    templates = Jinja2Templates(directory=ROOT / "templates")
    templates.env.globals["fixture_mode"] = fixture_mode
    templates.env.filters.update(
        money=format_money,
        signed_money=format_signed_money,
        quantity=format_quantity,
        pct=format_pct,
        signed_pct=format_signed_pct,
        movement_class=movement_class,
        movement_arrow=movement_arrow,
        badge_label=badge_label,
        badge_tone=badge_tone,
        date_label=format_date,
        timestamp_label=format_timestamp,
        reason_label=explain_unavailable,
    )

    @app.get("/favicon.ico")
    async def favicon():
        return Response(status_code=204)

    return app, templates


def create_app(path, *, research_root=RESEARCH_ROOT):
    """Create the fixture app used by dashboard regression tests."""
    path = Path(path).resolve()
    app, templates = dashboard_shell(fixture_mode=True)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"], www_redirect=False)
    app.add_middleware(DashboardHeaders)

    @app.get("/", response_class=HTMLResponse)
    @app.get("/holdings", response_class=HTMLResponse)
    @app.get("/transactions", response_class=HTMLResponse)
    def overview(request: Request, account: str = "", as_of: str = ""):
        summary = None
        message = None
        status_code = 200
        try:
            summary = portfolio_summary(path, account or None, as_of=as_of or None)
        except InvalidPortfolioScope:
            message = "Choose an available account and an exact snapshot date."
            status_code = 400
        except (OSError, sqlite3.Error, ValueError):
            message = "The synthetic snapshot store could not be read. Check the fixture import and reload."
            status_code = 503

        if summary is not None and summary.get("data_class") != "synthetic":
            summary = None
            message = "This dashboard can display synthetic snapshots only."
            status_code = 503

        ready = summary is not None and summary["status"] == "ready"
        account_names = {item["id"]: item["label"] for item in summary["scope"]["accounts"]} if ready else {}
        rows = allocation_rows(summary) if ready else []
        chart_available = (
            ready and summary["totals"]["total_value_gbp"] is not None
            and Decimal(summary["totals"]["total_value_gbp"]) > 0
            and all(row["value"] is not None and Decimal(row["value"]) >= 0 for row in rows)
        )
        detail = request.url.path.lstrip("/")
        detail = detail if detail in {"holdings", "transactions"} else None
        refresh_warning = None
        if detail is None and status_code == 200:
            try:
                attempt = journal_state(path)["latest_attempt"]
            except (OSError, sqlite3.Error, ValueError):
                refresh_warning = "Refresh status is unavailable."
            else:
                if attempt and attempt["status"] in {"error", "rejected"}:
                    refresh_warning = "The last fixture refresh failed. Any displayed values come from a saved snapshot."
        return templates.TemplateResponse(
            request=request,
            name="portfolio_detail.html" if detail else "overview.html",
            context={
                "active_page": "overview", "summary": summary, "message": message,
                "section": detail, "filter_action": f"/{detail}" if detail else "/",
                "selected_account": account, "selected_date": as_of,
                "account_names": account_names,
                "allocation": rows, "chart_available": chart_available,
                "refresh_warning": refresh_warning,
            },
            status_code=status_code,
        )

    @app.get("/account/{account_id}", response_class=HTMLResponse)
    def account_page(request: Request, account_id: str, as_of: str = ""):
        return overview(request, account_id, as_of)

    register_research_routes(app, templates, research_root)
    register_analytics_routes(app, templates, path)
    register_workspace_routes(app, templates, path)
    return app


def create_private_app(path, *, research_root=RESEARCH_ROOT, refresh=None):
    """Create the normal localhost dashboard without an outbound transport."""
    from .live_store import LiveStore
    from .live_web import LocalDashboardOnly, register_private_routes

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            if refresh is not None:
                await refresh.close()

    app, templates = dashboard_shell(fixture_mode=False, lifespan=lifespan)
    app.add_middleware(LocalDashboardOnly)
    app.add_middleware(DashboardHeaders, allow_local_fetch=True)
    register_research_routes(app, templates, research_root)
    register_private_routes(app, templates, LiveStore(path), refresh=refresh, research_root=research_root)
    return app
