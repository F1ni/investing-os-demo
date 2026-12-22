"""Synthetic-only dashboard route and browser-boundary contracts."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
import unittest

try:
    import httpx
    from investing_os.web import create_app
except ModuleNotFoundError as error:
    if error.name not in {"fastapi", "httpx", "jinja2"}:
        raise
    create_app = None

from investing_os.mock_broker import sync_demo
from investing_os.sync_journal import finish_attempt, start_attempt


@unittest.skipUnless(create_app, "Install the optional dashboard and HTTP test dependencies.")
class DashboardTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        root = Path(directory)
        self.database = root / "portfolio.sqlite3"
        self.assertEqual(sync_demo(self.database, history=True)["status"], "imported")
        research = root / "research"
        company = research / "example-company"
        company.mkdir(parents=True)
        (company / "2025-05-01-initial-review.md").write_text(
            "# Example Company\n\n## Results\n\n<script>inert text</script>\n", encoding="utf-8",
        )
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.database, research_root=research)),
            base_url="http://127.0.0.1",
        ))

    async def test_existing_views_and_report_isolation(self):
        for path in ("/", "/account/income", "/holdings", "/transactions", "/performance", "/risk",
                     "/dividends", "/research", "/watchlist", "/analysis"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        report_path = "/research/example-company/2025-05-01-initial-review"
        self.assertIn(report_path, (await self.client.get("/research")).text)
        report = await self.client.get(report_path)
        self.assertEqual(report.status_code, 200)
        self.assertIn("sandbox", report.headers["content-security-policy"])
        self.assertNotIn("<script>", report.text)
        self.assertIn("&lt;script&gt;inert text&lt;/script&gt;", report.text)

    async def test_fixture_boundary(self):
        origin = "https://other.example"
        invalid = await self.client.get("/", headers={"Host": "other.example"})
        self.assertEqual(invalid.status_code, 400)
        response = await self.client.get("/", headers={"Origin": origin})
        self.assertNotIn("access-control-allow-origin", response.headers)
        preflight = await self.client.options("/", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST",
        })
        self.assertEqual(preflight.status_code, 405)
        self.assertNotIn("access-control-allow-origin", preflight.headers)
        self.assertEqual((await self.client.post("/")).status_code, 405)
        for path in ("/openapi.json", "/docs", "/knowledge", "/broker"):
            self.assertEqual((await self.client.get(path)).status_code, 404)

    async def test_failed_refresh_keeps_previous_snapshot_visible(self):
        self.assertEqual(sync_demo(self.database, fixture_loader=lambda: None)["status"], "error")
        dashboard = await self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("The last fixture refresh failed", dashboard.text)
        self.assertIn("2,000.35", dashboard.text)

        timestamp = "2026-12-11T12:00:00+00:00"
        attempt = start_attempt(self.database, False, timestamp)
        finish_attempt(self.database, attempt, timestamp, {
            "status": "rejected", "code": "reconciliation_failed", "accounts": [],
        })
        dashboard = await self.client.get("/")
        self.assertIn("The last fixture refresh failed", dashboard.text)
        self.assertIn("2,000.35", dashboard.text)
