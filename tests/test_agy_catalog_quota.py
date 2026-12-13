"""Antigravity model catalog, quota parsing, persistence, API shape and panel UI."""
from contextlib import nullcontext
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "plugin"))

import agy_cli
import dashboard_server as dashboard
import monitor_actions
import routing

MODELS = (
    "\ufeffgemini-4-neon-high\tGemini 4 Neon (High)\r\n"
    "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\r\n"
    "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\r\n"
    "claude-opus-5-5-low\tClaude Opus 5.5 (Low)\r\n"
    "gemini-pro-orchestrator-neon\tNeon\r\n"
)

USAGE = (
    "Claude and GPT models\tWeekly Limit Remaining\t100%\t\r\n"
    "Gemini Models\tWeekly Limit Remaining\t11.5%\t2026-12-13T18:00:00+08:00\r\n"
    "Gemini Models\tFive Hour Limit Remaining\t87%\t2026-12-13T14:09:48Z\r\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\r\n"
    "Unknown group\tFive Hour Limit Remaining\t50%\t2026-12-13T10:00:00Z\r\n"
    "Gemini Models\tUnknown window\t50%\t2026-12-13T10:00:00Z\r\n"
)


class ModelParserTests(unittest.TestCase):
    def test_bom_crlf_full_ids_and_family_grouping(self):
        rows, invalid = agy_cli.parse_models(MODELS)
        self.assertEqual(invalid, 0)
        self.assertEqual([row["id"] for row in rows], [
            "gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-carbon-medium",
            "claude-opus-5-5-low", "gemini-pro-orchestrator-neon"])
        self.assertEqual([row["family"] for row in rows], [
            "gemini-4-neon", "gemini-4-neon", "gemini-4-carbon",
            "claude-opus-5-5", "gemini-pro-orchestrator"])
        self.assertEqual([row["variant"] for row in rows], ["high", "xhigh", "medium", "low", None])
        self.assertEqual(rows[0]["familyLabel"], "Gemini 4 Neon")
        self.assertEqual(rows[4]["label"], "Orchestrator (Neon)")
        self.assertEqual(rows[0]["efforts"], [])

    def test_variant_order_and_cli_first_family_order(self):
        text = (
            "z-family-high\tZ High\n"
            "a-family-medium\tA Medium\n"
            "z-family-none\tZ None\n"
            "z-family-low\tZ Low\n"
            "a-family-high\tA High\n"
            "z-family-custom\tZ Custom\n"
        )
        rows, _ = agy_cli.parse_models(text)
        self.assertEqual([row["family"] for row in rows],
                         ["z-family"] * 3 + ["a-family"] * 2 + ["z-family-custom"])
        self.assertEqual([row["variant"] for row in rows],
                         ["none", "low", "high", "medium", "high", None])

    def test_invalid_rows_are_skipped_and_counted(self):
        text = (
            "bad id!\tBad\n"
            "\tonly display\n"
            "missing-display\t\n"
            "three\tcolumns\there\n"
            "dup\tFirst\n"
            "dup\tSecond\n"
            "x" + "a" * 160 + "\tToo long\n"
            "control\tBad\x07name\n"
            "valid-id\tValid\n"
        )
        rows, invalid = agy_cli.parse_models(text)
        self.assertEqual([row["id"] for row in rows], ["dup", "valid-id"])
        self.assertEqual(rows[0]["label"], "First")
        self.assertEqual(invalid, 6)  # Every malformed row, not the duplicate.

    def test_empty_catalogue(self):
        self.assertEqual(agy_cli.parse_models(""), ([], 0))
        self.assertEqual(agy_cli.parse_models("\n\r\n")[0], [])

    def test_unknown_family_borrows_the_cli_title(self):
        rows, _ = agy_cli.parse_models("vendor-new-high\tVendor New (High)\n")
        self.assertEqual(rows[0]["familyLabel"], "Vendor New")
        self.assertEqual(rows[0]["variant"], "high")


class UsageParserTests(unittest.TestCase):
    def test_two_groups_four_windows_and_timezone_equivalent(self):
        parsed = agy_cli.parse_usage(USAGE)
        self.assertFalse(parsed["partial"])
        groups = parsed["groups"]
        self.assertEqual(groups["gemini"]["five_hour"], {
            "remaining_percent": 87.0, "window_minutes": 300,
            "resets_at_ms": 1797170988000})
        self.assertEqual(groups["gemini"]["weekly"], {
            "remaining_percent": 11.5, "window_minutes": 10080,
            "resets_at_ms": 1797156000000})
        self.assertEqual(groups["claude_gpt"]["five_hour"], {
            "remaining_percent": 100.0, "window_minutes": 300, "resets_at_ms": None})
        self.assertEqual(groups["claude_gpt"]["weekly"], {
            "remaining_percent": 100.0, "window_minutes": 10080, "resets_at_ms": None})
        self.assertEqual(parsed["unknown"], 2)

    def test_identical_duplicate_rows_merge_and_conflicts_become_null(self):
        merged = agy_cli.parse_usage(
            "Gemini Models\tFive Hour Limit Remaining\t42%\t2026-12-13T10:00:00Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t42%\t2026-12-13T18:00:00+08:00\n")
        self.assertEqual(merged["groups"]["gemini"]["five_hour"]["remaining_percent"], 42.0)
        conflict = agy_cli.parse_usage(
            "Gemini Models\tWeekly Limit Remaining\t42%\t\n"
            "Gemini Models\tWeekly Limit Remaining\t43%\t\n")
        self.assertTrue(conflict["partial"])
        self.assertIsNone(conflict["groups"]["gemini"]["weekly"])

    def test_invalid_percent_and_time_are_partial_not_fatal(self):
        for bad in ("-1%", "101%", "nan%", "Infinity%", "10", "1e2%"):
            with self.subTest(bad=bad):
                parsed = agy_cli.parse_usage(
                    "Gemini Models\tFive Hour Limit Remaining\t50%\t\n"
                    f"Claude and GPT models\tWeekly Limit Remaining\t{bad}\t\n")
                self.assertTrue(parsed["partial"])
                self.assertEqual(parsed["groups"]["gemini"]["five_hour"]["remaining_percent"], 50.0)
                self.assertIsNone(parsed["groups"]["claude_gpt"]["weekly"])
        bad_time = agy_cli.parse_usage(
            "Gemini Models\tFive Hour Limit Remaining\t50%\tnot-a-time\n")
        self.assertTrue(bad_time["partial"])
        self.assertEqual(bad_time["groups"]["gemini"]["five_hour"]["resets_at_ms"], None)
        self.assertEqual(bad_time["groups"]["gemini"]["five_hour"]["remaining_percent"], 50.0)

    def test_three_columns_and_trailing_empty_tab(self):
        self.assertIsNotNone(agy_cli.parse_usage(
            "Gemini Models\tFive Hour Limit Remaining\t0%\n")["groups"]["gemini"]["five_hour"])
        self.assertIsNotNone(agy_cli.parse_usage(
            "Gemini Models\tFive Hour Limit Remaining\t0%\t\n")["groups"]["gemini"]["five_hour"])
        self.assertIsNotNone(agy_cli.parse_usage(
            "Gemini Models\tFive Hour Limit Remaining\t0.5%\r\n")["groups"]["gemini"]["five_hour"])

    def test_no_known_window_is_an_invalid_sample(self):
        with self.assertRaises(ValueError):
            agy_cli.parse_usage("Unknown\tUnknown\t10%\t\n")
        with self.assertRaises(ValueError):
            agy_cli.parse_usage("Gemini Models\tFive Hour Limit Remaining\tbad\t\n")
        with self.assertRaises(ValueError):
            agy_cli.parse_usage("")


class CacheAndProcessTests(unittest.TestCase):
    def setUp(self):
        agy_cli.reset_caches()
        self.addCleanup(agy_cli.reset_caches)
        enter = patch.multiple(
            agy_cli,
            _identity=lambda cli=None: ("C:/agy.exe", 1, 2, "1.5.30", "C:/Users/test"),
            executables=MagicMock(executable=lambda name: "C:/agy.exe"),
        )
        enter.start()
        self.addCleanup(enter.stop)

    def wait_for_models(self):
        deadline = time.monotonic() + 5
        while agy_cli._model_pending is not None and time.monotonic() < deadline:
            time.sleep(.01)

    def wait_for_quota(self):
        deadline = time.monotonic() + 5
        while agy_cli._quota_pending and time.monotonic() < deadline:
            time.sleep(.01)

    def test_cold_catalogue_is_shared_and_then_cached(self):
        calls = []
        def run(cli, command):
            calls.append(command)
            time.sleep(.05)
            return MODELS, None
        with patch.object(agy_cli, "_run", side_effect=run):
            results = []
            threads = [threading.Thread(target=lambda: results.append(agy_cli.models("room")))
                       for _ in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(calls, ["models"])
            for result in results:
                self.assertEqual(len(result["models"]), 5)
                self.assertEqual(result["catalog_status"], "fresh")
            self.assertEqual(agy_cli.models("room")["catalog_status"], "fresh")
            self.assertEqual(calls, ["models"])

    def test_partial_catalogue_and_failure_keeps_the_last_good_rows(self):
        with patch.object(agy_cli, "_run", return_value=(MODELS, None)):
            first = agy_cli.models("room")
            self.assertEqual(first["catalog_status"], "fresh")
        agy_cli._model_entry["expires"] = 0
        with patch.object(agy_cli, "_run", return_value=(MODELS + "bad line\n", None)):
            agy_cli.models("room")  # Expired cache: answer immediately, refresh behind.
            self.wait_for_models()
            second = agy_cli.models("room")
            self.assertEqual(second["catalog_status"], "partial")
        agy_cli._model_entry["expires"] = 0
        with patch.object(agy_cli, "_run", return_value=(None, "timeout")):
            stale = agy_cli.models("room")
            self.assertEqual(stale["catalog_status"], "stale")
            self.wait_for_models()
            stale = agy_cli.models("room")
            self.assertEqual(stale["catalog_status"], "stale")
            self.assertEqual(stale["reason_code"], "timeout")
            self.assertEqual(len(stale["models"]), 5)

    def test_plain_snapshot_reads_never_start_a_query(self):
        with patch.object(agy_cli, "_run") as run:
            snapshot = agy_cli.quota()
            self.assertEqual(run.call_count, 0)
            self.assertEqual(snapshot["status"], "idle")
            self.assertIsNone(snapshot["updated_ms"])
            self.assertEqual(snapshot["groups"]["gemini"]["five_hour"], None)

    def test_quota_want_refreshes_once_and_force_is_throttled(self):
        calls = []
        def run(cli, command):
            calls.append(command)
            return USAGE, None
        with patch.object(agy_cli, "_run", side_effect=run), \
                patch.object(agy_cli, "FORCE_MIN_INTERVAL", 10):
            first = agy_cli.quota(want=True)
            self.assertEqual(first["status"], "loading")
            self.wait_for_quota()
            fresh = agy_cli.quota()
            self.assertEqual(fresh["status"], "fresh")
            self.assertEqual(fresh["groups"]["gemini"]["five_hour"]["remaining_percent"], 87.0)
            self.assertEqual(calls, ["usage"])
            agy_cli.quota(force=True)
            self.wait_for_quota()
            self.assertEqual(calls, ["usage", "usage"])
            agy_cli.quota(force=True)  # Inside the 10-second throttle.
            self.assertEqual(calls, ["usage", "usage"])
            agy_cli._quota_force_last = time.monotonic() - 11
            agy_cli.quota(force=True)
            self.wait_for_quota()
            self.assertEqual(calls, ["usage", "usage", "usage"])

    def test_quota_failure_keeps_the_last_sample_and_marks_stale(self):
        good = MagicMock(return_value=(USAGE, None))
        with patch.object(agy_cli, "_run", good):
            agy_cli.quota(want=True)
            self.wait_for_quota()
        updated = agy_cli.quota()["updated_ms"]
        with patch.object(agy_cli, "_run", return_value=(None, "command_failed")), \
                patch.object(agy_cli, "QUOTA_TTL", -1), \
                patch.object(agy_cli, "_quota_backoff_until", 0), \
                patch.object(agy_cli, "_quota_next", 0):
            agy_cli.quota(want=True)
            self.wait_for_quota()
            stale = agy_cli.quota()
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["reason_code"], "command_failed")
        self.assertEqual(stale["updated_ms"], updated)
        self.assertEqual(stale["groups"]["gemini"]["weekly"]["remaining_percent"], 11.5)


class FakeExecutableQuotaTests(unittest.TestCase):
    """Exercise the real `_run` path against a fake agy executable.

    These tests intentionally do not patch `_run`/`_identity`: the sampled
    state machine is what broke in production, and the fix must work through
    the same subprocess and identity code the server uses.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        agy_cli.reset_caches()
        self.addCleanup(agy_cli.reset_caches)
        self.addCleanup(self._drain)
        self.dir = Path(self.temp.name)

    def _drain(self):
        deadline = time.monotonic() + 30
        while agy_cli._quota_pending and time.monotonic() < deadline:
            time.sleep(.01)

    def _wait_for_quota(self):
        deadline = time.monotonic() + 30
        while agy_cli._quota_pending and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(agy_cli._quota_pending, "quota refresh did not finish")

    def _fake_cli(self, source):
        script = self.dir / "fake_agy.py"
        script.write_text(source, "utf-8")
        if os.name == "nt":
            shim = self.dir / "agy.cmd"
            shim.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', "utf-8")
            return str(shim)
        path = self.dir / "agy"
        path.write_text(f"#!{sys.executable}\n{source}", "utf-8")
        path.chmod(0o755)
        return str(path)

    def _usage_cli(self, counter=None):
        prefix = ""
        if counter is not None:
            prefix = f"with open({str(counter)!r}, 'a') as log: log.write('x\\n')\n"
        return self._fake_cli(prefix + f"import sys\nsys.stdout.write({USAGE!r})\n")

    def test_force_refresh_against_a_real_process_keeps_the_sample(self):
        cli = self._usage_cli()
        with patch.object(agy_cli.executables, "executable", return_value=cli):
            self.assertEqual(agy_cli.quota(force=True)["status"], "loading")
            self._wait_for_quota()
            snapshot = agy_cli.quota()
            self.assertIn(snapshot["status"], ("fresh", "partial"))
            self.assertIsNone(snapshot["reason_code"])
            for group in ("gemini", "claude_gpt"):
                for window in ("five_hour", "weekly"):
                    self.assertIsNotNone(
                        snapshot["groups"][group][window]["remaining_percent"],
                        f"{group}/{window} missing after a successful refresh")
            # Regression: the age used to be read as milliseconds against
            # second-valued thresholds, so a healthy sample expired after 0.9s.
            time.sleep(1.2)
            again = agy_cli.quota()
        self.assertEqual(again["status"], "fresh")
        self.assertEqual(again["updated_ms"], snapshot["updated_ms"])
        self.assertEqual(again["groups"], snapshot["groups"])

    def test_manual_refresh_commits_without_a_scheduled_task(self):
        cli = self._usage_cli()
        with patch.object(agy_cli.executables, "executable", return_value=cli):
            agy_cli._refresh_quota(None)
            snapshot = agy_cli.quota()
        self.assertEqual(snapshot["status"], "fresh")
        self.assertIsNone(snapshot["reason_code"])
        self.assertEqual(snapshot["groups"]["gemini"]["weekly"]["remaining_percent"], 11.5)

    def test_failed_process_reports_a_concrete_reason(self):
        cli = self._fake_cli("import sys\nsys.stdout.write('not a usage table\\n')\n")
        with patch.object(agy_cli.executables, "executable", return_value=cli):
            agy_cli.quota(force=True)
            self._wait_for_quota()
            snapshot = agy_cli.quota()
        self.assertEqual(snapshot["status"], "unavailable")
        self.assertEqual(snapshot["reason_code"], "invalid_output")
        self.assertEqual(snapshot["groups"], agy_cli._empty_groups())

    def test_exit_failure_reports_command_failed_and_missing_cli_reports_cli_missing(self):
        cli = self._fake_cli("import sys\nsys.exit(2)\n")
        with patch.object(agy_cli.executables, "executable", return_value=cli):
            agy_cli.quota(force=True)
            self._wait_for_quota()
            failed = agy_cli.quota()
        self.assertEqual(failed["status"], "unavailable")
        self.assertEqual(failed["reason_code"], "command_failed")
        with patch.object(agy_cli.executables, "executable", return_value=None):
            missing = agy_cli.quota(force=True)
        self.assertEqual(missing["status"], "unavailable")
        self.assertEqual(missing["reason_code"], "cli_missing")

    def test_repeated_force_and_poll_calls_do_not_restart_the_refresh(self):
        counter = self.dir / "calls"
        cli = self._usage_cli(counter)
        with patch.object(agy_cli.executables, "executable", return_value=cli), \
                patch.object(agy_cli, "FORCE_MIN_INTERVAL", 60):
            agy_cli.quota(force=True)
            for _ in range(5):
                agy_cli.quota(force=True)
                agy_cli.quota(want=True)
            self._wait_for_quota()
            snapshot = agy_cli.quota()
            for _ in range(5):
                polled = agy_cli.quota(want=True)
                self.assertEqual(polled["updated_ms"], snapshot["updated_ms"])
                self.assertEqual(polled["groups"], snapshot["groups"])
        self.assertEqual(counter.read_text("utf-8").count("x"), 1)

    def test_identity_change_while_refreshing_does_not_stick_in_loading(self):
        started, gate = threading.Event(), threading.Event()

        def run(cli, command):
            started.set()
            gate.wait(10)
            return USAGE, None

        identity = {"value": ("C:/agy.exe", 1, 2, "home")}
        with patch.object(agy_cli, "_identity", side_effect=lambda cli=None: identity["value"]), \
                patch.object(agy_cli.executables, "executable", return_value="C:/agy.exe"), \
                patch.object(agy_cli, "_run", side_effect=run):
            self.assertEqual(agy_cli.quota(force=True)["status"], "loading")
            event = agy_cli._quota_event
            self.assertTrue(started.wait(10))
            identity["value"] = ("C:/agy.exe", 9, 9, "home")
            # The poll notices the new identity and invalidates the in-flight task.
            self.assertEqual(agy_cli.quota()["status"], "idle")
            gate.set()
            self.assertTrue(event.wait(10))
            snapshot = agy_cli.quota()
        self.assertFalse(snapshot["refreshing"])
        self.assertIsNone(snapshot["reason_code"])
        self.assertEqual(snapshot["status"], "idle")

    def test_aged_sample_keeps_groups_and_reports_expiry(self):
        cli = self._usage_cli()
        with patch.object(agy_cli.executables, "executable", return_value=cli):
            agy_cli.quota(force=True)
            self._wait_for_quota()
            agy_cli._quota_sample_at -= 121_000  # 121 seconds in epoch-ms.
            stale = agy_cli.quota()
            self.assertEqual(stale["status"], "stale")
            self.assertIsNone(stale["reason_code"])
            self.assertEqual(stale["groups"]["gemini"]["weekly"]["remaining_percent"], 11.5)
            agy_cli._quota_sample_at -= 16 * 60 * 1000
            expired = agy_cli.quota()
        self.assertEqual(expired["status"], "stale")
        self.assertEqual(expired["reason_code"], "expired")
        self.assertEqual(expired["groups"]["claude_gpt"]["weekly"]["remaining_percent"], 100.0)


class ApiShapeTests(unittest.TestCase):
    def request(self, path):
        handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
        handler.path = path
        handler.wfile = BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.do_GET()
        return json.loads(handler.wfile.getvalue())

    def test_models_endpoint_shape(self):
        catalog = {"models": [{"id": "gemini-4-neon-high", "model": "gemini-4-neon-high",
                               "label": "Gemini 4 Neon (High)", "family": "gemini-4-neon",
                               "familyLabel": "Gemini 4 Neon", "variant": "high", "efforts": []}],
                   "catalog_status": "partial", "reason_code": None}
        configured = {"model": "gemini-4-neon-high", "requested_model": None}
        with patch.object(dashboard.monitor_actions, "models", AsyncMock(return_value=catalog)), \
                patch.object(dashboard.monitor_actions, "configured_model", return_value=configured):
            data = self.request("/api/models?executor=agy&conversation_id=room")
        self.assertEqual(data["models"], catalog["models"])
        self.assertEqual(data["configured"], configured)
        self.assertEqual(data["catalog_status"], "partial")
        self.assertIsNone(data["reason_code"])

    def test_state_endpoint_attaches_the_same_agy_snapshot(self):
        snapshot = {"status": "fresh", "refreshing": False, "updated_ms": 123,
                    "reason_code": None,
                    "groups": {"gemini": {"five_hour": None, "weekly": None},
                               "claude_gpt": {"five_hour": None, "weekly": None}}}
        seen = {}
        def fingerprint(*args, **kwargs):
            seen["agy"] = kwargs.get("agy_quota")
            return "fp"
        with patch.object(dashboard, "agy_quota_state", return_value=snapshot) as quota, \
                patch.object(dashboard, "compute_fingerprint", side_effect=fingerprint), \
                patch.object(dashboard, "build_state", return_value={"sessions": []}), \
                patch.object(dashboard, "add_conversation_tasks"), \
                patch.object(dashboard, "preferred_language", return_value="en"), \
                patch.object(dashboard, "_fit_state", side_effect=lambda data, *args: data), \
                patch.object(dashboard.monitor_context, "resolve",
                             return_value=dashboard.monitor_context.scope_for_ledger(routing.database())), \
                patch.object(dashboard, "panel_capabilities",
                             return_value=dict(monitor_actions.CAPABILITIES)):
            data = self.request("/api/state?conversation_id=&agy_quota=want")
        self.assertEqual(data["agy_quota"], snapshot)
        self.assertEqual(data["capabilities"], monitor_actions.CAPABILITIES)
        self.assertEqual(seen["agy"], snapshot)
        quota.assert_called_once_with(force=False, want=True)


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ledger = Path(temporary.name) / "ledger.sqlite"
        self.root = Path(temporary.name)
        manager = routing.use_ledger(self.ledger)
        manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        self.env = patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def prepare(self, **kwargs):
        return routing.prepare("room", "dispatch-1", "Do work", str(self.root), "read-only",
                               "medium", defer_start=True, **kwargs)

    def row(self, sql, args=()):
        with routing.connection() as db:
            return db.execute(sql, args).fetchone()

    def test_v19_database_migrates_agy_storage(self):
        with routing.connection(True):
            pass
        raw = sqlite3.connect(self.ledger)
        try:
            raw.execute("DROP TABLE agy_settings")
            raw.execute("ALTER TABLE jobs DROP COLUMN requested_agy_model")
            raw.execute("ALTER TABLE jobs DROP COLUMN launch_agy_model")
            raw.execute("ALTER TABLE dispatch_inputs DROP COLUMN agy_model")
            raw.execute("PRAGMA user_version=19")
            raw.commit()
        finally:
            raw.close()
        with routing.connection(True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
            self.assertIn("model", {row["name"] for row in db.execute("PRAGMA table_info(agy_settings)")})
            for table, column in (("jobs", "requested_agy_model"), ("jobs", "launch_agy_model"),
                                  ("dispatch_inputs", "agy_model")):
                self.assertIn(column, {row["name"] for row in db.execute(f"PRAGMA table_info({table})")})

    def test_conversation_preset_and_pending_override_are_separate(self):
        self.prepare(agy_model="gemini-4-neon-high")
        self.assertEqual(self.row("SELECT requested_agy_model FROM jobs WHERE id=?", ("dispatch-1",))[0],
                         "gemini-4-neon-high")
        self.assertEqual(self.row("SELECT agy_model FROM dispatch_inputs WHERE id=?", ("dispatch-1",))[0],
                         "gemini-4-neon-high")
        routing.save_agy_model_settings("room", model="claude-opus-5-5-low")
        self.assertEqual(self.row("SELECT model FROM agy_settings WHERE conversation=?", ("room",))[0],
                         "claude-opus-5-5-low")
        routing.save_agy_model_settings("room", model="", dispatch_id="dispatch-1")
        self.assertEqual(self.row("SELECT requested_agy_model FROM jobs WHERE id=?", ("dispatch-1",))[0], "")
        routing.save_agy_model_settings("room", dispatch_id="dispatch-1", clear_override=True)
        self.assertIsNone(self.row("SELECT requested_agy_model FROM jobs WHERE id=?", ("dispatch-1",))[0])

    def test_duplicate_prepare_must_reuse_the_original_agy_input(self):
        self.prepare(agy_model="gemini-4-neon-high")
        routing.save_agy_model_settings("room", model="claude-opus-5-5-low", dispatch_id="dispatch-1")
        with patch.object(routing, "executable",
                          side_effect=lambda name: "cli" if name in ("codex", "agy") else None), \
                patch.object(routing, "discover_executable", return_value=None):
            # The edited pending override does not rewrite the original input snapshot.
            self.assertEqual(routing.prepare("room", "dispatch-1", "Do work", str(self.root), "read-only",
                                             "medium", agy_model="gemini-4-neon-high")["status"], "pending")
            with self.assertRaises(ValueError):
                routing.prepare("room", "dispatch-1", "Do work", str(self.root), "read-only",
                                "medium", agy_model="gemini-4-carbon-medium")

    def test_start_job_freezes_the_override_or_the_conversation_default(self):
        self.prepare(agy_model="")
        routing.save_agy_model_settings("room", model="claude-opus-5-5-low")
        with patch.object(routing, "claim_job_resources", return_value=MagicMock(record=lambda: {})), \
                patch.object(routing, "check_resume"), \
                patch.object(routing, "codex_environment", return_value={}), \
                patch.object(routing.subprocess, "Popen") as popen, \
                patch("updates.monitor.local_state", return_value={"reload_required": False}):
            popen.return_value.pid = 99
            with routing.connection(True) as db:
                routing.start_job(db, "dispatch-1", "agy")
        self.assertIsNone(self.row("SELECT launch_agy_model FROM jobs WHERE id=?", ("dispatch-1",))[0])
        self.assertEqual(self.row("SELECT status FROM jobs WHERE id=?", ("dispatch-1",))[0], "running")

    def test_conversation_default_is_frozen_when_no_override_exists(self):
        self.prepare()
        routing.save_agy_model_settings("room", model="gemini-4-carbon-medium")
        with patch.object(routing, "claim_job_resources", return_value=MagicMock(record=lambda: {})), \
                patch.object(routing, "check_resume"), \
                patch.object(routing, "codex_environment", return_value={}), \
                patch.object(routing.subprocess, "Popen") as popen, \
                patch("updates.monitor.local_state", return_value={"reload_required": False}):
            popen.return_value.pid = 99
            with routing.connection(True) as db:
                routing.start_job(db, "dispatch-1", "agy")
        self.assertEqual(self.row("SELECT launch_agy_model FROM jobs WHERE id=?", ("dispatch-1",))[0],
                         "gemini-4-carbon-medium")

    def test_native_continuation_uses_the_cli_session_model(self):
        routing.prepare("room", "dispatch-1", "Continue", str(self.root), "read-only", "medium",
                        "conversation-1", defer_start=True)
        routing.save_agy_model_settings("room", model="gemini-4-carbon-medium")
        with patch.object(routing, "claim_job_resources", return_value=MagicMock(record=lambda: {})), \
                patch.object(routing, "check_resume"), \
                patch.object(routing, "codex_environment", return_value={}), \
                patch.object(routing.subprocess, "Popen") as popen, \
                patch("updates.monitor.local_state", return_value={"reload_required": False}):
            popen.return_value.pid = 99
            with routing.connection(True) as db:
                routing.start_job(db, "dispatch-1", "agy")
        self.assertIsNone(self.row("SELECT launch_agy_model FROM jobs WHERE id=?", ("dispatch-1",))[0])

    def test_resume_with_a_new_model_is_rejected(self):
        routing.prepare("room", "dispatch-1", "Continue", str(self.root), "read-only", "medium",
                        "conversation-1", defer_start=True, agy_model="gemini-4-neon-high")
        with self.assertRaisesRegex(ValueError, "更换模型请新开任务"):
            with routing.connection(True) as db:
                routing.start_job(db, "dispatch-1", "agy")

    def test_non_agy_executor_rejects_an_explicit_agy_model(self):
        self.prepare(agy_model="gemini-4-neon-high")
        with self.assertRaises(routing.ModelPolicyError) as error:
            with routing.connection(True) as db:
                routing.start_job(db, "dispatch-1", "codex")
        self.assertEqual(error.exception.code, "model_requires_agy")

    def test_run_agy_adds_only_the_model_argument(self):
        import dispatch_worker
        job = dict(id="one", attempt_id="attempt", conversation="room", prompt="Return 42",
                   cwd=str(self.root), mode="read-only", resume="", launch_agy_model="gemini-4-neon-high")
        lines = MagicMock()
        lines.get.side_effect = [None]
        child = MagicMock()
        child.wait.return_value = 0
        spawn = MagicMock()
        spawn.return_value.__enter__.return_value = child
        stopped = MagicMock()
        stopped.is_set.return_value = False
        trace = {"events": []}
        with patch.object(dispatch_worker.routing, "executable", return_value="agy"), \
                patch.object(dispatch_worker.routing, "attempt_cancelled", return_value=False), \
                patch.object(dispatch_worker, "save"), \
                patch.object(dispatch_worker.dsh_control, "live_run") as live, \
                patch.object(dispatch_worker.dsh_control, "command", side_effect=lambda args, _: args), \
                patch.object(dispatch_worker.dsh_control, "watch", return_value=nullcontext(stopped)), \
                patch.object(dispatch_worker.subprocess, "Popen", spawn), \
                patch.object(dispatch_worker, "stdout_queue", return_value=lines):
            live.return_value.__enter__.return_value = ({"run_token": "t"}, MagicMock())
            dispatch_worker.run_agy(job, trace, None)
        args = spawn.call_args.args[0]
        self.assertEqual(args[args.index("--model") + 1], "gemini-4-neon-high")
        self.assertNotIn("--effort", args)
        self.assertEqual(trace["model"], "gemini-4-neon-high")
        self.assertEqual(trace["model_source"], "specified")


class BuiltPanelTests(unittest.TestCase):
    def setUp(self):
        self.html = (ROOT / "plugin/ui/app.html").read_text("utf-8")
        self.source = (ROOT / "ui-src/app.ts").read_text("utf-8")
        self.english = json.loads((ROOT / "ui-src/en.json").read_text("utf-8"))

    def test_quota_card_and_model_entry_are_in_the_packaged_panel(self):
        for marker in ('id="agy-quota-section"', 'id="agy-quota-refresh"', 'id="agy-quota-status"',
                       'data-agy-group="gemini"', 'data-agy-group="claude_gpt"',
                       'data-agy-window="five_hour"', 'data-agy-window="weekly"',
                       'role="group" aria-labelledby="agy-group-gemini"',
                       'id="choice-agy-settings"', 'id="codex-quota-section"'):
            self.assertIn(marker, self.html)
        self.assertEqual(self.html.count('data-agy-window="five_hour"'), 2)
        self.assertEqual(self.html.count('data-agy-window="weekly"'), 2)

    def test_model_dialog_has_grouping_default_and_manual_paths(self):
        for marker in ("model-option-group", "model-group-label", "list_agy_models",
                       "save_agy_model_settings", "agy_model", "AGY_VARIANT_LABELS"):
            self.assertIn(marker, self.source)
        for label in ("使用 CLI 默认模型", "沿用对话模型", "输入模型 ID", "模型目录不完整",
                      "当前目录未列出此模型", "目录暂不可用，可手动输入模型 ID"):
            self.assertIn(label, self.source)
            self.assertIn(label, self.english)

    def test_quota_copy_is_localized(self):
        for label in ("额度", "刷新 Antigravity 额度", "Gemini 模型", "Claude 与 GPT 模型",
                      "5 小时窗口", "每周窗口", "正在查询 Antigravity 额度…",
                      "部分额度暂无数据", "暂无法读取 Antigravity 额度"):
            self.assertIn(label, self.english)


@unittest.skipUnless(__import__("test_multitask_ui").chromium(), "requires Chromium")
class AgyPanelBrowserTests(unittest.TestCase):
    PAGE = r'''<!doctype html><meta charset="utf-8"><body data-result="loading">
<iframe style="width:1200px;height:800px;border:0"></iframe><script>
const frame=document.querySelector('iframe'), doc=()=>frame.contentDocument, q=s=>doc().querySelector(s);
const wait=ms=>new Promise(r=>setTimeout(r,ms));
const until=async(fn,label)=>{for(let i=0;i<250;i++){try{if(fn())return}catch(e){}await wait(20)}throw new Error(label)};
const assert=(v,l)=>{if(!v)throw new Error(l)};
const now=Date.now();
const catalog={models:[
  {id:'gemini-4-neon-high',model:'gemini-4-neon-high',label:'Gemini 4 Neon (High)',family:'gemini-4-neon',familyLabel:'Gemini 4 Neon',variant:'high',efforts:[]},
  {id:'gemini-4-neon-xhigh',model:'gemini-4-neon-xhigh',label:'Gemini 4 Neon (XHigh)',family:'gemini-4-neon',familyLabel:'Gemini 4 Neon',variant:'xhigh',efforts:[]},
  {id:'claude-opus-5-5-low',model:'claude-opus-5-5-low',label:'Claude Opus 5.5 (Low)',family:'claude-opus-5-5',familyLabel:'Claude Opus 5.5',variant:'low',efforts:[]}
],configured:{model:'gemini-4-neon-high',requested_model:null},catalog_status:'fresh',reason_code:null};
const quota={status:'fresh',refreshing:false,updated_ms:now,reason_code:null,groups:{
  gemini:{five_hour:{remaining_percent:87,window_minutes:300,resets_at_ms:now+3600000},
          weekly:{remaining_percent:11.5,window_minutes:10080,resets_at_ms:now+86400000}},
  claude_gpt:{five_hour:{remaining_percent:100,window_minutes:300,resets_at_ms:null},
              weekly:{remaining_percent:42,window_minutes:10080,resets_at_ms:null}}}};
let state={history_version:3,sessions:[],conversation_id:'chat',route_executor:'agy',language:'zh-CN',
  capabilities:{dispatch:true,models:true,delete:true,agy_models:true,agy_quota:true},
  default_agy_model:'gemini-4-neon-high',executors:{codex:{available:true},dsh:{available:true},claude:{available:true},agy:{available:true}},
  codex_quota:{plan_type:'plus',updated_ms:now,primary:{remaining_percent:60,window_minutes:300,resets_at_ms:now+3600000},secondary:null},
  agy_quota:quota};
let forceCalls=0, saves=[], pending=false;
const post=m=>frame.contentWindow.postMessage({jsonrpc:'2.0',...m},location.origin);
const reply=(id,data)=>post({id,result:{content:[],structuredContent:data}});
const push=()=>post({method:'ui/notifications/tool-result',params:{content:[],structuredContent:state}});
window.addEventListener('message',({source,data})=>{
  if(source!==frame.contentWindow||data.id==null)return;
  if(data.method==='ui/initialize')return post({id:data.id,result:{protocolVersion:data.params.protocolVersion,
    hostInfo:{name:'agy-test',version:'1'},hostCapabilities:{serverTools:{}},hostContext:{theme:'light'}}});
  const name=data.params?.name, args=data.params?.arguments||{};
  if(name==='get_codex_state'){
    if(args.agy_quota==='force')forceCalls++;
    return reply(data.id,state);
  }
  if(name==='list_agy_models')return reply(data.id,catalog);
  if(name==='save_agy_model_settings'){
    saves.push(args);
    if(args.dispatch_id&&state.pending_choice)state.pending_choice.requested_agy_model=args.model;
    else state.default_agy_model=args.model;
    return reply(data.id,state);
  }
  if(name==='confirm_monitor_dispatch'){pending=false;state.pending_choice=null;return reply(data.id,state)}
  reply(data.id,state);
});
const click=el=>el.dispatchEvent(new MouseEvent('click',{bubbles:true}));
async function run(){
  frame.src='panel.html';
  await until(()=>q('#model-settings-btn')&&!q('#model-settings-btn').hidden,'toolbar');
  for(const width of [1200,800,380,360]){
    frame.style.width=width+'px';
    for(const lang of ['zh-CN','en']){
      state.language=lang; push();
      await until(()=>doc().documentElement.lang===lang,'language '+lang);
      const button=q('#model-settings-btn');
      assert(button.getBoundingClientRect().right<=width+1,'model pill outside '+width);
      click(button);
      await until(()=>q('#model-settings')?.open,'dialog '+width);
      const dialog=q('#model-settings');
      await until(()=>dialog.querySelector('.model-option-group'),'catalogue '+width);
      assert(dialog.getBoundingClientRect().width<=width+1,'dialog too wide '+width);
      assert(dialog.querySelector('.model-option-group[aria-label="Gemini 4 Neon"]'),'gemini group');
      assert(dialog.querySelector('.model-option-group[aria-label="Claude Opus 5.5"]'),'claude group');
      assert(dialog.querySelector('[role="option"][data-model=""]'),'CLI default option');
      assert(!dialog.querySelector('#effort-picker')||dialog.querySelector('#effort-picker').hidden,'effort hidden');
      const options=[...dialog.querySelectorAll('[role="option"]')].filter(o=>o.dataset.model);
      click(options.find(o=>o.dataset.model==='gemini-4-neon-xhigh')||options[0]);
      click(q('#model-confirm'));
      await until(()=>!q('#model-settings').open,'close');
      assert(saves.length>0,'saved '+(saves.at(-1)?.model||''));
      assert(saves.at(-1).model==='gemini-4-neon-xhigh','save model');
      const quotaBtn=q('#codex-quota-btn');
      click(quotaBtn);
      await until(()=>q('#codex-quota-card').matches(':popover-open'),'quota open');
      const card=q('#codex-quota-card');
      assert(!q('#agy-quota-section').hidden,'agy section');
      const agyRows=[...card.querySelectorAll('[data-agy-group]')];
      assert(agyRows.length===4,'four rows');
      assert(agyRows.every(row=>row.getBoundingClientRect().width>0),'rows visible');
      assert(card.getBoundingClientRect().right<=width+1,'card outside '+width);
      const refresh=q('#agy-quota-refresh'), rect=refresh.getBoundingClientRect();
      assert(rect.width>=44&&rect.height>=44,'refresh touch target');
      const before=forceCalls; click(refresh);
      await until(()=>forceCalls>before,'force refresh');
      card.hidePopover(); await wait(20);
    }
  }
  // Single-dispatch override: choose a model for the pending task, then clear it
  // back to "use conversation model" from the same dialog.
  frame.style.width='380px';
  state.pending_choice={dispatch_id:'p1',prompt:'pending task',mode:'read-only',cwd:'',requested_agy_model:null};
  push();
  await until(()=>q('#first-choice')?.open,'pending choice');
  assert(q('#choice-agy-settings')?.getClientRects().length>0,'pending agy settings button');
  click(q('#choice-agy-settings'));
  await until(()=>q('#model-settings')?.open,'pending model dialog');
  await until(()=>q('#model-options').querySelector('.model-option-group'),'pending catalog');
  const pendingOptions=[...q('#model-options').querySelectorAll('[role="option"]')];
  assert(pendingOptions.some(o=>o.dataset.inherit==='1'),'inherit option');
  click(pendingOptions.find(o=>o.dataset.model==='gemini-4-neon-xhigh'));
  click(q('#model-confirm'));
  await until(()=>!q('#model-settings').open,'pending save close');
  assert(saves.at(-1).dispatch_id==='p1'&&saves.at(-1).model==='gemini-4-neon-xhigh','pending override');
  click(q('#choice-agy-settings'));
  await until(()=>q('#model-settings')?.open,'pending reopen');
  await until(()=>q('#model-options').querySelector('.model-option-group'),'pending reopen catalog');
  const inherit=[...q('#model-options').querySelectorAll('[role="option"]')].find(o=>o.dataset.inherit==='1');
  click(inherit);
  click(q('#model-confirm'));
  await until(()=>!q('#model-settings').open,'clear close');
  assert(saves.at(-1).dispatch_id==='p1'&&saves.at(-1).model===null,'pending cleared');
  document.body.dataset.result='passed';
}
run().catch(error=>{document.body.dataset.result=String(error&&error.message||error)});
</script>'''

    def test_wide_and_narrow_antigravity_panel_in_both_languages(self):
        from test_audit_panel import exercise_panel
        self.assertEqual(exercise_panel(ROOT / "plugin/ui/app.html", self.PAGE), "passed")


if __name__ == "__main__":
    unittest.main()
