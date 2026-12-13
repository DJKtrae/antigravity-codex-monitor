from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Barrier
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
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                             [("codex_quota_snapshot",)])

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
