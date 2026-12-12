import asyncio
from contextlib import ExitStack
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

import dashboard_server
import dispatch_worker
import model_catalog
import monitor_actions
import routing


class ClaudeCatalogTests(unittest.TestCase):
    def test_settings_aliases_are_deduplicated_and_marked(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(json.dumps({"env": {
                "ANTHROPIC_AUTH_TOKEN": "must-not-leak",
                "ANTHROPIC_MODEL": "deepseek-flash[1m]",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-flash[1m]",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "sonnet-custom",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-flash[1m]",
                "ANTHROPIC_FALLBACK_MODEL": "fallback-model",
            }}), encoding="utf-8")
            with patch.object(model_catalog, "claude_settings_path", return_value=path):
                catalog = model_catalog.claude_models("")
            self.assertEqual([row["id"] for row in catalog["models"]],
                             ["deepseek-flash[1m]", "sonnet-custom"])
            self.assertEqual(catalog["configured"], "deepseek-flash[1m]")
            self.assertEqual(catalog["fallback"], "fallback-model")
            self.assertTrue(catalog["models"][0]["configured"])
            self.assertFalse(catalog["models"][1]["configured"])
            self.assertEqual(catalog["models"][0]["efforts"],
                             ["low", "medium", "high", "xhigh", "max"])
            self.assertNotIn("must-not-leak", json.dumps(catalog))

    def test_missing_or_malformed_settings_degrade_without_raising(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder) / "missing.json"
            broken = Path(folder) / "settings.json"
            broken.write_text("{not json", encoding="utf-8")
            for path in (missing, broken):
                with self.subTest(path=path.name), patch.object(
                        model_catalog, "claude_settings_path", return_value=path):
                    catalog = model_catalog.claude_models("")
                    self.assertEqual(catalog["models"], [])
                    self.assertIsNone(catalog["configured"])
                    self.assertTrue(catalog["reason"])


class ClaudeCommandTests(unittest.TestCase):
    def test_read_only_and_writable_commands_include_flags(self):
        launch = {"model": "deepseek-flash[1m]", "effort": "high", "fallback": "backup[1m]"}
        read_only = dispatch_worker.claude_args(
            "claude", {"mode": "read-only", "resume": "", "prompt": "x"}, "read-only", launch)
        self.assertIn("--safe-mode", read_only)
        self.assertIn("plan", read_only)
        write = dispatch_worker.claude_args(
            "claude", {"mode": "write", "resume": "session-1", "prompt": "x"}, "full-access", launch)
        self.assertIn("acceptEdits", write)
        for args in (read_only, write):
            self.assertEqual(args[args.index("--model") + 1], "deepseek-flash[1m]")
            self.assertEqual(args[args.index("--effort") + 1], "high")
            self.assertEqual(args[args.index("--fallback-model") + 1], "backup[1m]")
        self.assertEqual(write[write.index("--resume") + 1], "session-1")
        empty = dispatch_worker.claude_args(
            "claude", {"mode": "read-only", "resume": "", "prompt": "x"}, "read-only",
            {"model": "", "effort": "", "fallback": ""})
        self.assertNotIn("--model", empty)
        self.assertNotIn("--effort", empty)
        self.assertNotIn("--fallback-model", empty)

    def test_request_override_wins_over_conversation_preset(self):
        self.assertEqual(
            dispatch_worker.claude_launch_values(
                {"model": "request", "effort": "", "fallback": ""},
                ("panel", "low", "panel-backup")),
            {"model": "request", "effort": "low", "fallback": "panel-backup"})
        self.assertEqual(
            dispatch_worker.claude_launch_values({"model": "", "effort": "", "fallback": ""},
                                                 (None, None, None)),
            {"model": "", "effort": "", "fallback": ""})


class ClaudeSettingsTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.stack.enter_context(patch.dict(os.environ, {
            "CODEX_HOME": str(self.home), "DSH_HOME": str(self.home / "dsh"),
            "DSH_PROFILE": "desktop", "ANTIGRAVITY_MONITOR_HOST": "dsh",
            "ANTIGRAVITY_MONITOR_DATA_MODE": "shared", "ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "0",
        }))
        self.stack.enter_context(patch.object(routing, "executable", return_value=None))

    def test_conversation_settings_round_trip_and_pending_override(self):
        routing.save_claude_settings("room", model="deepseek-flash[1m]", effort="high",
                                     fallback="backup[1m]")
        with routing.connection() as db:
            self.assertEqual(routing.claude_conversation_settings(db, "room"),
                             ("deepseek-flash[1m]", "high", "backup[1m]"))
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
            db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,status,created,updated)
                          VALUES ('one','room','task',?,'read-only','medium','','pending',1,1)""",
                       (str(self.home),))
        routing.save_claude_settings("room", model="panel-model", dispatch_id="one")
        with routing.connection() as db:
            row = db.execute("""SELECT model,effort,fallback FROM claude_settings WHERE conversation='room'""").fetchone()
            self.assertEqual(tuple(row), ("panel-model", "high", "backup[1m]"))
            pending = db.execute("""SELECT requested_claude_model,requested_claude_effort,
                requested_claude_fallback FROM jobs WHERE id='one'""").fetchone()
            self.assertEqual(pending[0], "panel-model")
        state = routing.context_state("room")
        self.assertEqual(state["default_claude_model"], "panel-model")
        self.assertEqual(state["next_claude_effort"], "high")
        self.assertEqual(state["claude_fallback"], "backup[1m]")
        self.assertEqual(state["pending_choice"]["requested_claude_model"], "panel-model")
        with self.assertRaises(ValueError):
            routing.save_claude_settings("room", effort="impossible")
        with self.assertRaises(ValueError):
            routing.save_claude_settings("room", model="bad model")

    def test_settings_actions_and_models_endpoint_shape(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(json.dumps({"env": {
                "ANTHROPIC_MODEL": "deepseek-flash[1m]",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-flash[1m]",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-flash[1m]",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-flash[1m]",
            }}), encoding="utf-8")
            with patch.object(model_catalog, "claude_settings_path", return_value=path):
                catalog = asyncio.run(monitor_actions.models("claude", "room", ""))
        self.assertEqual(set(catalog), {"models", "configured", "fallback"})
        self.assertEqual(catalog["configured"], "deepseek-flash[1m]")
        self.assertEqual(set(catalog["models"][0]), {"id", "label", "configured", "efforts"})

        for action, payload in (
                ("claude_model", {"model": "deepseek-flash[1m]"}),
                ("claude_effort", {"effort": "xhigh"}),
                ("claude_fallback", {"fallback": "backup[1m]"})):
            context = monitor_actions.settings_request({
                "conversation_id": "room", "action": action, **payload})
        self.assertEqual(context["default_claude_model"], "deepseek-flash[1m]")
        self.assertEqual(context["next_claude_effort"], "xhigh")
        self.assertEqual(context["claude_fallback"], "backup[1m]")

    def test_models_http_endpoint_returns_claude_shape(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(json.dumps({"env": {
                "ANTHROPIC_MODEL": "deepseek-flash[1m]",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-flash[1m]",
            }}), encoding="utf-8")
            class Quiet(dashboard_server.DashboardHandler):
                def log_message(self, *args):
                    pass
            with patch.object(model_catalog, "claude_settings_path", return_value=path), \
                    dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=8)
                    conn.request("GET", "/api/models?executor=claude&conversation_id=room")
                    response = conn.getresponse()
                    payload = json.load(response)
                    conn.close()
                finally:
                    server.shutdown()
                    thread.join()
        self.assertEqual(response.status, 200)
        self.assertEqual(set(payload), {"models", "configured", "fallback"})
        self.assertEqual(payload["configured"], "deepseek-flash[1m]")
        self.assertEqual(payload["models"][0]["id"], "deepseek-flash[1m]")
        self.assertTrue(payload["models"][0]["configured"])


if __name__ == "__main__":
    unittest.main()
