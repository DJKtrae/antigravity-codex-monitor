from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

import dashboard_server
import dispatch_worker
import dispatch_workspace
import dsh_followup
import model_catalog
import monitor_actions
import monitor_context
import routing


class MonitorActionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(
            tempfile.TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        self.stack.enter_context(patch.dict(os.environ, {
            "CODEX_HOME": str(self.home), "DSH_HOME": str(self.home / "dsh"),
            "ANTIGRAVITY_MONITOR_RUNTIME_DIR": str(self.home / "runtime"),
            "DSH_PROFILE": "desktop", "ANTIGRAVITY_MONITOR_HOST": "dsh",
            "ANTIGRAVITY_MONITOR_DATA_MODE": "shared", "ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "0",
            "ANTIGRAVITY_MONITOR_CODEX_MODEL_POLICY": "allow_override",
            "ANTIGRAVITY_MONITOR_WRITE_SANDBOX": "full-access",
        }))
        self.stack.enter_context(patch.object(routing, "executable", return_value=None))
        self.stack.enter_context(patch.object(routing, "discover_executable", return_value=None))
        self.request = dict(conversation_id="room", dispatch_id="one", prompt="Inspect the workspace",
                            cwd=str(self.home), mode="read-only", effort="medium", executor="codex")

    def test_confirmation_after_unavailable_executor_replays_without_a_second_launch(self):
        with self.assertRaises(ValueError):
            monitor_actions.confirm_request(dict(self.request, dsh_allow_subagents=False))
        pending = monitor_actions.panel_context("room")["pending_choice"]
        self.assertEqual(pending["dispatch_id"], "one")
        self.assertIs(pending["requested_dsh_allow_subagents"], False)

        routing.save_dsh_model_settings("room", policy="allow_override")
        # A confirmation can carry per-dispatch edits alongside the panel's prompt preview.
        request = dict(self.request, executor="dsh", cwd=str(self.home / "missing"), prompt="…",
                       dsh_model="provider/model", effort="native-high", dsh_allow_subagents=False)
        with patch.object(routing, "executable", side_effect=lambda key: key if key == "dsh" else None), \
                patch.object(routing, "claim_job_resources", return_value=dispatch_workspace.WorkspacePlan(self.home)), \
                patch.object(routing.subprocess, "Popen") as spawn:
            spawn.return_value.pid = os.getpid()
            with ThreadPoolExecutor(2) as pool:
                one, two = pool.map(monitor_actions.confirm_request, (request, request))
            self.assertEqual({one["replayed"], two["replayed"]}, {True, False})
            self.assertEqual(one["attempt_id"], two["attempt_id"])
            self.assertEqual(one["executor"], "dsh")
            self.assertEqual(spawn.call_count, 1)

        self.assertTrue(monitor_actions.confirm_request(self.request)["replayed"])
        with self.assertRaises(ValueError):
            monitor_actions.confirm_request(dict(self.request, conversation_id="other"))
        with routing.connection() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT id,prompt,cwd FROM jobs")],
                             [("one", self.request["prompt"], self.request["cwd"])])
            self.assertEqual(tuple(db.execute("SELECT model,effort,allow_subagents FROM dsh_launch_settings").fetchone()),
                             ("provider/model", "native-high", 0))

    def test_confirmation_honors_explicit_executor_and_worker_ledger(self):
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DATA_MODE="profile"), \
                patch.object(routing, "executable", side_effect=lambda key: key if key == "dsh" else None):
            with self.assertRaises(ValueError):
                monitor_actions.confirm_request(self.request)
            self.assertEqual(routing.context_state("room")["pending_choice"]["dispatch_id"], "one")
            ledger = routing.database()
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DATA_MODE="host"), \
                patch.object(dispatch_worker, "_run_job") as run:
            run.side_effect = lambda *_: routing.database()
            self.assertEqual(dispatch_worker.main("one", "attempt", str(ledger)), ledger)
            self.assertNotEqual(routing.database(), ledger)

    def test_ledger_modes_initialize_separate_schema_and_keep_shared_unchanged(self):
        shared = routing.database()
        routing.set_speed("room", "fast")
        quota = {"limit_id": "codex", "updated_ms": 1000}
        routing.save_codex_quota_snapshot(quota, None, None)
        original = shared.stat().st_mtime_ns, shared.read_bytes()
        for mode, path in (("host", Path("monitor/ledgers/dsh")),
                           ("profile", Path("monitor/ledgers/dsh/desktop"))):
            with self.subTest(mode=mode), patch.dict(os.environ, ANTIGRAVITY_MONITOR_DATA_MODE=mode):
                self.assertEqual(routing.database(), self.home / path / shared.name)
                routing.migrate_existing_database()
                with routing.connection() as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
                self.assertEqual(routing.context_state("room")["next_codex_speed"], "inherit")
                routing.set_speed("room", "standard")
                with patch.object(dashboard_server, "_QUOTA_STATE", {"root": None}):
                    with dashboard_server._QUOTA_LOCK:
                        dashboard_server._quota_root()
                    self.assertEqual(dashboard_server._QUOTA_STATE["saved"], quota)
        self.assertEqual((shared.stat().st_mtime_ns, shared.read_bytes()), original)
        self.assertEqual(routing.context_state("room")["next_codex_speed"], "fast")
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DATA_MODE="profile", DSH_PROFILE="../desktop"):
            with self.assertRaises(ValueError):
                routing.database()

    def test_dsh_stdio_rejects_untrusted_conversation_and_allows_bound_dispatch(self):
        import panel_auth
        import server as mcp_server
        runtime = self.home / "runtime"
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_RUNTIME_DIR=str(runtime)):
            self.addCleanup(panel_auth.clear_trusted_scope, runtime / "panel-scope.json")
            self.addCleanup(panel_auth.PANEL_AUTH.clear)

            # Without trusted host metadata DSH rejects writes...
            denied = mcp_server.open_codex_monitor(
                conversation_id="room", prompt="Inspect", dispatch_id="untrusted", cwd=str(self.home))
            self.assertTrue(denied.is_error)
            self.assertEqual(denied.structured_content["code"], "panel_auth_required")
            self.assertFalse(routing.database().exists())
            # ...and only publishes safe (read-only) capabilities.
            state = mcp_server.get_codex_state(conversation_id="room").structured_content
            self.assertFalse(any(state["capabilities"].values()), state["capabilities"])

            panel_auth.write_trusted_scope({
                "version": 1, "host_instance": "stdio-host", "profile_id": "desktop",
                "ledger_id": panel_auth.ledger_id(), "conversation_id": "room",
                "scope_generation": 1, "allowed_actions": sorted(panel_auth.BOUND_ACTIONS),
                "expires_at_ms": int(time.time() * 1000) + 60_000,
            })
            with patch.object(routing, "executable", side_effect=lambda key: key if key in ("codex", "dsh") else None):
                foreign = mcp_server.open_codex_monitor(
                    conversation_id="other", prompt="Inspect", dispatch_id="foreign", cwd=str(self.home))
                self.assertTrue(foreign.is_error)
                self.assertEqual(foreign.structured_content["code"], "panel_forbidden")
                bound = mcp_server.open_codex_monitor(
                    conversation_id="room", prompt="Inspect", dispatch_id="bound", cwd=str(self.home))
            self.assertFalse(bound.is_error, bound.structured_content)
            self.assertEqual(bound.structured_content["dispatch_receipt"]["dispatch_id"], "bound")
            with routing.connection() as db:
                self.assertEqual([row[0] for row in db.execute("SELECT id FROM jobs")], ["bound"])

    def test_two_profiles_have_isolated_state_defaults_and_worker_ledger(self):
        runtime = self.home / "runtime"
        base = self.home / "profiles"
        profiles = {}
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_RUNTIME_DIR=str(runtime)):
            for name in ("alpha", "beta"):
                root = base / name
                entry = monitor_context.register_profile(
                    name, codex_home=root / "codex", dsh_home=root / "dsh",
                    worktree_root=root / "worktrees", data_mode="profile")
                profiles[name] = monitor_context.resolve_profile(name)
                self.assertEqual(entry["data_mode"], "profile")
                self.assertEqual(profiles[name].ledger_path,
                                 root / "codex" / "monitor" / "ledgers" / "dsh" / name
                                 / monitor_context.LEDGER_NAME)
            alpha, beta = profiles["alpha"], profiles["beta"]
            self.assertNotEqual(alpha.ledger_path, beta.ledger_path)
            self.assertNotEqual(alpha.ledger_id, beta.ledger_id)
            # A registered profile name resolves to its ledger; the name is
            # never treated as a path component chosen by the browser.
            with patch.dict(os.environ, {"DSH_PROFILE": "alpha", "ANTIGRAVITY_MONITOR_HOST": "dsh"}):
                self.assertEqual(routing.database(), alpha.ledger_path)

            for scope, model in ((alpha, "alpha/model"), (beta, "beta/model")):
                with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
                    routing.migrate_existing_database()
                    routing.save_dsh_model_settings("room", model=model)
            for scope, model in ((alpha, "alpha/model"), (beta, "beta/model")):
                with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
                    self.assertEqual(routing.database(), scope.ledger_path)
                    self.assertEqual(routing.context_state("room")["default_dsh_model"], model)
                    configured = monitor_actions.configured_model("dsh", "room", scope=scope)
                    self.assertEqual(configured["model"], model)
            # A later environment switch cannot move an already frozen worker.
            with patch.dict(os.environ, DSH_PROFILE="beta"):
                for scope in (alpha, beta):
                    for frozen in (True, False):
                        with patch.object(dispatch_worker, "_run_job") as run:
                            run.side_effect = lambda *_: (routing.database(),
                                                          monitor_context.current_scope().profile)
                            observed = dispatch_worker.main(
                                "job", "attempt", str(scope.ledger_path),
                                monitor_context.encode_scope(scope) if frozen else None)
                        # Only the frozen context keeps the owning profile;
                        # a legacy invocation falls back to the worker's env.
                        self.assertEqual(observed, (scope.ledger_path,
                                                    scope.profile if frozen else "beta"))

            with self.assertRaises(ValueError):
                monitor_context.register_profile("../escape", codex_home=base / "x" / "codex",
                                                 dsh_home=base / "x" / "dsh", data_mode="profile")
            outside = self.home / "outside-codex"
            outside.mkdir()
            link = self.home / "linked-codex"
            try:
                os.symlink(outside, link, target_is_directory=True)
            except (OSError, NotImplementedError):
                link = None
            if link is not None:
                with self.assertRaises(ValueError):
                    monitor_context.register_profile("linked", codex_home=link,
                                                     dsh_home=base / "linked" / "dsh",
                                                     data_mode="profile")

    def test_home_git_marker_is_ignored_but_repository_and_gitfile_are_guarded(self):
        def init(directory):
            subprocess.run(["git", "init", "-q", str(directory)], check=True, capture_output=True)

        home = self.home / "user"
        home.mkdir()
        (home / ".git").mkdir()
        nested = home / "project"
        nested.mkdir()
        with patch.object(Path, "home", return_value=home):
            self.assertIsNone(dispatch_workspace.git_root(home, writing=True))
            self.assertIsNone(dispatch_workspace.git_root(nested, writing=True))
            (nested / ".git").write_text("unrelated marker", encoding="utf-8")
            self.assertIsNone(dispatch_workspace.git_root(nested, writing=True))
            (nested / ".git").unlink()
            init(nested)
            self.assertEqual(dispatch_workspace.git_root(nested, writing=True), nested)
            with patch.object(dispatch_workspace, "git", side_effect=FileNotFoundError):
                with self.assertRaises(ValueError):
                    dispatch_workspace.git_root(nested, writing=True)
            with self.assertRaises(ValueError):
                dispatch_workspace.require_plain_workspace(nested)
            linked = home / "linked"
            linked.mkdir()
            (linked / ".git").write_text(f"gitdir: {nested / '.git'}", encoding="utf-8")
            with self.assertRaises(ValueError):
                dispatch_workspace.require_plain_workspace(linked)
        with patch.object(Path, "home", return_value=nested):
            with self.assertRaises(ValueError):
                dispatch_workspace.require_plain_workspace(home)

    def test_claude_tool_flags_only_apply_to_write_mode(self):
        env_key = "ANTIGRAVITY_MONITOR_CLAUDE_ALLOWED_TOOLS"
        for mode, value, expected in (("write", None, "Bash"), ("write", "Bash, Read ,", "Bash,Read"),
                                       ("write", "", None), ("read-only", "Bash", None)):
            with self.subTest(mode=mode, value=value), patch.dict(os.environ), \
                    patch.object(routing, "executable", return_value="claude"), \
                    patch.object(routing, "attempt_cancelled", return_value=False), \
                    patch.object(dispatch_worker, "save"), patch.object(dispatch_worker.dsh_control, "command",
                                                                       side_effect=lambda args, _: args), \
                    patch.object(dispatch_worker.dsh_control, "watch"), \
                    patch.object(dispatch_worker.subprocess, "Popen") as spawn, \
                    patch.object(dispatch_worker, "stdout_queue") as lines:
                if value is None:
                    os.environ.pop(env_key, None)
                else:
                    os.environ[env_key] = value
                lines.return_value.get.return_value = None
                dispatch_worker.run_claude(dict(self.request, resume="", id="one", attempt_id="attempt", mode=mode),
                                          {}, None)
                args = spawn.call_args.args[0]
                permission = "plan" if mode == "read-only" else "acceptEdits"
                self.assertEqual(args[args.index("--permission-mode") + 1], permission)
                if expected is None:
                    self.assertNotIn("--allowedTools", args)
                else:
                    self.assertEqual(args[args.index("--allowedTools") + 1], expected)
                if mode == "read-only":
                    self.assertEqual(args[args.index("--tools") + 1], "Read,Glob,Grep")

    def test_http_actions_catalog_and_same_origin_validation(self):
        offered = [{"model": "catalog-model"}]
        self.stack.enter_context(patch.object(model_catalog, "available_models", AsyncMock(return_value={"models": offered})))
        self.stack.enter_context(patch.object(model_catalog, "dsh_models", return_value=offered))
        self.stack.enter_context(patch.object(dashboard_server, "build_state", side_effect=lambda *a, **kw: {
            "sessions": [], "codex_quota": None, "pending_questions": [],
        }))
        self.stack.enter_context(patch.object(dashboard_server, "compute_fingerprint", return_value="isolated"))
        self.stack.enter_context(patch.object(dashboard_server.DashboardHandler, "log_message"))
        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), dashboard_server.DashboardHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                auth = dashboard_server.panel_auth
                ticket, _ = auth.PANEL_AUTH.issue(
                    host_instance="http-actions", ledger_id=auth.ledger_id(),
                    profile_id=auth.profile_id(), conversation_id="room", scope_generation=1)
                token = {"X-Monitor-Token": ticket}

                def call(path, data=None, headers=None):
                    conn = HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        if data is None:
                            conn.request("GET", path, headers={**token, **(headers or {})})
                        else:
                            conn.request("POST", path, json.dumps(data), {
                                "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json",
                                "X-Monitor-Action": path.rsplit("/", 1)[-1], **token, **(headers or {}),
                            })
                        response = conn.getresponse()
                        return response.status, json.load(response)
                    finally:
                        conn.close()

                status, state = call("/api/state")
                self.assertEqual((status, state["capabilities"]),
                                 (200, {"dispatch": True, "models": True, "delete": True, "compact": True,
                                        "agy_models": True, "agy_quota": True}))
                status, state = call("/api/state?last_fingerprint=" + state["fingerprint"])
                self.assertEqual((status, state["changed"]), (200, False))
                self.assertTrue(state["capabilities"]["dispatch"])
                for executor in ("codex", "dsh"):
                    status, catalog = call(f"/api/models?executor={executor}")
                    self.assertEqual((status, catalog["models"]), (200, offered))
                    self.assertIsInstance(catalog["configured"], dict)
                self.assertEqual(call("/api/models?executor=invalid")[0], 400)

                confirm = "/api/dispatch/confirm"
                for headers in ({"Origin": "http://invalid"}, {"Host": "invalid"}, {"X-Monitor-Action": "stop"}):
                    status, result = call(confirm, self.request, headers)
                    self.assertEqual(status, 403)
                    self.assertTrue(result["error"])
                self.assertEqual(call(confirm, dict(self.request, prompt=[]))[0], 400)
                self.assertFalse(routing.database().exists())
                with patch.object(routing, "executable", return_value="codex"), \
                        patch.object(routing, "claim_job_resources", return_value=dispatch_workspace.WorkspacePlan(self.home)), \
                        patch.object(routing.subprocess, "Popen") as spawn:
                    spawn.return_value.pid = os.getpid()
                    status, result = call(confirm, self.request)
                    self.assertEqual(status, 200)
                    self.assertEqual(result["receipt"]["dispatch_id"], "one")
                    status, result = call(confirm, self.request)
                    self.assertEqual(status, 200)
                    self.assertTrue(result["receipt"]["replayed"])
                    self.assertEqual(spawn.call_count, 1)

                settings = "/api/dispatch/settings"
                delete = "/api/conversation/delete"
                status, result = call(delete, {"dispatch_id": "one"})
                self.assertEqual(status, 400)
                self.assertTrue(result["error"])
                # The panel endpoint exposes only the Monitor-record branch.
                status, result = call(delete, {"dispatch_id": "one", "mode": "native"})
                self.assertEqual((status, result["code"]), (403, "forbidden"))
                self.assertEqual(call(settings, {"conversation_id": "room", "action": []})[0], 400)
                self.assertEqual(call(settings, {"conversation_id": "room", "action": "delete"})[0], 400)
                for data, field, value in (
                    ({"action": "codex_speed", "speed": "fast"}, "next_codex_speed", "fast"),
                    ({"action": "codex_model", "model": "catalog-model"}, "default_codex_model", "catalog-model"),
                    ({"action": "dsh_model", "model": "provider/model"}, "default_dsh_model", "provider/model"),
                    ({"action": "dsh_allow_subagents", "allow_subagents": False}, "dsh_allow_subagents", False),
                ):
                    status, result = call(settings, {"conversation_id": "room", **data})
                    self.assertEqual((status, result["ok"], result["state"][field]), (200, True, value))
                with patch.object(routing, "executable", return_value="dsh"):
                    status, result = call(settings, {"conversation_id": "room", "action": "executor", "executor": "dsh"})
                    self.assertEqual((status, result["state"]["route_executor"]), (200, "dsh"))
            finally:
                server.shutdown()
                thread.join()


    def test_dsh_followup_host_pull_protocol_leases_and_acknowledges(self):
        self.stack.enter_context(patch.object(dashboard_server.DashboardHandler, "log_message"))
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs
                (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,
                 attempt_id,cancel_requested)
                VALUES ('job-1','room','test',?,'read-only','low','','dsh','running',1,1,1,'attempt-1',0)""",
                (str(self.home),))
            self.assertTrue(dsh_followup.bind_in_transaction(db, "room", "job-1"))
            self.assertTrue(dsh_followup.enqueue_terminal_in_transaction(db, "job-1", "completed"))
        auth = dashboard_server.panel_auth
        credential = auth.credential()
        self.assertTrue(credential)
        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), dashboard_server.DashboardHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                base = {"host_instance": "host-http", "profile_id": auth.profile_id(),
                        "ledger_id": auth.ledger_id(), "active_session_id": "room"}
                def post(path, data, extra=None):
                    headers = {"Content-Type": "application/json",
                               "X-Monitor-Action": "dsh_followup_" + path.rsplit("/", 1)[-1],
                               "Authorization": "Bearer " + credential}
                    conn = HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request("POST", path, json.dumps(data), {**headers, **(extra or {})})
                        response = conn.getresponse()
                        return response.status, json.load(response)
                    finally:
                        conn.close()

                claim = "/internal/dsh-followup/v1/claim"
                self.assertEqual(post(claim, base, {"Authorization": "Bearer wrong"})[0], 403)
                self.assertEqual(post(claim, base, {"X-Monitor-Action": "panel_session"})[0], 403)
                self.assertEqual(post(claim, {**base, "profile_id": "other"})[0], 409)
                self.assertEqual(post(claim, {**base, "ledger_id": "other"})[0], 409)
                status, result = post(claim, base)
                self.assertEqual(status, 200)
                self.assertEqual(len(result["items"]), 1)
                item = result["items"][0]
                self.assertEqual((item["dispatch_id"], item["status"], item["host_session_id"]),
                                 ("job-1", "completed", "room"))
                # Another claim cannot take an active lease.
                self.assertEqual(post(claim, base)[1]["items"], [])

                ack = "/internal/dsh-followup/v1/ack"
                wrong = post(ack, {**base, "items": [{"notification_id": item["notification_id"],
                                                       "lease_token": "wrong"}]})
                self.assertEqual(wrong[0], 200)
                self.assertEqual(wrong[1]["results"][0]["state"], "retry")
                acked = post(ack, {**base, "items": [{"notification_id": item["notification_id"],
                                                       "lease_token": item["lease_token"]}]})
                self.assertEqual(acked[0], 200)
                self.assertEqual(acked[1]["results"][0]["state"], "delivered")
                # A retried ACK after a lost response returns the same result.
                self.assertEqual(post(ack, {**base, "items": [
                    {"notification_id": item["notification_id"], "lease_token": item["lease_token"]}]})[1]
                    ["results"][0]["state"], "delivered")
                self.assertEqual(post(claim, base)[1]["items"], [])
                # A malformed or oversized batch never reaches the queue.
                self.assertEqual(post(ack, {**base, "items": []})[0], 400)
                self.assertEqual(post(ack, {**base, "items": [{"notification_id": "x"}]})[0], 400)
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
