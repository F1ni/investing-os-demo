"""Run narrowly scoped refreshes in a broker process owned by the dashboard."""

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from .live_store import ACCOUNT_ID, checked_account_id, utc_now, utc_stamp
from .market_sync import load_market_config
from .paths import CHECKOUT, selected_credential_path


def connector_status():
    """Check the local interface in the broker process without loading keys."""
    try:
        result = subprocess.run(
            [sys.executable, "-E", "-s", "-m", "investing_os.broker_cli", "connector-status"],
            cwd=CHECKOUT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=True,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
        report = json.loads(result.stdout)
        if isinstance(report, dict) and report.get("operation") == "connector_status":
            status = report.get("connector")
            if status in ("ready", "missing", "incompatible"):
                return status
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return "unavailable"


class DashboardRefresh:
    def __init__(self, store, *, credentials=None, enabled=True):
        self._store = store
        self._credential_override = (Path(credentials).expanduser().absolute()
                                     if enabled and credentials is not None else None)
        self._enabled = enabled
        self._connector = connector_status() if enabled else "not_checked"
        self._lock = asyncio.Lock()
        self._startup = None
        self._task = None
        self._process = None
        self._closing = False
        self._status = {"state": "idle", "generation": 0, "started_at": None, "active_accounts": (), "counts": {},
                        "market_status": "idle"}

    def status(self):
        snapshot = self._status
        return {**snapshot, "enabled": self._enabled and self._connector == "ready",
                "connector": self._connector, "network_enabled": self._enabled,
                "active_accounts": list(snapshot["active_accounts"]),
                "counts": dict(snapshot["counts"])}

    def launch(self):
        """Schedule a single startup refresh after the dashboard is listening."""
        if self._enabled and self._connector == "ready" and self._startup is None:
            self._startup = asyncio.create_task(self._start_all())

    async def _start_all(self):
        try:
            await self.start()
        except (OSError, ValueError, sqlite3.Error):
            self._status = {**self._status, "state": "failed", "generation": 1, "counts": {"failed": 1}}

    async def start(self, account_id=None):
        if account_id is not None:
            checked_account_id(account_id)
        if not self._enabled or self._closing:
            return "offline"
        if self._connector != "ready":
            return "connector_unavailable"
        async with self._lock:
            if self._task is not None and not self._task.done():
                return "busy"
            accounts = await asyncio.to_thread(self._eligible_accounts, account_id)
            if self._closing:
                return "offline"
            if not accounts:
                return "no_accounts"
            self._begin(accounts)
            return "started"

    async def start_market(self):
        if not self._enabled or self._closing:
            return "offline"
        async with self._lock:
            if self._closing:
                return "offline"
            if self._task is not None and not self._task.done():
                return "busy"
            config = await asyncio.to_thread(load_market_config, self._store.path)
            if self._closing:
                return "offline"
            if not config.get("enabled") or config.get("provider") == "none":
                return "market_disabled"
            self._begin((), market_only=True)
            return "started"

    def _begin(self, accounts, *, credentials=None, sync_market=True, market_only=False):
        generation = self._status["generation"] + 1
        self._status = {"state": "running", "generation": generation, "started_at": utc_stamp(utc_now()),
                        "active_accounts": accounts, "counts": {}, "market_only": market_only}
        self._task = asyncio.create_task(self._run(accounts, credentials=credentials, sync_market=sync_market))

    async def connect_portfolio(self, fields):
        if not self._enabled or self._closing:
            return "offline"
        if self._connector != "ready":
            return "connector_unavailable"
        async with self._lock:
            if self._closing:
                return "offline"
            if self._task is not None and not self._task.done():
                return "busy"
            credentials = selected_credential_path(self._store.path, self._credential_override)
            result = await self._configure_portfolio(fields, credentials)
            account_id = result.get("account_id")
            if result.get("status") == "ready" and isinstance(account_id, str) and ACCOUNT_ID.fullmatch(account_id):
                if self._closing:
                    return "portfolio_saved"
                self._begin((account_id,), credentials=credentials, sync_market=False)
                return "portfolio_added"
            code = result.get("code")
            return code if isinstance(code, str) else "setup_error"

    async def _configure_portfolio(self, fields, credentials):
        options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                   else {"start_new_session": True})
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-E", "-s", "-m", "investing_os.broker_cli",
                "--data-dir", str(self._store.path.parent), "--credentials", str(credentials),
                "--dashboard-pipe", "dashboard-setup",
                cwd=CHECKOUT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, **options,
            )
            try:
                output, _ = await process.communicate(json.dumps(fields).encode("ascii"))
            except asyncio.CancelledError:
                self._terminate(process, force=True)
                await process.wait()
                raise
            report = json.loads(output)
        except (OSError, ValueError):
            return {}
        return report if isinstance(report, dict) and report.get("operation") == "dashboard_setup" else {}

    def _eligible_accounts(self, account_id):
        accounts = (self._store.list_accounts(include_disconnected=False) if account_id is None
                    else [self._store.get_account(account_id)])
        return tuple(row["id"] for row in accounts if row["connected"] and row["live_enabled"])

    async def _run(self, accounts, *, credentials=None, sync_market=True):
        if accounts and credentials is None:
            credentials = selected_credential_path(self._store.path, self._credential_override)
        counts = {}
        for index, account_id in enumerate(accounts):
            if self._closing:
                break
            outcome = await self._run_account(account_id, credentials)
            counts[outcome] = counts.get(outcome, 0) + 1
            self._status = {**self._status, "active_accounts": accounts[index + 1:], "counts": counts.copy()}
        market_status = "skipped"
        if sync_market and not self._closing:
            cfg = await asyncio.to_thread(load_market_config, self._store.path)
            if cfg.get("enabled") and cfg.get("provider") != "none":
                market_status = await self._run_market_sync()
        self._status = {**self._status, "state": "failed" if "failed" in counts or market_status == "failed" else "complete",
                        "active_accounts": (), "counts": counts, "market_status": market_status}

    async def _run_market_sync(self):
        options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                   else {"start_new_session": True})
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-E", "-s", "-m", "investing_os.broker_cli",
                "--data-dir", str(self._store.path.parent),
                "--dashboard-pipe", "market-sync",
                cwd=CHECKOUT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, **options,
            )
        except OSError:
            return "failed"
        self._process = process
        if self._closing:
            self._terminate(process)
        try:
            output = await process.stdout.read()
            await process.wait()
        except asyncio.CancelledError:
            self._terminate(process, force=True)
            await process.stdout.read()
            await process.wait()
            raise
        finally:
            process.stdin.close()
            self._process = None
        try:
            report = json.loads(output)
            if isinstance(report, dict) and report.get("operation") == "market_sync":
                return str(report.get("status", "failed"))
        except (ValueError, TypeError):
            pass
        return "failed"

    async def _run_account(self, account_id, credentials):
        options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                   else {"start_new_session": True})
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-E", "-s", "-m", "investing_os.broker_cli",
                "--data-dir", str(self._store.path.parent), "--credentials", str(credentials),
                "--dashboard-pipe", "refresh", "--account", account_id,
                cwd=CHECKOUT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, **options,
            )
        except OSError:
            return "failed"

        self._process = process
        if self._closing:
            self._terminate(process)
        try:
            output = await process.stdout.read()
            await process.wait()
        except asyncio.CancelledError:
            self._terminate(process, force=True)
            await process.stdout.read()
            await process.wait()
            raise
        finally:
            process.stdin.close()
            self._process = None
            if self._closing:
                await asyncio.to_thread(self._recover_interruption, account_id)
        return _outcome(process.returncode, output)

    @staticmethod
    def _terminate(process, *, force=False):
        if process is not None and process.returncode is None:
            try:
                process.kill() if force else process.terminate()
            except OSError:
                pass

    def _recover_interruption(self, account_id):
        try:
            self._store.recover_interrupted_refresh(account_id)
        except (OSError, ValueError, sqlite3.Error):
            # The next refresh can reclaim an interrupted attempt under the existing account lock.
            pass

    async def close(self):
        self._closing = True
        if self._startup is not None:
            await self._startup
        async with self._lock:
            pass  # Let an in-flight local credential write finish before shutting down.
        if self._task is None:
            return
        self._terminate(self._process)
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout=2)
        except TimeoutError:
            self._terminate(self._process, force=True)
            await self._task


def _outcome(returncode, output):
    if returncode != 0:
        return "failed"
    try:
        report = json.loads(output)
    except (ValueError, TypeError):
        return "failed"
    if isinstance(report, dict) and report.get("status") == "ready" and report.get("operation") == "refresh":
        for outcome in ("updated", "busy", "skipped"):
            if report.get("counts") == {outcome: 1}:
                return outcome
    return "failed"
