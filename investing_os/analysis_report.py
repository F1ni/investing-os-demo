"""Assemble a repeatable, non-advisory synthetic portfolio report."""

from .paths import external_path
from .performance import performance_summary
from .portfolio import portfolio_summary
from .risk import risk_summary

DEMO_WATCHLIST = (
    {"instrument_id": "sample-uk", "label": "Synthetic UK Equity", "currency": "GBP"},
    {"instrument_id": "sample-us", "label": "Synthetic US Equity", "currency": "USD"},
)


def format_gbp(value):
    return "Unavailable" if value is None else f"{value} GBP"


def analysis_summary(path, account=None, *, as_of=None):
    snapshot = portfolio_summary(path, account, as_of=as_of)
    if snapshot["status"] != "ready" or snapshot["data_class"] != "synthetic":
        return {"status": "unavailable", "schema_version": 1, "data_class": "synthetic"}
    risk = risk_summary(path, account, as_of=snapshot["as_of"])
    if risk["revision"] != snapshot["revision"]:
        return {"status": "unavailable", "schema_version": 1, "data_class": "synthetic"}
    performance = performance_summary(path, account, end=snapshot["as_of"])
    valuations = performance["valuations"]
    if not valuations or valuations[-1]["revision"] != snapshot["revision"]:
        return {"status": "unavailable", "schema_version": 1, "data_class": "synthetic"}
    return {
        "status": "ready", "schema_version": 1, "data_class": "synthetic",
        "source": "Committed synthetic snapshots", "scope": snapshot["scope"],
        "as_of": snapshot["as_of"], "revision": snapshot["revision"],
        "totals": snapshot["totals"], "performance_window": performance["window"],
        "performance_metrics": performance["metrics"], "concentration": risk["concentration"],
        "historical_risk": risk["historical_risk"],
    }


def export_analysis(path, destination, account=None, *, as_of=None):
    report = analysis_summary(path, account, as_of=as_of)
    if report["status"] != "ready":
        raise ValueError("A reconciled synthetic snapshot is required.")
    totals = report["totals"]
    gains = report["performance_metrics"]["investment_gain_gbp"]
    twr = report["performance_metrics"]["twr_pct"]
    start, end = (report["performance_window"][key] for key in ("start", "end"))
    scope = "All accounts" if account is None else report["scope"]["account_id"]
    value_lines = [
        ("Portfolio value", format_gbp(totals["total_value_gbp"])),
        ("Cash", format_gbp(totals["cash_gbp"])),
        ("Holdings", format_gbp(totals["holdings_gbp"])),
        ("Economic realised gain", format_gbp(totals["realised_gain_gbp"])),
        ("Economic unrealised gain", format_gbp(totals["unrealised_gain_gbp"])),
    ]
    content = [
        "# Synthetic portfolio review", "",
        f"Scope **{scope}** · snapshot **{report['as_of']}** · revision **{report['revision']}**.", "",
        "Source is the committed synthetic portfolio ledger and snapshot observations. "
        "Values describe fixture data and support education.", "",
        "## Portfolio value", "", "| Measure | Result |", "| --- | --- |",
        *(f"| {label} | {value} |" for label, value in value_lines), "",
        "## Investment performance", "", f"Available history is {start} to {end}.",
        f"Investment gain after cash flows is {format_gbp(gains['value'])}.",
        f"Time-weighted return is {twr['value'] + '%' if twr['value'] is not None else 'unavailable'}.",
        "Where external flows occur, the linked return assumes end-of-day timing. "
        "Saved valuation dates limit drawdown and historical risk coverage.", "",
        "## Interpretation", "",
        "Deposits can increase the balance without generating an investment gain. "
        "Current GBP value uses closing FX, while cost basis can require earlier transaction-date FX.",
        "Historical measures and hypotheticals describe the supplied data. Investment decisions remain with the user.", "",
    ]
    with external_path(destination).open("x", encoding="utf-8", newline="\n") as file:
        file.write("\n".join(content))
    return {"status": "exported", "data_class": "synthetic", "revision": report["revision"], "as_of": report["as_of"]}
