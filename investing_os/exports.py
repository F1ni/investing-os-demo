"""Write scoped synthetic transaction extracts outside the checkout."""

import csv
import json

from .paths import external_path
from .portfolio import portfolio_summary

FIELDS = (
    "date", "account_id", "id", "sequence", "kind", "instrument_id", "quantity",
    "split_multiplier", "cash_currency", "cash", "cash_gbp", "gbp_per_unit", "fx_source",
    "transfer_id", "related_trade_id",
)
NUMERIC = {"quantity", "split_multiplier", "cash", "cash_gbp", "gbp_per_unit", "sequence"}


def csv_row(transaction):
    values = {}
    for field in FIELDS:
        value = transaction[field]
        if isinstance(value, str) and field not in NUMERIC and value.lstrip().startswith(("=", "+", "-", "@")):
            value = "'" + value
        values[field] = value
    return values


def export_transactions(database, destination, format_name, account=None, as_of=None):
    summary = portfolio_summary(database, account, as_of=as_of)
    if summary["status"] != "ready":
        raise ValueError("A reconciled snapshot is required to export transactions.")
    transactions = summary["transactions"]
    metadata = {
        "export_schema_version": 1,
        "data_class": summary["data_class"],
        "source": summary["freshness"]["source"],
        "status": summary["status"],
        "revision": summary["revision"],
        "as_of": summary["as_of"],
        "scope": account if account is not None else "combined",
        "method_version": summary["method_version"],
    }
    output = external_path(destination)
    with output.open("x", encoding="utf-8", newline="") as stream:
        try:
            if format_name == "json":
                stream.write(json.dumps({**metadata, "transactions": transactions}, indent=2) + "\n")
            else:
                writer = csv.DictWriter(stream, fieldnames=[*metadata, *FIELDS, "unavailable"])
                writer.writeheader()
                for transaction in transactions:
                    writer.writerow({
                        **metadata, **csv_row(transaction),
                        "unavailable": json.dumps(transaction["unavailable"], sort_keys=True),
                    })
        except Exception:
            stream.close()
            output.unlink()
            raise
    return {"status": "exported", "data_class": summary["data_class"], "format": format_name,
            "transactions": len(transactions), "revision": summary["revision"]}
