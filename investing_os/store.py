"""Store and reconcile complete synthetic snapshots in SQLite."""

from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal, localcontext
import sqlite3

from .fixture import fixture_digest

APPLICATION_ID = 0x494F5331
SCHEMA_VERSION = 2
SCHEMA = """
CREATE TABLE snapshot (
    revision INTEGER PRIMARY KEY, as_of TEXT NOT NULL, digest TEXT NOT NULL, imported_at TEXT NOT NULL
);
CREATE TABLE account (
    revision INTEGER NOT NULL REFERENCES snapshot, id TEXT NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY (revision, id)
);
CREATE TABLE instrument (
    revision INTEGER NOT NULL REFERENCES snapshot, id TEXT NOT NULL, name TEXT NOT NULL,
    quote_currency TEXT NOT NULL, PRIMARY KEY (revision, id)
);
CREATE TABLE event (
    revision INTEGER NOT NULL, account_id TEXT NOT NULL, id TEXT NOT NULL, date TEXT NOT NULL,
    kind TEXT NOT NULL, cash_currency TEXT NOT NULL, cash TEXT NOT NULL,
    instrument_id TEXT, quantity TEXT, transfer_id TEXT,
    PRIMARY KEY (revision, account_id, id),
    FOREIGN KEY (revision, account_id) REFERENCES account,
    FOREIGN KEY (revision, instrument_id) REFERENCES instrument
);
CREATE TABLE cash_observation (
    revision INTEGER NOT NULL, account_id TEXT NOT NULL, currency TEXT NOT NULL, amount TEXT NOT NULL,
    PRIMARY KEY (revision, account_id, currency),
    FOREIGN KEY (revision, account_id) REFERENCES account
);
CREATE TABLE position_observation (
    revision INTEGER NOT NULL, account_id TEXT NOT NULL, instrument_id TEXT NOT NULL,
    quantity TEXT NOT NULL, PRIMARY KEY (revision, account_id, instrument_id),
    FOREIGN KEY (revision, account_id) REFERENCES account,
    FOREIGN KEY (revision, instrument_id) REFERENCES instrument
);
CREATE TABLE price (
    revision INTEGER NOT NULL, instrument_id TEXT NOT NULL, quote TEXT NOT NULL,
    PRIMARY KEY (revision, instrument_id),
    FOREIGN KEY (revision, instrument_id) REFERENCES instrument
);
CREATE TABLE fx_rate (
    revision INTEGER NOT NULL REFERENCES snapshot, currency TEXT NOT NULL, gbp_per_unit TEXT NOT NULL,
    PRIMARY KEY (revision, currency)
);
"""
MIGRATION_2 = (
    "ALTER TABLE event ADD COLUMN sequence INTEGER",
    "ALTER TABLE event ADD COLUMN related_trade_id TEXT",
    """CREATE TABLE dated_fx_rate (
        revision INTEGER NOT NULL REFERENCES snapshot, date TEXT NOT NULL, currency TEXT NOT NULL,
        gbp_per_unit TEXT NOT NULL, PRIMARY KEY (revision, date, currency)
    )""",
)


class ReconciliationFailed(ValueError):
    def __init__(self, result):
        super().__init__("Cash or positions differ from the independent fixture observations.")
        self.result = result


def configure(database):
    database.execute("PRAGMA foreign_keys = ON")
    database.row_factory = sqlite3.Row


def verify_schema(database, *, create=False):
    application_id = database.execute("PRAGMA application_id").fetchone()[0]
    version = database.execute("PRAGMA user_version").fetchone()[0]
    if (application_id, version) == (APPLICATION_ID, SCHEMA_VERSION):
        return
    if not create and (application_id, version) == (APPLICATION_ID, 1):
        return
    if create and application_id == 0 and version == 0:
        if database.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise ValueError("File is not a supported Investing OS synthetic database.")
        for statement in SCHEMA.strip().rstrip(";").split(";"):
            database.execute(statement)
        database.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    elif not (create and (application_id, version) == (APPLICATION_ID, 1)):
        raise ValueError("File is not a supported Investing OS synthetic database.")
    for statement in MIGRATION_2:
        database.execute(statement)
    database.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def latest_snapshot(database):
    return database.execute("SELECT * FROM snapshot ORDER BY revision DESC LIMIT 1").fetchone()


def insert_fixture(database, fixture, digest):
    revision = fixture["revision"]
    database.execute(
        "INSERT INTO snapshot VALUES (?, ?, ?, ?)",
        (revision, fixture["as_of"], digest, datetime.now(UTC).isoformat(timespec="seconds")),
    )
    database.executemany(
        "INSERT INTO account VALUES (?, ?, ?)",
        ((revision, key, label) for key, label in fixture["accounts"].items()),
    )
    database.executemany(
        "INSERT INTO instrument VALUES (?, ?, ?, ?)",
        ((revision, key, instrument["name"], instrument["currency"])
         for key, instrument in fixture["instruments"].items()),
    )
    database.executemany(
        """INSERT INTO event (revision, account_id, id, date, kind, cash_currency, cash,
            instrument_id, quantity, transfer_id, sequence, related_trade_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ((revision, event["account"], event["id"], event["date"], event["kind"],
          event["currency"], event["cash"], event.get("instrument"),
          event.get("quantity"), event.get("transfer"), event.get("sequence"), event.get("related_trade_id"))
         for event in fixture["events"]),
    )
    for account, observation in fixture["observations"].items():
        database.executemany(
            "INSERT INTO cash_observation VALUES (?, ?, ?, ?)",
            ((revision, account, currency, cash) for currency, cash in observation["cash"].items()),
        )
        database.executemany(
            "INSERT INTO position_observation VALUES (?, ?, ?, ?)",
            ((revision, account, instrument, quantity)
             for instrument, quantity in observation["positions"].items()),
        )
    database.executemany(
        "INSERT INTO price VALUES (?, ?, ?)",
        ((revision, instrument, quote) for instrument, quote in fixture["prices"].items()),
    )
    database.executemany(
        "INSERT INTO fx_rate VALUES (?, ?, ?)",
        ((revision, currency, rate) for currency, rate in fixture["gbp_per_currency"].items()),
    )
    database.executemany(
        "INSERT INTO dated_fx_rate VALUES (?, ?, ?, ?)",
        ((revision, day, currency, rate)
         for day, rates in fixture.get("dated_fx", {}).items() for currency, rate in rates.items()),
    )


def compare(calculated, observed, dimension):
    entries = []
    for key in sorted(calculated.keys() | observed.keys()):
        actual = calculated.get(key, Decimal(0))
        expected = observed.get(key, Decimal(0))
        entries.append({
            dimension: key,
            "calculated": format(actual, "f"),
            "observed": format(expected, "f"),
            "matches": actual == expected,
        })
    return entries


def reconcile(database, snapshot):
    revision = snapshot["revision"]
    storage_version = database.execute("PRAGMA user_version").fetchone()[0]
    event_query = """
        SELECT cash_currency, cash, instrument_id, quantity, kind
        FROM event WHERE revision = ? AND account_id = ?
    """
    event_query += " ORDER BY date, COALESCE(sequence, 0), id" if storage_version >= 2 else " ORDER BY date, id"
    accounts = []
    total_events = 0
    for account in database.execute(
        "SELECT id, label FROM account WHERE revision = ? ORDER BY id", (revision,)
    ):
        scope = (revision, account["id"])
        posted_cash = defaultdict(Decimal)
        posted_positions = defaultdict(Decimal)
        count = 0
        with localcontext() as context:
            context.prec = 34
            for row in database.execute(event_query, scope):
                count += 1
                posted_cash[row["cash_currency"]] += Decimal(row["cash"])
                if row["kind"] == "split":
                    posted_positions[row["instrument_id"]] *= Decimal(row["quantity"])
                elif row["quantity"] is not None:
                    posted_positions[row["instrument_id"]] += Decimal(row["quantity"])
        observed_cash = {
            key: Decimal(value) for key, value in database.execute(
                "SELECT currency, amount FROM cash_observation WHERE revision = ? AND account_id = ?", scope
            )
        }
        observed_positions = {
            key: Decimal(value) for key, value in database.execute(
                "SELECT instrument_id, quantity FROM position_observation WHERE revision = ? AND account_id = ?", scope
            )
        }
        cash = compare(posted_cash, observed_cash, "currency")
        positions = compare(posted_positions, observed_positions, "instrument")
        accounts.append({
            "account": account["id"], "label": account["label"], "events": count,
            "cash": cash, "positions": positions,
            "reconciled": all(entry["matches"] for entry in cash + positions),
        })
        total_events += count
    return {
        "data_class": "synthetic", "schema_version": storage_version,
        "revision": revision, "as_of": snapshot["as_of"], "imported_at": snapshot["imported_at"],
        "events": total_events, "accounts": accounts,
        "reconciled": bool(accounts) and all(account["reconciled"] for account in accounts),
    }


def ingest(path, fixture):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as database, database:
        configure(database)
        database.execute("BEGIN IMMEDIATE")
        verify_schema(database, create=True)
        revision = fixture["revision"]
        digest = fixture_digest(fixture)
        snapshot = latest_snapshot(database)
        previous = database.execute("SELECT digest FROM snapshot WHERE revision = ?", (revision,)).fetchone()
        if previous is not None:
            if previous["digest"] != digest:
                raise ValueError("Fixture revision conflicts with the committed input.")
            return {"status": "unchanged", **reconcile(database, snapshot)}
        if snapshot and (revision < snapshot["revision"] or fixture["as_of"] < snapshot["as_of"]):
            raise ValueError("New snapshots must advance the revision and cannot move the as-of date back.")
        insert_fixture(database, fixture, digest)
        result = reconcile(database, latest_snapshot(database))
        if not result["reconciled"]:
            raise ReconciliationFailed(result)
        return {"status": "imported", **result}


def read_database(path):
    database = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        configure(database)
        verify_schema(database)
    except Exception:
        database.close()
        raise
    return database


def status(path):
    if not path.is_file() or path.stat().st_size == 0:
        return {"status": "empty", "data_class": "synthetic"}
    with closing(read_database(path)) as database:
        snapshot = latest_snapshot(database)
        if snapshot is None:
            return {"status": "empty", "data_class": "synthetic"}
        return {"status": "ready", **reconcile(database, snapshot)}


def backup(path, destination):
    with closing(read_database(path)) as database:
        # Reserve a fresh destination so backup cannot replace an existing file.
        with destination.open("xb"):
            pass
        try:
            with closing(sqlite3.connect(destination)) as copy:
                database.backup(copy)
                if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Backup integrity check failed.")
        except BaseException:
            destination.unlink()
            raise
    return {"status": "backed_up", "data_class": "synthetic"}
