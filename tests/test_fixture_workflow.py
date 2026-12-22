import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from investing_os.fixture import bundled_fixture
from investing_os.paths import CHECKOUT
from investing_os.periods import trailing_start


class FixtureWorkflowTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="investing-os-workflow-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def invoke(self, *args, scoped=True):
        command = [sys.executable, "-B", "-m", "investing_os"]
        if scoped:
            command += ["--data-dir", str(self.root / "runtime")]
        return subprocess.run([*command, *args], cwd=CHECKOUT, capture_output=True, text=True)

    def test_custom_synthetic_import_requires_explicit_store(self):
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps(bundled_fixture()), encoding="utf-8")
        blocked = self.invoke("ingest-synthetic", str(fixture), scoped=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("explicit --data-dir", json.loads(blocked.stderr)["message"])
        imported = self.invoke("ingest-synthetic", str(fixture))
        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.assertEqual(json.loads(imported.stdout)["events"], 11)

    def test_report_reproduces_committed_history_without_overwriting(self):
        imported = self.invoke("ingest-demo", "--history")
        self.assertEqual(imported.returncode, 0, imported.stderr)
        destination = self.root / "example.md"
        created = self.invoke("analysis-report", "--output", str(destination))
        self.assertEqual(created.returncode, 0, created.stderr)
        report = destination.read_text(encoding="utf-8")
        self.assertIn("25.55 GBP", report)
        self.assertIn("2025-04-30", report)
        rejected = self.invoke("analysis-report", "--output", str(destination))
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(destination.read_text(encoding="utf-8"), report)

    def test_period_boundaries_and_structured_invalid_data(self):
        self.assertEqual(trailing_start("2025-02-28", "1m"), "2025-01-31")
        self.assertEqual(trailing_start("2024-02-29", "1y"), "2023-02-28")
        invalid = self.invoke("performance", "--period", "1d", "--end", "0001-01-01")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertEqual(json.loads(invalid.stderr)["status"], "error")
