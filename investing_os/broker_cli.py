"""Broker-side account setup and bounded Trading 212 refresh operations."""

import argparse
from collections import Counter
from functools import partial
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Thread

from .broker_connector import authorized_reader, require_connector
from .trading212 import Trading212ReadError
from .paths import private_database_path, remember_credential_path, selected_credential_path


OWNER_COMMANDS = {
    "setup": "Guide the owner through read-only Trading 212 setup and a first refresh.",
    "rotate": "Replace the read-only key pair for an activated portfolio and verify it.",
    "test": "Verify an activated portfolio with a read-only refresh.",
    "reconnect": "Reactivate a saved portfolio with its original account number.",
    "delete": "Permanently delete a selected local portfolio and its credential entries.",
}


def parser():
    program = argparse.ArgumentParser(description=__doc__)
    program.add_argument("--data-dir", type=Path, help="Private runtime directory outside the checkout.")
    program.add_argument("--credentials", type=Path, help="Path of the external .env file. Never pass key values here.")
    program.add_argument("--confirm-live", action="store_true",
                         help="For activation only. Confirm applicable broker permission and owner consent.")
    program.add_argument("--dashboard-pipe", action="store_true", help=argparse.SUPPRESS)
    commands = program.add_subparsers(dest="command", required=True)
    for name, help_text in OWNER_COMMANDS.items():
        commands.add_parser(name, help=help_text)
    commands.add_parser("remember-credentials", help="Save the selected external .env path without contacting Trading 212.")
    activate = commands.add_parser("activate", help="Record owner confirmation and pin the account number locally.")
    activate.add_argument("--account", required=True, help="Local portfolio ID used in the account URL.")
    activate.add_argument("--broker-account-id", type=int, required=True,
                          help="Primary account number shown by Trading 212.")
    deactivate = commands.add_parser("deactivate", help="Revoke local activation without deleting account history.")
    deactivate.add_argument("--account", required=True)
    preflight = commands.add_parser("preflight", help="Check local activation without credentials or network.")
    preflight.add_argument("--account", required=True)
    refresh = commands.add_parser("refresh", help="Perform an explicitly authorised read-only sync.")
    scope = refresh.add_mutually_exclusive_group(required=True)
    scope.add_argument("--account")
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--pending", action="store_true")
    scope.add_argument("--scheduled", action="store_true")
    refresh.add_argument("--full-history", action="store_true",
                         help="Compatibility option. A normal refresh already replays bounded broker history.")
    backup = commands.add_parser("backup", help="Back up the private store, including sync metadata.")
    backup.add_argument("destination", type=Path)
    commands.add_parser("market-sync", help="Run one bounded, opt-in market-data cache sync pass.")
    commands.add_parser("connector-status", help="Check the local connector interface without refreshing.")
    commands.add_parser("dashboard-setup", help=argparse.SUPPRESS)
    return program


def run(args):
    from .live_store import LiveStore

    if args.command == "connector-status":
        try:
            require_connector()
        except Trading212ReadError as error:
            connector = "missing" if str(error) == "connector_missing" else "incompatible"
        else:
            connector = "ready"
        return {"status": "ready", "operation": "connector_status", "connector": connector}

    store = LiveStore(private_database_path(args.data_dir))
    if args.confirm_live and args.command != "activate":
        raise ValueError("Use --confirm-live only with activate.")
    if args.command == "dashboard-setup":
        if not args.dashboard_pipe or sys.stdin.isatty():
            raise ValueError
        return dashboard_setup(store, selected_credential_path(store.path, args.credentials))
    if args.command == "remember-credentials":
        if args.credentials is None:
            return {"status": "error", "operation": "remember_credentials",
                    "message": "Pass --credentials with the absolute path of the external .env file."}
        try:
            remember_credential_path(store.path, args.credentials)
        except (OSError, ValueError, RuntimeError):
            return {"status": "error", "operation": "remember_credentials",
                    "message": "Could not save the external credential file location."}
        return {"status": "ready", "operation": "remember_credentials", "network_used": False}
    if args.command in OWNER_COMMANDS:
        from .broker_onboarding import run_owner_command

        if args.command != "delete":
            require_connector()

        path = selected_credential_path(store.path, args.credentials)
        result = run_owner_command(args.command, store, path, partial(run_refresh, store))
        if args.command == "setup" and args.credentials is not None and result["status"] == "ready":
            try:
                remember_credential_path(store.path, path)
            except (OSError, ValueError, RuntimeError):
                result["message"] = "Setup succeeded. Use remember-credentials to save the credential file location."
        return result
    if args.command == "activate":
        if not args.confirm_live:
            raise ValueError("Explicit confirmation is required to activate a local account.")
        store.activate_account(args.account, args.broker_account_id)
        return {"status": "ready", "operation": "activate", "network_used": False}
    if args.command == "deactivate":
        store.deactivate_account(args.account)
        return {"status": "ready", "operation": "deactivate", "network_used": False}
    if args.command == "backup":
        if args.credentials:
            raise ValueError("Backup does not need broker options.")
        store.backup(args.destination)
        return {"status": "ready", "operation": "backup"}
    if args.command == "preflight":
        store.live_broker_account(args.account)
        return {"status": "ready", "operation": "preflight", "network_used": False}
    if args.command == "market-sync":
        from .market_sync import sync_market_data

        summary = sync_market_data(store)
        return {"operation": "market_sync", **summary}
    if args.full_history and not args.account:
        raise ValueError("Replay full history for one account at a time.")
    path = selected_credential_path(store.path, args.credentials)
    return run_refresh(store, path, args.account, scheduled=args.scheduled, pending=args.pending,
                       full_history=args.full_history)


def dashboard_setup(store, path):
    from .broker_config import checked_credential
    from .broker_onboarding import OWNER_ERRORS, OwnerInputError, checked_broker_number, configure_portfolio
    from .live_store import AccountStoreError, checked_account_id

    report = {"operation": "dashboard_setup", "status": "error"}
    try:
        require_connector()
    except Trading212ReadError:
        return {**report, "code": "connector_unavailable"}
    payload = sys.stdin.buffer.read(16_385)
    try:
        if len(payload) > 16_384:
            raise ValueError
        fields = json.loads(payload)
        if (not isinstance(fields, dict) or fields.get("consent") != "yes"
                or set(fields) not in (
                    {"display_name", "broker_number", "api_key", "api_secret", "consent"},
                    {"account_id", "broker_number", "api_key", "api_secret", "consent"},
                )):
            raise ValueError
        number = checked_broker_number(fields["broker_number"])
        pair = checked_credential(fields["api_key"]), checked_credential(fields["api_secret"])
        account_id = checked_account_id(fields["account_id"]) if "account_id" in fields else None
        account_id = configure_portfolio(store, path, number, pair, name=fields.get("display_name"),
                                         account_id=account_id, initial_setup=True)
    except (AccountStoreError, Trading212ReadError) as error:
        code = str(error)
        return {**report, "code": code if code in OWNER_ERRORS else "setup_error"}
    except OwnerInputError:
        return {**report, "code": "invalid_broker_number"}
    except (TypeError, ValueError):
        return {**report, "code": "invalid_setup"}
    return {"operation": "dashboard_setup", "status": "ready", "account_id": account_id}


def run_refresh(store, credential_path, account_id, *, scheduled=False, pending=False, full_history=False):
    from .live_sync import refresh_account

    if account_id:
        store.live_broker_account(account_id)
    factory = require_connector()
    unattended = scheduled or pending

    def reader_for(account_id):
        expected_account_id, run_token = store.broker_refresh_target(account_id, unattended=unattended)
        return authorized_reader(
            factory, account_id, credential_path=credential_path, expected_account_id=expected_account_id,
            verify_identity=partial(store.verify_broker_identity, unattended=unattended, run_token=run_token),
        )

    if account_id:
        outcomes = [refresh_account(store, account_id, reader_for, full_history=full_history)]
    else:
        accounts = store.list_accounts(include_disconnected=False)
        outcomes = [
            refresh_account(store, account["id"], reader_for, scheduled=scheduled, pending_only=pending)
            for account in accounts
            if account["live_enabled"] and (not unattended or account["scheduled_enabled"])
        ]
    return broker_results(outcomes)


def broker_results(outcomes):
    """Summarise runner outcomes without account identifiers or broker payloads."""
    from .live_sync import http_failure_details

    counts = {}
    http_failures = Counter()
    for outcome in outcomes:
        state = outcome.get("status")
        if state not in {"updated", "busy", "skipped"}:
            state = "failed"
            details = http_failure_details(outcome.get("code"))
            if details:
                http_failures[details] += 1
        counts[state] = counts.get(state, 0) + 1
    report = {"status": "error" if counts.get("failed") else "ready", "operation": "refresh", "counts": counts}
    if http_failures:
        report["http_failures"] = [
            {"code": code, "http_status": status, "endpoint": endpoint, "count": count}
            for (code, status, endpoint), count in sorted(http_failures.items())
        ]
    return report


def watch_dashboard_parent():
    def wait_for_pipe_close():
        try:
            os.read(sys.stdin.fileno(), 1)
        finally:
            # An abruptly closed dashboard cannot terminate us itself. The OS
            # releases the account lock and SQLite rolls back any uncommitted write.
            os._exit(1)

    Thread(target=wait_for_pipe_close, daemon=True).start()


def main():
    args = parser().parse_args()
    if args.dashboard_pipe:
        if args.command == "refresh":
            if not args.account or args.confirm_live:
                return 1
        elif args.command not in {"market-sync", "dashboard-setup"} or args.confirm_live:
            return 1
        if args.command != "dashboard-setup":
            watch_dashboard_parent()
    try:
        result = run(args)
    except Trading212ReadError:
        result = {"status": "error", "message": "Install a compatible local connector in Account settings."}
    except OSError:
        result = {"status": "error", "message": "Could not access the private runtime or configuration."}
    except (sqlite3.Error, TypeError):
        result = {"status": "error", "message": "The private store or sync runner could not complete the operation."}
    except ValueError:
        result = {"status": "error", "message": "Configuration or authorisation did not pass validation."}
    failed = result["status"] == "error"
    print(json.dumps(result), file=sys.stderr if failed else sys.stdout)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
