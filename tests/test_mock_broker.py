"""Exercise the mock GET transport, scoped retries and snapshot publication."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from investing_os.fixture import bundled_fixture, bundled_history
from investing_os.mock_broker import (
    ACCOUNTS, SNAPSHOT, MockBroker, MockResponse, json_response, stream_url, sync_demo, sync_status,
)
from investing_os.portfolio import portfolio_summary
from investing_os.store import ingest
from investing_os.sync_journal import RETAINED_ATTEMPTS, finish_attempt, journal_path, start_attempt


def clock(*seconds):
    return iter(f"2026-12-11T18:00:{second:02d}.000000+00:00" for second in seconds).__next__


class ScriptedBroker:
    """Record requests and apply a test response transform to the mock wire."""

    def __init__(self, fixture, transform, requests):
        self.mock = MockBroker(fixture)
        self.transform = transform
        self.requests = requests
        self.revision = fixture["revision"]

    def request(self, method, url):
        self.requests.append((method, url))
        return self.transform(url, self.mock.request(method, url), self.revision)


class MockBrokerTests(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.path = Path(sandbox.name) / "portfolio.sqlite3"
        self.requests = []
        self.delays = []

    def run_sync(self, transform, **kwargs):
        def transport(fixture):
            return ScriptedBroker(fixture, transform, self.requests)

        return sync_demo(self.path, transport_factory=transport, sleep=self.delays.append, **kwargs)

    def test_transport_has_no_mutation_or_redirect_route(self):
        transport = MockBroker(bundled_fixture())
        self.assertEqual(transport.request("POST", SNAPSHOT).status, 405)
        self.assertEqual(transport.request("GET", "https://outside.invalid/v1/snapshot").status, 404)
        self.assertEqual(transport.request("GET", stream_url("outside", "positions")).status, 404)

    def test_independent_streams_publish_and_replay(self):
        result = self.run_sync(lambda _url, response, _revision: response)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(result["revision"], 1)
        self.assertTrue(result["reconciled"])
        self.assertEqual([account["status"] for account in result["accounts"]], ["synced"] * 3)
        for account in ACCOUNTS:
            for stream in ("cash", "positions", "events"):
                self.assertIn(("GET", stream_url(account, stream)), self.requests)
        self.assertIn(("GET", f"{stream_url('long-term', 'events')}?cursor=2"), self.requests)
        self.assertTrue(all(method == "GET" for method, _ in self.requests))
        self.assertEqual(portfolio_summary(self.path)["totals"]["total_value_gbp"], "1924.8")
        self.assertEqual(portfolio_summary(self.path, "reserve")["holdings"], [])

        replay = sync_demo(self.path)
        self.assertEqual(replay["status"], "unchanged")
        self.assertEqual(replay["imported_at"], result["imported_at"])
        self.assertEqual(sync_status(self.path)["status"], "ready")
        self.assertEqual(sync_status(self.path)["accounts"][0]["last_success_at"], replay["last_success_at"])
        self.assertTrue(all("cash" not in account for account in replay["accounts"]))

    def test_bounded_quota_and_transport_retry(self):
        target = stream_url("income", "events")
        calls = 0

        def transform(url, response, _revision):
            nonlocal calls
            if url == target:
                calls += 1
                if calls == 1:
                    return MockResponse(429, headers={"retry-after": "3"})
                if calls == 2:
                    raise TimeoutError("Injected timeout")
            return response

        self.assertEqual(self.run_sync(transform)["status"], "imported")
        self.assertEqual(self.delays, [3, 2])
        self.assertEqual(calls, 3)

    def test_quota_exhaustion_preserves_committed_success(self):
        prior = sync_demo(self.path)
        target = stream_url("income", "events")

        def transform(url, response, _revision):
            return MockResponse(429) if url == target else response

        result = self.run_sync(transform)
        account = result["accounts"][0]
        self.assertEqual((result["status"], account["code"]), ("error", "quota_exhausted"))
        self.assertEqual(self.requests.count(("GET", target)), 3)
        self.assertEqual(self.delays, [1, 2])
        self.assertEqual(account["last_success_at"], prior["last_success_at"])
        self.assertEqual(sync_status(self.path)["revision"], prior["revision"])
        self.assertEqual(sync_status(self.path)["latest_attempt"]["accounts"][0]["code"], "quota_exhausted")
        self.assertEqual(sync_status(self.path)["latest_attempt"]["status"], "error")

    def test_quota_wait_over_budget_does_not_retry_early(self):
        target = stream_url("income", "cash")

        def transform(url, response, _revision):
            return MockResponse(429, headers={"Retry-After": "60"}) if url == target else response

        result = self.run_sync(transform)
        self.assertEqual(result["accounts"][0]["code"], "quota_wait_exceeds_budget")
        self.assertEqual(self.delays, [])
        self.assertEqual(self.requests.count(("GET", target)), 1)

    def test_unauthorised_account_does_not_retry_or_publish(self):
        target = stream_url("income", "positions")

        def transform(url, response, _revision):
            return MockResponse(401, "Untrusted upstream diagnostic") if url == target else response

        result = self.run_sync(transform)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["accounts"][0]["code"], "authorization_failed")
        self.assertEqual(result["accounts"][1]["status"], "fetched")
        self.assertEqual(self.requests.count(("GET", target)), 1)
        self.assertNotIn("Untrusted upstream diagnostic", json.dumps(result))
        self.assertFalse(self.path.exists())
        self.assertEqual(sync_status(self.path)["status"], "empty")

    def test_rejects_wrong_origin_scope_or_repeating_cursor(self):
        source = stream_url("income", "events")
        variants = (
            "https://outside.invalid/page",
            f"{stream_url('reserve', 'events')}?cursor=2",
            f"{stream_url('income', 'positions')}?cursor=2",
            f"{source}?cursor=1",
            f"{source}?cursor=02",
            None,
        )
        for next_url in variants:
            with self.subTest(next_url=next_url):
                self.requests.clear()

                def transform(url, response, _revision):
                    if url == source:
                        return json_response({**json.loads(response.body), "next": next_url})
                    return response

                result = self.run_sync(transform)
                self.assertEqual(result["accounts"][0]["code"], "invalid_cursor")
                self.assertFalse(self.path.exists())
                self.assertNotIn(("GET", f"{source}?cursor=2"), self.requests)

    def test_empty_or_invalid_page_cannot_hide_more_records(self):
        target = stream_url("income", "events")
        variants = (
            (MockResponse(200, ""), "invalid_response"),
            (MockResponse(200, '{"items":[],"items":[]}'), "invalid_response"),
            (json_response({"revision": 1, "total": 1, "items": [], "next": f"{target}?cursor=1"}), "invalid_cursor"),
            (json_response({"revision": 1, "total": 0, "items": {}, "next": None}), "invalid_page"),
            (json_response({"revision": 2, "total": 0, "items": [], "next": None}), "inconsistent_revision"),
        )
        for replacement, code in variants:
            with self.subTest(code=code):
                def transform(url, response, _revision):
                    return replacement if url == target else response

                result = self.run_sync(transform)
                self.assertEqual(result["accounts"][0]["code"], code)
                self.assertFalse(self.path.exists())

    def test_rejects_empty_manifest(self):
        result = self.run_sync(lambda url, response, _revision: json_response({}) if url == SNAPSHOT else response)
        self.assertEqual(result["code"], "invalid_snapshot")
        self.assertEqual(self.requests, [("GET", SNAPSHOT)])
        self.assertFalse(self.path.exists())

    def test_cross_account_record_is_rejected(self):
        target = stream_url("income", "events")

        def transform(url, response, _revision):
            if url != target:
                return response
            page = json.loads(response.body)
            page["items"][0]["account"] = "reserve"
            return json_response(page)

        result = self.run_sync(transform)
        self.assertEqual(result["accounts"][0]["code"], "invalid_stream_record")
        self.assertFalse(self.path.exists())

    def test_exact_overlapping_page_record_deduplicates(self):
        target = f"{stream_url('income', 'events')}?cursor=2"
        original = bundled_fixture()["events"][5]

        def transform(url, response, _revision):
            if url.startswith(stream_url("income", "events")):
                page = json.loads(response.body)
                page["total"] = 4
                if url == target:
                    page["items"].append(original)
                return json_response(page)
            return response

        result = self.run_sync(transform)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(len(portfolio_summary(self.path)["transactions"]), len(bundled_fixture()["events"]))

    def test_conflicting_duplicate_does_not_publish(self):
        source = stream_url("income", "events")

        def transform(url, response, _revision):
            if url == source:
                page = json.loads(response.body)
                page["items"][1] = {**page["items"][0], "cash": "1"}
                return json_response(page)
            return response

        result = self.run_sync(transform)
        self.assertEqual(result["accounts"][0]["code"], "conflicting_duplicate")
        self.assertFalse(self.path.exists())

    def test_reconciliation_failure_preserves_previous_snapshot(self):
        original = sync_demo(self.path)
        target = stream_url("income", "cash")

        def transform(url, response, revision):
            if url == target and revision == 2:
                page = json.loads(response.body)
                page["items"][0]["amount"] = "0"
                return json_response(page)
            return response

        result = self.run_sync(transform, history=True, fixture_loader=lambda: bundled_history()[:2])
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["code"], "reconciliation_failed")
        saved = sync_status(self.path)
        self.assertEqual(saved["revision"], original["revision"])
        self.assertEqual(saved["last_success_at"], original["last_success_at"])
        self.assertEqual(saved["latest_attempt"]["status"], "rejected")
        self.assertEqual(saved["latest_attempt"]["code"], "reconciliation_failed")

    def test_late_fetch_failure_preserves_empty_store(self):
        target = f"{stream_url('long-term', 'events')}?cursor=2"

        def transform(url, response, revision):
            return MockResponse(503) if revision == 2 and url == target else response

        result = self.run_sync(transform, history=True, fixture_loader=lambda: bundled_history()[:2])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["accounts"][1]["code"], "transient_failure")
        self.assertEqual(self.delays, [1, 2])
        self.assertFalse(self.path.exists())

    def test_bundled_history_replay_preserves_latest_revision(self):
        last = bundled_history()[-1]
        result = sync_demo(self.path, history=True)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(result["revision"], last["revision"])
        self.assertEqual(result["as_of"], last["as_of"])
        self.assertEqual(sync_demo(self.path, history=True)["status"], "unchanged")

    def test_direct_ingest_and_unchanged_sync_have_distinct_timestamps(self):
        empty = sync_status(self.path)
        self.assertIsNone(empty["latest_attempt"])
        self.assertIsNone(empty["last_success_at"])
        self.assertFalse(journal_path(self.path).exists())

        imported = ingest(self.path, bundled_fixture())
        state = sync_status(self.path)
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["imported_at"], imported["imported_at"])
        self.assertIsNone(state["latest_attempt"])
        self.assertTrue(all(item["last_success_at"] is None for item in state["accounts"]))

        first = sync_demo(self.path, clock=clock(1, 2))
        self.assertEqual(first["status"], "unchanged")
        self.assertEqual(first["latest_attempt"]["started_at"], clock(1)())
        self.assertEqual(first["last_success_at"], clock(2)())
        replay = sync_demo(self.path, clock=clock(5, 6))
        self.assertEqual(replay["status"], "unchanged")
        self.assertEqual(replay["imported_at"], imported["imported_at"])
        self.assertEqual(replay["last_success_at"], clock(6)())
        self.assertNotEqual(first["attempt_id"], replay["attempt_id"])

        direct = ingest(self.path, bundled_history()[1])
        state = sync_status(self.path)
        self.assertEqual(state["revision"], direct["revision"])
        self.assertEqual(state["latest_attempt"], replay["latest_attempt"])
        self.assertEqual(state["last_success_at"], clock(6)())

    def test_started_attempt_is_visible_then_records_interruption(self):
        def interrupt(url, _response, _revision):
            self.assertEqual(url, SNAPSHOT)
            running = sync_status(self.path)["latest_attempt"]
            self.assertEqual(running["status"], "running")
            self.assertEqual(running["started_at"], clock(10)())
            self.assertIsNone(running["finished_at"])
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_sync(interrupt, clock=clock(10, 11))
        state = sync_status(self.path)
        self.assertEqual(state["status"], "empty")
        self.assertEqual(state["latest_attempt"]["status"], "error")
        self.assertEqual(state["latest_attempt"]["code"], "interrupted")
        self.assertEqual(state["latest_attempt"]["finished_at"], clock(11)())
        self.assertIsNone(state["last_success_at"])

    def test_corrupt_journal_preserves_committed_status_and_blocks_new_sync(self):
        saved = ingest(self.path, bundled_fixture())
        broken = b"unsupported journal"
        journal_path(self.path).write_bytes(broken)
        state = sync_status(self.path)
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["revision"], saved["revision"])
        self.assertEqual(state["journal_error"], "journal_unavailable")
        self.assertEqual(sync_demo(self.path, history=True)["code"], "journal_unavailable")
        self.assertEqual(sync_status(self.path)["revision"], saved["revision"])
        self.assertEqual(journal_path(self.path).read_bytes(), broken)

    def test_retention_keeps_last_success_after_more_than_one_hundred_failures(self):
        success = sync_demo(self.path, clock=clock(1, 2))
        outstanding = start_attempt(self.path, False, clock(3)())
        for _ in range(RETAINED_ATTEMPTS + 1):
            result = sync_demo(self.path, fixture_loader=lambda: None, clock=clock(10, 11))
            self.assertEqual(result["status"], "error")
        state = sync_status(self.path)
        self.assertEqual(state["last_success_at"], success["last_success_at"])
        self.assertEqual(state["latest_attempt"]["status"], "error")
        with closing(sqlite3.connect(journal_path(self.path))) as database:
            retained = database.execute("SELECT count(*) FROM attempt").fetchone()[0]
        self.assertEqual(retained, RETAINED_ATTEMPTS + 2)
        finish_attempt(self.path, outstanding, clock(12)(), {"status": "unchanged", "accounts": []})
        self.assertEqual(sync_status(self.path)["last_success_at"], clock(12)())

    def test_journal_refuses_symlinks_without_modifying_the_destination(self):
        destination = self.path.with_name("unexpected.sqlite3")
        destination.write_bytes(b"unrelated")
        try:
            journal_path(self.path).symlink_to(destination)
        except OSError:
            self.skipTest("The local filesystem does not permit symlinks.")
        self.assertEqual(sync_status(self.path)["journal_error"], "journal_unavailable")
        self.assertEqual(sync_demo(self.path)["code"], "journal_unavailable")
        self.assertEqual(destination.read_bytes(), b"unrelated")
        self.assertFalse(self.path.exists())
