"""Verify exact identities and the boundaries of historical display aliases."""

import unittest

from investing_os.instruments import describe_listing


class InstrumentIdentityTests(unittest.TestCase):
    def test_exact_listing_and_share_class(self):
        record = {"ticker": "GOOG_US_EQ", "isin": "US02079K1079", "quote_currency": "USD", "listing_id": "saved"}
        info = describe_listing(record)
        self.assertEqual((info["status"], info["ticker"]), ("verified", "GOOG"))
        self.assertEqual((info["listing"].issuer, info["listing"].exchange), ("alphabet", "Nasdaq"))
        self.assertEqual(record["listing_id"], "saved")
        for change in ({"isin": "US02079K3059"}, {"quote_currency": "GBP"}, {"ticker": "GOOG"}):
            with self.subTest(change=change):
                unresolved = describe_listing({**record, **change})
                self.assertEqual(unresolved["status"], "unresolved")
                self.assertIsNone(unresolved["listing"])

    def test_spac_and_holding_company_transitions_preserve_historical_security(self):
        cases = (
            ("AGC_US_EQ", "KYG0370L1086", "AGC", "GRAB"),
            ("VACQ_US_EQ", "KYG9442R1267", "VACQ", "RKLB"),
            ("RKLB_US_EQ", "US7731221062", "RKLB", "RKLB"),
        )
        for alias, isin, old_ticker, successor_ticker in cases:
            with self.subTest(alias=alias):
                resolved = describe_listing({"ticker": alias, "isin": isin, "quote_currency": "USD"})
                self.assertEqual((resolved["status"], resolved["ticker"]), ("historical", old_ticker))
                self.assertIsNone(resolved["listing"])
                self.assertEqual(resolved["successor"].ticker, successor_ticker)

    def test_evidence_backed_equity_and_fund_classifications(self):
        for ticker, isin, currency, issuer, asset_type, sector, headquarters in (
            ("AAPL_US_EQ", "US0378331005", "USD", "apple", "Equity", "Information technology", "United States"),
            ("MSFT_US_EQ", "US5949181045", "USD", "microsoft", "Equity", "Information technology", "United States"),
            ("VWRP_UK_EQ", "IE00BK5BQT80", "GBP", "vanguard-ftse-all-world-ucits-etf", "ETF", None, None),
        ):
            with self.subTest(ticker=ticker):
                record = {"ticker": ticker, "isin": isin, "quote_currency": currency}
                identity = describe_listing(record)
                self.assertEqual(identity["status"], "verified")
                listing = identity["listing"]
                self.assertEqual((listing.issuer, listing.asset_type, listing.sector, listing.headquarters),
                                 (issuer, asset_type, sector, headquarters))
                self.assertTrue(listing.sources)
                self.assertEqual(describe_listing({**record, "isin": None})["status"], "unresolved")
        self.assertEqual(describe_listing({
            "ticker": "VWRP_UK_EQ", "isin": "IE00BK5BQT80", "quote_currency": "GBp",
        })["status"], "unresolved")

    def test_unrecognised_instruments_and_cash(self):
        info = describe_listing({"ticker": "OTHER_US_EQ", "name": "Broker Name"})
        self.assertEqual((info["status"], info["name"], info["ticker"]),
                         ("unresolved", "Broker Name", "OTHER_US_EQ"))
        self.assertIsNone(describe_listing({"kind": "DEPOSIT"}))
