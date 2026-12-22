"""Owner-local account settings and private portfolio views."""

import re
import secrets
import sqlite3
from urllib.parse import parse_qsl

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers

from .live_store import ACCOUNT_ID, AccountStoreError
from .live_sync import http_failure_details
from .live_views import instrument_detail_view, portfolio_details, portfolio_url, view_filters
from .market_data import MarketDataCache, market_cache_path
from .market_sync import load_market_config, save_market_config
from .paths import CHECKOUT
from .research import RESEARCH_ROOT


HOST = re.compile(r"(127\.0\.0\.1|localhost)(?::([1-9][0-9]{0,4}))?")
MAX_FORM_BYTES = 4096
MAX_SETUP_FORM_BYTES = 14_336
CONNECTOR_PROMPT = CHECKOUT / "docs" / "LOCAL_CONNECTOR_PROMPT.txt"
SETUP_ERRORS = {
    "connector_unavailable": (503, "Install a compatible local connector and restart the dashboard."),
    "busy": (409, "A refresh is running. Try connecting again after it finishes."),
    "invalid_setup": (422, "Check the portfolio name and enter the exact API key and secret without spaces or quotes."),
    "invalid_display_name": (422, "Enter a portfolio name of 1 to 80 printable characters."),
    "invalid_broker_number": (422, "Enter the numeric Trading 212 account number."),
    "broker_account_already_configured": (409, "This Trading 212 account is already linked to a portfolio."),
    "broker_identity_changed": (409, "Enter the original Trading 212 account number for this portfolio."),
    "portfolio_already_active": (409, "This portfolio already has a successful refresh. Use the rotation command to replace its credentials."),
    "refresh_in_progress": (409, "This portfolio is refreshing. Try connecting again after it finishes."),
    "account_not_found": (404, "This portfolio is no longer available."),
    "credential_config_unavailable": (503, "The key pair could not be saved. Check the local credential file and its permissions."),
    "setup_error": (503, "Could not set up the local portfolio. Check Account settings before retrying."),
}
MESSAGES = {
    "saved": "Account settings saved.",
    "portfolio_added": "Portfolio credentials saved. Check the first refresh result below.",
    "portfolio_saved": "Portfolio credentials saved. Use Refresh to check the connection.",
    "market_saved": "Market-data settings saved.",
    "disconnected": "Portfolio disconnected. Saved history is still available.",
    "no_accounts": "No activated accounts are available for this refresh.",
    "offline": "Offline mode. Trading 212 refresh is disabled.",
    "connector_unavailable": "Trading 212 refresh needs a compatible local connector. See Account settings.",
    "market_disabled": "Enable a market-data provider before refreshing.",
    "market_busy": "A refresh is already running.",
    "refresh_error": "The local refresh could not start. Any saved portfolio remains available.",
}
PORTFOLIO_PAGES = {
    "/": ("overview", "Portfolio overview"),
    "/holdings": ("holdings", "Holdings"),
    "/transactions": ("transactions", "Transactions"),
    "/dividends": ("dividends", "Dividends"),
    "/performance": ("performance", "Performance"),
    "/risk": ("risk", "Risk and allocation"),
}
STORAGE_ERRORS = {"private_database_unavailable", "unsupported_private_database"}
REFRESH_ERRORS = {
    "live_not_authorized": "This account still needs live authorisation.",
    "authorization_failed": "Trading 212 declined the configured read credentials.",
    "credential_config_unavailable": "Check the external broker credential configuration.",
    "authorization_config_unavailable": "Check the external live authorisation record.",
    "broker_account_mismatch": "The key pair belongs to a different Trading 212 account.",
    "broker_identity_changed": "Trading 212 returned an unexpected account identity.",
    "cash_components_mismatch": "The reported balances did not reconcile.",
    "position_values_mismatch": "The reported holding values did not reconcile.",
    "position_currency_mismatch": "A reported holding value used an unexpected currency.",
    "quota_exhausted": "The broker rate limit was reached.",
    "quota_wait_exceeds_budget": "The broker rate limit requires waiting longer before retrying.",
    "transient_failure": "Trading 212 could not be reached. Try again later.",
    "redirect_rejected": "The broker redirected the request.",
    "invalid_response": "The broker response could not be read.",
    "invalid_quota_header": "The broker returned invalid rate-limit information.",
    "unexpected_status": "Trading 212 returned an unexpected HTTP status.",
}
OFFLINE_REFRESH = {"enabled": False, "state": "idle", "generation": 0, "active_accounts": [], "counts": {}}


def refresh_error_message(error_code):
    details = http_failure_details(error_code)
    if details is None:
        return REFRESH_ERRORS.get(error_code)
    code, status, endpoint = details
    if status == 400:
        message = "The broker rejected the request as invalid."
    elif status == 404:
        message = "The broker could not find the requested endpoint."
    elif 500 <= status < 600:
        message = "The service returned a server error. Try again later."
    else:
        message = REFRESH_ERRORS.get(code, "") if code != "unexpected_status" else ""
    return f"Trading 212 returned HTTP {status} while reading {endpoint.replace('_', ' ')}. {message}".strip()


class LocalDashboardOnly:
    """Require a direct loopback peer and a canonical local Host."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            client = scope.get("client")
            if not client or client[0] not in {"127.0.0.1", "::1"}:
                return await PlainTextResponse("Local access only.", status_code=403)(scope, receive, send)
            hosts = Headers(scope=scope).getlist("host")
            host = HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
            if not host or (host.group(2) and int(host.group(2)) > 65535):
                return await PlainTextResponse("Invalid local Host.", status_code=400)(scope, receive, send)
            server = scope.get("server")
            default_port = 443 if scope["scheme"] == "https" else 80
            port = int(host.group(2)) if host.group(2) else default_port
            if server and server[1] is not None and port != server[1]:
                return await PlainTextResponse("Invalid local Host.", status_code=400)(scope, receive, send)
        await self.app(scope, receive, send)


async def private_form(request, token, *, max_bytes=MAX_FORM_BYTES):
    expected_origin = f"{request.scope['scheme']}://{request.headers['host']}"
    if (request.headers.getlist("origin") != [expected_origin]
            or request.headers.getlist("sec-fetch-site") not in ([], ["same-origin"])):
        raise HTTPException(403, "Open the local dashboard and try again.")
    content_types = request.headers.getlist("content-type")
    if (len(content_types) != 1
            or content_types[0].split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded"):
        raise HTTPException(415, "Submit this action using the local dashboard.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > max_bytes:
            raise HTTPException(413, "Account settings request is too large.")
        data.extend(chunk)
    try:
        pairs = parse_qsl(data.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                          max_num_fields=12, errors="strict")
    except ValueError:
        raise HTTPException(400, "Account settings request is invalid.") from None
    form = dict(pairs)
    if len(form) != len(pairs):
        raise HTTPException(400, "Account settings request contains duplicate fields.")
    supplied = form.pop("csrf", "").encode()
    if not secrets.compare_digest(supplied, token.encode()):
        raise HTTPException(403, "Reload the local dashboard and try again.")
    return form


def settings_redirect(outcome):
    return RedirectResponse(f"/settings?result={outcome}", status_code=303)


def refresh_revision(job, accounts):
    """Track changes in active accounts without including any portfolio data."""
    active = set(job["active_accounts"])
    return [
        [row["id"], row["status"], row["last_attempt_at"], row["last_success_at"]]
        for row in accounts if row["id"] in active
    ]


def register_private_routes(app, templates, store, refresh=None, research_root=RESEARCH_ROOT):
    token = secrets.token_urlsafe(32)
    templates.env.filters["refresh_error"] = refresh_error_message

    def render(request, template, context, status=200):
        response = templates.TemplateResponse(request=request, name=template, context=context, status_code=status)
        # Native form posts need the actual same-origin Origin header.
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    def refresh_job():
        return refresh.status() if refresh is not None else OFFLINE_REFRESH

    def refresh_context(job, accounts):
        return {
            "csrf": token, "refresh_job": job, "refresh_revision": refresh_revision(job, accounts),
            "eligible": [row for row in accounts if row["connected"] and row["live_enabled"]],
        }

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request, result: str = ""):
        return settings_view(request, notice=MESSAGES.get(result))

    def settings_view(request, *, notice=None, error=None, status=200):
        job = refresh_job()
        try:
            accounts = store.list_accounts()
        except (AccountStoreError, OSError, sqlite3.Error):
            accounts = []
            error, status = "The local account settings could not be loaded.", 503
        market_config = load_market_config(store.path)
        cache_path = market_cache_path(store.path)
        market_summary = MarketDataCache(cache_path).cache_summary() if cache_path.exists() else {"exists": False, "counts": {}, "coverage": []}
        return render(request, "account_settings.html", {
            **refresh_context(job, accounts), "active_page": "settings", "accounts": accounts,
            "market_config": market_config, "market_summary": market_summary,
            "connector_prompt": CONNECTOR_PROMPT.read_text(encoding="utf-8") if job.get("connector") in
                                {"missing", "incompatible", "unavailable"} else None,
            "notice": notice, "error": error,
        }, status)

    @app.post("/settings/market-data")
    async def save_market_settings(request: Request):
        form = await private_form(request, token)
        allowed_fields = {"provider", "enabled", "ecb_fx_enabled", "portfolio_symbols_enabled", "include_intraday", "include_metadata"}
        if form.keys() - allowed_fields or "provider" not in form:
            raise HTTPException(400, "Market-data settings request is invalid.")
        try:
            current = await run_in_threadpool(load_market_config, store.path)
            updated = {
                **current,
                "provider": form["provider"],
                "enabled": form.get("enabled") == "yes",
                "ecb_fx_enabled": form.get("ecb_fx_enabled") == "yes",
                "portfolio_symbols_enabled": form.get("portfolio_symbols_enabled") == "yes",
                "include_intraday": form.get("include_intraday") == "yes",
                "include_metadata": form.get("include_metadata") == "yes",
            }
            await run_in_threadpool(save_market_config, store.path, updated)
        except ValueError:
            return await run_in_threadpool(settings_view, request, error="Choose a valid market-data provider.", status=422)
        except OSError:
            return await run_in_threadpool(settings_view, request, error="Could not save market-data settings.", status=503)
        return settings_redirect("market_saved")

    @app.post("/settings/market-data/refresh")
    async def refresh_market_settings(request: Request):
        if await private_form(request, token):
            raise HTTPException(400, "Market-data refresh request is invalid.")
        try:
            outcome = await refresh.start_market() if refresh is not None else "offline"
        except (ValueError, OSError, sqlite3.Error):
            outcome = "refresh_error"
        if outcome == "busy":
            outcome = "market_busy"
        return settings_redirect(outcome) if outcome in MESSAGES else RedirectResponse("/settings", status_code=303)

    @app.post("/settings/accounts")
    async def add_account(request: Request):
        form = await private_form(request, token)
        if form.keys() != {"display_name"}:
            raise HTTPException(400, "Account settings request is invalid.")
        try:
            await run_in_threadpool(store.add_account, form["display_name"])
        except ValueError as error:
            if str(error) in STORAGE_ERRORS:
                return await run_in_threadpool(settings_view, request, error="Could not save the account.", status=503)
            return await run_in_threadpool(settings_view, request, error="Enter a valid account display name.",
                                           status=422)
        except (OSError, sqlite3.Error):
            return await run_in_threadpool(settings_view, request, error="Could not save the account.", status=503)
        return settings_redirect("saved")

    @app.post("/settings/trading212")
    @app.post("/settings/trading212/{account_id}")
    async def connect_trading212(request: Request, account_id: str | None = None):
        form = await private_form(request, token, max_bytes=MAX_SETUP_FORM_BYTES)
        expected = {"broker_number", "api_key", "api_secret"}
        if account_id is None:
            expected.add("display_name")
        if form.keys() - {"consent"} != expected or (account_id is not None and not ACCOUNT_ID.fullmatch(account_id)):
            raise HTTPException(400, "Portfolio setup request is invalid.")
        if form.get("consent") != "yes":
            return await run_in_threadpool(settings_view, request,
                                           error="Confirm account ownership, broker permission and read-only credentials.",
                                           status=422)
        if account_id is not None:
            form["account_id"] = account_id
        outcome = await refresh.connect_portfolio(form) if refresh is not None else "offline"
        if outcome in {"offline", "portfolio_added", "portfolio_saved"}:
            return settings_redirect(outcome)
        status, error = SETUP_ERRORS.get(outcome, SETUP_ERRORS["setup_error"])
        return await run_in_threadpool(settings_view, request, error=error, status=status)

    @app.post("/settings/accounts/{account_id}")
    async def update_account(request: Request, account_id: str):
        form = await private_form(request, token)
        if (not ACCOUNT_ID.fullmatch(account_id)
                or form.keys() != {"display_name"}):
            raise HTTPException(400, "Account settings request is invalid.")
        try:
            await run_in_threadpool(store.update_account, account_id, display_name=form["display_name"])
        except ValueError as error:
            if str(error) in STORAGE_ERRORS:
                return await run_in_threadpool(settings_view, request, error="Could not save the account.", status=503)
            return await run_in_threadpool(
                settings_view, request,
                error="Enter a valid portfolio name.",
                status=422,
            )
        except (OSError, sqlite3.Error):
            return await run_in_threadpool(settings_view, request, error="Could not save the account.", status=503)
        return settings_redirect("saved")

    @app.post("/settings/accounts/{account_id}/disconnect")
    async def disconnect_account(request: Request, account_id: str):
        form = await private_form(request, token)
        if form or not ACCOUNT_ID.fullmatch(account_id):
            raise HTTPException(400, "Account settings request is invalid.")
        try:
            await run_in_threadpool(store.update_account, account_id, connected=False)
        except (ValueError, OSError, sqlite3.Error):
            return await run_in_threadpool(
                settings_view, request, error="Could not disconnect the portfolio.", status=422,
            )
        return settings_redirect("disconnected")

    @app.post("/settings/refresh")
    @app.post("/settings/accounts/{account_id}/refresh")
    @app.post("/refresh")
    @app.post("/account/{account_id}/refresh")
    async def refresh_accounts(request: Request):
        account_id = request.path_params.get("account_id")
        form = await private_form(request, token)
        if form or (account_id is not None and not ACCOUNT_ID.fullmatch(account_id)):
            raise HTTPException(400, "Refresh request is invalid.")
        try:
            outcome = await refresh.start(account_id) if refresh is not None else "offline"
        except (ValueError, OSError, sqlite3.Error):
            outcome = "refresh_error"
        if request.url.path.startswith("/settings/"):
            destination = "/settings"
        else:
            destination = f"/account/{account_id}" if account_id else "/"
        query = f"?result={outcome}" if outcome in MESSAGES else ""
        return RedirectResponse(destination + query, status_code=303)

    @app.get("/refresh/status")
    def refresh_status():
        job = refresh_job()
        try:
            accounts = store.list_accounts() if job["state"] == "running" else []
        except (AccountStoreError, OSError, sqlite3.Error):
            raise HTTPException(503, "Local refresh status is unavailable.") from None
        return {"state": job["state"], "generation": job["generation"], "revision": refresh_revision(job, accounts)}

    @app.get("/", response_class=HTMLResponse)
    @app.get("/holdings", response_class=HTMLResponse)
    @app.get("/transactions", response_class=HTMLResponse)
    @app.get("/dividends", response_class=HTMLResponse)
    @app.get("/performance", response_class=HTMLResponse)
    @app.get("/risk", response_class=HTMLResponse)
    def portfolio(request: Request, account: str = "", as_of: str = ""):
        return portfolio_page(request, account, as_of, *PORTFOLIO_PAGES[request.url.path])

    @app.get("/account/{account_id}", response_class=HTMLResponse)
    def individual(request: Request, account_id: str, as_of: str = ""):
        return portfolio_page(request, account_id, as_of, "overview", "Portfolio overview")

    @app.get("/instrument/{listing_key}", response_class=HTMLResponse)
    def instrument_detail(request: Request, listing_key: str, account: str = "", range: str = "1y"):
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", listing_key):
            return render(request, "private_instrument.html", {
                "active_page": "overview", "title": "Instrument unavailable",
                "error": "Invalid instrument identifier.", "detail": None,
            }, 400)
        if account and not ACCOUNT_ID.fullmatch(account):
            return render(request, "private_instrument.html", {
                "active_page": "overview", "title": "Instrument unavailable",
                "error": "Choose a saved portfolio.", "detail": None,
            }, 400)
        if range not in {"1d", "1w", "1m", "3m", "ytd", "1y", "max"}:
            range = "1y"
        try:
            all_accounts = store.portfolio(None)["accounts"]
            detail = instrument_detail_view(
                store, all_accounts, account, listing_key, range_code=range, research_root=research_root,
            )
        except (ValueError, OSError, sqlite3.Error):
            return render(request, "private_instrument.html", {
                "active_page": "overview", "title": "Instrument unavailable",
                "error": "The local portfolio database could not be read.", "detail": None,
            }, 503)
        if detail is None:
            return render(request, "private_instrument.html", {
                "active_page": "overview", "title": "Instrument not found",
                "error": "No saved holding matches this instrument.", "detail": None,
            }, 404)
        ident = detail["position"].get("identity") or {}
        title = ident.get("name") or detail["position"].get("name") or detail["position"].get("ticker") or "Instrument"
        return render(request, "private_instrument.html", {
            "active_page": "overview",
            "section": "holdings",
            "title": title,
            "detail": detail,
            "refresh_job": refresh_job(),
            "error": None,
        })

    def portfolio_page(request, account, as_of, page, title):
        filters = view_filters(request.query_params)
        filter_action = "/" if page == "overview" else f"/{page}"
        context = {
            "active_page": page if page in {"risk", "performance", "dividends"} else "overview",
            "page": page, "title": title, "selected_account": account, "selected_date": as_of,
            "section": page if page in {"holdings", "transactions"} else "",
            "filter_action": filter_action,
            "filters": filters, "page_url": portfolio_url(filter_action, account, as_of, filters),
        }
        if account and not ACCOUNT_ID.fullmatch(account):
            return render(request, "private_portfolio.html", {**context, "error": "Choose a saved account."}, 400)
        job = refresh_job()
        try:
            accounts = store.list_accounts()
            result = store.portfolio(account or None, as_of=as_of or None)
            all_connected = (
                store.portfolio(None, as_of=as_of or None)["accounts"]
                if account else result["accounts"]
            )
            data = portfolio_details(
                store, result["accounts"], page, filters, research_root,
                all_connected_accounts=all_connected,
            )
        except ValueError as error:
            if str(error) in STORAGE_ERRORS:
                return render(request, "private_portfolio.html", {
                    **context, "error": "The local portfolio database could not be read.",
                }, 503)
            return render(request, "private_portfolio.html", {
                **context, "error": "Check the selected account, date range and filters.",
            }, 400)
        except (OSError, sqlite3.Error):
            return render(request, "private_portfolio.html", {
                **context, "error": "The local portfolio database could not be read.",
            }, 503)
        return render(request, "private_portfolio.html", {
            **context, **data, **refresh_context(job, accounts), "accounts": accounts, "result": result,
            "notice": MESSAGES.get(request.query_params.get("result")),
        })

    @app.get("/analysis", response_class=HTMLResponse)
    @app.get("/watchlist", response_class=HTMLResponse)
    def workspace(request: Request):
        page = request.url.path[1:]
        return render(request, "private_workspace.html", {"active_page": page, "page": page})
