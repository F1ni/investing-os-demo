"""Store private account settings, reconciled observations and resumable sync metadata."""

from contextlib import contextmanager, closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import mkstemp
from uuid import uuid4

from .paths import external_path

APPLICATION_ID = 0x494F534C
SCHEMA_VERSION = 2
VIEW_SCHEMA_VERSION = 1
ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
BROKER_IDENTITY = re.compile(r"[0-9a-f]{64}")
STREAMS = ("orders", "dividends", "transactions")
UNSET = object()

SCHEMA = (
    """CREATE TABLE account (
        id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        connected INTEGER NOT NULL DEFAULT 1 CHECK(connected IN (0, 1)),
        refresh_minutes INTEGER CHECK(refresh_minutes BETWEEN 5 AND 1440),
        status TEXT NOT NULL DEFAULT 'idle',
        last_attempt_at TEXT,
        last_success_at TEXT,
        error_code TEXT,
        run_token TEXT,
        request_seq INTEGER NOT NULL DEFAULT 0,
        handled_seq INTEGER NOT NULL DEFAULT 0,
        broker_identity TEXT UNIQUE
    )""",
    """CREATE TABLE snapshot (
        account_id TEXT NOT NULL REFERENCES account(id),
        revision INTEGER NOT NULL,
        observed_at TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY(account_id, revision)
    ) STRICT""",
    """CREATE TABLE event_version (
        account_id TEXT NOT NULL,
        stream TEXT NOT NULL,
        source_key TEXT NOT NULL,
        revision INTEGER NOT NULL,
        occurred_at TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY(account_id, stream, source_key, revision),
        FOREIGN KEY(account_id, revision) REFERENCES snapshot(account_id, revision)
    ) STRICT""",
    """CREATE TABLE checkpoint (
        account_id TEXT NOT NULL REFERENCES account(id),
        stream TEXT NOT NULL,
        revision INTEGER NOT NULL,
        latest TEXT,
        requested_start TEXT,
        PRIMARY KEY(account_id, stream),
        FOREIGN KEY(account_id, revision) REFERENCES snapshot(account_id, revision)
    ) STRICT""",
)

ONBOARDING_MIGRATION = (
    """ALTER TABLE account ADD COLUMN expected_broker_account_id INTEGER
       CHECK (expected_broker_account_id IS NULL OR
              (typeof(expected_broker_account_id) = 'integer' AND expected_broker_account_id > 0))""",
    """CREATE UNIQUE INDEX account_expected_broker_id ON account(expected_broker_account_id)
       WHERE expected_broker_account_id IS NOT NULL""",
    """ALTER TABLE account ADD COLUMN live_enabled INTEGER NOT NULL DEFAULT 0
       CHECK (live_enabled = 0 OR
              (live_enabled = 1 AND connected = 1 AND expected_broker_account_id IS NOT NULL))""",
    """ALTER TABLE account ADD COLUMN scheduled_enabled INTEGER NOT NULL DEFAULT 0
       CHECK (scheduled_enabled = 0 OR
              (scheduled_enabled = 1 AND live_enabled = 1 AND refresh_minutes IS NOT NULL))""",
)


class AccountStoreError(ValueError):
    """A safe, categorical owner-runtime error."""


def utc_now():
    return datetime.now(UTC)


def utc_stamp(when):
    if when.utcoffset() is None:
        raise AccountStoreError("timestamp_requires_timezone")
    return when.astimezone(UTC).isoformat(timespec="microseconds")


def timestamp_filter(as_of):
    if as_of is None:
        return None
    try:
        cutoff = datetime.fromisoformat(as_of)
        if len(as_of) == 10:
            cutoff = cutoff.replace(hour=23, minute=59, second=59, microsecond=999999, tzinfo=UTC)
        return utc_stamp(cutoff)
    except (OverflowError, TypeError, ValueError):
        raise AccountStoreError("invalid_snapshot_date") from None


def exact_sum(values):
    with localcontext() as context:
        context.prec = 256
        return sum((Decimal(value) for value in values), Decimal(0))


def encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def checked_path(path):
    path = Path(path).expanduser()
    if path.is_symlink() or path.is_junction():
        raise AccountStoreError("private_path_link")
    return external_path(path)


def checked_account_id(account_id):
    if not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id):
        raise AccountStoreError("invalid_account_id")
    return account_id


def checked_name(display_name):
    if isinstance(display_name, str):
        display_name = display_name.strip()
        if 1 <= len(display_name) <= 80 and display_name.isprintable():
            return display_name
    raise AccountStoreError("invalid_display_name")


def checked_minutes(refresh_minutes):
    if refresh_minutes is not None and (type(refresh_minutes) is not int or not 5 <= refresh_minutes <= 1440):
        raise AccountStoreError("invalid_refresh_interval")
    return refresh_minutes


def checked_limit(limit):
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise AccountStoreError("invalid_result_limit")
    return limit


def checked_revision(revision):
    if revision is not None and (type(revision) is not int or not 1 <= revision < 2**63):
        raise AccountStoreError("invalid_snapshot_revision")
    return revision


def provision_file(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(descriptor)


def verify_runtime_file(path):
    if os.name != "nt":
        details = path.stat()
        if details.st_uid != os.getuid() or details.st_mode & 0o077:
            raise AccountStoreError("private_database_requires_owner_permissions")


def account_view(row):
    connected = bool(row["connected"])
    has_activation = "live_enabled" in row.keys()
    return {
        "id": row["id"], "display_name": row["display_name"], "connected": connected,
        "refresh_minutes": row["refresh_minutes"],
        "live_enabled": has_activation and bool(row["live_enabled"]),
        "scheduled_enabled": has_activation and bool(row["scheduled_enabled"]),
        "status": row["status"] if connected else "disconnected",
        "last_attempt_at": row["last_attempt_at"], "last_success_at": row["last_success_at"],
        "error_code": row["error_code"], "pending_refresh": connected and row["request_seq"] > row["handled_seq"],
    }


def snapshot_view(row):
    return {"revision": row["revision"], "observed_at": row["observed_at"], **json.loads(row["payload"])}


def account_row(database, account_id):
    row = database.execute("SELECT * FROM account WHERE id = ?", (checked_account_id(account_id),)).fetchone()
    if row is None:
        raise AccountStoreError("account_not_found")
    return row


def check_broker_binding(database, row, identity):
    if identity is not None and (not isinstance(identity, str) or not BROKER_IDENTITY.fullmatch(identity)):
        raise AccountStoreError("broker_identity_invalid")
    existing = row["broker_identity"]
    if existing is not None and identity != existing:
        raise AccountStoreError("broker_identity_changed")
    if identity and database.execute(
        "SELECT 1 FROM account WHERE broker_identity = ? AND id <> ?", (identity, row["id"]),
    ).fetchone():
        raise AccountStoreError("broker_account_already_configured")


def live_broker_id(row, unattended):
    if "live_enabled" not in row.keys() or not row["connected"] or not row["live_enabled"]:
        raise AccountStoreError("live_not_authorized")
    if unattended and not row["scheduled_enabled"]:
        raise AccountStoreError("scheduled_refresh_not_authorized")
    return row["expected_broker_account_id"]


def compatible_schema(database, *, create=False, migrate=False):
    identity = (database.execute("PRAGMA application_id").fetchone()[0],
                database.execute("PRAGMA user_version").fetchone()[0])
    if identity == (APPLICATION_ID, SCHEMA_VERSION):
        return
    if identity == (APPLICATION_ID, 1):
        if not migrate:
            return
    elif create and identity == (0, 0) and not database.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        for statement in SCHEMA:
            database.execute(statement)
        database.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    else:
        raise AccountStoreError("unsupported_private_database")
    for statement in ONBOARDING_MIGRATION:
        database.execute(statement)
    database.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def pending(row):
    return row["request_seq"] > row["handled_seq"]


def is_due(row, now):
    interval = row["refresh_minutes"]
    last = row["last_attempt_at"]
    return interval is not None and (
        last is None or datetime.fromisoformat(last) + timedelta(minutes=interval) <= now
    )


def lock_file(descriptor):
    if os.name == "nt":
        from msvcrt import LK_NBLCK, locking
        locking(descriptor, LK_NBLCK, 1)
    else:
        from fcntl import LOCK_EX, LOCK_NB, flock
        flock(descriptor, LOCK_EX | LOCK_NB)


class LiveStore:
    """A private database with no dependency on broker credentials or the fixture runtime."""

    def __init__(self, path):
        self.path = checked_path(path)

    @contextmanager
    def _database(self, *, write=False, create=False):
        try:
            if create and not self.path.exists():
                try:
                    provision_file(self.path)
                except FileExistsError:
                    pass
            verify_runtime_file(self.path)
            mode = "rw" if write else "ro"
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)) as database, database:
                database.row_factory = sqlite3.Row
                database.execute("PRAGMA foreign_keys = ON")
                database.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                compatible_schema(database, create=create, migrate=write)
                yield database
        except (OSError, sqlite3.Error):
            raise AccountStoreError("private_database_unavailable") from None

    def list_accounts(self, *, include_disconnected=True):
        if not self.path.exists():
            return []
        with self._database() as database:
            rows = database.execute(
                """SELECT * FROM account WHERE connected = 1 OR ?
                   ORDER BY display_name COLLATE NOCASE, id""", (bool(include_disconnected),),
            )
            return [account_view(row) for row in rows]

    def get_account(self, account_id):
        checked_account_id(account_id)
        if not self.path.exists():
            raise AccountStoreError("account_not_found")
        with self._database() as database:
            return account_view(account_row(database, account_id))

    def verify_broker_identity(self, account_id, identity, *, unattended=False, run_token=None):
        """Recheck the current live permission and binding immediately before each broker request."""
        from .trading212 import broker_identity_digest

        with self._database() as database:
            row = account_row(database, account_id)
            expected = live_broker_id(row, unattended)
            if run_token is not None and row["run_token"] != run_token:
                raise AccountStoreError("refresh_attempt_changed")
            if identity != broker_identity_digest(expected):
                raise AccountStoreError("broker_identity_changed")
            check_broker_binding(database, row, identity)

    def activate_account(self, account_id, broker_account_id, *, reconnect=False, configure_credentials=None,
                         initial_setup=False):
        """Pin an explicitly approved broker account to its local slot without making a request."""
        with self._database(write=True) as database:
            row = account_row(database, account_id)
            if initial_setup and row["live_enabled"] and row["last_success_at"]:
                raise AccountStoreError("portfolio_already_active")
            self._activate(database, row, broker_account_id, reconnect=reconnect)
            if configure_credentials is not None:
                configure_credentials()
            return account_view(account_row(database, account_id))

    @staticmethod
    def _activate(database, row, broker_account_id, *, reconnect=False):
        from .trading212 import broker_identity_digest

        if not row["connected"] and not reconnect:
            raise AccountStoreError("account_disconnected")
        existing_id = row["expected_broker_account_id"]
        if reconnect and broker_account_id is None:
            broker_account_id = existing_id
        try:
            identity = broker_identity_digest(broker_account_id)
        except ValueError:
            raise AccountStoreError("broker_identity_invalid") from None
        if existing_id is not None and existing_id != broker_account_id:
            raise AccountStoreError("broker_identity_changed")
        check_broker_binding(database, row, identity)
        database.execute(
            """UPDATE account SET connected = 1, live_enabled = 1, expected_broker_account_id = ?,
               broker_identity = ? WHERE id = ?""", (broker_account_id, identity, row["id"]),
        )

    def deactivate_account(self, account_id):
        with self._database(write=True) as database:
            row = account_row(database, account_id)
            self._disable_live(database, account_id, connected=bool(row["connected"]))
            return account_view(account_row(database, account_id))

    def delete_account(self, account_id, *, expected_name, remove_credentials):
        """Fence refresh and remove one explicitly confirmed account and its history."""
        with self.account_lock(account_id) as locked:
            if not locked:
                raise AccountStoreError("refresh_in_progress")
            with self._database(write=True) as database:
                row = account_row(database, account_id)
                if row["display_name"] != expected_name:
                    raise AccountStoreError("account_changed")
                self._disable_live(database, account_id, connected=False)
            with self._database(write=True) as database:
                row = account_row(database, account_id)
                if row["connected"] or row["display_name"] != expected_name:
                    raise AccountStoreError("account_changed")
                remove_credentials()
                database.execute("PRAGMA secure_delete = ON")
                for relation in ("checkpoint", "event_version", "snapshot", "account"):
                    field = "id" if relation == "account" else "account_id"
                    database.execute(f"DELETE FROM {relation} WHERE {field} = ?", (account_id,))

    def live_broker_account(self, account_id, *, unattended=False):
        """Get the expected broker identity inside the gated broker process."""
        with self._database() as database:
            return live_broker_id(account_row(database, account_id), unattended)

    def broker_refresh_target(self, account_id, *, unattended=False):
        """Bind a broker reader to the authorised account and the claimed refresh."""
        with self._database() as database:
            row = account_row(database, account_id)
            expected = live_broker_id(row, unattended)
            if row["run_token"] is None:
                raise AccountStoreError("refresh_attempt_unavailable")
            return expected, row["run_token"]

    def add_account(self, display_name, *, refresh_minutes=None, broker_account_id=None, configure_credentials=None):
        account_id = uuid4().hex
        display_name = checked_name(display_name)
        refresh_minutes = checked_minutes(refresh_minutes)
        with self._database(write=True, create=True) as database:
            database.execute("INSERT INTO account (id, display_name, refresh_minutes) VALUES (?, ?, ?)",
                             (account_id, display_name, refresh_minutes))
            if broker_account_id is not None:
                self._activate(database, account_row(database, account_id), broker_account_id)
                configure_credentials(account_id)
            return account_view(account_row(database, account_id))

    def update_account(self, account_id, *, display_name=UNSET, connected=UNSET, refresh_minutes=UNSET,
                       scheduled_enabled=UNSET):
        if connected is not UNSET and type(connected) is not bool:
            raise AccountStoreError("invalid_connection_status")
        if scheduled_enabled is not UNSET and type(scheduled_enabled) is not bool:
            raise AccountStoreError("invalid_schedule_status")
        with self._database(write=True) as database:
            row = account_row(database, account_id)
            name = row["display_name"] if display_name is UNSET else checked_name(display_name)
            interval = row["refresh_minutes"] if refresh_minutes is UNSET else checked_minutes(refresh_minutes)
            enabled = bool(row["connected"]) if connected is UNSET else connected
            scheduled = bool(row["scheduled_enabled"]) if scheduled_enabled is UNSET else scheduled_enabled
            if not enabled:
                self._disable_live(database, account_id, connected=False)
                scheduled = False
            elif scheduled and (not row["live_enabled"] or interval is None):
                if scheduled_enabled is not UNSET:
                    raise AccountStoreError("schedule_requires_active_account_and_interval")
                scheduled = False
            database.execute(
                """UPDATE account SET display_name = ?, refresh_minutes = ?, connected = ?, scheduled_enabled = ?
                   WHERE id = ?""", (name, interval, enabled, scheduled, account_id),
            )
            return account_view(account_row(database, account_id))

    @staticmethod
    def _disable_live(database, account_id, *, connected):
        database.execute(
            """UPDATE account SET connected = ?, live_enabled = 0, scheduled_enabled = 0,
               run_token = NULL, handled_seq = request_seq,
               status = CASE WHEN status = 'refreshing' THEN 'interrupted' ELSE status END
               WHERE id = ?""", (connected, account_id),
        )

    def request_refresh(self, account_id=None, *, require_live=False):
        if account_id is None and not self.path.exists():
            return 0
        if account_id is not None:
            self.get_account(account_id)
        with self._database(write=True) as database:
            return database.execute(
                """UPDATE account SET request_seq = request_seq + 1
                   WHERE connected = 1 AND (? = 0 OR live_enabled = 1) AND (? IS NULL OR id = ?)""",
                (require_live, account_id, account_id),
            ).rowcount

    @contextmanager
    def account_lock(self, account_id):
        self.get_account(account_id)
        path = checked_path(self.path.parent / f"{self.path.name}.{account_id}.lock")
        try:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError:
            raise AccountStoreError("account_lock_unavailable") from None
        try:
            try:
                lock_file(descriptor)
            except OSError as error:
                if isinstance(error, (BlockingIOError, PermissionError)) or error.errno in {11, 13}:
                    yield False
                    return
                raise AccountStoreError("account_lock_unavailable") from None
            yield True
        finally:
            os.close(descriptor)

    def start_attempt(self, account_id, now, *, scheduled, pending_only):
        with self._database(write=True) as database:
            row = account_row(database, account_id)
            if not row["connected"]:
                return "disconnected", None
            if pending_only and not pending(row):
                return "not_requested", None
            if scheduled and not pending(row) and not is_due(row, now):
                return "not_due", None
            token = uuid4().hex
            database.execute(
                """UPDATE account SET status = 'refreshing', last_attempt_at = ?, run_token = ?,
                   error_code = NULL WHERE id = ?""", (utc_stamp(now), token, account_id),
            )
            checkpoints = {
                item["stream"]: {"latest": item["latest"]}
                for item in database.execute("SELECT stream, latest FROM checkpoint WHERE account_id = ?", (account_id,))
            }
            return None, (token, row["request_seq"], checkpoints)

    def recover_interrupted_refresh(self, account_id):
        """Clear an abandoned run only when no broker runner owns its lock."""
        with self.account_lock(account_id) as locked:
            if locked:
                with self._database(write=True) as database:
                    database.execute(
                        """UPDATE account SET status = 'interrupted', run_token = NULL
                           WHERE id = ? AND status = 'refreshing'""", (account_id,),
                    )

    def finish_failure(self, account_id, token, request_seq, code):
        with self._database(write=True) as database:
            return database.execute(
                """UPDATE account SET status = 'error', error_code = ?, run_token = NULL,
                   handled_seq = max(handled_seq, ?) WHERE id = ? AND connected = 1 AND run_token = ?""",
                (code, request_seq, account_id, token),
            ).rowcount == 1

    def publish(self, account_id, token, request_seq, *, now, observation, streams, history_start, identity):
        with self._database(write=True) as database:
            row = account_row(database, account_id)
            if not row["connected"] or row["run_token"] != token:
                return None
            check_broker_binding(database, row, identity)
            revision = database.execute(
                "SELECT coalesce(max(revision), 0) + 1 FROM snapshot WHERE account_id = ?", (account_id,),
            ).fetchone()[0]
            observed_at = utc_stamp(now)
            if observed_at < row["last_attempt_at"] or (row["last_success_at"] and observed_at < row["last_success_at"]):
                raise AccountStoreError("clock_moved_backwards")
            database.execute("INSERT INTO snapshot VALUES (?, ?, ?, ?)",
                             (account_id, revision, observed_at, encoded(observation)))
            for stream in STREAMS:
                self._publish_stream(
                    database, account_id, revision, stream, streams[stream], history_start.get(stream),
                )
            database.execute(
                """UPDATE account SET status = 'ready', last_success_at = ?, error_code = NULL,
                   run_token = NULL, handled_seq = max(handled_seq, ?), broker_identity = ?
                   WHERE id = ?""", (observed_at, request_seq, identity, account_id),
            )
            return revision

    @staticmethod
    def _publish_stream(database, account_id, revision, stream, events, requested_start):
        for source_key, event in events:
            payload = encoded(event)
            previous = database.execute(
                """SELECT payload FROM event_version
                   WHERE account_id = ? AND stream = ? AND source_key = ? ORDER BY revision DESC LIMIT 1""",
                (account_id, stream, source_key),
            ).fetchone()
            if previous is None or previous["payload"] != payload:
                database.execute("INSERT INTO event_version VALUES (?, ?, ?, ?, ?, ?)",
                                 (account_id, stream, source_key, revision, event["occurred_at"], payload))
        latest = max((event["occurred_at"] for _, event in events), default=None)
        database.execute(
            """INSERT INTO checkpoint VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(account_id, stream) DO UPDATE SET
                 revision = excluded.revision, requested_start = excluded.requested_start,
                 latest = CASE WHEN checkpoint.latest IS NULL THEN excluded.latest
                               WHEN excluded.latest IS NULL THEN checkpoint.latest
                               ELSE max(checkpoint.latest, excluded.latest) END""",
            (account_id, stream, revision, latest, requested_start),
        )

    def history(self, account_id, *, as_of=None, through_revision=None, limit=100):
        cutoff = timestamp_filter(as_of)
        revision = checked_revision(through_revision)
        with self._database() as database:
            account_row(database, account_id)
            rows = database.execute(
                """SELECT * FROM snapshot WHERE account_id = ? AND (? IS NULL OR observed_at <= ?)
                   AND (? IS NULL OR revision <= ?) ORDER BY revision DESC LIMIT ?""",
                (account_id, cutoff, cutoff, revision, revision, checked_limit(limit)),
            )
            return [snapshot_view(row) for row in rows]

    def activity(self, account_id, *, as_of=None, through_revision=None, limit=100, stream=None,
                 occurred_from=None, occurred_to=None):
        if stream is not None and stream not in STREAMS:
            raise AccountStoreError("invalid_history_stream")
        cutoff = timestamp_filter(as_of)
        revision = checked_revision(through_revision)
        for boundary in (occurred_from, occurred_to):
            if boundary is not None and date.fromisoformat(boundary).isoformat() != boundary:
                raise AccountStoreError("invalid_activity_date")
        if occurred_from and occurred_to and occurred_from > occurred_to:
            raise AccountStoreError("invalid_activity_date")
        with self._database() as database:
            account_row(database, account_id)
            rows = database.execute(
                """WITH latest AS (
                       SELECT coalesce(max(revision), 0) AS revision FROM snapshot
                       WHERE account_id = ? AND (? IS NULL OR observed_at <= ?)
                         AND (? IS NULL OR revision <= ?)
                   ), versions AS (
                       SELECT stream, source_key, max(revision) AS revision FROM event_version
                       WHERE account_id = ? AND revision <= (SELECT revision FROM latest)
                         AND (? IS NULL OR stream = ?)
                       GROUP BY stream, source_key
                   )
                   SELECT event_version.payload FROM event_version JOIN versions USING(stream, source_key, revision)
                   WHERE account_id = ?
                     AND (? IS NULL OR substr(occurred_at, 1, 10) >= ?)
                     AND (? IS NULL OR substr(occurred_at, 1, 10) <= ?)
                   ORDER BY occurred_at DESC, stream, source_key LIMIT ?""",
                (account_id, cutoff, cutoff, revision, revision, account_id, stream, stream, account_id,
                 occurred_from, occurred_from, occurred_to, occurred_to, checked_limit(limit)),
            )
            return [json.loads(row["payload"]) for row in rows]

    def portfolio(self, account_id=None, *, as_of=None):
        cutoff = timestamp_filter(as_of)
        view = {
            "schema_version": VIEW_SCHEMA_VERSION, "data_class": "private_processed", "status": "empty",
            "accounts": [], "totals": {"currency": None, "total_value": None, "status": "unavailable"},
        }
        if not self.path.exists():
            if account_id is not None:
                self.get_account(account_id)
            return view
        with self._database() as database:
            rows = [account_row(database, account_id)] if account_id is not None else database.execute(
                "SELECT * FROM account WHERE connected = 1 ORDER BY display_name COLLATE NOCASE, id",
            )
            for row in rows:
                latest = database.execute(
                    """SELECT * FROM snapshot WHERE account_id = ? AND (? IS NULL OR observed_at <= ?)
                       ORDER BY revision DESC LIMIT 1""", (row["id"], cutoff, cutoff),
                ).fetchone()
                view["accounts"].append({**account_view(row), "snapshot": snapshot_view(latest) if latest else None})
        snapshots = [account["snapshot"] for account in view["accounts"] if account["snapshot"] is not None]
        if snapshots:
            view["status"] = "ready" if len(snapshots) == len(view["accounts"]) else "partial"
        currencies = {item["currency"] for item in snapshots}
        if view["status"] == "ready" and len(currencies) == 1:
            total = exact_sum(item["total_value"] for item in snapshots)
            as_of_dates = {item["observed_at"] for item in snapshots}
            view["totals"] = {
                "currency": next(iter(currencies)), "total_value": format(total, "f"),
                "status": "asynchronous" if len(as_of_dates) > 1 else "broker_observed",
            }
        return view

    def backup(self, destination):
        destination = checked_path(destination)
        verify_runtime_file(self.path)
        if destination.exists():
            raise FileExistsError
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary = mkstemp(prefix=".investing-os-backup-", suffix=".partial", dir=destination.parent)
        staging = Path(temporary)
        try:
            os.close(descriptor)
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)) as source, closing(
                sqlite3.connect(f"{staging.as_uri()}?mode=rw", uri=True),
            ) as target:
                compatible_schema(source)
                source.backup(target)
                if target.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
                    raise AccountStoreError("private_backup_failed")
                with target:
                    target.execute("BEGIN IMMEDIATE")
                    compatible_schema(target, migrate=True)
                    target.execute(
                        """UPDATE account SET live_enabled = 0, scheduled_enabled = 0, run_token = NULL,
                           handled_seq = CASE WHEN live_enabled = 1 OR run_token IS NOT NULL
                                             THEN request_seq ELSE handled_seq END,
                           status = CASE WHEN status = 'refreshing' THEN 'interrupted' ELSE status END""",
                    )
                if target.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise AccountStoreError("private_backup_failed")
                if target.execute("PRAGMA foreign_key_check").fetchone():
                    raise AccountStoreError("private_backup_failed")
            # Windows rename refuses an existing target. On POSIX, hard linking
            # gives that guarantee instead of rename's replacement behaviour.
            publish = os.rename if os.name == "nt" else os.link
            publish(staging, destination)
        except FileExistsError:
            raise
        except (AccountStoreError, OSError, sqlite3.Error):
            raise AccountStoreError("private_backup_failed") from None
        finally:
            staging.unlink(missing_ok=True)
