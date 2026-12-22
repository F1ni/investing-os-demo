"""Bounded attempt history for the synthetic mock broker."""

from contextlib import closing
import json
import sqlite3

from .paths import external_path

APPLICATION_ID = 0x494F534A
VERSION = 1
RETAINED_ATTEMPTS = 100
SCHEMA = """
CREATE TABLE attempt (
    id INTEGER PRIMARY KEY,
    history INTEGER NOT NULL CHECK(history IN (0, 1)),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    finish_order INTEGER,
    status TEXT NOT NULL CHECK(status IN ('running', 'imported', 'unchanged', 'rejected', 'error')),
    code TEXT,
    accounts TEXT
)
"""
LAST_SUCCESS = """
SELECT id, finished_at FROM attempt
WHERE status IN ('imported', 'unchanged')
ORDER BY finish_order DESC LIMIT 1
"""


def journal_path(path):
    journal = path.with_suffix(".sync.sqlite3")
    if journal.is_symlink():
        raise ValueError("Unsupported synthetic sync journal path.")
    return external_path(journal)


def connect(journal, mode):
    connection = sqlite3.connect(journal.as_uri() + f"?mode={mode}", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def schema_identity(database):
    return (
        database.execute("PRAGMA application_id").fetchone()[0],
        database.execute("PRAGMA user_version").fetchone()[0],
    )


def check_schema(database, *, create=False):
    identity = schema_identity(database)
    if identity == (APPLICATION_ID, VERSION):
        return
    if not create or identity != (0, 0) or database.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        raise ValueError("Unsupported synthetic sync journal.")
    database.execute(SCHEMA)
    database.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    database.execute(f"PRAGMA user_version = {VERSION}")


def start_attempt(path, history, started_at):
    journal = journal_path(path)
    journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(connect(journal, "rwc")) as database, database:
        database.execute("BEGIN IMMEDIATE")
        check_schema(database, create=True)
        cursor = database.execute(
            "INSERT INTO attempt (history, started_at, status) VALUES (?, ?, 'running')",
            (history, started_at),
        )
        return cursor.lastrowid


def prune_attempts(database):
    database.execute(
        f"""DELETE FROM attempt
            WHERE finished_at IS NOT NULL
            AND id NOT IN (SELECT id FROM attempt WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT ?)
            AND id IS NOT (SELECT id FROM ({LAST_SUCCESS}))""",
        (RETAINED_ATTEMPTS,),
    )


def finish_attempt(path, attempt_id, finished_at, outcome):
    with closing(connect(journal_path(path), "rw")) as database, database:
        database.execute("BEGIN IMMEDIATE")
        check_schema(database)
        cursor = database.execute(
            """UPDATE attempt
               SET finished_at = ?, finish_order = (SELECT coalesce(max(finish_order), 0) + 1 FROM attempt),
                   status = ?, code = ?, accounts = ?
               WHERE id = ? AND status = 'running'""",
            (finished_at, outcome["status"], outcome.get("code"), json.dumps(outcome["accounts"]), attempt_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("Synthetic sync attempt is unavailable.")
        prune_attempts(database)


def attempt_view(row):
    view = {
        "id": row["id"], "history": bool(row["history"]), "started_at": row["started_at"],
        "finished_at": row["finished_at"], "status": row["status"],
        "accounts": json.loads(row["accounts"]) if row["accounts"] is not None else [],
    }
    if row["code"]:
        view["code"] = row["code"]
    return view


def journal_state(path):
    empty = {"latest_attempt": None, "last_success_at": None}
    journal = journal_path(path)
    if not journal.exists():
        return empty
    with closing(connect(journal, "ro")) as database:
        database.execute("BEGIN")
        check_schema(database)
        latest = database.execute("SELECT * FROM attempt ORDER BY id DESC LIMIT 1").fetchone()
        last_success = database.execute(LAST_SUCCESS).fetchone()
    return {
        "latest_attempt": attempt_view(latest) if latest is not None else None,
        "last_success_at": last_success["finished_at"] if last_success is not None else None,
    }
