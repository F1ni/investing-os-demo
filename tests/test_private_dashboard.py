"""Account settings, localhost boundaries and private views with invented records."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
import unittest
from unittest.mock import patch

from investing_os.broker_config import credential_pair
from investing_os.dashboard_refresh import DashboardRefresh
from investing_os.live_store import LiveStore, STREAMS
from investing_os.trading212 import broker_identity_digest

try:
    import httpx
    from investing_os.web import create_private_app
except ModuleNotFoundError as error:
    if error.name not in {"fastapi", "httpx", "jinja2"}:
        raise
    create_private_app = None


@unittest.skipUnless(create_private_app, "Install dashboard and HTTP test dependencies.")
class PrivateDashboardTests(IsolatedAsyncioTestCase):
    origin = "http://127.0.0.1:8765"

    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        root = Path(directory)
        self.store = LiveStore(root / "private.sqlite3")
        self.research_root = root / "research"
        await self.open_dashboard()

    async def open_dashboard(self, refresh=None):
        self.app = create_private_app(self.store.path, research_root=self.research_root, refresh=refresh)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=self.origin,
        ))
        settings = await self.client.get("/settings")
        self.assertEqual(settings.status_code, 200)
        self.assertEqual(settings.headers["Referrer-Policy"], "same-origin")
        self.token = re.search(r'name="csrf" value="([^"]+)"', settings.text)[1]

    async def post(self, path, values=None):
        return await self.client.post(path, data={"csrf": self.token, **(values or {})},
                                      headers={"Origin": self.origin, "Sec-Fetch-Site": "same-origin"})

    def isolated_runner(self):
        source = Path(__file__).resolve().parents[1] / "investing_os"
        checkout = self.store.path.parent / "checkout"
        package = checkout / "investing_os"
        shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__", "local_broker_connector.py"))
        self.enterContext(patch("investing_os.dashboard_refresh.CHECKOUT", checkout))
        return package / "local_broker_connector.py"

    async def test_missing_connector_blocks_setup_and_refresh_without_storing_keys(self):
        self.isolated_runner()
        refresh = DashboardRefresh(self.store)
        self.addAsyncCleanup(refresh.close)
        await self.open_dashboard(refresh)
        page = await self.client.get("/settings")
        self.assertIn("Broker integration", page.text)
        self.assertIn("Copy prompt", page.text)
        self.assertNotIn('name="api_secret"', page.text)
        fields = {"display_name": "Fixture", "broker_number": "123456789",
                  "api_key": "fixture+key", "api_secret": "fixture/secret=", "consent": "yes"}
        self.assertEqual((await self.post("/settings/trading212", fields)).status_code, 503)
        self.assertEqual((await self.post("/settings/refresh")).headers["Location"],
                         "/settings?result=connector_unavailable")
        self.assertFalse(self.store.path.with_name(".env").exists())
        self.assertEqual(self.store.list_accounts(), [])

    async def test_market_refresh_is_independent_of_the_connector(self):
        self.isolated_runner()
        self.store.add_account("Synthetic portfolio")
        refresh = DashboardRefresh(self.store)
        self.addAsyncCleanup(refresh.close)
        await self.open_dashboard(refresh)
        route = "/settings/market-data/refresh"
        self.assertEqual((await self.post(route)).headers["Location"], "/settings?result=market_disabled")
        self.assertEqual((await self.post("/settings/market-data", {
            "enabled": "yes", "provider": "ecb_only", "ecb_fx_enabled": "yes",
        })).status_code, 303)
        with patch.object(refresh, "_run_market_sync", return_value="ready") as market:
            self.assertEqual((await self.post(route)).headers["Location"], "/settings")
            await refresh._task
            market.assert_awaited_once()
        page = await self.client.get("/settings")
        self.assertIn("Market-data refresh finished.", page.text)
        self.assertEqual(refresh.status()["counts"], {})

    async def test_incompatible_connector_is_reported_separately(self):
        self.isolated_runner().write_text("CONNECTOR_API_VERSION = 2\n", encoding="utf-8")
        refresh = DashboardRefresh(self.store)
        self.addAsyncCleanup(refresh.close)
        await self.open_dashboard(refresh)
        self.assertEqual(refresh.status()["connector"], "incompatible")
        self.assertIn("does not match the supported interface", (await self.client.get("/settings")).text)

    async def test_trading212_setup_uses_protected_form_and_broker_pipe(self):
        self.store = LiveStore(self.store.path.with_name("accounts.sqlite3"))
        credentials = self.store.path.with_name(".env")
        connector = self.isolated_runner()
        fixture = Path(__file__).with_name("local_connector_fixture.py")
        shutil.copyfile(fixture, connector)
        refresh = DashboardRefresh(self.store)
        self.assertEqual(refresh.status()["connector"], "ready")
        self.addAsyncCleanup(refresh.close)
        route = "/settings/trading212"
        fields = {"display_name": "Synthetic account", "broker_number": "123456789",
                  "api_key": "fixture+key", "api_secret": "fixture/secret=", "consent": "yes"}
        self.assertEqual((await self.post(route, fields)).headers["Location"], "/settings?result=offline")
        self.assertFalse(credentials.exists())

        await self.open_dashboard(refresh)
        settings = await self.client.get("/settings")
        self.assertIn('action="/settings/trading212"', settings.text)
        self.assertIn('name="api_secret" type="password"', settings.text)
        self.assertIn('aria-label="Where to find your Trading 212 account number"', settings.text)
        self.assertIn("My account → Account details", settings.text)
        self.assertIn("<strong>Account ID</strong>", settings.text)
        self.assertIn('aria-label="How to create a Trading 212 API key"', settings.text)
        self.assertIn("Settings → API (Beta) → Generate API key", settings.text)
        self.assertIn("Execute orders, Orders (write), Pies (write), and any other write permissions.", settings.text)
        wrong_origin = await self.client.post(route, data={**fields, "csrf": self.token},
                                              headers={"Origin": "http://localhost:8765"})
        self.assertEqual(wrong_origin.status_code, 403)
        self.assertEqual((await self.post(route, {**fields, "csrf": "invalid"})).status_code, 403)
        self.assertEqual((await self.post(route, {**fields, "consent": ""})).status_code, 422)
        invalid = await self.post(route, {**fields, "broker_number": "0"})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(self.store.list_accounts(), [])
        self.assertFalse(credentials.exists())

        with patch.object(refresh, "_run_account", return_value="failed") as first_refresh:
            response = await self.post(route, fields)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["Location"], "/settings?result=portfolio_added")
            await refresh._task
            account, = self.store.list_accounts()
            first_refresh.assert_awaited_once_with(account["id"], credentials)
            self.assertEqual(refresh.status()["counts"], {"failed": 1})

        self.assertEqual(self.store.live_broker_account(account["id"]), 123456789)
        self.assertEqual(credential_pair(credentials, account["id"]), (fields["api_key"], fields["api_secret"]))
        duplicate = await self.post(route, {**fields, "display_name": "Duplicate"})
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(len(self.store.list_accounts()), 1)
        view = await self.client.get(response.headers["Location"])
        for page in (invalid, response, duplicate, view):
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            for field in ("broker_number", "api_key", "api_secret"):
                self.assertNotIn(fields[field], page.text + str(page.headers))

        retry_route = f"{route}/{account['id']}"
        retry_fields = {key: value for key, value in fields.items() if key != "display_name"}
        mismatch = await self.post(retry_route, {**retry_fields, "broker_number": "987654321"})
        self.assertEqual(mismatch.status_code, 409)
        self.assertEqual(credential_pair(credentials, account["id"]), (fields["api_key"], fields["api_secret"]))

        retry = await self.post(retry_route, {**retry_fields, "api_secret": "corrected-fixture-secret"})
        self.assertEqual(retry.status_code, 303)
        await refresh._task
        self.assertEqual(refresh.status()["counts"], {"updated": 1})
        self.assertEqual(len(self.store.history(account["id"])), 1)
        self.assertIn("Last successful refresh", (await self.client.get("/settings")).text)
        self.assertNotIn("Broker integration", (await self.client.get("/settings")).text)
        self.assertEqual((await self.post(f"/settings/accounts/{account['id']}/refresh")).status_code, 303)
        await refresh._task
        self.assertEqual(refresh.status()["counts"], {"updated": 1})
        self.assertEqual(len(self.store.history(account["id"])), 2)
        self.assertEqual(credential_pair(credentials, account["id"]), (fields["api_key"], "corrected-fixture-secret"))
        self.assertEqual(len(self.store.list_accounts()), 1)

        wrong_account = await self.post(route, {**fields, "broker_number": "987654321",
                                                "display_name": "Wrong synthetic account"})
        self.assertEqual(wrong_account.status_code, 303)
        await refresh._task
        wrong = next(row for row in self.store.list_accounts() if row["id"] != account["id"])
        self.assertEqual(wrong["error_code"], "broker_account_mismatch")
        self.assertEqual(self.store.history(wrong["id"]), [])
        self.assertEqual(len(self.store.history(account["id"])), 2)

    async def test_empty_dashboard_uses_private_setup_instead_of_fixtures(self):
        for page in ("/", "/holdings", "/transactions", "/dividends", "/risk", "/performance"):
            with self.subTest(page=page):
                response = await self.client.get(page)
                self.assertEqual(response.status_code, 200)
                self.assertIn("No accounts configured", response.text)
                self.assertNotIn("Fixture mode", response.text)
                self.assertNotIn("ingest-demo", response.text)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertFalse(self.store.path.exists())

    async def test_origin_token_host_and_client_checks_precede_mutation(self):
        path = "/settings/accounts"
        data = {"csrf": self.token, "display_name": "Boundary check"}
        for headers, code in (
            ({}, 403),
            ({"Origin": "null"}, 403),
            ({"Origin": "https://example.test"}, 403),
            ({"Origin": "http://127.0.0.1:9999"}, 403),
            ({"Origin": "http://localhost:8765"}, 403),
            ({"Origin": self.origin, "Sec-Fetch-Site": "cross-site"}, 403),
            ({"Host": "example.test:8765", "Origin": self.origin}, 400),
            ({"Host": "127.0.0.1:9999", "Origin": "http://127.0.0.1:9999"}, 400),
            ([("Origin", self.origin), ("Origin", self.origin)], 403),
            ([("Host", "127.0.0.1:8765"), ("Host", "127.0.0.1:8765")], 400),
        ):
            with self.subTest(headers=headers):
                response = await self.client.post(path, data=data, headers=headers)
                self.assertEqual(response.status_code, code)
                self.assertNotIn("access-control-allow-origin", response.headers)
        missing_token = await self.client.post(path, data={"display_name": "No token"},
                                               headers={"Origin": self.origin})
        self.assertEqual(missing_token.status_code, 403)
        incorrect_token = await self.post(path, {"csrf": "incorrect", "display_name": "Wrong token"})
        self.assertEqual(incorrect_token.status_code, 403)
        for body, code in (("csrf=a&csrf=b", 400), ("csrf=" + 4096 * "a", 413)):
            response = await self.client.post(path, content=body, headers={
                "Origin": self.origin, "Content-Type": "application/x-www-form-urlencoded",
            })
            self.assertEqual(response.status_code, code)
        for response in (
            await self.client.get(path),
            await self.client.options(path, headers={"Origin": "https://example.test"}),
        ):
            self.assertEqual(response.status_code, 405)
            self.assertNotIn("access-control-allow-origin", response.headers)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(
            app=self.app, client=("192.0.2.1", 43210),
        ), base_url=self.origin) as nonlocal_client:
            response = await nonlocal_client.get("/settings", headers={"X-Forwarded-For": "127.0.0.1"})
            self.assertEqual(response.status_code, 403)
        self.assertFalse(self.store.path.exists())

    async def test_terminal_activation_and_existing_schedule_compatibility(self):
        account = self.store.add_account("Activation example")["id"]
        settings = await self.client.get("/settings")
        self.assertIn("Activation required.", settings.text)
        self.assertIn("python -m investing_os.broker_cli setup", settings.text)
        self.assertIn("python -m investing_os.broker_cli delete", settings.text)
        self.assertNotIn('name="scheduled_enabled"', settings.text)
        offline = await self.post(f"/settings/accounts/{account}/refresh")
        self.assertEqual(offline.headers.get("Location"), "/settings?result=offline")
        self.assertFalse(self.store.get_account(account)["pending_refresh"])

        route = f"/settings/accounts/{account}"
        values = {"display_name": "Renamed example"}
        self.assertEqual((await self.post(route, {**values, "scheduled_enabled": "yes"})).status_code, 400)
        self.assertEqual((await self.post(route, {**values, "live_enabled": "yes"})).status_code, 400)
        self.assertEqual((await self.post(route, {**values, "broker_account_id": "123456789"})).status_code, 400)
        self.assertFalse(self.store.get_account(account)["live_enabled"])

        self.store.activate_account(account, 123456789)
        self.store.update_account(account, refresh_minutes=30, scheduled_enabled=True)
        settings = await self.client.get("/settings")
        self.assertNotIn('name="scheduled_enabled"', settings.text)
        self.assertNotIn('name="refresh_minutes"', settings.text)
        self.assertNotIn("123456789", settings.text)
        self.assertEqual((await self.post(route, values)).status_code, 303)
        self.assertTrue(self.store.get_account(account)["scheduled_enabled"])
        self.assertEqual(self.store.get_account(account)["refresh_minutes"], 30)
        self.assertEqual((await self.post(f"{route}/disconnect")).status_code, 303)
        self.assertFalse(self.store.get_account(account)["scheduled_enabled"])
        self.assertFalse(self.store.get_account(account)["live_enabled"])
        self.assertEqual((await self.post(route, values)).status_code, 303)
        self.assertFalse(self.store.get_account(account)["live_enabled"])

    def publish_invented_observations(self, account, broker_id, *, holdings=None, investment="315", orders=(),
                                      available_cash="100", reserved_cash="0", observed_at=None):
        now = observed_at or datetime(2026, 1, 15, 14, tzinfo=UTC)
        _, (token, generation, _) = self.store.start_attempt(
            account, now - timedelta(seconds=1), scheduled=False, pending_only=False,
        )
        amount = {
            "currency": "GBP", "total_value": str(int(investment) + int(available_cash) + int(reserved_cash or 0)),
            "investment_value": investment, "available_cash": available_cash, "reserved_cash": reserved_cash, "in_pies": "0",
            "holdings": holdings if holdings is not None else [{"quantity": "3", "quote": "10500", "quote_currency": "GBp",
                          "broker_value": "315", "broker_value_currency": "GBP", "ticker": "EXAMPLE"}],
            "reconciliation": {"status": "observations_checked"}, "coverage": [],
        }
        streams = {stream: [] for stream in STREAMS}
        streams["orders"] = list(orders)
        streams["dividends"] = [("example-reference", {
            "stream": "dividends", "kind": "dividend", "occurred_at": now.isoformat(),
            "currency": "GBP", "amount": "3.10", "ticker": "EXAMPLE",
        })]
        self.store.publish(account, token, generation, now=now, observation=amount,
                           streams=streams, history_start={}, identity=broker_identity_digest(broker_id))

    async def test_account_settings_and_retained_history_offline(self):
        result = await self.post("/settings/accounts", {"display_name": "Fictional & Family"})
        self.assertEqual(result.status_code, 303)
        first = self.store.list_accounts()[0]["id"]
        self.assertEqual((await self.post("/settings/accounts", {"display_name": "Other account"})).status_code, 303)
        second = next(row["id"] for row in self.store.list_accounts() if row["id"] != first)
        self.store.activate_account(first, 123456)
        self.store.activate_account(second, 234567)
        offline = await self.post(f"/settings/accounts/{second}/refresh")
        self.assertEqual(offline.headers["Location"], "/settings?result=offline")
        self.assertFalse(self.store.get_account(first)["pending_refresh"])
        self.assertFalse(self.store.get_account(second)["pending_refresh"])

        self.publish_invented_observations(first, 123456)
        combined = await self.client.get("/")
        self.assertIn("A combined total needs a saved observation", combined.text)
        settings = await self.client.get("/settings")
        self.assertIn("Fictional &amp; Family", settings.text)
        self.assertIn("Last successful refresh", settings.text)
        self.assertNotIn('name="api_key"', settings.text)

        renamed = "Renamed <Portfolio>"
        change = await self.post(f"/settings/accounts/{first}", {"display_name": renamed})
        self.assertEqual(change.status_code, 303)
        self.assertEqual(self.store.get_account(first)["display_name"], renamed)
        self.assertEqual((await self.post(f"/settings/accounts/{first}/disconnect")).status_code, 303)
        self.assertFalse(self.store.get_account(first)["connected"])
        self.assertEqual((await self.post("/settings/refresh")).status_code, 303)
        self.assertFalse(self.store.get_account(first)["pending_refresh"])
        self.assertFalse(self.store.get_account(second)["pending_refresh"])
        individual = await self.client.get(f"/account/{first}")
        self.assertIn("Renamed &lt;Portfolio&gt;", individual.text)
        self.assertIn("£415.00", individual.text)
        self.assertIn("10,500 GBp", individual.text)
        self.assertIn("Saved portfolio values", individual.text)
        self.assertNotIn("Renamed &lt;Portfolio&gt;", (await self.client.get("/")).text.split("</form>")[-1])
        dividends = await self.client.get("/dividends", params={"account": first})
        self.assertIn("£3.10", dividends.text)
        self.assertNotIn("example-reference", dividends.text)
        self.store.activate_account(first, None, reconnect=True)
        self.assertTrue(self.store.get_account(first)["connected"])
        self.assertIn("£415.00", (await self.client.get(f"/account/{first}")).text)

    async def test_saved_dashboard_charts_filters_and_unavailable_returns(self):
        first = self.store.add_account("Example portfolio")["id"]
        self.store.activate_account(first, 123456)
        self.publish_invented_observations(first, 123456)

        overview = await self.client.get("/", params={"range": "1m"})
        self.assertIn("One saved observation", overview.text)
        self.assertIn('data-chart-value="415"', overview.text)
        self.assertIn('data-private-chart="donut"', overview.text)
        self.assertIn('data-total="415"', overview.text)
        self.assertIn('data-basis-label="Total portfolio"', overview.text)
        self.assertIn('data-allocation-cash="true"', overview.text)
        self.assertIn("Investments only", overview.text)

        investments_only = await self.client.get("/", params={"cash": "no"})
        self.assertEqual(investments_only.status_code, 200)
        self.assertIn('data-total="315"', investments_only.text)
        self.assertIn('data-basis-label="Investments only"', investments_only.text)
        self.assertNotIn('data-allocation-cash="true"', investments_only.text)
        self.assertIn("excludes £100.00 cash", investments_only.text)

        individual_no_cash = await self.client.get(f"/account/{first}", params={"cash": "no"})
        self.assertEqual(individual_no_cash.status_code, 200)
        self.assertIn('data-total="315"', individual_no_cash.text)
        self.assertIn('data-basis-label="Investments only"', individual_no_cash.text)

        holdings = await self.client.get("/holdings", params={"account": first, "q": "example"})
        self.assertIn("Unresolved listing", holdings.text)
        missing = await self.client.get("/holdings", params={"account": first, "q": "missing"})
        self.assertIn("No holdings match this selection", missing.text)

        transactions = await self.client.get("/transactions", params={"type": "dividend", "from": "2026-01-01"})
        self.assertIn("£3.10", transactions.text)
        filtered = await self.client.get("/transactions", params={"from": "2026-02-01"})
        self.assertNotIn("£3.10", filtered.text)
        invalid = await self.client.get("/transactions", params={"from": "2026-02-01", "to": "2026-01-01"})
        self.assertEqual(invalid.status_code, 400)

        performance = await self.client.get("/performance", params={"account": first})
        self.assertIn("Cash-flow-adjusted returns unavailable", performance.text)
        self.assertIn("Open positions", performance.text)

    async def test_saved_holdings_keep_donut_when_the_latest_cash_is_negative_or_unavailable(self):
        for broker_id, fields, notice in (
            (123456, {"available_cash": "-5"}, "The saved net cash balance is negative"),
            (234567, {"reserved_cash": None}, "Cash is unavailable in the selected snapshots"),
        ):
            with self.subTest(cash=fields):
                account = self.store.add_account(f"Cash fixture {broker_id}")["id"]
                self.store.activate_account(account, broker_id)
                self.publish_invented_observations(account, broker_id)
                self.publish_invented_observations(account, broker_id, **fields,
                                                   observed_at=datetime(2026, 1, 16, 14, tzinfo=UTC))

                route = f"/account/{account}"
                latest = await self.client.get(route, params={"cash": "yes"})
                self.assertEqual(latest.status_code, 200)
                self.assertIn(notice, latest.text)
                self.assertIn("Showing investments only.", latest.text)
                self.assertIn('data-private-chart="donut"', latest.text)
                self.assertIn('data-total="315"', latest.text)
                self.assertIn('data-basis-label="Investments only"', latest.text)
                self.assertNotIn('data-allocation-cash="true"', latest.text)

                invested = await self.client.get(route, params={"cash": "no"})
                self.assertIn('data-total="315"', invested.text)
                self.assertNotIn("Showing investments only.", invested.text)

                earlier = await self.client.get(route, params={"as_of": "2026-01-15", "cash": "yes"})
                self.assertIn('data-total="415"', earlier.text)
                self.assertIn('data-allocation-cash="true"', earlier.text)
                self.assertNotIn("Showing investments only.", earlier.text)

                missing = await self.client.get(route, params={"as_of": "2026-01-14", "cash": "yes"})
                self.assertIn("There is no saved Trading 212 snapshot for this selection.", missing.text)
                self.assertNotIn('data-private-chart="donut"', missing.text)

                risk = await self.client.get("/risk", params={"account": account, "cash": "yes"})
                self.assertIn("Showing investments only.", risk.text)
                self.assertIn('id="risk-concentration-heading"', risk.text)

    async def test_allocation_summary_preserves_full_rows_and_classification_basis(self):
        account = self.store.add_account("Allocation fixture")["id"]
        self.store.activate_account(account, 123456)
        positions = [
            ("GOOG_US_EQ", "US02079K1079", 70),
            ("GRAB_US_EQ", "KYG4124C1096", 10),
            *((f"FIXTURE_{index}", None, value) for index, value in enumerate((6, 4, 3, 3, 2, 2))),
        ]
        holdings = [
            {"listing_id": ticker.lower(), "ticker": ticker, "isin": isin, "quote_currency": "USD",
             "broker_value_currency": "GBP", "broker_value": str(value), "quantity": "1", "quote": "10"}
            for ticker, isin, value in positions
        ]
        self.publish_invented_observations(account, 123456, holdings=holdings, investment="100")

        overview = await self.client.get(f"/account/{account}")
        self.assertEqual(overview.status_code, 200)
        allocation = overview.text.split('aria-labelledby="allocation-heading"')[1].split("</section>")[0]
        self.assertEqual(allocation.count("data-allocation-value="), 8)
        self.assertRegex(allocation, r'data-allocation-value="4"\s+data-allocation-weight="2"\s+data-allocation-name="Other holdings"')
        self.assertRegex(allocation, r'<details class="private-details">\s*<summary>View full allocation</summary>')
        self.assertIn("FIXTURE_5", allocation.split("View full allocation")[1])
        no_cash = await self.client.get(f"/account/{account}", params={"cash": "no"})
        self.assertRegex(no_cash.text, r'data-allocation-value="4"\s+data-allocation-weight="4"\s+data-allocation-name="Other holdings"')

        for params in ({"account": account}, {"account": account, "cash": "yes"}):
            with self.subTest(params=params):
                risk = await self.client.get("/risk", params=params)
                self.assertEqual(risk.status_code, 200)
                self.assertIn("<dt>Sector</dt><dd>70.00%</dd>", risk.text)
                self.assertIn("This breakdown covers 80.00% of invested value.", risk.text)
                collapsed = re.search(r'<details class="private-details">\s*<summary>View incomplete breakdowns</summary>(.*?)</details>', risk.text, re.S)[1]
                self.assertIn('id="risk-sector-heading"', collapsed)
                self.assertIn("Unknown", collapsed)
                self.assertNotIn('id="risk-issuer-heading"', collapsed)

        unresolved = await self.client.get("/instrument/fixture_0")
        self.assertEqual(unresolved.status_code, 200)
        main_position, more_details = unresolved.text.split('<summary>More details</summary>', 1)
        self.assertIn("Current holding value", main_position)
        self.assertNotIn("Issuer identity unverified", main_position)
        self.assertIn("Issuer identity unverified", more_details)

    async def test_recent_transactions_keep_filters_and_trade_details_across_pages(self):
        account = self.store.add_account("Activities fixture")["id"]
        self.store.activate_account(account, 123456)
        orders = [
            (f"order-{day}", {"stream": "orders", "kind": "MARKET", "side": "BUY", "currency": "GBP",
                              "occurred_at": f"2026-01-{day:02d}T09:00:00+00:00", "amount": f"-{day}",
                              "ticker": "EXAMPLE", "quantity": str(day), "quote": "125", "quote_currency": "GBp"})
            for day in range(1, 15)
        ]
        self.publish_invented_observations(account, 123456, orders=orders)

        recent = await self.client.get("/transactions")
        self.assertEqual(recent.status_code, 200)
        self.assertIn("Recent activity", recent.text)
        self.assertIn("Showing 1–12 of 15 transactions", recent.text)
        self.assertEqual(recent.text.count("data-category="), 12)
        self.assertRegex(recent.text, r'<details class="private-details"\s*>\s*<summary>More filters</summary>')
        self.assertNotIn('class="numeric">Trade price', recent.text)

        params = {"account": account, "type": "purchase", "q": "example", "sort": "oldest", "details": "yes"}
        details = await self.client.get("/transactions", params=params)
        self.assertIn("Showing 1–12 of 14 transactions", details.text)
        self.assertIn("<th scope=\"col\">Charges</th>", details.text)
        self.assertRegex(details.text, r'<details class="private-details"\s+open>\s*<summary>More filters</summary>')
        self.assertLess(details.text.index("1 Jan 2026, 09:00 UTC"), details.text.index("2 Jan 2026, 09:00 UTC"))
        next_link = re.search(r'href="([^"]+)" rel="next"', details.text)[1].replace("&amp;", "&")
        self.assertTrue(all(f"{key}={value}" in next_link for key, value in params.items()))
        next_page = await self.client.get(next_link)
        self.assertIn("Showing 13–14 of 14 transactions", next_page.text)
        self.assertIn("125 GBp", next_page.text)
        self.assertEqual(next_page.text.count("data-category="), 2)

        dated = await self.client.get("/transactions", params={**params, "from": "2026-01-13", "to": "2026-01-13"})
        self.assertIn("Showing 1–1 of 1 transaction", dated.text)
        self.assertIn("13 Jan 2026, 09:00 UTC", dated.text)

    async def test_daily_movements_movers_and_holdings_sorting(self):
        from investing_os.market_data import MarketDataCache, import_market_bundle, market_cache_path

        first = self.store.add_account("Movers portfolio")["id"]
        self.store.activate_account(first, 654321)
        now = datetime(2026, 1, 7, 15, 0, tzinfo=UTC)
        _, (token, seq, _) = self.store.start_attempt(
            first, now - timedelta(seconds=1), scheduled=False, pending_only=False,
        )
        obs = {
            "currency": "GBP", "total_value": "1500", "investment_value": "1300",
            "available_cash": "200", "reserved_cash": "0", "in_pies": "0",
            "broker_cost": "1100", "broker_unrealised_pnl": "200",
            "holdings": [
                {"listing_id": "gainer", "ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
                 "quantity": "10", "quote": "110", "broker_value": "880", "broker_value_currency": "GBP",
                 "broker_cost": "700", "broker_unrealised_pnl": "180"},
                {"listing_id": "decliner", "ticker": "RKLB_US_EQ", "isin": "US7731211089", "quote_currency": "USD",
                 "quantity": "20", "quote": "26.25", "broker_value": "420", "broker_value_currency": "GBP",
                 "broker_cost": "400", "broker_unrealised_pnl": "20"},
            ],
            "reconciliation": {"status": "observations_checked"}, "coverage": [],
        }
        self.store.publish(first, token, seq, now=now, observation=obs,
                           streams={s: [] for s in STREAMS}, history_start={},
                           identity=broker_identity_digest(654321))
        cache = MarketDataCache(market_cache_path(self.store.path))
        import_market_bundle(cache, {
            "daily_prices": [
                {"listing_key": "gainer", "session_date": "2026-01-06", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "close": "100"},
                {"listing_key": "decliner", "session_date": "2026-01-06", "source": "test",
                 "quote_currency": "USD", "exchange": "NASDAQ", "close": "27.5"},
            ],
            "fx_rates": [
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-06",
                 "source": "ECB", "target_per_source": "0.80"},
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-07",
                 "source": "ECB", "target_per_source": "0.80"},
            ],
        })
        overview = await self.client.get("/")
        self.assertEqual(overview.status_code, 200)
        self.assertIn("Today&#39;s movers", overview.text)
        self.assertIn("+10.00%", overview.text)
        self.assertIn("−4.55%", overview.text)
        self.assertIn("+£60.00", overview.text)

        sorted_pct = await self.client.get("/holdings", params={"sort": "daily_pct"})
        self.assertEqual(sorted_pct.status_code, 200)
        self.assertLess(sorted_pct.text.index("Alphabet Inc. Class C"), sorted_pct.text.index("Rocket Lab Corporation"))
        sorted_pnl = await self.client.get("/holdings", params={"sort": "daily_pnl"})
        self.assertEqual(sorted_pnl.status_code, 200)
        self.assertIn("+£80.00", sorted_pnl.text)
        self.assertIn("−£20.00", sorted_pnl.text)

    async def test_trading212_style_chart_ranges_and_modes(self):
        from investing_os.market_data import MarketDataCache, import_market_bundle, market_cache_path

        acc = self.store.add_account("Chart portfolio")["id"]
        self.store.activate_account(acc, 777888)
        now = datetime(2026, 1, 9, 16, 30, tzinfo=UTC)
        _, (token, seq, _) = self.store.start_attempt(
            acc, now - timedelta(seconds=1), scheduled=False, pending_only=False,
        )
        obs = {
            "currency": "GBP", "total_value": "1620", "investment_value": "1100",
            "available_cash": "520", "reserved_cash": "0", "in_pies": "0",
            "broker_cost": "1000", "broker_unrealised_pnl": "100", "broker_realised_pnl": "0",
            "holdings": [{
                "listing_id": "uk1", "ticker": "UK1_UK_EQ", "isin": "GB0000000001", "quote_currency": "GBp",
                "quantity": "10", "quote": "11000", "broker_value": "1100", "broker_value_currency": "GBP",
                "broker_cost": "1000", "broker_unrealised_pnl": "100",
            }],
            "reconciliation": {"status": "observations_checked"}, "coverage": [],
        }
        streams = {
            "transactions": [
                ("dep1", {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-01-05T09:00:00+00:00",
                          "currency": "GBP", "amount": "1000"}),
                ("dep2", {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-01-09T11:00:00+00:00",
                          "currency": "GBP", "amount": "500"}),
            ],
            "orders": [
                ("ord1", {"stream": "orders", "kind": "MARKET", "side": "BUY", "occurred_at": "2026-01-05T10:00:00+00:00",
                          "listing_id": "uk1", "ticker": "UK1_UK_EQ", "isin": "GB0000000001", "quote_currency": "GBp",
                          "quantity": "10", "quote": "10000", "currency": "GBP", "amount": "-1000", "charge_observations": []}),
            ],
            "dividends": [
                ("div1", {"stream": "dividends", "kind": "ORDINARY", "occurred_at": "2026-01-08",
                          "listing_id": "uk1", "ticker": "UK1_UK_EQ", "currency": "GBP", "amount": "20"}),
            ],
        }
        self.store.publish(acc, token, seq, now=now, observation=obs, streams=streams,
                           history_start={}, identity=broker_identity_digest(777888))
        cache = MarketDataCache(market_cache_path(self.store.path))
        import_market_bundle(cache, {
            "daily_prices": [
                {"listing_key": "uk1", "session_date": "2026-01-05", "source": "test", "quote_currency": "GBp", "exchange": "LSE", "close": "10000"},
                {"listing_key": "uk1", "session_date": "2026-01-06", "source": "test", "quote_currency": "GBp", "exchange": "LSE", "close": "10500"},
                {"listing_key": "uk1", "session_date": "2026-01-07", "source": "test", "quote_currency": "GBp", "exchange": "LSE", "close": "10400"},
                {"listing_key": "uk1", "session_date": "2026-01-08", "source": "test", "quote_currency": "GBp", "exchange": "LSE", "close": "10800"},
                {"listing_key": "uk1", "session_date": "2026-01-09", "source": "test", "quote_currency": "GBp", "exchange": "LSE", "close": "11000"},
            ],
            "intraday_prices": [
                {"listing_key": "uk1", "observed_at": "2026-01-09T09:00:00+00:00", "source": "test", "quote_currency": "GBp", "exchange": "LSE", "price": "10850"},
                {"listing_key": "uk1", "observed_at": "2026-01-09T15:00:00+00:00", "source": "test", "quote_currency": "GBp", "exchange": "LSE", "price": "11000"},
            ],
        })
        for code in ("1d", "1w", "1m", "3m", "ytd", "max"):
            resp = await self.client.get("/", params={"range": code})
            self.assertEqual(resp.status_code, 200, code)
            self.assertIn(f'data-range="{code}"', resp.text)
        max_view = await self.client.get("/", params={"range": "max", "contrib": "yes"})
        self.assertIn('data-series-style="line"', max_view.text)
        self.assertIn('data-show-contributions="true"', max_view.text)
        self.assertIn("Verified since inception", max_view.text)
        self.assertIn("+£120.00", max_view.text)
        self.assertIn("+12.00%", max_view.text)

        perf_mode = await self.client.get("/", params={"range": "max", "mode": "performance"})
        self.assertEqual(perf_mode.status_code, 200)
        self.assertIn('data-mode="performance"', perf_mode.text)

        intraday = await self.client.get("/", params={"range": "1d"})
        self.assertIn("Intraday reconstructed", intraday.text)

        perf_page = await self.client.get("/performance", params={"range": "max"})
        self.assertEqual(perf_page.status_code, 200)
        self.assertIn("Cash-flow-adjusted performance", perf_page.text)
        self.assertIn("Time-weighted return (TWR)", perf_page.text)
        self.assertIn("Money-weighted return (XIRR)", perf_page.text)
        self.assertIn("Maximum drawdown", perf_page.text)
        self.assertIn("+12.00%", perf_page.text)
        self.assertIn("+£120.00", perf_page.text)
        self.assertIn("+£20.00", perf_page.text)

    async def test_manual_refresh_progress_failure_and_saved_snapshot(self):
        first = self.store.add_account("Example portfolio")['id']
        second = self.store.add_account("Second portfolio")['id']
        self.store.activate_account(first, 123456)
        self.store.activate_account(second, 234567)
        self.publish_invented_observations(first, 123456)
        calls = []
        job = {"enabled": True, "state": "idle", "generation": 0, "active_accounts": [], "counts": {}}

        class TestRefresh:
            def status(self):
                return job.copy()

            async def start(self, account_id):
                if job["state"] == "running":
                    return "busy"
                calls.append(account_id)
                job.update(state="running", generation=job["generation"] + 1,
                           active_accounts=[account_id] if account_id else [first, second], counts={})
                return "started"

        await self.open_dashboard(TestRefresh())
        overview = await self.client.get("/")
        self.assertIn('action="/refresh"', overview.text)
        self.assertIn('connect-src \'self\'', overview.headers["Content-Security-Policy"])
        self.assertEqual(overview.headers["Referrer-Policy"], "same-origin")
        route = f"/account/{first}/refresh"
        self.assertIn(f'action="{route}"', overview.text)
        self.assertEqual((await self.client.post(route, data={"csrf": self.token}, headers={
            "Origin": "https://example.test", "Sec-Fetch-Site": "cross-site",
        })).status_code, 403)
        self.assertEqual((await self.post(route, {"command": "arbitrary"})).status_code, 400)
        self.assertEqual((await self.post("/account/invalid/refresh")).status_code, 400)
        self.assertEqual(calls, [])

        self.assertEqual((await self.post(route)).headers["Location"], f"/account/{first}")
        self.assertEqual((await self.post("/refresh")).headers["Location"], "/")
        self.assertEqual(calls, [first])
        started = datetime(2026, 1, 16, tzinfo=UTC)
        _, (token, sequence, _) = self.store.start_attempt(first, started, scheduled=False, pending_only=False)
        during = await self.client.get(f"/account/{first}")
        self.assertIn("Refreshing portfolios", during.text)
        self.assertIn("Refresh in progress", during.text)
        self.assertIn("£415.00", during.text)
        status = await self.client.get("/refresh/status")
        self.assertEqual(status.json()["generation"], 1)
        self.assertEqual(status.json()["revision"][0][:2], [first, "refreshing"])

        self.assertTrue(self.store.finish_failure(first, token, sequence, "quota_wait_exceeds_budget"))
        job.update(state="failed", active_accounts=[], counts={"failed": 1})
        after = await self.client.get(f"/account/{first}")
        self.assertIn("1 portfolio failed to refresh", after.text)
        self.assertIn("broker rate limit requires waiting longer", after.text)
        self.assertIn("£415.00", after.text)
        self.assertIn("Last successful refresh 15 Jan 2026", after.text)
        self.assertEqual((await self.post("/settings/refresh")).headers["Location"], "/settings")
        self.assertEqual(calls, [first, None])

        self.publish_invented_observations(second, 234567)
        job.update(state="complete", active_accounts=[], counts={"updated": 2})
        overview = await self.client.get("/")
        self.assertIn("Refresh complete. Updated 2 portfolios.", overview.text)
        self.assertIn("£830.00", overview.text)

    async def test_refresh_diagnostics_render_without_echoing_unknown_error_codes(self):
        first = self.store.add_account("First portfolio")["id"]
        second = self.store.add_account("Second portfolio")["id"]
        third = self.store.add_account("Third portfolio")["id"]
        for number, account, code in (
            (123456, first, "unexpected_status:400:cash_transactions"),
            (234567, second, "unexpected_status"),
            (345678, third, "unexpected_status:400:/sensitive_path?cursor=private"),
        ):
            self.store.activate_account(account, number)
            _, (token, sequence, _) = self.store.start_attempt(
                account, datetime(2026, 1, 16, tzinfo=UTC), scheduled=False, pending_only=False,
            )
            self.assertTrue(self.store.finish_failure(account, token, sequence, code))

        for url in ("/", "/settings", f"/account/{first}"):
            with self.subTest(url=url):
                response = await self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Trading 212 returned HTTP 400 while reading cash transactions.", response.text)
                self.assertIn("The broker rejected the request as invalid.", response.text)
                self.assertIn("Any saved portfolio remains available.", response.text)
                self.assertNotIn("sensitive_path", response.text)
        settings = await self.client.get("/settings")
        self.assertIn("Trading 212 returned an unexpected HTTP status.", settings.text)

    async def test_combined_pnl_account_cards_and_consolidated_holdings_offline(self):
        isa = self.store.add_account("Growth ISA")["id"]
        invest = self.store.add_account("General Invest")["id"]
        self.store.activate_account(isa, 111222)
        self.store.activate_account(invest, 333444)
        now = datetime(2026, 2, 10, 15, 0, tzinfo=UTC)

        for acc_id, broker_id, obs in (
            (isa, 111222, {
                "currency": "GBP", "total_value": "700", "investment_value": "500",
                "available_cash": "200", "reserved_cash": "0", "in_pies": "0",
                "broker_cost": "400", "broker_unrealised_pnl": "100", "broker_realised_pnl": "12",
                "holdings": [{
                    "listing_id": "goog-isa", "ticker": "GOOG_US_EQ", "isin": "US02079K1079",
                    "quote_currency": "USD", "quantity": "2", "quote": "150", "average_price_paid": "120",
                    "broker_value": "500", "broker_value_currency": "GBP",
                    "broker_cost": "400", "broker_unrealised_pnl": "100", "broker_fx_impact": "-5",
                }],
                "reconciliation": {"status": "observations_checked"}, "coverage": [],
            }),
            (invest, 333444, {
                "currency": "GBP", "total_value": "500", "investment_value": "450",
                "available_cash": "50", "reserved_cash": "0", "in_pies": "0",
                "broker_cost": "400", "broker_unrealised_pnl": "50", "broker_realised_pnl": "8",
                "holdings": [
                    {
                        "listing_id": "goog-inv", "ticker": "GOOG_US_EQ", "isin": "US02079K1079",
                        "quote_currency": "USD", "quantity": "1", "quote": "150", "average_price_paid": "135",
                        "broker_value": "250", "broker_value_currency": "GBP",
                        "broker_cost": "200", "broker_unrealised_pnl": "50", "broker_fx_impact": "-3",
                    },
                    {
                        "listing_id": "googl-inv", "ticker": "GOOGL_US_EQ", "isin": "US02079K3059",
                        "quote_currency": "USD", "quantity": "1", "quote": "148", "average_price_paid": "148",
                        "broker_value": "200", "broker_value_currency": "GBP",
                        "broker_cost": "200", "broker_unrealised_pnl": "0", "broker_fx_impact": "0",
                    },
                ],
                "reconciliation": {"status": "observations_checked"}, "coverage": [],
            }),
        ):
            _, (token, seq, _) = self.store.start_attempt(
                acc_id, now - timedelta(seconds=1), scheduled=False, pending_only=False,
            )
            self.store.publish(
                acc_id, token, seq, now=now, observation=obs,
                streams={s: [] for s in STREAMS}, history_start={},
                identity=broker_identity_digest(broker_id),
            )

        # Combined overview works with no market-data cache configured
        overview = await self.client.get("/")
        self.assertEqual(overview.status_code, 200)
        # Combined value = 1200, combined unrealised = 150, combined cost = 800 -> +18.75%
        self.assertIn("£1,200.00", overview.text)
        self.assertIn("+£150.00", overview.text)
        self.assertIn("+18.75%", overview.text)
        self.assertIn("Unrealised P&amp;L on open positions", overview.text)
        # Individual summary cards with per-account unrealised P&L and return %
        self.assertIn("Growth ISA", overview.text)
        self.assertIn("General Invest", overview.text)
        self.assertIn("+£100.00", overview.text)
        self.assertIn("+25.00%", overview.text)
        self.assertIn("+£50.00", overview.text)
        self.assertIn("+12.50%", overview.text)
        self.assertIn("2 portfolios", overview.text)

        # Selecting an individual portfolio highlights it and provides combined return link
        single = await self.client.get(f"/account/{isa}")
        self.assertEqual(single.status_code, 200)
        self.assertIn("£700.00", single.text)
        self.assertIn("View combined portfolio", single.text)
        self.assertIn("is-selected", single.text)

        # Consolidated holdings merges GOOG across both accounts, keeps GOOGL separate, shows breakdown
        holdings = await self.client.get("/holdings")
        self.assertEqual(holdings.status_code, 200)
        self.assertIn("2 positions", holdings.text)
        self.assertIn("Account breakdown", holdings.text)
        self.assertIn("Alphabet Inc. Class C", holdings.text)
        self.assertIn("Alphabet Inc. Class A", holdings.text)
        self.assertIn("£750.00", holdings.text)
        # Weighted avg price for GOOG: (2*120 + 1*135)/3 = $125.00
        self.assertIn("$125.00", holdings.text)

        # Today's Movers sorting selector works cleanly
        by_val = await self.client.get("/", params={"msort": "value"})
        self.assertEqual(by_val.status_code, 200)
        self.assertIn("£750.00", by_val.text)

    async def test_market_data_settings_opt_in_and_csrf(self):
        from investing_os.market_sync import load_market_config

        settings = await self.client.get("/settings")
        self.assertEqual(settings.status_code, 200)
        self.assertIn("Market data &amp; local cache", settings.text)
        self.assertFalse(load_market_config(self.store.path)["enabled"])

        # Reject invalid provider and missing CSRF
        bad_csrf = await self.client.post(
            "/settings/market-data",
            data={"provider": "yahoo_finance"},
            headers={"Origin": self.origin, "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(bad_csrf.status_code, 403)

        bad_provider = await self.post("/settings/market-data", {"provider": "evil_provider"})
        self.assertEqual(bad_provider.status_code, 422)

        saved = await self.post("/settings/market-data", {
            "provider": "yahoo_finance",
            "enabled": "yes",
            "ecb_fx_enabled": "yes",
            "portfolio_symbols_enabled": "yes",
            "include_intraday": "yes",
            "include_metadata": "yes",
        })
        self.assertEqual(saved.status_code, 303)
        self.assertEqual(saved.headers["Location"], "/settings?result=market_saved")
        cfg = load_market_config(self.store.path)
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["provider"], "yahoo_finance")
        self.assertTrue(cfg["portfolio_symbols_enabled"])
        self.assertTrue(cfg["include_intraday"])

    async def test_individual_stock_detail_page_public_personal_and_research_link(self):
        import json
        from investing_os.market_data import MarketDataCache, import_market_bundle, market_cache_path

        isa = self.store.add_account("ISA")["id"]
        invest = self.store.add_account("Invest")["id"]
        self.store.activate_account(isa, 555001)
        self.store.activate_account(invest, 555002)
        now = datetime(2026, 2, 10, 15, 0, tzinfo=UTC)

        for acc_id, broker_id, qty, avg, cost, val, pnl, fx in (
            (isa, 555001, "2", "120", "192", "240", "48", "-4"),
            (invest, 555002, "3", "140", "336", "360", "24", "-6"),
        ):
            _, (token, seq, _) = self.store.start_attempt(
                acc_id, now - timedelta(seconds=1), scheduled=False, pending_only=False,
            )
            obs = {
                "currency": "GBP", "total_value": val, "investment_value": val,
                "available_cash": "0", "reserved_cash": "0", "in_pies": "0",
                "broker_cost": cost, "broker_unrealised_pnl": pnl,
                "holdings": [{
                    "listing_id": f"goog-{acc_id[:4]}", "ticker": "GOOG_US_EQ", "isin": "US02079K1079",
                    "quote_currency": "USD", "quantity": qty, "quote": "150", "average_price_paid": avg,
                    "broker_value": val, "broker_value_currency": "GBP",
                    "broker_cost": cost, "broker_unrealised_pnl": pnl, "broker_fx_impact": fx,
                }],
                "reconciliation": {"status": "observations_checked"}, "coverage": [],
            }
            streams = {s: [] for s in STREAMS}
            streams["orders"] = [(f"buy-{acc_id[:4]}", {
                "stream": "orders", "side": "BUY", "kind": "MARKET",
                "occurred_at": "2026-01-15T14:30:00+00:00",
                "currency": "GBP", "amount": f"-{cost}", "quantity": qty, "quote": avg,
                "listing_id": f"goog-{acc_id[:4]}", "ticker": "GOOG_US_EQ", "isin": "US02079K1079",
                "quote_currency": "USD",
            })]
            streams["dividends"] = [(f"div-{acc_id[:4]}", {
                "stream": "dividends", "kind": "ORDINARY",
                "occurred_at": "2026-02-01T09:00:00+00:00",
                "currency": "GBP", "amount": "2.50", "gross_per_share": "0.20",
                "listing_id": f"goog-{acc_id[:4]}", "ticker": "GOOG_US_EQ", "isin": "US02079K1079",
                "quote_currency": "USD",
            })]
            self.store.publish(
                acc_id, token, seq, now=now, observation=obs,
                streams=streams, history_start={}, identity=broker_identity_digest(broker_id),
            )

        # Populate public market cache (daily prices + intraday + metadata)
        cache = MarketDataCache(market_cache_path(self.store.path))
        import_market_bundle(cache, {
            "daily_prices": [
                {"listing_key": "GOOG", "session_date": "2026-02-06", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted", "close": "140"},
                {"listing_key": "GOOG", "session_date": "2026-02-09", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted", "close": "145"},
                {"listing_key": "GOOG", "session_date": "2026-02-10", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted", "close": "150"},
            ],
            "intraday_prices": [
                {"listing_key": "GOOG", "observed_at": "2026-02-10T14:35:00+00:00", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "price": "148"},
                {"listing_key": "GOOG", "observed_at": "2026-02-10T15:00:00+00:00", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "price": "150"},
            ],
            "metadata": [{
                "listing_key": "GOOG", "source": "yahoo_finance", "provider_symbol": "GOOG",
                "name": "Alphabet Inc.", "exchange": "NASDAQ", "quote_currency": "USD",
                "asset_type": "EQUITY", "sector": "Communication Services", "country": "United States",
                "fifty_two_week_low": "120", "fifty_two_week_high": "165", "pe_ratio": "24.5",
                "summary": "Global technology and search company.",
            }],
        })

        # Create a matching verified company research report in self.research_root
        comp_dir = self.research_root / "alphabet"
        comp_dir.mkdir(parents=True, exist_ok=True)
        (comp_dir / "2026-02-01-initial-review.md").write_text("# Alphabet FY2025 Review\n\nTest report.\n", encoding="utf-8")
        (comp_dir / "2026-02-01-initial-review.html").write_text("<html><body><h1>Alphabet FY2025 Review</h1></body></html>", encoding="utf-8")
        (comp_dir / "2026-02-01-initial-review.report.json").write_text(json.dumps({
            "schema_version": 1,
            "research_date": "2026-02-01",
            "reporting_period": "FY2025",
            "issuer_evidence": {"alphabet": "https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm"},
        }), encoding="utf-8")

        key = "goog-us02079k1079-usd"
        page = await self.client.get(f"/instrument/{key}")
        self.assertEqual(page.status_code, 200)
        # Public market info
        self.assertIn("Price history", page.text)
        self.assertIn("Alphabet Inc. Class C", page.text)
        self.assertIn("$150.00", page.text)
        self.assertIn("data-private-chart=\"stock\"", page.text)
        self.assertIn("Global technology and search company.", page.text)
        # Personal investment info (combined: 5 shares, £600 value, £528 cost, +£72 unrealised, -£10 FX)
        self.assertIn("Your position", page.text)
        self.assertRegex(page.text, r'<details class="private-details private-instrument-details">\s*<summary>More details</summary>')
        visible_metrics, disclosed = page.text.split("<summary>More details</summary>", 1)
        self.assertIn("Average purchase price", visible_metrics)
        self.assertIn("10 Feb 2026, 15:00 UTC", visible_metrics)
        self.assertIn("+13.64%", visible_metrics)
        self.assertNotIn("Cost of current holding", visible_metrics)
        self.assertIn("Cost of current holding", disclosed)
        self.assertIn("£600.00", page.text)
        self.assertIn("+£72.00", page.text)
        self.assertIn("−£10.00", page.text)
        self.assertIn("Account breakdown", page.text)
        self.assertIn("Purchases &amp; sales", page.text)
        self.assertIn("Received dividends", page.text)
        self.assertIn("£5.00", page.text)
        # Verified company research link
        self.assertIn("Alphabet FY2025 Review", page.text)
        self.assertIn("/research/alphabet/2026-02-01-initial-review", page.text)

        # Switch to individual account view & 1D range
        scoped = await self.client.get(f"/instrument/{key}", params={"account": isa, "range": "1d"})
        self.assertEqual(scoped.status_code, 200)
        self.assertIn("£240.00", scoped.text)
        self.assertIn("+£48.00", scoped.text)
        self.assertIn("Intraday bars (2026-02-10", scoped.text)

        # Unknown & invalid keys return clean 404 / 400
        self.assertEqual((await self.client.get("/instrument/nonexistent-key")).status_code, 404)
        self.assertEqual((await self.client.get("/instrument/bad!key")).status_code, 400)
