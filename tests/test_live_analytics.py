"""Controlled financial vectors for the dashboard's broker read models."""

from decimal import Decimal
from unittest import TestCase

from investing_os.live_analytics import (
    account_summaries, activity_page, allocation_summary, consolidated_holdings, dividend_summary,
    holding_details, observed_history, overview_summary,
)


FIRST = "2026-01-02T10:00:00+00:00"
LATER_SAME_DAY = "2026-01-02T12:00:00+00:00"
SECOND_DAY = "2026-01-03T10:00:00+00:00"
GOOG = {"ticker": "GOOG_US_EQ", "listing_id": "goog", "isin": "US02079K1079", "quote_currency": "USD"}
GOOGL = {"ticker": "GOOGL_US_EQ", "listing_id": "googl", "isin": "US02079K3059", "quote_currency": "USD"}
VACQ = {"ticker": "VACQ_US_EQ", "listing_id": "vacq", "isin": "KYG9442R1267", "quote_currency": "USD"}
RKLB = {"ticker": "RKLB_US_EQ", "listing_id": "rklb", "isin": "US7731211089", "quote_currency": "USD"}
OTHER = {"ticker": "OTHER_EQ", "listing_id": "other", "isin": "GB1111111111", "quote_currency": "GBp"}


def holding(listing, value, **fields):
    return {**listing, "broker_value": value, "broker_value_currency": "GBP", **fields}


def snapshot(when=FIRST, **fields):
    return {"observed_at": when, "currency": "GBP", "total_value": "250", "investment_value": "150",
            "available_cash": "60", "in_pies": "30", "reserved_cash": "10",
            "broker_cost": "125", "broker_unrealised_pnl": "25", "broker_realised_pnl": "5",
            "holdings": [], **fields}


def account(account_id, value=None):
    return {"id": account_id, "display_name": f"Fixture {account_id}", "snapshot": value}


def entry(when, kind, amount, *, stream="transactions", currency="GBP", **fields):
    return {"occurred_at": when, "kind": kind, "amount": amount, "stream": stream, "currency": currency, **fields}


class LiveAnalyticsTests(TestCase):
    def test_overview_only_sums_covered_accounts_in_comparable_currencies(self):
        saved = snapshot()
        position = account("a", saved)
        pending = account("b")
        subtotal = overview_summary([position, pending])
        self.assertEqual(subtotal["status"], "covered_subtotal")
        self.assertEqual((subtotal["covered_accounts"], subtotal["total_accounts"]), (1, 2))
        self.assertEqual(subtotal["total_value"], Decimal("250"))
        self.assertEqual(subtotal["total_cash"], Decimal("100"))
        self.assertEqual(subtotal["available_cash"], Decimal("60"))
        self.assertEqual(subtotal["basis_return_pct"], Decimal("20"))
        self.assertEqual(subtotal["broker_realised_pnl"], Decimal("5"))
        self.assertEqual(subtotal["observations"][0]["observed_at"], FIRST)

        different_currency = overview_summary([position, account("b", snapshot(currency="USD"))])
        self.assertEqual(different_currency["status"], "mixed_currency")
        self.assertIsNone(different_currency["total_value"])
        self.assertEqual({row["currency"] for row in different_currency["observations"]}, {"USD", "GBP"})

        combined = overview_summary([position, account("b", snapshot(LATER_SAME_DAY, broker_unrealised_pnl="0"))])
        self.assertEqual(combined["status"], "asynchronous")
        self.assertEqual(combined["total_value"], Decimal("500"))
        self.assertEqual(combined["basis_return_pct"], Decimal("10"))
        self.assertEqual([row["observed_at"] for row in combined["observations"]], [FIRST, LATER_SAME_DAY])

    def test_missing_or_unusable_basis_does_not_create_percentage_return(self):
        left = account("a", snapshot())
        for cost in (None, "0", "-10"):
            with self.subTest(cost=cost):
                result = overview_summary([left, account("b", snapshot(broker_cost=cost))])
                self.assertIsNone(result["basis_return_pct"])
        result = overview_summary([left, account("b", snapshot(broker_unrealised_pnl=None))])
        self.assertIsNone(result["broker_unrealised_pnl"])
        self.assertIsNone(result["basis_return_pct"])

        held = holding(GOOG, "50", broker_cost="40", broker_unrealised_pnl="10")
        detail = holding_details(held, snapshot())
        self.assertEqual(detail["identity"]["ticker"], "GOOG")
        self.assertEqual(detail["basis_return_pct"], Decimal("25"))
        self.assertEqual(detail["weight_pct"], Decimal("20"))
        self.assertIsNone(holding_details(held, snapshot(currency="USD"))["weight_pct"])
        self.assertIsNone(holding_details(held, snapshot(currency="USD"))["basis_return_pct"])

    def test_allocation_preserves_share_classes_and_groups_by_verified_issuer(self):
        left = account("a", snapshot(holdings=[holding(GOOG, "60"), holding(OTHER, "25")]))
        right = account("b", snapshot(LATER_SAME_DAY, holdings=[holding(GOOGL, "15")]))
        result = allocation_summary([left, right])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["basis"], Decimal("100"))
        self.assertEqual([(row["key"], row["weight_pct"]) for row in result["holdings"]],
                         [("goog", Decimal("60")), ("other", Decimal("25")), ("googl", Decimal("15"))])
        self.assertEqual([(row["label"], row["weight_pct"]) for row in result["dimensions"]["issuer"]],
                         [("Alphabet Inc.", Decimal("75")), ("Unknown", Decimal("25"))])
        self.assertEqual([(row["label"], row["weight_pct"]) for row in result["dimensions"]["quote_currency"]],
                         [("USD", Decimal("75")), ("GBP", Decimal("25"))])
        self.assertEqual({row["label"] for row in result["dimensions"]["sector"]},
                         {"Communication services", "Unknown"})
        self.assertEqual({row["label"] for row in result["dimensions"]["headquarters"]},
                         {"United States", "Unknown"})

        with_cash = allocation_summary([left], include_cash=True)
        self.assertEqual(with_cash["basis"], Decimal("185"))
        self.assertEqual(with_cash["investment_value"], Decimal("85"))
        self.assertEqual(with_cash["cash_value"], Decimal("100"))
        self.assertEqual(with_cash["total_value"], Decimal("185"))
        self.assertEqual(with_cash["dimensions"]["quote_currency"][0]["label"],
                         "Cash (currency breakdown unavailable)")
        self.assertEqual(with_cash["investment_cash"][0]["value"], Decimal("100"))
        self.assertEqual(with_cash["investment_cash"][1]["value"], Decimal("85"))
        self.assertEqual([(row["key"], row.get("is_cash", False)) for row in with_cash["holdings"]],
                         [("goog", False), ("other", False), ("cash", True)])
        self.assertLess(abs(sum(row["weight_pct"] for row in with_cash["holdings"]) - Decimal("100")), Decimal("1e-20"))
        self.assertEqual(with_cash["holdings"][0]["ticker"], "GOOG")
        self.assertEqual(with_cash["holdings"][0]["label"], "Alphabet Inc. Class C")

        without_cash = allocation_summary([left], include_cash=False)
        self.assertEqual(without_cash["basis"], Decimal("85"))
        self.assertEqual([row["key"] for row in without_cash["holdings"]], ["goog", "other"])
        self.assertLess(abs(sum(row["weight_pct"] for row in without_cash["holdings"]) - Decimal("100")), Decimal("1e-20"))

    def test_allocation_rejects_incompatible_coverage_and_valuation_bases(self):
        left = account("a", snapshot(holdings=[holding(GOOG, "100")]))
        self.assertEqual(allocation_summary([left, account("b")])["status"], "incomplete")
        self.assertEqual(allocation_summary([left, account("b", snapshot(SECOND_DAY))])["status"],
                         "different_dates")
        self.assertEqual(allocation_summary([left, account("b", snapshot(currency="USD"))])["status"],
                         "mixed_currency")
        negative = account("a", snapshot(holdings=[holding(GOOG, "-100")]))
        rejected = allocation_summary([negative])
        self.assertEqual(rejected["status"], "invalid_basis")
        self.assertEqual(rejected["reason"], "negative_holding_value")
        self.assertEqual(allocation_summary([account("a", snapshot())])["reason"], "no_positive_value")

        incompatible = account("a", snapshot(holdings=[holding(GOOG, "100", broker_value_currency="USD")]))
        self.assertEqual(allocation_summary([incompatible])["reason"], "holding_currency_mismatch")

    def test_observed_history_combines_complete_same_day_marks_only(self):
        accounts = [account("a"), account("b")]
        histories = {
            "a": [snapshot(FIRST, total_value="100"), snapshot(LATER_SAME_DAY, total_value="110"),
                  snapshot(SECOND_DAY, total_value="121")],
            "b": [snapshot(FIRST, total_value="200"), snapshot("2026-01-04T12:00:00+00:00", total_value="210")],
        }
        result = observed_history(accounts, histories)
        self.assertEqual(result["status"], "single_observation")
        self.assertIsNone(result["value_change"])
        self.assertEqual(result["points"][0]["total_value"], Decimal("310"))
        self.assertIsNone(result["points"][0]["observed_at"])
        self.assertEqual([row["observed_at"] for row in result["points"][0]["observations"]], [LATER_SAME_DAY, FIRST])
        self.assertEqual(result["excluded_days"], {"incomplete": 2, "mixed_currency": 0})

        histories["b"].append(snapshot(SECOND_DAY, total_value="220"))
        result = observed_history(accounts, histories)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["value_change"], Decimal("31"))
        self.assertIn("time_weighted_return", result["unavailable"])
        self.assertIn("investment_gain", result["unavailable"])
        self.assertEqual(observed_history(accounts, histories, start="2026-01-04")["status"],
                         "no_matching_observations")
        self.assertEqual(observed_history(accounts[:1], histories)["points"][1]["observed_at"], LATER_SAME_DAY)

    def test_observed_history_rejects_changes_in_currency(self):
        accounts = [account("a")]
        histories = {"a": [snapshot(FIRST, total_value="100"), snapshot(SECOND_DAY, currency="USD")]}
        self.assertEqual(observed_history(accounts, histories)["status"], "mixed_currency")
        self.assertEqual(observed_history(accounts, histories, end="2026-01-02")["status"], "single_observation")
        with self.assertRaises(ValueError):
            observed_history(accounts, histories, start="2026-02-01", end="2026-01-01")

    def test_dividend_summary_separates_currencies_and_keeps_corrections(self):
        rows = {"a": [
            entry("2026-01-02", "ORDINARY", "10.01", stream="dividends", **GOOG),
            entry("2026-01-03", "ORDINARY", "-1.01", stream="dividends", **GOOGL),
            entry("2026-02-01", "ORDINARY", "5", stream="dividends", **VACQ),
            entry("2026-02-01", "ORDINARY", "3", stream="dividends", **RKLB),
            entry("2026-02-01", "ORDINARY", "4", stream="dividends", currency="USD", **GOOG),
            entry("2026-02-01", "DEPOSIT", "200"),
        ]}
        gbp, usd = dividend_summary([account("a")], rows)
        self.assertEqual((gbp["total"], usd["total"]), (Decimal("17"), Decimal("4")))
        self.assertEqual(gbp["monthly"], [{"period": "2026-01", "amount": Decimal("9")},
                                           {"period": "2026-02", "amount": Decimal("8")}])
        self.assertEqual(gbp["annual"], [{"period": "2026", "amount": Decimal("17")}])
        self.assertEqual({row["key"]: row["amount"] for row in gbp["issuers"]},
                         {"alphabet": Decimal("9"), "vacq": Decimal("5"), "rocket-lab": Decimal("3")})
        self.assertEqual(dividend_summary([account("a")], rows, end="2026-01-31")[0]["total"], Decimal("9"))

    def test_transaction_filters_sort_and_paginate_saved_rows(self):
        rows = {
            "a": [entry(FIRST, "MARKET", "-50", stream="orders", side="BUY", **GOOG),
                  entry(SECOND_DAY, "MARKET", "75", stream="orders", side="SELL", **GOOGL)],
            "b": [entry(FIRST, "FEE", "-3"), entry(SECOND_DAY, "DEPOSIT", "100")],
        }
        accounts = [account("a"), account("b")]
        filtered = activity_page(accounts, rows, search="Alphabet", company="alphabet", sort="oldest", page_size=1)
        self.assertEqual((filtered["total"], filtered["page_count"]), (2, 2))
        self.assertEqual(filtered["items"][0]["category"], "purchase")
        self.assertEqual(filtered["items"][0]["account_name"], "Fixture a")
        self.assertEqual(filtered["companies"], [{"key": "alphabet", "label": "Alphabet Inc."}])
        fee = activity_page(accounts, rows, category="fee")
        self.assertEqual(fee["items"][0]["amount"], "-3")
        self.assertIsNone(fee["items"][0]["identity"])
        self.assertEqual(activity_page(accounts, rows, start="2026-01-03")["total"], 2)
        self.assertEqual(activity_page(accounts, rows, page=20, page_size=2)["page"], 2)

    def test_account_summaries_and_partial_combined_basis(self):
        isa = account("isa", snapshot(
            total_value="1000", investment_value="800", available_cash="200", in_pies="0", reserved_cash="0",
            broker_cost="600", broker_unrealised_pnl="200", broker_realised_pnl="15",
            holdings=[holding(GOOG, "800", quantity="4", broker_cost="600", broker_unrealised_pnl="200",
                              broker_fx_impact="-12.50")],
        ))
        invest = account("inv", snapshot(
            LATER_SAME_DAY,
            total_value="500", investment_value="400", available_cash="100", in_pies="0", reserved_cash="0",
            broker_cost=None, broker_unrealised_pnl=None, broker_realised_pnl=None,
            holdings=[holding(GOOGL, "400", quantity="2", broker_cost="400", broker_unrealised_pnl="0",
                              broker_fx_impact="5.00")],
        ))
        incomplete = account("inc", snapshot(
            LATER_SAME_DAY,
            total_value="300", investment_value="300", available_cash="0", in_pies="0", reserved_cash="0",
            broker_cost=None, broker_unrealised_pnl=None,
            holdings=[holding(OTHER, "300", quantity="10", broker_cost=None, broker_unrealised_pnl=None)],
        ))
        empty = account("emp")

        cards = account_summaries([isa, invest, incomplete, empty])
        self.assertEqual(len(cards), 4)
        # ISA uses broker summary: 200 / 600 = 33.3333...%
        self.assertEqual(cards[0]["broker_unrealised_pnl"], Decimal("200"))
        self.assertAlmostEqual(float(cards[0]["basis_return_pct"]), 33.333333, places=5)
        self.assertEqual(cards[0]["broker_fx_impact"], Decimal("-12.50"))
        self.assertEqual(cards[0]["basis_source"], "broker_summary")
        # Invest falls back cleanly to summed open positions (0 / 400 = 0%)
        self.assertEqual(cards[1]["broker_cost"], Decimal("400"))
        self.assertEqual(cards[1]["broker_unrealised_pnl"], Decimal("0"))
        self.assertEqual(cards[1]["basis_return_pct"], Decimal("0"))
        self.assertEqual(cards[1]["basis_source"], "summed_positions")
        # Incomplete has no cost basis
        self.assertIsNone(cards[2]["basis_return_pct"])
        self.assertFalse(cards[3]["has_snapshot"])

        # Combined across isa + invest uses total unrealised / total cost = 200 / 1000 = 20%
        # (NOT average of 33.33% and 0% = 16.67%)
        both = overview_summary([isa, invest])
        self.assertEqual(both["broker_cost"], Decimal("1000"))
        self.assertEqual(both["broker_unrealised_pnl"], Decimal("200"))
        self.assertEqual(both["basis_return_pct"], Decimal("20"))
        self.assertEqual(both["basis_coverage"], "complete")
        self.assertEqual(both["broker_fx_impact"], Decimal("-7.50"))
        self.assertEqual(both["fx_covered_positions"], 2)

        # Adding incomplete leaves strict basis_return_pct None while reporting partial basis clearly
        partial = overview_summary([isa, incomplete])
        self.assertIsNone(partial["basis_return_pct"])
        self.assertEqual(partial["basis_coverage"], "partial")
        self.assertEqual(partial["basis_covered_accounts"], 1)
        self.assertEqual(partial["partial_broker_cost"], Decimal("600"))
        self.assertEqual(partial["partial_broker_unrealised_pnl"], Decimal("200"))
        self.assertAlmostEqual(float(partial["partial_basis_return_pct"]), 33.333333, places=5)

    def test_consolidated_holdings_merges_only_verified_identical_listings(self):
        # ISA holds 1 share of GOOG at avg $100 (cost £80, val £120, gain +£40 -> +50%)
        # Invest holds 3 shares of GOOG at avg $140 (cost £320, val £360, gain +£40 -> +12.5%)
        # Combined GOOG: 4 shares, weighted avg = (1*100 + 3*140)/4 = $130, cost £400, val £480,
        # gain +£80, combined return = 80/400 = +20% (NOT average of 50% and 12.5% = 31.25%!)
        # Invest also holds GOOGL (different share class -> MUST NOT merge with GOOG!)
        # And two unresolved securities with same name but different ISINs MUST NOT merge!
        same_name_a = {"ticker": "ACME_US", "listing_id": "acme-1", "isin": "US0000000001", "name": "Acme Corp", "quote_currency": "USD"}
        same_name_b = {"ticker": "ACME_UK", "listing_id": "acme-2", "isin": "GB0000000002", "name": "Acme Corp", "quote_currency": "GBp"}
        isa = account("isa", snapshot(
            FIRST, total_value="600", investment_value="220", available_cash="380", in_pies="0", reserved_cash="0",
            holdings=[
                holding(GOOG, "120", quantity="1", quote="150", average_price_paid="100",
                        broker_cost="80", broker_unrealised_pnl="40", broker_fx_impact="-2"),
                holding(same_name_a, "100", quantity="2", quote="62.5", average_price_paid="50",
                        broker_cost="80", broker_unrealised_pnl="20"),
            ],
        ))
        invest = account("inv", snapshot(
            LATER_SAME_DAY, total_value="600", investment_value="560", available_cash="40", in_pies="0", reserved_cash="0",
            holdings=[
                holding({**GOOG, "listing_id": "goog-other-id"}, "360", quantity="3", quote="152",
                        average_price_paid="140", broker_cost="320", broker_unrealised_pnl="40", broker_fx_impact="-6"),
                holding(GOOGL, "100", quantity="1", quote="125", average_price_paid="100",
                        broker_cost="80", broker_unrealised_pnl="20", broker_fx_impact="-1"),
                holding(same_name_b, "100", quantity="10", quote="1000", average_price_paid="900",
                        broker_cost="90", broker_unrealised_pnl="10"),
            ],
        ))
        rows = consolidated_holdings([isa, invest])
        # Expect 4 distinct consolidated listings: GOOG, GOOGL, same_name_a, same_name_b
        self.assertEqual(len(rows), 4)
        by_ticker = {r["ticker"]: r for r in rows}
        goog = by_ticker["GOOG_US_EQ"]
        self.assertEqual(goog["account_count"], 2)
        self.assertEqual(goog["quantity"], Decimal("4"))
        self.assertEqual(goog["average_price_paid"], Decimal("130"))
        self.assertEqual(goog["broker_value"], Decimal("480"))
        self.assertEqual(goog["broker_cost"], Decimal("400"))
        self.assertEqual(goog["broker_unrealised_pnl"], Decimal("80"))
        self.assertEqual(goog["basis_return_pct"], Decimal("20"))
        self.assertEqual(goog["broker_fx_impact"], Decimal("-8"))
        self.assertEqual(goog["weight_pct"], Decimal("40"))  # 480 / 1200 = 40%
        self.assertEqual(goog["quote"], Decimal("152"))  # latest observed quote
        self.assertEqual(len(goog["accounts"]), 2)

        # GOOGL stayed completely separate from GOOG
        self.assertIn("GOOGL_US_EQ", by_ticker)
        self.assertEqual(by_ticker["GOOGL_US_EQ"]["account_count"], 1)
        # Same-name unresolved listings stayed separate
        self.assertIn("ACME_US", by_ticker)
        self.assertIn("ACME_UK", by_ticker)

        # Allocation summary also consolidates verified identical GOOG across accounts while keeping GOOGL separate
        alloc = allocation_summary([isa, invest], include_cash=False)
        self.assertEqual(alloc["status"], "ready")
        goog_slices = [r for r in alloc["holdings"] if r.get("ticker") == "GOOG"]
        self.assertEqual(len(goog_slices), 1)
        self.assertEqual(goog_slices[0]["value"], Decimal("480"))
        googl_slices = [r for r in alloc["holdings"] if r.get("ticker") == "GOOGL"]
        self.assertEqual(len(googl_slices), 1)
        self.assertEqual(googl_slices[0]["value"], Decimal("100"))
