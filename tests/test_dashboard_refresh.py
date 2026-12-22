"""Dashboard refresh lifecycle checks with isolated SQLite and scripted children."""

import asyncio
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from investing_os.dashboard_refresh import DashboardRefresh
from investing_os.live_store import AccountStoreError, LiveStore, utc_now
from investing_os.paths import CHECKOUT, remember_credential_path


UPDATED = b'{"status":"ready","operation":"refresh","counts":{"updated":1}}'
CREATE_SUBPROCESS = asyncio.create_subprocess_exec


class BrokerProcess:
    def __init__(self):
        self.returncode = None
        self.started = asyncio.Event()
        self.done = asyncio.Event()
        self.terminated = False
        self.output = b""
        self.stdin = Mock()
        self.stdout = self

    async def read(self):
        self.started.set()
        await self.done.wait()
        return self.output

    async def wait(self):
        await self.done.wait()
        return self.returncode

    def exit(self, returncode=0, output=UPDATED):
        self.returncode = returncode
        self.output = output
        self.done.set()

    def terminate(self):
        self.terminated = True
        self.exit(-1, b"")


class DashboardRefreshTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = LiveStore(self.root / "accounts.sqlite3")
        self.first = self.store.add_account("Authorised original")["id"]
        self.store.activate_account(self.first, 123)
        self.unactivated = self.store.add_account("Awaiting activation")["id"]
        self.disconnected = self.store.add_account("Disconnected")["id"]
        self.store.activate_account(self.disconnected, 456)
        self.store.update_account(self.disconnected, connected=False)
        self.enterContext(patch("investing_os.dashboard_refresh.connector_status", return_value="ready"))
        self.spawn = self.enterContext(patch("investing_os.dashboard_refresh.asyncio.create_subprocess_exec"))

    async def wait(self, event):
        await asyncio.wait_for(event.wait(), timeout=3)

    async def wait_for_completion(self, refresh):
        async with asyncio.timeout(3):
            while refresh.status()["state"] == "running":
                await asyncio.sleep(0.01)

    async def test_startup_runs_once_and_deduplicates_concurrent_requests(self):
        process = BrokerProcess()
        self.spawn.return_value = process
        refresh = DashboardRefresh(self.store)
        self.addAsyncCleanup(refresh.close)
        self.spawn.assert_not_called()

        refresh.launch()
        await self.wait(process.started)
        self.assertEqual(refresh.status()["active_accounts"], [self.first])
        self.assertEqual(await asyncio.gather(refresh.start(), refresh.start(self.first)), ["busy", "busy"])
        refresh.launch()
        args, options = self.spawn.call_args
        self.assertEqual(args[:6], (sys.executable, "-E", "-s", "-m", "investing_os.broker_cli", "--data-dir"))
        self.assertEqual(Path(args[6]), self.root)
        self.assertEqual(args[7], "--credentials")
        self.assertEqual(Path(args[8]), self.root / ".env")
        self.assertEqual(args[9:], ("--dashboard-pipe", "refresh", "--account", self.first))
        self.assertEqual(options["cwd"], CHECKOUT)
        self.assertEqual(options["stdin"], subprocess.PIPE)
        self.assertNotIn("shell", options)
        process.exit()
        await self.wait_for_completion(refresh)
        refresh.launch()
        self.spawn.assert_called_once()
        self.assertEqual(refresh.status()["counts"], {"updated": 1})

    async def test_startup_and_manual_refresh_use_saved_path_and_session_override(self):
        custom = self.root / "External credentials" / ".env"
        custom.parent.mkdir()
        custom.touch()
        remember_credential_path(self.store.path, custom)

        for explicit, expected in ((None, custom), (self.root / ".env", self.root / ".env")):
            with self.subTest(explicit=explicit):
                refresh = DashboardRefresh(self.store, credentials=explicit)
                self.addAsyncCleanup(refresh.close)
                on_start, on_manual = BrokerProcess(), BrokerProcess()
                self.spawn.side_effect = [on_start, on_manual]

                refresh.launch()
                await self.wait(on_start.started)
                self.assertEqual(Path(self.spawn.call_args.args[8]), expected)
                on_start.exit()
                await self.wait_for_completion(refresh)

                self.assertEqual(await refresh.start(self.first), "started")
                await self.wait(on_manual.started)
                self.assertEqual(Path(self.spawn.call_args.args[8]), expected)
                self.assertEqual(self.spawn.call_args.args[-1], self.first)
                on_manual.exit()
                await self.wait_for_completion(refresh)
                self.assertEqual(refresh.status()["counts"], {"updated": 1})

    async def test_offline_disallows_startup_and_manual_refresh(self):
        with patch("investing_os.dashboard_refresh.selected_credential_path") as select_path:
            refresh = DashboardRefresh(self.store, enabled=False)
            refresh.launch()
            self.assertEqual(await refresh.start(self.first), "offline")
            self.assertEqual(await refresh.start(), "offline")
            await refresh.close()
        select_path.assert_not_called()
        self.spawn.assert_not_called()
        self.assertFalse(refresh.status()["enabled"])

    async def test_invalid_inactive_and_disconnected_targets_never_spawn(self):
        refresh = DashboardRefresh(self.store)
        self.addAsyncCleanup(refresh.close)
        with self.assertRaisesRegex(AccountStoreError, "invalid_account_id"):
            await refresh.start("--all")
        self.assertEqual(await refresh.start(self.unactivated), "no_accounts")
        self.assertEqual(await refresh.start(self.disconnected), "no_accounts")
        self.spawn.assert_not_called()

    async def test_all_refresh_continues_after_individual_failure(self):
        second = self.store.add_account("Secondary")["id"]
        self.store.activate_account(second, 789)
        failed, accepted = BrokerProcess(), BrokerProcess()
        self.spawn.side_effect = [failed, accepted]
        refresh = DashboardRefresh(self.store, credentials=self.root / "external" / ".env")
        self.addAsyncCleanup(refresh.close)

        self.assertEqual(await refresh.start(), "started")
        await self.wait(failed.started)
        failed.exit(1, b"Private child details")
        await self.wait(accepted.started)
        self.assertEqual(refresh.status()["active_accounts"], [second])
        self.assertEqual(refresh.status()["counts"], {"failed": 1})
        accepted.exit()
        await self.wait_for_completion(refresh)
        self.assertEqual([call.args[-1] for call in self.spawn.call_args_list], [self.first, second])
        self.assertEqual(self.spawn.call_args.args[8], str(self.root / "external" / ".env"))
        self.assertEqual(refresh.status()["counts"], {"failed": 1, "updated": 1})
        self.assertEqual(refresh.status()["state"], "failed")
        self.assertNotIn("Private child details", str(refresh.status()))

    async def test_shutdown_terminates_child_and_restart_can_refresh(self):
        process, restarted_process = BrokerProcess(), BrokerProcess()
        self.spawn.side_effect = [process, restarted_process]
        refresh = DashboardRefresh(self.store)
        self.addAsyncCleanup(refresh.close)
        self.assertEqual(await refresh.start(self.first), "started")
        await self.wait(process.started)
        self.store.start_attempt(self.first, utc_now(), scheduled=False, pending_only=False)
        await refresh.close()

        self.assertTrue(process.terminated)
        self.assertEqual(self.store.get_account(self.first)["status"], "interrupted")
        self.assertEqual(await refresh.start(), "offline")

        restarted = DashboardRefresh(self.store)
        self.addAsyncCleanup(restarted.close)
        restarted.launch()
        await self.wait(restarted_process.started)
        restarted_process.exit()
        await self.wait_for_completion(restarted)
        self.assertEqual(restarted.status()["counts"], {"updated": 1})

    async def test_shutdown_reaps_a_real_subprocess(self):
        spawned = asyncio.Event()
        child = None

        async def test_process(*args, **options):
            nonlocal child
            child = await CREATE_SUBPROCESS(args[0], "-E", "-s", "-c", "import time; time.sleep(60)", **options)
            spawned.set()
            return child

        self.spawn.side_effect = test_process
        refresh = DashboardRefresh(self.store)
        self.addAsyncCleanup(refresh.close)
        self.assertEqual(await refresh.start(self.first), "started")
        await self.wait(spawned)
        await asyncio.wait_for(refresh.close(), timeout=3)
        self.assertIsNotNone(child.returncode)

    async def test_broker_exits_when_its_dashboard_pipe_closes(self):
        child = await CREATE_SUBPROCESS(
            sys.executable, "-E", "-s", "-c",
            "from investing_os.broker_cli import watch_dashboard_parent; "
            "from time import sleep; watch_dashboard_parent(); print('ready', flush=True); sleep(60)",
            cwd=CHECKOUT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        try:
            self.assertEqual((await asyncio.wait_for(child.stdout.readline(), timeout=5)).strip(), b"ready")
            child.stdin.close()
            self.assertEqual(await asyncio.wait_for(child.wait(), timeout=5), 1)
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()

    async def test_broker_can_exit_normally_with_live_dashboard_pipe(self):
        child = await CREATE_SUBPROCESS(
            sys.executable, "-E", "-s", "-c",
            "from investing_os.broker_cli import watch_dashboard_parent; watch_dashboard_parent()",
            cwd=CHECKOUT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            self.assertEqual(await asyncio.wait_for(child.wait(), timeout=5), 0)
        finally:
            child.stdin.close()
            if child.returncode is None:
                child.kill()
                await child.wait()
