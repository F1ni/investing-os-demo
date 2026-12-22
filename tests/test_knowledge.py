"""Exercise the owner knowledge boundary using only temporary invented records."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import StringIO
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from investing_os import knowledge
from investing_os.paths import CHECKOUT


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "knowledge.sqlite3"

    def draft(self, *, scope="owner", issuer="FICT:X01", record_id=None, day="2026-04-03",
              status="Watching"):
        return {
            "scope": scope, "kind": "watchlist", "effective_date": day, "issuer": issuer,
            "record_id": record_id, "payload": {"status": status},
        }

    def approve(self, draft, answer="approve test-challenge"):
        stderr = StringIO()
        with (
            patch.object(knowledge.sys, "stdin", StringIO()),
            patch.object(knowledge.sys, "stderr", stderr),
            patch.object(knowledge.sys.stdin, "isatty", return_value=True),
            patch.object(stderr, "isatty", return_value=True),
            patch.object(knowledge, "token_hex", return_value="test-challenge"),
            patch("builtins.input", return_value=answer),
        ):
            saved = knowledge.approve_knowledge(self.path, draft)
        return saved, stderr.getvalue()

    def query(self, **filters):
        return knowledge.query_knowledge(self.path, **{"scope": "owner", "kind": "watchlist", **filters})

    def test_preview_and_noninteractive_or_declined_approval_leave_no_file(self):
        draft = {**self.draft(), "kind": "decision", "payload": {"rationale": "Fictional decision"}}
        change = knowledge.prepare_knowledge(self.path, draft)
        self.assertEqual((change["base_version"], change["payload"]), (0, draft["payload"]))
        self.assertEqual(self.query()["status"], "empty")
        with patch.object(knowledge.sys, "stdin", StringIO()):
            with self.assertRaisesRegex(ValueError, "interactive owner terminal"):
                knowledge.approve_knowledge(self.path, draft)
        with self.assertRaisesRegex(ValueError, "was not approved"):
            self.approve(draft, "approve")
        self.assertFalse(self.path.exists())

    def test_records_retain_scope_date_and_version_history(self):
        first, preview = self.approve(self.draft())
        self.assertIn(first["record_id"], preview)
        self.assertIn('"status": "Watching"', preview)
        second, _ = self.approve(self.draft(record_id=first["record_id"], day="2026-05-07", status="Removed"))
        self.approve(self.draft(scope="account:fiction", status="Other scope"))
        self.approve(self.draft(issuer="FICT:X02", status="Other issuer"))

        self.assertEqual(self.query(issuer="FICT:X01")["records"][0]["payload"], {"status": "Removed"})
        first_record, = self.query(as_of="2026-04-30", issuer="FICT:X01")["records"]
        self.assertEqual((first_record["version"], first_record["approval_method"]), (1, "local-terminal"))
        self.assertEqual(first_record["proposal_sha256"], first["proposal_sha256"])
        self.assertNotEqual(first["proposal_sha256"], second["proposal_sha256"])
        self.assertEqual([row["version"] for row in self.query(issuer="FICT:X01", history=True)["records"]], [2, 1])
        self.assertEqual(len(self.query(since="2026-05-07", history=True)["records"]), 1)
        self.assertEqual(len(self.query(scope="account:fiction")["records"]), 1)
        self.assertEqual(self.query(scope="account:fiction", record_id=first["record_id"])["records"], [])
        self.assertTrue(self.query(limit=1)["has_more"])
        with self.assertRaisesRegex(ValueError, "unavailable for that scope"):
            self.approve(self.draft(scope="account:fiction", record_id=first["record_id"]))
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_confirmed_update_rejects_mutation_replay_and_concurrent_versions(self):
        first, _ = self.approve(self.draft())
        plans = [
            knowledge.prepare_knowledge(self.path, self.draft(record_id=first["record_id"], status=status))
            for status in ("Proposed version from writer A", "Proposed version from writer B")
        ]
        barrier = Barrier(2, timeout=5)

        def digest(plan):
            return sha256(knowledge._json(plan).encode()).hexdigest()

        def commit(plan):
            barrier.wait()
            try:
                return knowledge._commit(self.path, plan, digest(plan))
            except ValueError as error:
                return str(error)

        with self.assertRaisesRegex(ValueError, "approved proposal changed"):
            knowledge._commit(self.path, {**plans[0], "effective_date": "2026-01-01"}, digest(plans[0]))
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(commit, plans))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn("The knowledge record changed. Review a new proposal.", results)
        winner = next(result for result in results if isinstance(result, dict))
        winner_plan = next(plan for plan in plans if digest(plan) == winner["proposal_sha256"])
        with self.assertRaisesRegex(ValueError, "record changed"):
            knowledge._commit(self.path, winner_plan, digest(winner_plan))
        self.assertEqual([record["version"] for record in self.query(history=True)["records"]], [2, 1])

    def test_query_and_drafts_reject_invalid_scope_types_dates_and_content(self):
        for invalid in (
            {"scope": "public"}, {"scope": "account:../other"}, {"kind": "raw-broker"},
            {"issuer": "' OR 1=1"}, {"record_id": "../../other"}, {"since": "20260403"},
            {"as_of": "2026-02-31"}, {"since": "2026-05-01", "as_of": "2026-04-01"},
            {"limit": 51}, {"limit": True}, {"history": "true"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.query(**invalid)
        for invalid in (
            {"issuer": None}, {"approved": True}, {"payload": {"status": "Watching", "api_key": "fictional"}},
            {"payload": {"status": "x" * 2001}}, {"payload": {"status": ["Watching"]}},
            {"kind": "account-purpose", "payload": {"purpose": "Fiction"}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                knowledge.prepare_knowledge(self.path, {**self.draft(), **invalid})
        self.assertFalse(self.path.exists())

    def test_supported_owner_records_approve_only_their_whitelisted_fields(self):
        payloads = {
            "profile": {"summary": "Fictional profile"},
            "preferences": {"summary": "Fictional preferences"},
            "experience": {"level": "Fictional experience"},
            "goal": {"objective": "Fictional goal"},
            "horizon": {"timeframe": "Fictional horizon"},
            "account-purpose": {"purpose": "Fictional account purpose"},
            "principle": {"statement": "Fictional principle"},
            "thesis": {"rationale": "Fictional thesis rationale"},
            "decision": {"rationale": "Fictional decision rationale"},
        }
        for kind, payload in payloads.items():
            with self.subTest(kind=kind):
                scope = "account:fiction" if kind == "account-purpose" else "owner"
                draft = {**self.draft(scope=scope), "kind": kind, "payload": payload}
                saved, _ = self.approve(draft)
                row, = self.query(scope=scope, kind=kind)["records"]
                self.assertEqual((row["record_id"], row["payload"]), (saved["record_id"], payload))

    def test_analysis_index_keeps_only_metadata_and_rejects_unsafe_artifacts(self):
        root = self.path.parent / "analysis"
        root.mkdir()
        report = root / "fictional-report.md"
        report.write_text("# Fictional\n\nBody is private.", encoding="utf-8")
        draft = {
            **self.draft(), "kind": "analysis-report",
            "payload": {"title": "A fictional report", "artifact": report.name},
        }
        self.approve(draft)
        row, = self.query(kind="analysis-report")["records"]
        self.assertEqual(row["artifact_status"], "available")
        self.assertNotIn("Body is private", str(row))
        for artifact in ("../fictional-report.md", report.as_posix(), "https://example.test/a.md",
                         "nonexistent.md", "report.html", "any\\fictional-report.md"):
            with self.subTest(artifact=artifact), self.assertRaisesRegex(ValueError, "existing Markdown"):
                knowledge.prepare_knowledge(self.path, {**draft, "payload": {**draft["payload"], "artifact": artifact}})
        report.unlink()
        row, = self.query(kind="analysis-report")["records"]
        self.assertEqual(row["artifact_status"], "unavailable")
        outside = self.path.parent / "outside.md"
        outside.write_text("# Outside", encoding="utf-8")
        try:
            report.symlink_to(outside)
        except (OSError, NotImplementedError):
            return
        with self.assertRaisesRegex(ValueError, "existing Markdown"):
            knowledge.prepare_knowledge(self.path, draft)
        self.assertEqual(self.query(kind="analysis-report")["records"][0]["artifact_status"], "unavailable")

    def test_checkout_and_other_sqlite_stores_remain_untouched(self):
        with self.assertRaisesRegex(ValueError, "outside the source checkout"):
            knowledge.prepare_knowledge(CHECKOUT / "test-knowledge.sqlite3", self.draft())
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute("CREATE TABLE other_data (text TEXT)")
            database.execute("INSERT INTO other_data VALUES ('untouched')")
        self.path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "supported knowledge database"):
            self.approve(self.draft())
        with closing(sqlite3.connect(self.path)) as database:
            self.assertEqual(database.execute("SELECT text FROM other_data").fetchone(), ("untouched",))


if __name__ == "__main__":
    unittest.main()
