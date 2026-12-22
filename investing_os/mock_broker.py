"""Synchronise synthetic snapshots through an in-process, GET-only mock broker.

The mock origin is a routing identifier. No HTTP client opens a connection.
The snapshot endpoint supplies shared metadata. Each of the three accounts
has independent cash, positions and events streams. Pages carry an exact
revision, the stream's record count, and an optional next URL.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sqlite3
import time

from .fixture import IDENTIFIER, bundled_fixture, bundled_history, object_keys, validate_fixture
from .store import ReconciliationFailed, ingest, status
from .sync_journal import finish_attempt, journal_state, start_attempt

ORIGIN = "https://broker.fixture.invalid"
SNAPSHOT = f"{ORIGIN}/v1/snapshot"
ACCOUNTS = ("income", "long-term", "reserve")
STREAMS = ("cash", "positions", "events")
CURSOR = re.compile(r"cursor=([1-9][0-9]{0,4})")
MAX_RECORDS = 10_000
MAX_BODY = 2_000_000
MAX_ATTEMPTS = 3
MAX_RETRY_AFTER = 5
TRANSIENT_STATUS = {408, 500, 502, 503, 504}
SYNC_CODES = {
    "account_fetch_failed", "authorization_failed", "conflicting_duplicate", "inconsistent_revision",
    "interrupted", "invalid_cursor", "invalid_fixture", "invalid_fixture_or_revision", "invalid_page",
    "invalid_response", "invalid_retry_after", "invalid_snapshot", "invalid_snapshot_sequence",
    "invalid_stream_record", "quota_exhausted", "quota_wait_exceeds_budget", "reconciliation_failed",
    "store_unavailable", "transient_failure", "unexpected_status", "unexpected_sync_error",
}


@dataclass(frozen=True)
class MockResponse:
    status: int
    body: str = ""
    headers: dict[str, str] = field(default_factory=dict)


class MockSyncError(ValueError):
    """A categorical source error safe to include in sync output."""


def stream_url(account, stream):
    return f"{ORIGIN}/v1/accounts/{account}/{stream}"


def json_response(payload):
    return MockResponse(200, json.dumps(payload, separators=(",", ":")))


class MockBroker:
    """Serve a seeded snapshot through deterministic mock HTTP responses."""

    def __init__(self, fixture, *, page_size=2):
        if type(page_size) is not int or not 1 <= page_size <= MAX_RECORDS:
            raise ValueError("Invalid mock page size.")
        self.page_size = page_size
        self.metadata = {key: value for key, value in fixture.items() if key not in {"events", "observations"}}
        self.streams = {}
        for account, observation in fixture["observations"].items():
            self.streams[stream_url(account, "cash")] = [
                {"currency": currency, "amount": value} for currency, value in sorted(observation["cash"].items())
            ]
            self.streams[stream_url(account, "positions")] = [
                {"instrument": instrument, "quantity": value}
                for instrument, value in sorted(observation["positions"].items())
            ]
            self.streams[stream_url(account, "events")] = []
        for event in fixture["events"]:
            self.streams[stream_url(event["account"], "events")].append(event)

    def request(self, method, url):
        if method != "GET":
            return MockResponse(405, headers={"Allow": "GET"})
        if url == SNAPSHOT:
            return json_response(self.metadata)
        path, _, query = url.partition("?")
        records = self.streams.get(path)
        cursor = CURSOR.fullmatch(query)
        if records is None or (path != url and not cursor):
            return MockResponse(404)
        offset = int(cursor[1]) if cursor else 0
        if offset and offset >= len(records):
            return MockResponse(404)
        items = records[offset:offset + self.page_size]
        end = offset + len(items)
        return json_response({
            "revision": self.metadata["revision"],
            "total": len(records),
            "items": items,
            "next": f"{path}?cursor={end}" if end < len(records) else None,
        })


def get_json(transport, url, sleep):
    for attempt in range(MAX_ATTEMPTS):
        delay = 2 ** attempt
        try:
            response = transport.request("GET", url)
        except (TimeoutError, ConnectionError):
            code = "transient_failure"
        else:
            if not isinstance(response, MockResponse) or type(response.status) is not int:
                raise MockSyncError("invalid_response")
            if response.status == 200:
                if not isinstance(response.body, str) or len(response.body) > MAX_BODY:
                    raise MockSyncError("invalid_response")
                try:
                    return json.loads(response.body, object_pairs_hook=object_keys)
                except (ValueError, RecursionError):
                    raise MockSyncError("invalid_response") from None
            if response.status in {401, 403}:
                raise MockSyncError("authorization_failed")
            if response.status == 429:
                code = "quota_exhausted"
                if not isinstance(response.headers, dict):
                    raise MockSyncError("invalid_response")
                retry_after = next(
                    (value for key, value in response.headers.items()
                     if isinstance(key, str) and key.lower() == "retry-after"),
                    None,
                )
                if retry_after is not None:
                    if not isinstance(retry_after, str) or not re.fullmatch(r"[0-9]{1,2}", retry_after):
                        raise MockSyncError("invalid_retry_after")
                    delay = int(retry_after)
                    if delay > MAX_RETRY_AFTER:
                        raise MockSyncError("quota_wait_exceeds_budget")
            elif response.status in TRANSIENT_STATUS:
                code = "transient_failure"
            else:
                raise MockSyncError("unexpected_status")
        if attempt + 1 < MAX_ATTEMPTS:
            sleep(delay)
    raise MockSyncError(code)


def index_record(record, account, stream):
    if not isinstance(record, dict):
        raise MockSyncError("invalid_stream_record")
    if stream == "events":
        identity = record.get("id")
        if record.get("account") != account or not isinstance(identity, str) or not IDENTIFIER.fullmatch(identity):
            raise MockSyncError("invalid_stream_record")
        return identity, record
    identity_field, value_field = ("currency", "amount") if stream == "cash" else ("instrument", "quantity")
    if record.keys() != {identity_field, value_field} or not isinstance(record[identity_field], str):
        raise MockSyncError("invalid_stream_record")
    return record[identity_field], record[value_field]


def read_stream(transport, account, stream, revision, sleep):
    path = stream_url(account, stream)
    url = path
    consumed = 0
    total = None
    indexed = {}
    while url:
        page = get_json(transport, url, sleep)
        if not isinstance(page, dict) or page.keys() != {"revision", "total", "items", "next"}:
            raise MockSyncError("invalid_page")
        if type(page["revision"]) is not int or page["revision"] != revision:
            raise MockSyncError("inconsistent_revision")
        count = page["total"]
        if total is None:
            total = count
        items = page["items"]
        if (type(count) is not int or not 0 <= count <= MAX_RECORDS or count != total
                or not isinstance(items, list) or consumed + len(items) > total):
            raise MockSyncError("invalid_page")
        consumed += len(items)
        expected_next = f"{path}?cursor={consumed}" if consumed < total else None
        if page["next"] != expected_next or (expected_next and not items):
            raise MockSyncError("invalid_cursor")
        for record in items:
            identity, value = index_record(record, account, stream)
            if identity in indexed and indexed[identity] != value:
                raise MockSyncError("conflicting_duplicate")
            indexed[identity] = value
        url = expected_next
    return indexed


def fetch_snapshot(transport, revision, as_of, sleep):
    metadata = get_json(transport, SNAPSHOT, sleep)
    fields = {"schema_version", "revision", "as_of", "accounts", "instruments", "prices", "gbp_per_currency"}
    if (not isinstance(metadata, dict) or metadata.keys() not in (fields, fields | {"dated_fx"})
            or not isinstance(metadata["accounts"], dict) or set(metadata["accounts"]) != set(ACCOUNTS)
            or type(metadata["revision"]) is not int or metadata["revision"] != revision
            or metadata["as_of"] != as_of):
        raise MockSyncError("invalid_snapshot")

    account_results = []
    observations = {}
    events = []
    for account in ACCOUNTS:
        try:
            cash, positions, transactions = (
                read_stream(transport, account, stream, revision, sleep) for stream in STREAMS
            )
        except MockSyncError as error:
            account_results.append({"account": account, "status": "error", "code": safe_code(error)})
            continue
        observations[account] = {"cash": cash, "positions": positions}
        events.extend(transactions.values())
        account_results.append({"account": account, "status": "fetched"})

    if len(observations) != len(ACCOUNTS):
        return None, account_results
    try:
        fixture = validate_fixture(json.dumps({**metadata, "observations": observations, "events": events}))
    except (ValueError, RecursionError):
        return None, account_results
    return fixture, account_results


def committed_status(path):
    try:
        committed = status(path)
    except (OSError, sqlite3.Error, ValueError):
        return {"status": "error", "code": "store_unavailable"}
    if committed.get("reconciled") is False:
        return {**committed, "status": "rejected", "code": "reconciliation_failed"}
    return committed


def sync_result(committed, *, result=None, account_results=(), code=None):
    accounts = {item["account"]: item for item in committed.get("accounts", [])}
    outcomes = {item["account"]: item for item in account_results}
    for account in ACCOUNTS:
        previous = accounts.get(account, {})
        if result is not None:
            state = "not_attempted"
        elif previous:
            state = "ready" if previous.get("reconciled") else "unreconciled"
        else:
            state = "not_synced"
        outcomes.setdefault(account, {"account": account, "status": state})
    summary = {
        "status": result or committed["status"],
        "data_class": "synthetic",
        "source": "mock_broker",
        "accounts": [outcomes[account] for account in ACCOUNTS],
    }
    for field in ("revision", "as_of", "imported_at", "reconciled"):
        if field in committed:
            summary[field] = committed[field]
    if code or committed.get("code"):
        summary["code"] = code or committed["code"]
    return summary


def safe_code(error):
    code = str(error)
    return code if code in SYNC_CODES else "unexpected_sync_error"


def with_journal(path, result):
    try:
        state = journal_state(path)
    except (OSError, sqlite3.Error, ValueError):
        state = {"latest_attempt": None, "last_success_at": None, "journal_error": "journal_unavailable"}
    return {
        **result, **state,
        "accounts": [{**account, "last_success_at": state["last_success_at"]} for account in result["accounts"]],
    }


def sync_status(path):
    """Return the committed snapshot and the actual synthetic sync state."""
    path = Path(path).resolve()
    return with_journal(path, sync_result(committed_status(path)))


def sync_once(path, history, fixture_loader, transport_factory, sleep):
    loader = fixture_loader or (bundled_history if history else bundled_fixture)
    outcomes = []
    try:
        seeded = loader()
        revisions = seeded if history else [seeded]
        if not isinstance(revisions, list) or not revisions:
            raise MockSyncError("invalid_fixture")
        fetched = []
        for revision in revisions:
            validated_seed = validate_fixture(json.dumps(revision))
            fixture, outcomes = fetch_snapshot(
                transport_factory(validated_seed), validated_seed["revision"], validated_seed["as_of"], sleep
            )
            if fixture is None:
                code = "account_fetch_failed" if any(item["status"] == "error" for item in outcomes) else "invalid_snapshot"
                raise MockSyncError(code)
            if fetched and (fixture["revision"] <= fetched[-1]["revision"] or fixture["as_of"] < fetched[-1]["as_of"]):
                raise MockSyncError("invalid_snapshot_sequence")
            fetched.append(fixture)
        imported = False
        for fixture in fetched:
            committed = ingest(path, fixture)
            imported |= committed["status"] == "imported"
    except MockSyncError as error:
        return sync_result(committed_status(path), result="error", account_results=outcomes, code=safe_code(error))
    except ReconciliationFailed:
        return sync_result(committed_status(path), result="rejected", account_results=outcomes, code="reconciliation_failed")
    except (OSError, sqlite3.Error):
        return sync_result(committed_status(path), result="error", account_results=outcomes, code="store_unavailable")
    except (ValueError, TypeError, RecursionError):
        return sync_result(committed_status(path), result="error", account_results=outcomes, code="invalid_fixture_or_revision")

    for account in outcomes:
        account["status"] = "synced"
    return sync_result(committed, result="imported" if imported else "unchanged", account_results=outcomes)


def utc_timestamp():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def sync_demo(path, *, history=False, fixture_loader=None, transport_factory=MockBroker, sleep=time.sleep, clock=utc_timestamp):
    """Journal a synthetic sync and publish only complete reconciled revisions."""
    path = Path(path).resolve()
    try:
        attempt_id = start_attempt(path, history, clock())
    except (OSError, sqlite3.Error, ValueError):
        return with_journal(path, sync_result(committed_status(path), result="error", code="journal_unavailable"))

    interrupted = False
    try:
        result = sync_once(path, history, fixture_loader, transport_factory, sleep)
    except KeyboardInterrupt:
        result = sync_result(committed_status(path), result="error", code="interrupted")
        interrupted = True
    except Exception:
        result = sync_result(committed_status(path), result="error", code="unexpected_sync_error")

    try:
        finish_attempt(path, attempt_id, clock(), result)
    except (OSError, sqlite3.Error, ValueError):
        result = sync_result(committed_status(path), result="error", code="journal_unavailable")
    if interrupted:
        raise KeyboardInterrupt
    return with_journal(path, {**result, "attempt_id": attempt_id})
