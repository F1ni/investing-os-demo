"""Serve research through the existing restricted Markdown renderer."""

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from reports.render import Report

from .paths import CHECKOUT
from .research import RESEARCH_ROOT, research_index, research_report

REPORT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'; sandbox"
)


def register_research_routes(app, templates, research_root=RESEARCH_ROOT):
    @app.get("/research", response_class=HTMLResponse)
    def library(request: Request, issuer: str | None = None):
        return templates.TemplateResponse(
            request=request,
            name="research.html",
            context={"active_page": "research", "reports": research_index(research_root, issuer=issuer)},
        )

    @app.get("/research/{company}/{report_id}", response_class=HTMLResponse)
    def report(company: str, report_id: str):
        item = research_report(research_root, company, report_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Research report unavailable.")
        try:
            markdown = item["path"].read_text(encoding="utf-8-sig")
            stylesheet = (CHECKOUT / "reports" / "report.css").read_text(encoding="utf-8")
            document = Report().render(markdown, stylesheet)
        except (OSError, ValueError, ArithmeticError, RecursionError):
            raise HTTPException(status_code=422, detail="Research report could not be rendered.") from None
        return HTMLResponse(document, headers={"Content-Security-Policy": REPORT_CSP})
