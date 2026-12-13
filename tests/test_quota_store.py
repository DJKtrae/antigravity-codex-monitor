from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Barrier, Event, Thread
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))

import dashboard_server as dashboard
import quota_store
import routing


class QuotaStoreTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="quota #%", dir=ROOT / "tests")))
        stack.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(self.home),
                                                  "ANTIGRAVITY_MONITOR_DATA_MODE": "shared",
                                                  "ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "0"}))
        self.quota = {"limit_id": "codex", "updated_ms": 1000, "primary": {"remaining_percent": 80.0}}
        self.sessions = self.home / "sessions"
        self.path = self.sessions / "rollout-original.jsonl"
        self.signature = (320, 123)

    def test_migrates_v17_snapshot_once_and_preserves_ledger(self):
        routing.save_codex_quota_snapshot(self.quota, self.path, self.signature)
        legacy = routing.database()
        before = legacy.read_bytes()
        self.assertFalse(quota_store.database().exists())
        self.assertEqual(quota_store.read_codex_quota_snapshot(), (self.quota, self.path, self.signature))
        self.assertEqual(legacy.read_bytes(), before)
        with closing(sqlite3.connect(quota_store.database())) as db:
            tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(tables, {"codex_quota_snapshots"})
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],
                             quota_store.QUOTA_SCHEMA_VERSION)

        newer_legacy = dict(self.quota, updated_ms=2000)
        routing.save_codex_quota_snapshot(newer_legacy, None, None)
        self.assertEqual(quota_store.read_codex_quota_snapshot(), (self.quota, self.path, self.signature))
        independent = dict(self.quota, updated_ms=1500)
        quota_store.save_codex_quota_snapshot(independent, None, None)
        self.assertEqual(routing.read_codex_quota_snapshot(), (newer_legacy, None, None))

    def test_import_reads_committed_wal_from_active_ledger(self):
        with closing(sqlite3.connect(routing.database())) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("PRAGMA user_version=17")
            db.execute("CREATE TABLE codex_quota_snapshot (id INTEGER PRIMARY KEY, quota TEXT, "
                       "source_path TEXT, source_signature TEXT, updated_ms INTEGER)")
            db.execute("INSERT INTO codex_quota_snapshot VALUES (1, ?, NULL, NULL, ?)",
                       (json.dumps(self.quota), self.quota["updated_ms"]))
            db.commit()
            self.assertEqual(quota_store.read_codex_quota_snapshot(), (self.quota, None, None))

    def test_concurrent_writes_retain_newest_codex_snapshot_without_creating_ledger(self):
        snapshots = [self.quota, dict(self.quota, updated_ms=2000),
                     dict(self.quota, limit_id="other", updated_ms=3000)]
        barrier = Barrier(len(snapshots))

        def save(quota):
            barrier.wait(timeout=5)
            return quota_store.save_codex_quota_snapshot(quota, None, None)

        with ThreadPoolExecutor(max_workers=len(snapshots)) as pool:
            list(pool.map(save, snapshots))
        self.assertEqual(quota_store.read_codex_quota_snapshot(), (snapshots[1], None, None))
        self.assertFalse(routing.database().exists())

    def test_read_only_verification_loads_old_data_without_creating_new_database(self):
        routing.save_codex_quota_snapshot(self.quota, None, None)
        with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "1"}):
            self.assertEqual(quota_store.read_codex_quota_snapshot(), (self.quota, None, None))
        self.assertFalse(quota_store.database().exists())

    def test_dashboard_restores_snapshot_and_retries_failed_write_in_quota_database(self):
        self.sessions.mkdir()
        self.path.write_text("", encoding="utf-8")
        stamp = dashboard.run_models.signature(self.path)
        with patch.multiple(dashboard, CODEX_HOME=self.home, SESSIONS_DIR=self.sessions,
                            STATE_DB=self.home / "state_missing.sqlite", _QUOTA_STATE={"root": None},
                            _QUOTA_FILE_CACHE=OrderedDict()), \
                patch.object(dashboard.routing, "now_ms", return_value=2500), \
                patch.object(dashboard._QUOTA_RPC_POOL, "submit"), \
                patch.object(dashboard.time, "monotonic", return_value=100) as clock:
            with patch.object(quota_store, "save_codex_quota_snapshot",
                              side_effect=sqlite3.OperationalError("database locked")) as save:
                with self.assertLogs(dashboard.__name__, level="WARNING"):
                    dashboard.remember_codex_quota(self.quota, self.path, stamp)
                save.assert_called_once()
            clock.return_value += dashboard._QUOTA_SAVE_RETRY_SEC
            self.assertEqual(dashboard.latest_codex_quota(), dict(self.quota, stale=False, age_ms=1500))
            self.assertEqual(quota_store.read_codex_quota_snapshot(), (self.quota, self.path, stamp))
            self.path.unlink()
            with patch.object(dashboard, "_QUOTA_STATE", {"root": None}):
                self.assertEqual(dashboard.latest_codex_quota(), dict(self.quota, stale=True, age_ms=1500))
        self.assertFalse(routing.database().exists())

    def test_dashboard_saves_account_snapshot_without_source_in_quota_database(self):
        with patch.object(dashboard, "_QUOTA_STATE", {"root": None}), \
                patch.object(dashboard, "account_rate_limits", return_value=self.quota):
            root = dashboard._quota_root()
            dashboard._refresh_account_quota(root)
        self.assertEqual(quota_store.read_codex_quota_snapshot(), (self.quota, None, None))
        self.assertFalse(routing.database().exists())

    def test_ready_snapshot_read_does_not_take_writer_lock(self):
        account = "acct:ready"
        quota_store.save_codex_quota_snapshot(self.quota, None, None, account_key=account)
        with closing(sqlite3.connect(quota_store.database(), timeout=0.1)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("""INSERT INTO codex_quota_snapshots(account_key,quota,source_path,
                source_signature,updated_ms) VALUES('acct:pending','{}',NULL,NULL,0)""")
            started = time.monotonic()
            self.assertEqual(quota_store.read_codex_quota_snapshot(account),
                             (self.quota, None, None))
            self.assertLess(time.monotonic() - started, 2,
                            "a ready read must not wait for the writer lock")
            writer.rollback()

    def test_concurrent_initialization_imports_legacy_once(self):
        self.sessions.mkdir()
        self.path.write_text('{"type":"event_msg"}\n', encoding="utf-8")
        stamp = quota_store.run_models.signature(self.path)
        routing.save_codex_quota_snapshot(self.quota, self.path, stamp)
        account = "acct:parallel"
        barrier = Barrier(4)

        def read():
            barrier.wait(timeout=5)
            return quota_store.read_codex_quota_snapshot(account)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: read(), range(4)))
        self.assertEqual(results, [(self.quota, self.path, stamp)] * 4)
        with closing(sqlite3.connect(quota_store.database())) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM codex_quota_snapshots").fetchone(), (1,))

        # A later legacy write must not overwrite the account's imported row.
        routing.save_codex_quota_snapshot(dict(self.quota, updated_ms=5000), self.path, stamp)
        self.assertEqual(quota_store.read_codex_quota_snapshot(account),
                         (self.quota, self.path, stamp))

    def test_account_switch_rejects_inflight_and_unattributed_snapshots(self):
        # An account-server sample with no verifiable source cannot be attributed.
        routing.save_codex_quota_snapshot(dict(self.quota, updated_ms=9000), None, None)
        auth = self.home / "auth.json"
        counter = [0]

        def set_account(name):
            counter[0] += 1
            auth.write_text(json.dumps({"tokens": {"account_id": name}}), encoding="utf-8")
            stamp = time.time_ns() + counter[0] * 1_000_000_000
            os.utime(auth, ns=(stamp, stamp))

        set_account("account-a")
        state = {"root": None}
        with patch.multiple(dashboard, CODEX_HOME=self.home, SESSIONS_DIR=self.sessions,
                            STATE_DB=self.home / "state_missing.sqlite",
                            _QUOTA_STATE=state, _QUOTA_FILE_CACHE=OrderedDict(),
                            _QUOTA_SCOPES={}):
            root_a = dashboard._quota_root()
            self.assertIsNone(quota_store.read_codex_quota_snapshot(root_a[2]))
            dashboard._save_quota(self.quota)
            self.assertEqual(quota_store.read_codex_quota_snapshot(root_a[2]),
                             (self.quota, None, None))

            started, release = Event(), Event()

            def slow_sample():
                started.set()
                self.assertTrue(release.wait(5))
                return dict(self.quota, updated_ms=8000)

            with patch.object(dashboard, "account_rate_limits", side_effect=slow_sample):
                worker = Thread(target=dashboard._refresh_account_quota, args=(state["root"],))
                worker.start()
                self.assertTrue(started.wait(5))
                set_account("account-b")
                root_b = dashboard._quota_scope()
                set_account("account-a")
                root_a2 = dashboard._quota_scope()
                self.assertEqual(root_a[2], root_a2[2])
                self.assertNotEqual(root_a[3], root_a2[3],
                                    "returning to the same account must advance the epoch")
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())

            # The in-flight sample from the old epoch is discarded.
            self.assertEqual(quota_store.read_codex_quota_snapshot(root_a[2]),
                             (self.quota, None, None))
            self.assertIsNone(quota_store.read_codex_quota_snapshot(root_b[2]))

    def test_verification_read_never_creates_or_repairs_the_quota_database(self):
        with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "1"}):
            self.assertIsNone(quota_store.read_codex_quota_snapshot("acct:missing"))
        self.assertFalse(quota_store.database().exists())

        quota_store.database().write_bytes(b"not a sqlite database")
        with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "1"}):
            self.assertIsNone(quota_store.read_codex_quota_snapshot("acct:missing"))
        self.assertEqual(quota_store.database().read_bytes(), b"not a sqlite database")
        # A damaged store is reported as unavailable instead of raising on reads.
        self.assertIsNone(quota_store.read_codex_quota_snapshot("acct:missing"))
