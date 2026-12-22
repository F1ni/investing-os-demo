from pathlib import Path
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from investing_os.research import check_publication, research_index, research_report
from investing_os.paths import CHECKOUT


class ResearchDiscoveryTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="investing-os-research-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "research"
        self.company = self.root / "example-company"
        self.company.mkdir(parents=True)

    def write(self, name, content="# Example Company\n\n## Financial results\n"):
        (self.company / name).write_text(content, encoding="utf-8")

    def test_discovers_only_eligible_markdown_and_preserves_older_reports(self):
        self.write("2025-01-01-initial-review.md")
        self.write("2025-04-30-earnings-update.md")
        self.write("2025-04-30-earnings-update-design.md")
        self.write("2025-04-30-earnings-update.html", "<!doctype html>")
        self.write("2025-02-30-initial-review.md")
        self.write("2024-01-01-initial-review.md", "No title")
        runs = self.root / "runs"
        runs.mkdir()
        (runs / "2025-04-30-earnings-update.md").write_text("# Scratch\n", encoding="utf-8")
        items = research_index(self.root)
        self.assertEqual([item["file_date"] for item in items], ["2025-04-30", "2025-01-01"])
        self.assertEqual(items[0]["title"], "Example Company")
        self.assertNotIn("path", items[0])
        self.assertEqual([item["html_companion_status"] for item in items], ["present", "missing"])

    def test_rejects_path_traversal_unapproved_files_and_symlinks(self):
        self.write("2025-01-01-initial-review.md")
        self.assertIsNone(research_report(self.root, "../example-company", "2025-01-01-initial-review"))
        self.assertIsNone(research_report(self.root, self.company.name, "../2025-01-01-initial-review"))
        unrelated = self.root.parent / "outside.md"
        unrelated.write_text("# Outside\n", encoding="utf-8")
        alias = self.company / "2025-08-01-initial-review.md"
        try:
            alias.symlink_to(unrelated)
        except (OSError, NotImplementedError):
            self.skipTest("This host does not permit creating symlinks.")
        self.assertIsNone(research_report(self.root, self.company.name, alias.stem))
        directory_alias = self.root.parent / "aliased-research"
        directory_alias.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(research_index(directory_alias), [])

    def test_publication_metadata_and_verified_issuer_filter(self):
        stem = "2025-04-30-earnings-update"
        self.write(stem + ".md", "# Example Company\n\n## Results\n\nRevenue appears in the [filing](https://example.com/filing).\n")
        sidecar = self.company / (stem + ".report.json")
        self.assertEqual(check_publication(self.company.name, stem, self.root)["status"], "rejected")
        self.write("2025-01-01-initial-review.md")
        metadata = {"schema_version": 1, "research_date": "2025-04-30", "reporting_period": "Q1 2025",
                    "issuer_evidence": {"sample-issuer": "https://example.com/identity"},
                    "predecessor": "2025-01-01-initial-review"}
        sidecar.write_text(json.dumps(metadata), encoding="utf-8")
        self.assertIn("html_companion_required", check_publication(self.company.name, stem, self.root)["issues"])
        subprocess.run(
            [sys.executable, str(CHECKOUT / "reports" / "render.py"), str(self.company / (stem + ".md"))],
            check=True, capture_output=True,
        )
        result = check_publication(self.company.name, stem, self.root)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(research_index(self.root, issuer="sample-issuer")[0]["reporting_period"], "Q1 2025")
        self.assertTrue(research_index(self.root, issuer="sample-issuer")[0]["predecessor_available"])
        self.assertEqual(research_index(self.root, issuer="other"), [])
        self.write(stem + ".html", "<script>unexpected content</script>")
        self.assertIn("html_companion_does_not_match_render",
                      check_publication(self.company.name, stem, self.root)["issues"])
        metadata["research_date"] = "2025-05-01"
        sidecar.write_text(json.dumps(metadata), encoding="utf-8")
        self.assertEqual(research_index(self.root)[0]["metadata_status"], "invalid_sidecar")

    def test_publication_rejects_unreconciled_waterfall(self):
        stem = "2025-04-30-earnings-update"
        self.write(stem + ".md", """# Example Company

## Results

Read the [filing](https://example.com/filing).

| Item | GBP |
| --- | ---: |
| Opening | 100 |
| Movement | 20 |
| Closing | 40 |

<!-- chart: {"type":"waterfall","title":"Example","unit":"GBP","column":"GBP"} -->
""")
        (self.company / (stem + ".report.json")).write_text(json.dumps({
            "schema_version": 1, "research_date": "2025-04-30", "reporting_period": "Q1 2025",
            "issuer_evidence": {},
        }), encoding="utf-8")
        self.assertIn("waterfall_does_not_reconcile", check_publication(self.company.name, stem, self.root)["issues"])
