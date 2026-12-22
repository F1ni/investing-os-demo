"""Evidence-backed display identities for Trading 212 securities."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Listing:
    name: str
    ticker: str
    isin: str
    issuer: str
    exchange: str
    currency: str
    asset_type: str
    sector: str | None
    industry: str | None
    headquarters: str | None
    sources: tuple[str, ...]


ALPHABET_REPORT = "https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm"
ALPHABET_C_ID = "https://www.sec.gov/Archives/edgar/data/1408970/000094040026046222/xslFormNPORT-P_X01/primary_doc.xml"
ALPHABET_A_ID = "https://www.sec.gov/Archives/edgar/data/836267/000200032426006745/xslFormNPORT-P_X01/primary_doc.xml"
BROADCOM_REPORT = "https://www.sec.gov/Archives/edgar/data/1730168/000173016825000121/avgo-20251102.htm"
BROADCOM_ID = "https://www.sec.gov/Archives/edgar/data/1363526/000136352626000116/primary_doc.xml"
APPLE_REPORT = "https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/aapl-20250927.htm"
MICROSOFT_REPORT = "https://www.microsoft.com/investor/reports/ar25/"
APPLE_MICROSOFT_IDS = "https://www.sec.gov/Archives/edgar/data/756913/000114554923033476/primary_doc.xml"
GRAB_REPORT = "https://www.sec.gov/Archives/edgar/data/1855612/000185561226000020/ck0001855612-20251231.htm"
GRAB_MERGER = "https://classic.nasdaqtrader.com/TraderNews.aspx?id=ECA2021-267"
ROCKET_LAB_REPORT = "https://www.sec.gov/Archives/edgar/data/1819994/000181999426000074/rklb-20260930.htm"
ROCKET_LAB_REORGANISATION = "https://www.sec.gov/Archives/edgar/data/1819994/000162828025027473/rklb-20250523.htm"
VECTOR_MERGER = "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2021-176"
VWRP_FACTS = "https://www.vanguard.co.uk/content/dam/intl/europe/documents/en/ED_global-equities-unpacked-eu-uk-en-pro.pdf#page=10"
VWRP_LISTING = "https://www.trading212.com/trading-instruments/invest/VWRP.GB"

CURRENT_LISTINGS = {
    "AAPL_US_EQ": Listing(
        "Apple Inc.", "AAPL", "US0378331005", "apple",
        "Nasdaq", "USD", "Equity", "Information technology", "Consumer hardware and services", "United States",
        (APPLE_REPORT, APPLE_MICROSOFT_IDS),
    ),
    "GOOG_US_EQ": Listing(
        "Alphabet Inc. Class C", "GOOG", "US02079K1079", "alphabet",
        "Nasdaq", "USD", "Equity", "Communication services", "Internet services", "United States",
        (ALPHABET_REPORT, ALPHABET_C_ID),
    ),
    "GOOGL_US_EQ": Listing(
        "Alphabet Inc. Class A", "GOOGL", "US02079K3059", "alphabet",
        "Nasdaq", "USD", "Equity", "Communication services", "Internet services", "United States",
        (ALPHABET_REPORT, ALPHABET_A_ID),
    ),
    "AVGO_US_EQ": Listing(
        "Broadcom Inc.", "AVGO", "US11135F1012", "broadcom",
        "Nasdaq", "USD", "Equity", "Information technology", "Semiconductors and infrastructure software", "United States",
        (BROADCOM_REPORT, BROADCOM_ID),
    ),
    "GRAB_US_EQ": Listing(
        "Grab Holdings Limited", "GRAB", "KYG4124C1096", "grab-holdings",
        "Nasdaq", "USD", "Equity", None, "Mobility, deliveries and financial services", "Singapore",
        (GRAB_REPORT, GRAB_MERGER),
    ),
    "MSFT_US_EQ": Listing(
        "Microsoft Corporation", "MSFT", "US5949181045", "microsoft",
        "Nasdaq", "USD", "Equity", "Information technology", "Software and cloud services", "United States",
        (MICROSOFT_REPORT, APPLE_MICROSOFT_IDS),
    ),
    "RKLB_US_EQ": Listing(
        "Rocket Lab Corporation", "RKLB", "US7731211089", "rocket-lab",
        "Nasdaq", "USD", "Equity", "Industrials", "Space launch and systems", "United States",
        (ROCKET_LAB_REPORT, ROCKET_LAB_REORGANISATION),
    ),
    "VWRP_UK_EQ": Listing(
        "Vanguard FTSE All-World UCITS ETF (Acc)", "VWRP", "IE00BK5BQT80", "vanguard-ftse-all-world-ucits-etf",
        "London Stock Exchange", "GBP", "ETF", None, None, None,
        (VWRP_FACTS, VWRP_LISTING),
    ),
}


LEGACY_LISTINGS = {
    ("AGC_US_EQ", "KYG0370L1086"): (
        "Altimeter Growth Corp.", "AGC", "GRAB_US_EQ", "2021-12-02", GRAB_MERGER,
    ),
    ("VACQ_US_EQ", "KYG9442R1267"): (
        "Vector Acquisition Corporation", "VACQ", "RKLB_US_EQ", "2021-08-25", VECTOR_MERGER,
    ),
    ("RKLB_US_EQ", "US7731221062"): (
        "Rocket Lab USA, Inc.", "RKLB", "RKLB_US_EQ", "2025-05-23", ROCKET_LAB_REORGANISATION,
    ),
}


def describe_listing(record):
    """Keep the observed security distinct from a verified successor.

    Match the broker alias, exact share-class ISIN and quote currency together.
    A chart or ledger must still use the original listing ID and value basis.
    """
    alias = record.get("ticker")
    if not alias:
        return None
    isin = record.get("isin")
    currency = record.get("quote_currency")
    candidate = CURRENT_LISTINGS.get(alias)
    if candidate and (candidate.isin, candidate.currency) == (isin, currency):
        return {
            "status": "verified", "name": candidate.name, "ticker": candidate.ticker,
            "listing": candidate, "successor": None,
        }
    historical = LEGACY_LISTINGS.get((alias, isin))
    if historical and currency == "USD":
        name, ticker, successor, effective_date, source = historical
        return {
            "status": "historical", "name": name, "ticker": ticker, "listing": None,
            "successor": CURRENT_LISTINGS[successor], "effective_date": effective_date, "source": source,
        }
    broker_name = record.get("name")
    return {
        "status": "unresolved", "name": broker_name or alias, "ticker": alias,
        "listing": None, "successor": None,
    }
