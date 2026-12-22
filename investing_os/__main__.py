"""Run the synthetic portfolio workflow with python -m investing_os."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys
from threading import Thread
from time import sleep
import webbrowser

from .analysis_report import DEMO_WATCHLIST, analysis_summary, export_analysis
from .attribution import attribution_summary
from .exports import export_transactions
from .fixture import bundled_benchmark, bundled_fixture, bundled_history, validate_fixture
from .mock_broker import sync_demo, sync_status
from .paths import database_path, external_path, private_database_path
from .performance import performance_summary
from .periods import PERIODS, trailing_start
from .portfolio import portfolio_summary
from .research import check_publication, research_index
from .risk import risk_summary
from .store import ReconciliationFailed, backup, ingest, status


def serve_dashboard(uvicorn, app, refresh, port, *, start_refresh=False, browser_path=None):
    class DashboardServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started and not self.should_exit:
                if start_refresh:
                    refresh.launch()
                if browser_path is not None:
                    url = f"http://127.0.0.1:{port}{browser_path}"
                    Thread(target=webbrowser.open, args=(url,), daemon=True).start()

        async def serve(self, sockets=None):
            try:
                await super().serve(sockets=sockets)
            finally:
                if refresh is not None:
                    await refresh.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, proxy_headers=False, access_log=False, workers=1)
    server = DashboardServer(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    return 0 if server.started else 1


def main():
    parser = argparse.ArgumentParser(description="Investing OS local dashboard and fixture tools.")
    parser.add_argument("--data-dir", type=Path, help="Runtime directory outside this checkout.")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest_command = commands.add_parser("ingest-demo", help="Validate, reconcile and import the bundled fixtures.")
    ingest_command.add_argument("--history", action="store_true", help="Include all four dated synthetic observations.")
    custom_ingest = commands.add_parser("ingest-synthetic", help="Import a declared synthetic JSON fixture to a chosen store.")
    custom_ingest.add_argument("fixture", type=Path)
    sync_command = commands.add_parser("sync-demo", help="Fetch and reconcile synthetic broker pages locally.")
    sync_command.add_argument("--history", action="store_true", help="Fetch the full archived synthetic series.")
    sync_command.add_argument("--runs", type=int, default=1, help="Number of consecutive local attempts.")
    sync_command.add_argument("--interval", type=float, default=1, help="Seconds between successive attempts.")
    commands.add_parser("sync-status", help="Check the latest committed synthetic sync status.")
    commands.add_parser("watchlist", help="List the synthetic fixture watchlist.")
    analysis_command = commands.add_parser("analysis-report", help="Read or export a synthetic portfolio review.")
    analysis_command.add_argument("--account")
    analysis_command.add_argument("--as-of")
    analysis_command.add_argument("--output", type=Path)
    commands.add_parser("status", help="Reconcile and show the latest committed synthetic snapshot.")
    backup_command = commands.add_parser("backup", help="Back up the synthetic SQLite store to a new file.")
    backup_command.add_argument("destination", type=Path)
    portfolio_command = commands.add_parser("portfolio", help="Read a reconciled synthetic portfolio snapshot.")
    export_command = commands.add_parser("export", help="Export processed synthetic transactions to a new file.")
    export_command.add_argument("--format", choices=("csv", "json"), required=True)
    export_command.add_argument("destination", type=Path)
    for command in (portfolio_command, export_command):
        command.add_argument("--account", help="Show one account by its synthetic ID.")
        command.add_argument("--as-of", help="Select an exact committed date (YYYY-MM-DD).")
    performance_command = commands.add_parser("performance", help="Calculate supported performance over committed dates.")
    performance_command.add_argument("--account")
    performance_command.add_argument("--end")
    start_options = performance_command.add_mutually_exclusive_group()
    start_options.add_argument("--start")
    start_options.add_argument("--period", choices=PERIODS)
    attribution_command = commands.add_parser("attribution", help="Explain GBP gain by supported component.")
    attribution_command.add_argument("--account")
    attribution_command.add_argument("--start")
    attribution_command.add_argument("--end")
    attribution_command.add_argument("--benchmark-demo", action="store_true", help="Compare the synthetic GBP reference.")
    risk_command = commands.add_parser("risk", help="Calculate direct allocation and historical risk where supported.")
    risk_command.add_argument("--account")
    risk_command.add_argument("--as-of")
    risk_command.add_argument("--compare-account")
    risk_command.add_argument("--holding", help="Existing instrument ID for an optional hypothetical.")
    risk_command.add_argument("--amount-gbp", help="User-specified GBP cash amount for the hypothetical.")
    research_command = commands.add_parser("research", help="List eligible dated company research.")
    research_command.add_argument("--issuer", help="Use only evidence-linked metadata for this issuer ID.")
    check_report = commands.add_parser("check-report", help="Verify research publication metadata and rendering.")
    check_report.add_argument("company")
    check_report.add_argument("report_id")
    dashboard_command = commands.add_parser("dashboard", help="Open the private dashboard on localhost.")
    dashboard_command.add_argument("--port", type=int, default=8765)
    dashboard_command.add_argument("--no-refresh", action="store_true",
                                   help="Open saved data without automatic or manual broker refresh.")
    dashboard_command.add_argument("--credentials", type=Path,
                                   help="Override the saved broker .env path for this dashboard session.")
    dashboard_command.add_argument("--demo", action="store_true", help="Open the dashboard with fictional data.")
    dashboard_command.add_argument("--no-browser", action="store_true", help="Run without opening a browser tab.")
    dashboard_command.add_argument("--startup-refresh", action="store_true",
                                   help="Refresh connected accounts when the dashboard opens.")
    ecb_command = commands.add_parser("ecb-rate", help="Calculate a dated FX rate from an official ECB CSV export.")
    ecb_command.add_argument("csv_path", type=Path)
    ecb_command.add_argument("source_currency")
    ecb_command.add_argument("target_currency")
    ecb_command.add_argument("observation_date")
    args = parser.parse_args()

    try:
        if args.command == "dashboard":
            if not 1 <= args.port <= 65535:
                raise ValueError("Port must be between 1 and 65535.")
            try:
                import uvicorn
                from .web import create_app, create_private_app
            except ModuleNotFoundError as error:
                if error.name not in {"uvicorn", "fastapi", "jinja2"}:
                    raise
                raise ValueError("Install the dashboard dependencies from requirements-dashboard.txt.") from None
            from .dashboard_refresh import DashboardRefresh
            from .live_store import LiveStore

            if args.demo:
                if args.credentials or args.no_refresh or args.startup_refresh:
                    raise ValueError("Use --demo without broker options.")
                path = database_path(args.data_dir)
                if not path.exists() and sync_demo(path, history=True)["status"] not in {"imported", "unchanged"}:
                    raise ValueError("Could not load the sample portfolios.")
                return serve_dashboard(uvicorn, create_app(path), None, args.port,
                                       browser_path=None if args.no_browser else "/")
            if args.no_refresh and args.startup_refresh:
                raise ValueError("Choose either --no-refresh or --startup-refresh.")
            path = private_database_path(args.data_dir)
            refresh = DashboardRefresh(LiveStore(path), credentials=args.credentials, enabled=not args.no_refresh)
            app = create_private_app(path, refresh=refresh)
            return serve_dashboard(uvicorn, app, refresh, args.port, start_refresh=args.startup_refresh,
                                   browser_path=None if args.no_browser else "/settings")
        if args.command == "ecb-rate":
            from .ecb import read_reference_rates, reference_rate

            with args.csv_path.open(encoding="utf-8-sig", newline="") as stream:
                rates = read_reference_rates(stream)
            result = reference_rate(rates, args.source_currency.upper(),
                                    args.target_currency.upper(), args.observation_date)
            print(json.dumps(result, indent=2))
            return 0
        path = database_path(args.data_dir)
        if args.command == "research":
            result = {"status": "ready", "schema_version": 1, "reports": research_index(issuer=args.issuer)}
        elif args.command == "check-report":
            result = check_publication(args.company, args.report_id)
        elif args.command == "watchlist":
            result = {"status": "ready", "data_class": "synthetic", "schema_version": 1, "items": DEMO_WATCHLIST}
        elif args.command == "analysis-report":
            if args.output is None:
                result = analysis_summary(path, args.account, as_of=args.as_of)
            else:
                result = export_analysis(path, args.output, args.account, as_of=args.as_of)
        elif args.command == "ingest-demo":
            fixtures = bundled_history() if args.history else [bundled_fixture()]
            for fixture in fixtures:
                result = ingest(path, fixture)
        elif args.command == "ingest-synthetic":
            if args.data_dir is None:
                raise ValueError("Choose an explicit --data-dir for the synthetic fixture collection.")
            limit = 4 * 1024 * 1024
            with external_path(args.fixture).open("rb") as stream:
                payload = stream.read(limit + 1)
            if len(payload) > limit:
                raise ValueError("The synthetic fixture exceeds four MiB.")
            result = ingest(path, validate_fixture(payload))
        elif args.command == "sync-demo":
            if not 1 <= args.runs <= 100 or not 0 <= args.interval <= 86_400:
                raise ValueError("Choose 1–100 runs and an interval between zero and 86,400 seconds.")
            for run in range(args.runs):
                if run:
                    sleep(args.interval)
                result = sync_demo(path, history=args.history)
                if result["status"] not in {"imported", "unchanged"}:
                    break
            if args.runs > 1:
                result["runs_attempted"] = run + 1
        elif args.command == "sync-status":
            result = sync_status(path)
        elif args.command == "status":
            result = status(path)
        elif args.command == "backup":
            result = backup(path, external_path(args.destination))
        elif args.command == "portfolio":
            result = portfolio_summary(path, args.account, as_of=args.as_of)
        elif args.command == "performance":
            end = args.end
            start = args.start
            if args.period:
                end = end or portfolio_summary(path, args.account)["as_of"]
                start = trailing_start(end, args.period) if end else None
            result = performance_summary(path, args.account, start=start, end=end)
        elif args.command == "attribution":
            benchmark = bundled_benchmark() if args.benchmark_demo else None
            result = attribution_summary(path, args.account, start=args.start, end=args.end, benchmark=benchmark)
        elif args.command == "risk":
            if bool(args.holding) != bool(args.amount_gbp):
                raise ValueError("Provide both an existing holding and a hypothetical GBP cash amount.")
            hypothetical = {"instrument_id": args.holding, "amount_gbp": args.amount_gbp} if args.holding else None
            result = risk_summary(path, args.account, as_of=args.as_of,
                                  hypothetical=hypothetical, compare_account=args.compare_account)
        else:
            result = export_transactions(path, args.destination, args.format, args.account, args.as_of)
    except ReconciliationFailed as error:
        result = {"status": "rejected", **error.result, "message": str(error)}
    except FileExistsError:
        result = {"status": "error", "message": "The destination already exists."}
    except (OSError, sqlite3.Error):
        result = {"status": "error", "message": "Could not access the synthetic store or backup."}
    except ValueError as error:
        result = {"status": "error", "message": str(error)}

    failed = result["status"] in {"rejected", "error"} or result.get("reconciled") is False
    print(json.dumps(result, indent=2), file=sys.stderr if failed else sys.stdout)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
