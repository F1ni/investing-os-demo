"""Check grant scope and bounded processed results without accessing private data."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from investing_os.processed_cli import authorize, main, read_processed


FIRST, SECOND = "1" * 32, "2" * 32
TODAY = date(2026, 12, 11)


class ProcessedTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.file = Path(folder) / "grant.json"
        self.grant = {
            "schema_version": 1, "recipient": "codex", "purpose": "portfolio_education",
            "approved_until": TODAY.isoformat(), "accounts": {FIRST: ["balances"], SECOND: ["holdings"]},
        }

    def write_grant(self):
        self.file.write_text(json.dumps(self.grant), encoding="utf-8")
        self.file.chmod(0o600)

    def test_grant_requires_every_requested_account_field_and_recipient(self):
        self.write_grant()
        authorize(self.file, "codex", [FIRST], {"balances"}, TODAY)
        for client, accounts, fields in (("antigravity", [FIRST], {"balances"}),
                                        ("codex", [FIRST, SECOND], {"balances"}),
                                        ("codex", [FIRST], {"activity"}),
                                        ("codex", [FIRST], {"allocation"}),
                                        ("codex", [FIRST], {"gains"})):
            with self.subTest(client=client, accounts=accounts, fields=fields), self.assertRaises(ValueError):
                authorize(self.file, client, accounts, fields, TODAY)
        self.grant["approved_until"] = "2026-12-10"
        self.write_grant()
        with self.assertRaisesRegex(ValueError, "expired"):
            authorize(self.file, "codex", [FIRST], {"balances"}, TODAY)

    def test_cli_uses_recipient_default_and_requires_explicit_multi_account_scope(self):
        self.file = self.file.with_name("grant-codex.json")
        self.grant["approved_until"] = "2099-12-31"
        self.write_grant()
        arguments = ["processed_cli", "--data-dir", str(self.file.parent), "--recipient", "codex",
                     "--section", "balances"]
        output, error = StringIO(), StringIO()
        with patch("sys.argv", arguments), patch("investing_os.processed_cli.LiveStore") as store, \
                redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(main(), 1)
            store.assert_not_called()
            self.assertEqual(output.getvalue(), "")

        self.grant["accounts"] = {FIRST: ["balances"]}
        self.write_grant()
        with patch("sys.argv", arguments), patch("investing_os.processed_cli.LiveStore") as store, \
                redirect_stdout(output), redirect_stderr(error):
            store.return_value.portfolio.return_value = {"accounts": [
                {"id": FIRST, "display_name": "Approved account", "connected": True, "snapshot": None},
            ]}
            self.assertEqual(main(), 0)
            self.assertEqual(json.loads(output.getvalue())["accounts"][0]["display_name"], "Approved account")
            store.assert_called_once_with(self.file.parent / "accounts.sqlite3")
            store.return_value.portfolio.assert_called_once_with(FIRST)

    def test_named_selection_never_reads_account_outside_section_grant(self):
        self.file = self.file.with_name("grant-codex.json")
        self.grant["approved_until"] = "2099-12-31"
        self.write_grant()
        args = ["processed_cli", "--data-dir", str(self.file.parent), "--recipient", "codex",
                "--section", "balances", "--portfolio"]
        approved = {"id": FIRST, "display_name": "Approved account", "connected": True, "snapshot": None}
        for name, code in (("Approved account", 0), ("Other account", 1)):
            with self.subTest(name=name), patch("sys.argv", [*args, name]), \
                    patch("investing_os.processed_cli.LiveStore") as store, \
                    redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                store.return_value.get_account.return_value = approved
                store.return_value.portfolio.return_value = {"accounts": [approved]}
                self.assertEqual(main(), code)
                store.return_value.get_account.assert_called_once_with(FIRST)
                if code:
                    store.return_value.portfolio.assert_not_called()
                else:
                    store.return_value.portfolio.assert_called_once_with(FIRST)

    def test_projection_drops_identifiers_and_qualifies_combined_balances(self):
        def portfolio(account_id):
            first = account_id == FIRST
            return {"accounts": [{"id": account_id, "display_name": "First" if first else "Second", "connected": True,
                                  "snapshot": {
                                      "observed_at": "2025-01-01T00:00:00+00:00" if first else "2025-01-02T00:00:00+00:00",
                                      "total_value": "100.02" if first else "0.23",
                                      "currency": "GBP", "broker_id": "private-reference",
                                      "reconciliation": {"status": "observations_checked", "id": "private-ref"},
                                  }}]}

        store = Mock()
        store.portfolio.side_effect = portfolio
        result = read_processed(store, [FIRST, SECOND], {"balances"}, 10)
        self.assertEqual(result["combined_balance"]["total_value"], "100.25")
        self.assertEqual(result["combined_balance"]["status"], "qualified")
        self.assertNotIn("private-ref", json.dumps(result))
        self.assertNotIn(FIRST, json.dumps(result))
        store.activity.assert_not_called()
        store.history.assert_not_called()

    def test_performance_preserves_observations_without_inventing_return(self):
        store = Mock()
        history = {"observed_at": "2025-01-01T00:00:00+00:00", "total_value": "101.25", "currency": "USD"}
        account = {"id": FIRST, "display_name": "First", "connected": True, "snapshot": {**history, "revision": 9}}
        store.portfolio.return_value = {"accounts": [account]}
        store.history.return_value = [{**history, "broker_id": "private-reference"}]
        result = read_processed(store, [FIRST], {"performance"}, 2)
        self.assertEqual(result["accounts"][0]["performance"]["status"], "unavailable")
        self.assertEqual(result["accounts"][0]["performance"]["saved_values"], [history])
        self.assertEqual(result["accounts"][0]["performance"]["observed_value_change"]["status"], "single_observation")
        self.assertIsNone(result["accounts"][0]["performance"]["observed_value_change"]["value_change"])
        store.history.assert_called_once_with(FIRST, through_revision=9, limit=2)
        account["connected"] = False
        with self.assertRaisesRegex(ValueError, "disconnected"):
            read_processed(store, [FIRST], {"performance"}, 2)

    def test_combined_history_uses_matched_utc_days_and_is_unadjusted(self):
        store = Mock()

        def mark(day, total):
            return {"observed_at": f"2026-02-{day:02d}T13:00:00+00:00", "total_value": total, "currency": "GBP"}

        versions = {FIRST: [mark(3, "113"), mark(1, "100")],
                    SECOND: [mark(3, "210.08"), mark(2, "220"), mark(1, "200")]}
        store.portfolio.side_effect = lambda account_id: {"accounts": [
            {"id": account_id, "display_name": "Example", "connected": True,
             "snapshot": {**versions[account_id][0], "revision": 9}},
        ]}
        store.history.side_effect = lambda account_id, **kwargs: versions[account_id]
        result = read_processed(store, [FIRST, SECOND], {"performance"}, 10)
        self.assertEqual(result["combined_observed_value_change"], {
            "status": "ready", "scope": "unadjusted_saved_values", "currency": "GBP",
            "value_change": "23.08", "first_observed_date": "2026-02-01", "last_observed_date": "2026-02-03",
            "observation_count": 2,
        })
        self.assertEqual(result["accounts"][0]["performance"]["status"], "unavailable")
        self.assertNotIn(FIRST, json.dumps(result))
        self.assertNotIn(SECOND, json.dumps(result))

    def test_verified_identity_scope_and_redacted_allocation(self):
        store = Mock()
        known = {"ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
                 "listing_id": "broker-private-one", "name": "broker alias", "broker_value": "70",
                 "broker_value_currency": "GBP"}
        unknown = {**known, "ticker": "EXAMPLE_US_EQ", "name": "EXAMPLE_US_EQ", "isin": "EXAMPLE",
                   "listing_id": "broker-private-two", "broker_value": "30"}
        historical = {**known, "ticker": "VACQ_US_EQ", "isin": "KYG9442R1267", "stream": "orders"}
        store.portfolio.return_value = {"accounts": [
            {"id": FIRST, "display_name": "Fictional account", "connected": True,
             "snapshot": {"observed_at": "2026-01-01T13:00:00+00:00", "currency": "GBP", "revision": 1,
                          "holdings": [known, unknown], "broker_realised_pnl": "4.20", "broker_unrealised_pnl": "-2.19"}},
        ]}
        store.activity.return_value = [historical]
        result = read_processed(store, [FIRST], {"holdings", "activity", "allocation", "gains"}, 10)
        row = result["accounts"][0]
        self.assertEqual(row["holdings"][0]["ticker"], "GOOG")
        self.assertEqual(row["holdings"][0]["issuer"], "alphabet")
        self.assertEqual(row["holdings"][1]["identity_status"], "unresolved")
        self.assertIsNone(row["holdings"][1]["name"])
        self.assertEqual(row["activity"][0]["ticker"], "VACQ")
        self.assertEqual(row["activity"][0]["successor"]["ticker"], "RKLB")
        self.assertEqual(row["allocation"]["dimensions"]["sector"]["groups"], [
            {"label": "Communication services", "value": "70", "weight_pct": "70"},
            {"label": "Unknown", "value": "30", "weight_pct": "30"},
        ])
        self.assertEqual(row["gains"]["broker_realised_pnl"], "4.20")
        self.assertEqual(row["gains"]["source"], "trading212_broker_reported")
        for suppressed in (FIRST, "GOOG_US_EQ", "EXAMPLE_US_EQ", "VACQ_US_EQ", "broker-private"):
            self.assertNotIn(suppressed, json.dumps(result))
        allocation_only = read_processed(store, [FIRST], {"allocation"}, 10)["accounts"][0]
        self.assertNotIn("gains", allocation_only)
        self.assertNotIn("holdings", allocation_only)

    def test_daily_and_verified_performance_queries_share_engine_and_enforce_grants(self):
        from datetime import UTC, datetime, timedelta
        from investing_os.live_store import LiveStore, STREAMS
        from investing_os.market_data import MarketDataCache, import_market_bundle, market_cache_path
        from investing_os.trading212 import broker_identity_digest

        folder = self.enterContext(TemporaryDirectory())
        db_path = Path(folder) / "accounts.sqlite3"
        store = LiveStore(db_path)
        isa = store.add_account("Synthetic ISA")["id"]
        invest = store.add_account("Synthetic Invest")["id"]
        store.activate_account(isa, 811111)
        store.activate_account(invest, 822222)

        now = datetime(2026, 1, 9, 16, 30, tzinfo=UTC)
        _, (t1, s1, _) = store.start_attempt(isa, now - timedelta(seconds=1), scheduled=False, pending_only=False)
        store.publish(
            isa, t1, s1, now=now,
            observation={
                "currency": "GBP", "total_value": "1120", "investment_value": "880",
                "available_cash": "240", "reserved_cash": "0", "in_pies": "0",
                "broker_cost": "800", "broker_unrealised_pnl": "80", "broker_realised_pnl": "0",
                "holdings": [{
                    "listing_id": "goog", "ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
                    "quantity": "10", "quote": "110", "broker_value": "880", "broker_value_currency": "GBP",
                    "broker_cost": "800", "broker_unrealised_pnl": "80", "broker_fx_impact": "-20",
                }],
                "reconciliation": {"status": "observations_checked"}, "coverage": [],
            },
            streams={
                "transactions": [("d1", {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-01-05T09:00:00+00:00",
                                         "currency": "GBP", "amount": "1000"})],
                "orders": [("o1", {"stream": "orders", "kind": "MARKET", "side": "BUY", "occurred_at": "2026-01-05T10:00:00+00:00",
                                   "listing_id": "goog", "ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
                                   "quantity": "10", "quote": "100", "currency": "GBP", "amount": "-760", "charge_observations": []})],
                "dividends": [],
            },
            history_start={}, identity=broker_identity_digest(811111),
        )
        _, (t2, s2, _) = store.start_attempt(invest, now - timedelta(seconds=1), scheduled=False, pending_only=False)
        store.publish(
            invest, t2, s2, now=now,
            observation={
                "currency": "GBP", "total_value": "500", "investment_value": "0",
                "available_cash": "500", "reserved_cash": "0", "in_pies": "0",
                "holdings": [], "reconciliation": {"status": "observations_checked"}, "coverage": [],
            },
            streams={
                "transactions": [("d2", {"stream": "transactions", "kind": "DEPOSIT", "occurred_at": "2026-01-05T09:00:00+00:00",
                                         "currency": "GBP", "amount": "500"})],
                "orders": [], "dividends": [],
            },
            history_start={}, identity=broker_identity_digest(822222),
        )

        cache = MarketDataCache(market_cache_path(db_path))
        import_market_bundle(cache, {
            "daily_prices": [
                {"listing_key": "goog", "session_date": "2026-01-05", "source": "test", "quote_currency": "USD", "exchange": "NASDAQ", "close": "100"},
                {"listing_key": "goog", "session_date": "2026-01-08", "source": "test", "quote_currency": "USD", "exchange": "NASDAQ", "close": "100"},
                {"listing_key": "goog", "session_date": "2026-01-09", "source": "test", "quote_currency": "USD", "exchange": "NASDAQ", "close": "110"},
            ],
            "fx_rates": [
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-05", "source": "ECB", "target_per_source": "0.76"},
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-08", "source": "ECB", "target_per_source": "0.82"},
                {"source_currency": "USD", "target_currency": "GBP", "observation_date": "2026-01-09", "source": "ECB", "target_per_source": "0.80"},
            ],
        })

        grant_path = Path(folder) / "grant-antigravity.json"
        grant_path.write_text(json.dumps({
            "schema_version": 1, "recipient": "antigravity", "purpose": "portfolio_education",
            "approved_until": "2099-12-31",
            "accounts": {
                isa: ["daily", "performance", "holdings"],
                invest: ["daily", "performance"],
            },
        }), encoding="utf-8")
        grant_path.chmod(0o600)

        # Grant denies ungranted 'daily' if removed; works when granted via CLI with --range ytd
        output, error = StringIO(), StringIO()
        argv = [
            "processed_cli", "--data-dir", folder, "--recipient", "antigravity",
            "--portfolio", "Synthetic ISA", "--portfolio", "Synthetic Invest",
            "--section", "daily", "--section", "performance", "--range", "ytd",
        ]
        with patch("sys.argv", argv), redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(main(), 0, error.getvalue())
        payload = json.loads(output.getvalue())
        raw_text = output.getvalue()
        for forbidden in (isa, invest, "GOOG_US_EQ"):
            self.assertNotIn(forbidden, raw_text)

        isa_row = payload["accounts"][0]
        # Daily: 10 shares USD $100 @ 0.82 (£820) -> $110 @ 0.80 (£880): price=+£82, fx=-£22, total=+£60
        self.assertEqual(isa_row["daily"]["total_daily_pnl_gbp"], "60.00")
        self.assertEqual(isa_row["daily"]["gainers"][0]["ticker"], "GOOG")
        self.assertEqual(isa_row["daily"]["gainers"][0]["daily_price_effect_gbp"], "82.00")
        self.assertEqual(isa_row["daily"]["gainers"][0]["daily_fx_effect_gbp"], "-22.00")

        # Verified performance (YTD): Jan 5 (£1000) -> Jan 9 (£1120), gain=+£120, TWR=+12%
        self.assertEqual(isa_row["performance"]["status"], "ready")
        vp = isa_row["performance"]["verified_performance"]
        self.assertEqual(vp["range"], "ytd")
        self.assertEqual(vp["investment_gain"], "120.00")
        self.assertEqual(vp["twr_pct"]["value"], "12")
        self.assertTrue(vp["is_inception_verified"])

        # Combined verified performance across both portfolios over the exact same period
        self.assertIn("combined_verified_performance", payload)
        self.assertEqual(payload["combined_verified_performance"]["investment_gain"], "120.00")
        self.assertEqual(payload["combined_daily"]["total_daily_pnl_gbp"], "60.00")

    def test_milestone_h_combined_gains_company_exposure_period_drops_fx_and_research_links(self):
        from datetime import UTC, datetime, timedelta
        from investing_os.live_store import LiveStore, STREAMS
        from investing_os.market_data import MarketDataCache, import_market_bundle, market_cache_path
        from investing_os.trading212 import broker_identity_digest

        folder = self.enterContext(TemporaryDirectory())
        root = Path(folder)
        db_path = root / "accounts.sqlite3"
        research_root = root / "research"
        comp_dir = research_root / "alphabet"
        comp_dir.mkdir(parents=True, exist_ok=True)
        (comp_dir / "2026-02-01-initial-review.md").write_text("# Alphabet FY2025 Review\n", encoding="utf-8")
        (comp_dir / "2026-02-01-initial-review.html").write_text("<html></html>", encoding="utf-8")
        (comp_dir / "2026-02-01-initial-review.report.json").write_text(json.dumps({
            "schema_version": 1,
            "research_date": "2026-02-01",
            "reporting_period": "FY2025",
            "issuer_evidence": {"alphabet": "https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm"},
        }), encoding="utf-8")

        store = LiveStore(db_path)
        isa = store.add_account("Growth ISA")["id"]
        inv = store.add_account("General Invest")["id"]
        store.activate_account(isa, 910001)
        store.activate_account(inv, 910002)
        now = datetime(2026, 2, 10, 16, 0, tzinfo=UTC)

        for acc_id, broker_id, obs in (
            (isa, 910001, {
                "currency": "GBP", "total_value": "700", "investment_value": "700",
                "available_cash": "0", "reserved_cash": "0", "in_pies": "0",
                "broker_cost": "500", "broker_unrealised_pnl": "200", "broker_realised_pnl": "15",
                "holdings": [
                    {"listing_id": "goog-a", "ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
                     "quantity": "4", "quote": "150", "average_price_paid": "110",
                     "broker_value": "500", "broker_value_currency": "GBP",
                     "broker_cost": "350", "broker_unrealised_pnl": "150", "broker_fx_impact": "-10"},
                    {"listing_id": "rklb-a", "ticker": "RKLB_US_EQ", "isin": "US7731211089", "quote_currency": "USD",
                     "quantity": "10", "quote": "25", "average_price_paid": "20",
                     "broker_value": "200", "broker_value_currency": "GBP",
                     "broker_cost": "150", "broker_unrealised_pnl": "50", "broker_fx_impact": "-5"},
                ],
                "reconciliation": {"status": "observations_checked"}, "coverage": [],
            }),
            (inv, 910002, {
                "currency": "GBP", "total_value": "300", "investment_value": "300",
                "available_cash": "0", "reserved_cash": "0", "in_pies": "0",
                "broker_cost": "300", "broker_unrealised_pnl": "0", "broker_realised_pnl": "0",
                "holdings": [
                    {"listing_id": "goog-b", "ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD",
                     "quantity": "2", "quote": "150", "average_price_paid": "150",
                     "broker_value": "300", "broker_value_currency": "GBP",
                     "broker_cost": "300", "broker_unrealised_pnl": "0", "broker_fx_impact": "-4"},
                ],
                "reconciliation": {"status": "observations_checked"}, "coverage": [],
            }),
        ):
            _, (t, s, _) = store.start_attempt(acc_id, now - timedelta(seconds=1), scheduled=False, pending_only=False)
            store.publish(
                acc_id, t, s, now=now, observation=obs,
                streams={k: [] for k in STREAMS}, history_start={}, identity=broker_identity_digest(broker_id),
            )

        cache = MarketDataCache(market_cache_path(db_path))
        import_market_bundle(cache, {
            "daily_prices": [
                {"listing_key": "GOOG", "session_date": "2026-01-12", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted", "close": "140"},
                {"listing_key": "GOOG", "session_date": "2026-02-10", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted", "close": "150"},
                {"listing_key": "RKLB", "session_date": "2026-01-12", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted", "close": "30"},
                {"listing_key": "RKLB", "session_date": "2026-02-10", "source": "yahoo_finance",
                 "quote_currency": "USD", "exchange": "NASDAQ", "adjustment_convention": "split_adjusted", "close": "25"},
            ],
        })

        res = read_processed(
            store, [isa, inv], {"holdings", "gains", "daily"}, 25,
            range_code="1m", company="GOOG", min_drop_pct=10.0, research_root=research_root,
        )
        raw = json.dumps(res)
        for forbidden in (isa, inv, "GOOG_US_EQ", "RKLB_US_EQ", "goog-a", "goog-b"):
            self.assertNotIn(forbidden, raw)

        # Combined exposure to Alphabet (filtered by --company GOOG) + matched research report
        self.assertEqual(len(res["consolidated_holdings"]), 1)
        goog = res["consolidated_holdings"][0]
        self.assertEqual(goog["ticker"], "GOOG")
        self.assertEqual(goog["quantity"], "6")
        self.assertEqual(goog["broker_value"], "800")
        self.assertEqual(goog["account_count"], 2)
        self.assertTrue(goog["has_research"])
        self.assertEqual(goog["research_reports"][0]["dashboard_url"], "/research/alphabet/2026-02-01-initial-review")

        # Combined gains: unrealised 200 / cost 800 = 25%, FX impact = -19, top contributor = GOOG (75% of unrealised)
        cg = res["combined_gains"]
        self.assertEqual(cg["broker_unrealised_pnl"], "200")
        self.assertEqual(cg["broker_cost"], "800")
        self.assertEqual(cg["basis_return_pct"], "25")
        self.assertEqual(cg["broker_fx_impact"], "-19")
        self.assertEqual(cg["top_unrealised_contributors"][0]["ticker"], "GOOG")
        self.assertEqual(cg["top_unrealised_contributors"][0]["share_of_total_unrealised_pct"], "75")
        self.assertEqual(cg["fx_impact_summary"]["total_broker_fx_impact"], "-19")

        # 1M drops >= 10%: RKLB fell from 30 -> 25 (-16.67%), GOOG rose (+7.14%)
        pm = res["combined_daily"]["period_movements"]
        self.assertEqual(pm["status"], "ready")
        self.assertEqual(len(pm["matching_drops"]), 1)
        self.assertEqual(pm["matching_drops"][0]["ticker"], "RKLB")
        self.assertLess(float(pm["matching_drops"][0]["price_change_pct"]), -16.0)
