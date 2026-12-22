"""Discover dated company research under the project's public research root."""

from datetime import date
import json
import re
from urllib.parse import urlsplit

from reports.render import Report

from .paths import CHECKOUT

RESEARCH_ROOT = CHECKOUT / "research"
COMPANY_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
REPORT_STEM = re.compile(
    r"(?P<day>\d{4}-\d{2}-\d{2})-(?P<kind>initial-review|earnings-update|comparison)"
    r"(?:-phase-\d+|-v\d+)?"
)
MAX_REPORT_SIZE = 2 * 1024 * 1024
MAX_METADATA_SIZE = 16 * 1024


def eligible_root(root):
    return root.is_dir() and not root.is_symlink() and not root.is_junction()


def companion_status(path):
    companion = path.with_suffix(".html")
    try:
        if companion.is_symlink() or companion.is_junction():
            return "invalid"
        if not companion.exists():
            return "missing"
        if companion.is_file() and companion.stat().st_size > 0:
            return "present"
    except OSError:
        pass
    return "invalid"


def metadata_for(path, file_date):
    sidecar = path.with_suffix(".report.json")
    if sidecar.is_symlink():
        raise ValueError("Invalid report metadata file.")
    if not sidecar.exists():
        return {"research_date": None, "reporting_period": None, "issuer_evidence": {}, "predecessor": None}
    if not sidecar.is_file() or sidecar.stat().st_size > MAX_METADATA_SIZE:
        raise ValueError("Invalid report metadata file.")
    metadata = json.loads(sidecar.read_text(encoding="utf-8"))
    required = {"schema_version", "research_date", "reporting_period", "issuer_evidence"}
    if (not isinstance(metadata, dict) or not required <= metadata.keys() <= required | {"predecessor"}
            or type(metadata["schema_version"]) is not int or metadata["schema_version"] != 1):
        raise ValueError("Unsupported report metadata.")
    if metadata["research_date"] != file_date:
        raise ValueError("Report date must match the dated Markdown filename.")
    period = metadata["reporting_period"]
    if not isinstance(period, str) or not period.strip() or len(period) > 120:
        raise ValueError("The company reporting period is required.")
    evidence = metadata["issuer_evidence"]
    if not isinstance(evidence, dict):
        raise ValueError("Invalid issuer evidence.")
    for issuer, source in evidence.items():
        if not COMPANY_SLUG.fullmatch(issuer) or not isinstance(source, str) or len(source) > 1000:
            raise ValueError("An issuer needs a stable ID and a source URL.")
        url = urlsplit(source)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("An issuer needs an HTTPS evidence URL.")
    predecessor = metadata.get("predecessor")
    if predecessor is not None:
        match = REPORT_STEM.fullmatch(predecessor) if isinstance(predecessor, str) else None
        if match is None or date.fromisoformat(match["day"]).isoformat() > file_date or predecessor == path.stem:
            raise ValueError("Invalid predecessor report.")
    return {"research_date": file_date, "reporting_period": period, "issuer_evidence": evidence,
            "predecessor": predecessor}


def research_report(root, company, stem):
    if not eligible_root(root) or not COMPANY_SLUG.fullmatch(company) or company == "runs":
        return None
    match = REPORT_STEM.fullmatch(stem)
    if match is None:
        return None
    try:
        report_day = date.fromisoformat(match["day"])
        root = root.resolve()
        directory = root / company
        path = directory / (stem + ".md")
        if directory.is_symlink() or directory.is_junction() or path.is_symlink() or not path.is_file():
            return None
        if not path.resolve().is_relative_to(root) or path.stat().st_size > MAX_REPORT_SIZE:
            return None
        with path.open(encoding="utf-8-sig") as source:
            heading = source.readline(512).strip()
    except (OSError, ValueError):
        return None
    if not heading.startswith("# ") or not heading[2:].strip() or len(heading) >= 500:
        return None
    file_date = report_day.isoformat()
    try:
        metadata = metadata_for(path, file_date)
        metadata_status = "verified_format" if metadata["research_date"] else "legacy_filename_only"
    except (OSError, ValueError):
        metadata = {"research_date": None, "reporting_period": None, "issuer_evidence": {}, "predecessor": None}
        metadata_status = "invalid_sidecar"
    return {
        "company": company,
        "id": stem,
        "title": heading[2:].strip(),
        "file_date": file_date,
        "kind": match["kind"],
        "path": path,
        "metadata_status": metadata_status,
        "html_companion_status": companion_status(path),
        **metadata,
    }


def research_index(root=RESEARCH_ROOT, *, issuer=None):
    if not eligible_root(root):
        return []
    reports = []
    for company in root.iterdir():
        if not eligible_root(company) or company.name == "runs":
            continue
        for path in company.glob("*.md"):
            report = research_report(root, company.name, path.stem)
            if report is not None and (issuer is None or issuer in report["issuer_evidence"]):
                reports.append({key: value for key, value in report.items() if key != "path"})
    for report in reports:
        predecessor = report["predecessor"]
        report["predecessor_available"] = (
            bool(predecessor) and research_report(root, report["company"], predecessor) is not None
        )
    return sorted(reports, key=lambda row: (row["file_date"], row["company"], row["id"]), reverse=True)


def check_publication(company, report_id, root=RESEARCH_ROOT):
    report = research_report(root, company, report_id)
    if report is None:
        raise ValueError("Research report unavailable.")
    missing = []
    if report["metadata_status"] != "verified_format":
        missing.append("valid_report_metadata_required")
    predecessor = report["predecessor"]
    if predecessor and research_report(root, company, predecessor) is None:
        missing.append("predecessor_unavailable")
    try:
        renderer = Report()
        stylesheet = (CHECKOUT / "reports" / "report.css").read_text(encoding="utf-8")
        rendered = renderer.render(report["path"].read_text(encoding="utf-8-sig"), stylesheet)
        if not renderer.references:
            missing.append("in_text_sources_required")
        if '<p class="chart-note">Chart omitted. The displayed changes' in rendered:
            missing.append("waterfall_does_not_reconcile")
    except (OSError, ValueError, ArithmeticError, RecursionError):
        missing.append("report_rendering_failed")
    else:
        companion = report["path"].with_suffix(".html")
        expected_html = rendered.encode("utf-8")
        try:
            if report["html_companion_status"] == "invalid":
                missing.append("invalid_html_companion")
            elif report["html_companion_status"] == "missing":
                missing.append("html_companion_required")
            elif companion.stat().st_size != len(expected_html) or companion.read_bytes() != expected_html:
                missing.append("html_companion_does_not_match_render")
        except OSError:
            missing.append("invalid_html_companion")
    return {"status": "ready" if not missing else "rejected", "schema_version": 1,
            "report_id": report_id, "research_date": report["research_date"], "issues": missing}
