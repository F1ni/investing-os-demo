"""Versioned restricted knowledge for the local owner runtime."""

from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import sqlite3
import stat
import sys
from uuid import uuid4

from .paths import external_path


APPLICATION_ID = 0x494F534B
SCHEMA_VERSION = 1
MAX_QUERY_LIMIT = 50
PAYLOAD_FIELDS = {
    "profile": ("summary",),
    "preferences": ("summary",),
    "experience": ("level",),
    "goal": ("objective",),
    "horizon": ("timeframe",),
    "account-purpose": ("purpose",),
    "principle": ("statement",),
    "watchlist": ("status",),
    "thesis": ("rationale",),
    "decision": ("rationale",),
    "analysis-report": ("title", "artifact"),
}
SCHEMA = (
    """CREATE TABLE knowledge_record (
        id TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL, issuer TEXT
    )""",
    "CREATE INDEX knowledge_scope ON knowledge_record (scope, kind, issuer)",
    """CREATE TABLE knowledge_version (
        record_id TEXT NOT NULL REFERENCES knowledge_record, version INTEGER NOT NULL,
        effective_date TEXT NOT NULL, payload TEXT NOT NULL, approved_at TEXT NOT NULL,
        approval_method TEXT NOT NULL, proposal_sha256 TEXT NOT NULL,
        PRIMARY KEY (record_id, version)
    )""",
)
SCOPE = re.compile(r"owner|account:[a-z0-9][a-z0-9_-]{0,63}")
ISSUER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
RECORD_ID = re.compile(r"[a-f0-9]{32}")
ARTIFACT = re.compile(r"(?:[a-z0-9][a-z0-9_-]*/)*[a-z0-9][a-z0-9_-]*\.md")


def _json(data):
    return json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _filters(scope, kind, issuer, record_id):
    if not _matches(scope, SCOPE):
        raise ValueError("Choose the owner scope or an account scope with a local alias.")
    if not isinstance(kind, str) or kind not in PAYLOAD_FIELDS:
        raise ValueError("Choose a supported knowledge record type.")
    if issuer is not None and not _matches(issuer, ISSUER):
        raise ValueError("Choose a valid issuer identifier.")
    if record_id is not None and not _matches(record_id, RECORD_ID):
        raise ValueError("Choose a valid knowledge record ID.")


def _day(value):
    if isinstance(value, str):
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise ValueError("Use a calendar date in YYYY-MM-DD format.")


def _artifact_available(path, artifact):
    if not isinstance(artifact, str) or len(artifact) > 240 or not ARTIFACT.fullmatch(artifact):
        return False
    root = path.parent / "analysis"
    artifact_path = root.joinpath(*artifact.split("/"))
    try:
        relative_paths = (artifact_path, *artifact_path.parents)
        return (
            all(not entry.is_symlink() for entry in relative_paths if entry.is_relative_to(root))
            and artifact_path.resolve() == artifact_path
            and artifact_path.is_file()
        )
    except (OSError, RuntimeError):
        return False


def _draft(path, draft):
    required = {"scope", "kind", "effective_date", "payload"}
    if not isinstance(draft, dict) or not required <= draft.keys() <= required | {"issuer", "record_id"}:
        raise ValueError("Supply scope, kind, effective_date and payload, with an optional issuer or record ID.")
    scope, kind = draft["scope"], draft["kind"]
    issuer, record_id = draft.get("issuer"), draft.get("record_id")
    _filters(scope, kind, issuer, record_id)
    effective_date = _day(draft["effective_date"])
    if kind == "account-purpose" and not scope.startswith("account:"):
        raise ValueError("Account purposes require an account scope.")
    if kind in {"watchlist", "thesis"} and issuer is None:
        raise ValueError("Watchlist and thesis records require an issuer identifier.")

    payload = draft["payload"]
    required_fields = set(PAYLOAD_FIELDS[kind])
    if not isinstance(payload, dict) or not required_fields <= payload.keys() <= required_fields | {"notes"}:
        raise ValueError("Supply the supported payload fields for this knowledge record type.")
    if any(not isinstance(value, str) or not value.strip() or len(value) > 2000 for value in payload.values()):
        raise ValueError("Knowledge fields must contain 1 to 2,000 characters of text.")
    if kind == "analysis-report" and not _artifact_available(path, payload["artifact"]):
        raise ValueError("Choose an existing Markdown artifact inside the local analysis directory.")
    return {
        "scope": scope, "kind": kind, "issuer": issuer, "record_id": record_id,
        "effective_date": effective_date, "payload": dict(payload),
    }


def _verify_schema(database, *, create=False):
    application_id = database.execute("PRAGMA application_id").fetchone()[0]
    version = database.execute("PRAGMA user_version").fetchone()[0]
    if (application_id, version) == (APPLICATION_ID, SCHEMA_VERSION):
        return
    if create and (application_id, version) == (0, 0) and not database.execute(
        "SELECT 1 FROM sqlite_schema LIMIT 1"
    ).fetchone():
        for statement in SCHEMA:
            database.execute(statement)
        database.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        database.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return
    raise ValueError("File is not a supported knowledge database.")


def _check_file(path):
    try:
        metadata = path.stat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(metadata.st_mode) or (
        os.name == "posix" and (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077)
    ):
        raise ValueError("The knowledge database must be a regular file with owner-only access.")
    return True


@contextmanager
def _connect(path, *, write=False):
    if write:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
    if not _check_file(path):
        yield None
        return
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)) as database:
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA foreign_keys = ON")
        with database:
            database.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            _verify_schema(database, create=write)
            yield database


def _current(database, change):
    if database is None:
        return None
    return database.execute(
        """SELECT scope, kind, issuer, version, proposal_sha256 FROM knowledge_record
           JOIN knowledge_version ON record_id = id WHERE id = ?
           ORDER BY version DESC LIMIT 1""",
        (change["record_id"],),
    ).fetchone()


def prepare_knowledge(path, draft):
    """Validate a draft and bind it to its base version without saving it."""
    path = external_path(Path(path))
    change = _draft(path, draft)
    if change["record_id"] is None:
        change["record_id"] = uuid4().hex
        return {**change, "base_version": 0, "base_proposal_sha256": None}
    with _connect(path) as database:
        current = _current(database, change)
    if current is None or any(change[key] != current[key] for key in ("scope", "kind", "issuer")):
        raise ValueError("Knowledge record is unavailable for that scope, type and issuer.")
    return {
        **change, "base_version": current["version"], "base_proposal_sha256": current["proposal_sha256"],
    }


def _commit(path, change, digest):
    if digest != sha256(_json(change).encode()).hexdigest():
        raise ValueError("The approved proposal changed. Review a new proposal.")
    if change["kind"] == "analysis-report" and not _artifact_available(path, change["payload"]["artifact"]):
        raise ValueError("The analysis artifact is unavailable. Review a new proposal.")

    with _connect(path, write=True) as database:
        current = _current(database, change)
        base = change["base_version"]
        expected = (base, change["base_proposal_sha256"], change["scope"], change["kind"], change["issuer"])
        actual = (
            (current["version"], current["proposal_sha256"], current["scope"], current["kind"], current["issuer"])
            if current is not None else (0, None, change["scope"], change["kind"], change["issuer"])
        )
        if actual != expected:
            raise ValueError("The knowledge record changed. Review a new proposal.")
        if current is None:
            database.execute(
                "INSERT INTO knowledge_record VALUES (?, ?, ?, ?)",
                (change["record_id"], change["scope"], change["kind"], change["issuer"]),
            )
        approval = {
            "approved_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "approval_method": "local-terminal",
            "proposal_sha256": digest,
        }
        database.execute(
            "INSERT INTO knowledge_version VALUES (?, ?, ?, ?, ?, ?, ?)",
            (change["record_id"], base + 1, change["effective_date"], _json(change["payload"]),
             approval["approved_at"], approval["approval_method"], digest),
        )
    return {
        "status": "saved", "schema_version": SCHEMA_VERSION, "data_class": "restricted-private",
        "record_id": change["record_id"], "version": base + 1, **approval,
    }


def approve_knowledge(path, draft):
    """Show the exact mutation and require a fresh owner-terminal confirmation."""
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise ValueError("Knowledge changes require approval in an interactive owner terminal.")
    path = external_path(Path(path))
    change = prepare_knowledge(path, draft)
    digest = sha256(_json(change).encode()).hexdigest()
    confirmation = f"approve {token_hex(6)}"
    print(json.dumps(change, indent=2, sort_keys=True), file=sys.stderr)
    print(f"Type {confirmation} to save this version.", file=sys.stderr, flush=True)
    try:
        answer = input()
    except (EOFError, KeyboardInterrupt):
        answer = None
    if answer != confirmation:
        raise ValueError("Knowledge change was not approved.")
    return _commit(path, change, digest)


def query_knowledge(path, *, scope, kind, issuer=None, record_id=None, as_of=None, since=None,
                    history=False, limit=25):
    """Read a bounded type/scope, selecting the latest version in the date range by default."""
    path = external_path(Path(path))
    _filters(scope, kind, issuer, record_id)
    if as_of is not None:
        as_of = _day(as_of)
    if since is not None:
        since = _day(since)
    if since is not None and as_of is not None and since > as_of:
        raise ValueError("The start date must be on or before the end date.")
    if not isinstance(history, bool):
        raise ValueError("Choose whether to include historical versions.")
    if type(limit) is not int or not 1 <= limit <= MAX_QUERY_LIMIT:
        raise ValueError(f"Knowledge query limit must be from 1 to {MAX_QUERY_LIMIT}.")

    with _connect(path) as database:
        records = [] if database is None else _select_records(
            database, scope, kind, issuer, record_id, as_of, since, history, limit
        )
    has_more = len(records) > limit
    records = records[:limit]
    for record in records:
        record["payload"] = json.loads(record["payload"])
        if kind == "analysis-report":
            available = _artifact_available(path, record["payload"]["artifact"])
            record["artifact_status"] = "available" if available else "unavailable"
    return {
        "status": "ready" if records else "empty", "schema_version": SCHEMA_VERSION,
        "data_class": "restricted-private", "scope": scope, "kind": kind,
        "records": records, "has_more": has_more,
    }


def _select_records(database, scope, kind, issuer, record_id, as_of, since, history, limit):
    rows = database.execute(
        """WITH eligible AS (
               SELECT id AS record_id, kind, issuer, version, effective_date, payload,
                      approved_at, approval_method, proposal_sha256,
                      ROW_NUMBER() OVER (PARTITION BY id ORDER BY version DESC) AS rank
               FROM knowledge_record JOIN knowledge_version ON record_id = id
               WHERE scope = ? AND kind = ? AND (? IS NULL OR issuer = ?)
                 AND (? IS NULL OR id = ?) AND (? IS NULL OR effective_date <= ?)
                 AND (? IS NULL OR effective_date >= ?)
           )
           SELECT record_id, kind, issuer, version, effective_date, payload, approved_at,
                  approval_method, proposal_sha256
           FROM eligible WHERE ? OR rank = 1
           ORDER BY effective_date DESC, approved_at DESC, record_id, version DESC LIMIT ?""",
        (scope, kind, issuer, issuer, record_id, record_id, as_of, as_of, since, since, history, limit + 1),
    )
    return [dict(row) for row in rows]
