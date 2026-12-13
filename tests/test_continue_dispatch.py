import concurrent.futures
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import dashboard_server
import dispatch_status
import dispatch_worker
import followup_hook
import routing
from test_multitask_ui import chromium, ResultParser


class ContinueTests(unittest.TestCase):
    def setUp(self):
        # Windows can still hold the Codex state DB open for a moment after a
        # continuation; a failed temp cleanup must not fail the test itself.
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        for mock in (patch.dict(os.environ, CODEX_HOME=str(self.root), DSH_HOME=str(self.root),
                                ANTIGRAVITY_MONITOR_HOST="antigravity",
                                ANTIGRAVITY_MONITOR_RUNTIME_DIR=str(self.root / "runtime"),
                                ANTIGRAVITY_MONITOR_DATA_MODE="shared"),
                     patch.object(Path, "home", return_value=self.root),
                     patch.multiple(dashboard_server, CODEX_HOME=self.root, STATE_DB=self.root/"state.sqlite",
                                    SESSIONS_DIR=self.root/"sessions", DISPATCH_LOG=self.root/"codex-worker-dispatches.json")):
            mock.start()
            self.addCleanup(mock.stop)
        real_popen = subprocess.Popen
        self.launches = []

        def launch(args, **kwargs):
            if str(PLUGIN / "dispatch_worker.py") in args:
                self.launches.append(args[2])
                return SimpleNamespace(pid=os.getpid())
            return real_popen(args, **kwargs)

        launcher = patch.object(subprocess, "Popen", launch)
        launcher.start()
        self.addCleanup(launcher.stop)

    def parent(self, did="first", executor="codex", sid="native", status="completed", resume=""):
        trace = dict(session_id=sid, model="recorded", final_message="original result", workdir=str(self.cwd))
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,status,
                created,started,updated,ended_ms,trace) VALUES (?,'chat','original',?,'read-only','high',
                ?,?,?,10,10,20,20,?)""", (did, str(self.root), resume, executor, status, json.dumps(trace)))

    def job(self, did):
        with routing.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (did,)).fetchone()
            return dict(row) if row else None

    def turns(self, did):
        state = dashboard_server.build_state(limit=1, include_dispatch_id=did, conversation="chat")
        return {t["dispatch_id"]: t for s in state["sessions"] for t in s["turns"] if t.get("dispatch_id")}

    def test_change_model_during_continuation_does_not_carry_persistent(self):
        routing.save_model_settings("chat", policy="allow_override", model="A", effort="persistent")
        self.parent("first", "codex", "native-a")
        self.parent("second", "codex", "native-b")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET effort='persistent', launch_codex_model='A', codex_model_source='panel'")
        routing.continue_dispatch("chat", "first", "override", "reply", codex_model="B", effort="high")
        routing.continue_dispatch("chat", "second", "no-tier", "reply", codex_model="B")
        self.assertEqual(self.job("override")["effort"], "high")
        self.assertEqual(self.job("no-tier")["effort"], "medium")
        self.assertTrue(routing.continue_dispatch("chat", "second", "no-tier", "reply", codex_model="B")["replayed"])
        self.assertEqual(routing.context_state("chat")["next_codex_effort"], "persistent")

    def test_panel_effort_persists_for_codex_and_replays_original_request(self):
        self.parent("c", "codex", "native-c")
        self.parent("d", "dsh", "native-d")
        routing.save_model_settings("chat", effort="ultra")
        routing.continue_dispatch("chat", "d", "d2", "reply", effort="max")
        self.assertEqual(self.job("d2")["effort"], "max")
        self.assertEqual(routing.context_state("chat")["next_codex_effort"], "ultra")
        routing.continue_dispatch("chat", "c", "c2", "reply", effort="max")
        self.assertEqual(self.job("c2")["effort"], "ultra")
        self.assertEqual(routing.context_state("chat")["next_codex_effort"], "ultra")
        routing.save_model_settings("chat", effort="high")
        replay = routing.continue_dispatch("chat", "c", "c2", "reply", effort="max")
        self.assertTrue(replay["replayed"])
        self.assertEqual(routing.context_state("chat")["next_codex_effort"], "high")
        with self.assertRaises(ValueError):
            routing.continue_dispatch("chat", "c", "c2", "reply", effort="ultra")
        routing.save_model_settings("chat", effort="")
        self.assertIsNone(routing.context_state("chat")["next_codex_effort"])

    def test_original_executor_directory_mode_effort_and_receipt(self):
        for executor, other in (("codex", "dsh"), ("dsh", "codex")):
            with self.subTest(executor=executor):
                self.parent(executor, executor, executor + "-native")
                with routing.connection(True) as db:
                    db.execute("INSERT OR REPLACE INTO routes VALUES ('chat',?)", (other,))
                parent = self.job(executor)
                turn = self.turns(executor)[executor]
                self.assertTrue(turn["can_continue"])
                self.assertEqual(turn["continue_revision"], dispatch_status.summary("chat", executor)["revision"])
                did = executor + "-child"
                receipt = routing.continue_dispatch("chat", executor, did, "reply", expected_parent_revision=turn["continue_revision"])
                self.assertEqual((receipt["executor"], receipt["origin"], receipt["parent_dispatch_id"]), (executor, "agent", executor))
                job = self.job(did)
                self.assertEqual((job["resume"], job["cwd"], job["mode"], job["effort"], job["panel_notified"]),
                                 (executor + "-native", str(self.cwd), "read-only", "high", 1))
                self.assertEqual(json.loads(job["trace"])["workspace_plan"]["directory"], str(self.cwd))
                self.assertEqual(self.job(executor), parent)
                with routing.connection() as db:
                    self.assertEqual(db.execute("SELECT executor FROM routes WHERE conversation='chat'").fetchone()[0], other)
                self.assertFalse(self.turns(executor)[executor]["can_continue"])

    def test_dsh_handoff_continues_new_id_and_retires_old_parent(self):
        self.parent("old", "dsh", "old-id")
        self.parent("moved", "dsh", "", "running", resume="old-id")
        trace = {"events": []}
        job = self.job("moved")
        dispatch_worker.dsh_handoff(job, trace)
        dispatch_worker.save(job, dict(trace, session_id="new-id", workdir=str(self.cwd)), "completed")
        with self.assertRaisesRegex(ValueError, "最新"):
            routing.continue_dispatch("chat", "old", "invalid", "reply")
        routing.continue_dispatch("chat", "moved", "child", "reply", effort="low")
        self.assertEqual((self.job("child")["resume"], self.job("child")["effort"]), ("new-id", "low"))

    def test_write_continuation_keeps_recorded_git_checkout_and_leases_its_root(self):
        self.parent(executor="dsh")
        subprocess.run(["git", "init", "-q", str(self.cwd)], check=True)
        scope = self.cwd / "nested"
        scope.mkdir()
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET mode='write',trace=json_set(trace,'$.workdir',?)", (str(scope),))
        routing.continue_dispatch("chat", "first", "child", "edit")
        plan = json.loads(self.job("child")["trace"])["workspace_plan"]
        self.assertEqual((plan["directory"], plan["resume_source"], plan["target"]), (str(scope), str(scope), None))
        with routing.connection() as db:
            lease = db.execute("SELECT resource_path,access_mode FROM resource_leases WHERE kind='workspace'").fetchone()
            self.assertEqual(tuple(lease), (str(self.cwd), "exclusive"))

    def test_v7_read_then_first_write_migrates_existing_parent(self):
        self.parent()
        with routing.connection(True) as db:
            db.execute("DROP INDEX panel_notifications")
            for name in ("parent_dispatch_id", "origin", "panel_notified"):
                db.execute(f"ALTER TABLE jobs DROP COLUMN {name}")
            db.execute("PRAGMA user_version=7")
        old = dispatch_status.summary("chat", "first")
        turn = self.turns("first")["first"]
        self.assertEqual((turn["parent_dispatch_id"], turn["origin"], turn["continue_revision"]), (None, "agent", old["revision"]))
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(routing._dispatch_receipt(db, "chat", "first", replayed=True)["origin"], "agent")
        routing.continue_dispatch("chat", "first", "child", "reply", expected_parent_revision=old["revision"], origin="panel")
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
        self.assertEqual((self.job("first")["panel_notified"], self.job("child")["panel_notified"]), (1, 0))

    def test_concurrent_replay_and_lease_rollback(self):
        self.parent()
        def submit(_):
            return routing.continue_dispatch("chat", "first", "child", "reply", origin="panel")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(submit, range(2)))
        self.assertEqual({r["replayed"] for r in receipts}, {True, False})
        self.assertEqual(self.launches, ["child"])
        for options in ({"origin":"agent"}, {"origin":"panel","codex_speed":"fast"}, {"origin":"panel","effort":"low"}):
            with self.assertRaisesRegex(ValueError, "ID"):
                routing.continue_dispatch("chat", "first", "child", "reply", **options)
        with self.assertRaisesRegex(ValueError, "ID"):
            routing.continue_dispatch("chat", "first", "child", "changed", origin="panel")
        with self.assertRaises(routing.ResourceConflictError) as conflict:
            routing.continue_dispatch("chat", "first", "blocked", "next")
        self.assertEqual(conflict.exception.conflicts[0]["dispatch_id"], "child")
        self.assertIsNone(self.job("blocked"))
        with routing.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM resource_leases WHERE dispatch_id='blocked'").fetchone())
        # A different Codex session can edit the same plain folder while the child is reading.
        self.parent("other", sid="different")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET mode='write' WHERE id='other'")
        writer = routing.continue_dispatch("chat", "other", "writer", "reply")
        self.assertEqual(writer["status"], "running")

    def test_invalid_stale_and_unstarted_parents(self):
        self.parent()
        call = routing.continue_dispatch
        for args in (("other","first","bad","reply"), ("chat","missing","bad","reply"),
                     ("chat","first","","reply"), ("chat","first","bad","  "), ("chat","first","bad","x"*1_000_001)):
            with self.assertRaises(ValueError):
                call(*args)
        with self.assertRaises(ValueError):
            call("chat", "first", "bad", "reply", origin="unknown")
        revision = dispatch_status.summary("chat", "first")["revision"]
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET updated=30 WHERE id='first'")
        with self.assertRaisesRegex(routing.ParentRevisionError, "刷新"):
            call("chat", "first", "bad", "reply", expected_parent_revision=revision)
        for status, started, native in (("running", 10, "native"), ("pending", None, "native"),
                                        ("aborted", None, "native"), ("completed", 10, ""), ("failed", 10, "bad id")):
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET status=?,started=?,trace=json_set(trace,'$.session_id',?)",
                           (status, started, native))
            with self.assertRaises(ValueError):
                call("chat", "first", "bad", "reply")
        self.assertIsNone(self.job("bad"))
        self.assertFalse(self.launches)

    def test_panel_hook_without_watch_and_alongside_timer(self):
        artifacts = self.root / "chat"
        artifacts.mkdir()
        event = dict(conversationId="chat", artifactDirectoryPath=str(artifacts))
        wake = dict(event, hookEventName="PreInvocation", lastUserInput="Monitor-Dispatch: first")
        self.assertEqual(followup_hook.deliver(wake), {})
        self.assertFalse(routing.database().exists())
        self.parent()
        routing.continue_dispatch("chat", "first", "panel", "reply", origin="panel")
        notice, = followup_hook.deliver(wake)["injectSteps"]
        filename = followup_hook.receipt_filename("panel")
        for token in ("panel", "first", "running", "codex", filename):
            self.assertIn(token, notice["systemMessage"]["systemMessage"])
        self.assertFalse((artifacts / ".monitor-followup").exists())
        self.assertEqual(json.loads((artifacts / filename).read_text(encoding="utf-8")), dispatch_status.summary("chat", "panel"))
        self.assertEqual(self.job("panel")["panel_notified"], 1)
        self.assertEqual(followup_hook.deliver(wake), {})
        followup_hook.deliver(dict(event, hookEventName="PostToolUse", toolCall=dict(name="schedule",
            args=dict(DurationSeconds=30, Prompt="Monitor-Dispatch: first"))))
        self.parent("other", "dsh", "another-id")
        routing.continue_dispatch("chat", "other", "another-child", "reply", origin="panel")
        messages = [step["systemMessage"]["systemMessage"] for step in followup_hook.deliver(wake)["injectSteps"]]
        self.assertEqual(len(messages), 2)
        self.assertTrue(any("派单回执 first: completed" in message for message in messages))
        self.assertTrue(any("another-child" in message for message in messages))
        self.assertEqual(followup_hook.deliver(wake), {})

    def test_http_continue(self):
        self.parent()
        class Quiet(dashboard_server.DashboardHandler):
            def log_message(self, *args):
                pass
        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                auth = dashboard_server.panel_auth
                ticket, _ = auth.PANEL_AUTH.issue(
                    host_instance="continue-http", ledger_id=auth.ledger_id(),
                    profile_id=auth.profile_id(), conversation_id="chat", scope_generation=1)
                headers = {"Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": "application/json",
                           "X-Monitor-Action": "continue", "X-Monitor-Token": ticket}
                body = dict(parent_dispatch_id="first", dispatch_id="child", reply="x"*2000)
                def post(data, changes=None, path="/api/dispatch/continue"):
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=8)
                    try:
                        conn.request("POST", path, json.dumps(data), {**headers, **(changes or {})})
                        response = conn.getresponse()
                        return response.status, json.load(response)
                    finally:
                        conn.close()
                for changes in ({"Origin":"http://other"}, {"X-Monitor-Action":"stop"}, {"Content-Type":"text/plain"}):
                    self.assertEqual(post(body, changes)[0], 403)
                self.assertEqual(post(dict(body, conversation_id="elsewhere"))[0], 403)
                self.assertEqual(post(dict(body, reply="x"*262145))[0], 413)
                self.assertEqual(post(body, {"X-Monitor-Action":"stop"}, "/api/dispatch/stop")[1]["error"], "请求大小无效")
                self.assertEqual(post(dict(body, expected_parent_revision="stale"))[1]["code"], "stale_revision")
                status, result = post(body)
                self.assertEqual(status, 200)
                self.assertTrue(result["requested"])
                self.assertEqual(result["dispatch_receipt"]["origin"], "panel")
                self.assertEqual(self.job("child")["prompt"], body["reply"])
                self.assertTrue(post(dict(body, conversation_id="chat"))[1]["dispatch_receipt"]["replayed"])
                error = post(dict(body, dispatch_id="conflict"))[1]
                self.assertEqual((error["code"], error["conflicts"][0]["dispatch_id"]), ("resource_conflict", "child"))
            finally:
                server.shutdown()
                thread.join()

    @unittest.skipUnless(chromium(), "Chromium browser is unavailable")
    def test_standalone_built_panel_is_read_only_without_a_host_grant(self):
        self.parent(executor="dsh")
        page = (PLUGIN / "ui/app.html").read_bytes()
        for token in (b"<textarea", b"/api/dispatch/continue", b"continue_monitor_dispatch"):
            self.assertIn(token, page)
        exercise = b"""<script>
        async function exercise() {
          const until = async fn => {
            for(let i=0;i<400;i++){const v=fn(); if(v)return v;await new Promise(r=>setTimeout(r,20));}
            throw Error('Panel timed out: '+document.querySelector('#chat-feed').textContent);
          };
          await until(()=>document.querySelector('#chat-feed')&&document.querySelector('#chat-feed').textContent.includes('original result'));
          if(document.documentElement.dataset.readonly!=='true') throw Error('standalone panel was not read-only');
          if(document.querySelector('form[data-parent=first]')) throw Error('standalone panel exposed a reply form');
          document.body.dataset.result='passed';
        }
        exercise().catch(error=>document.body.dataset.result=error.message);
        </script>"""
        class Preview(dashboard_server.DashboardHandler):
            def do_GET(self):
                if self.path == "/":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(page.replace(b"</body>", exercise + b"</body>"))
                elif self.path == "/api/update":
                    self.update_json({"installed_version":"2.3.0"})
                else:
                    super().do_GET()

            def log_message(self, *args):
                pass

        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Preview) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                proc = subprocess.run([chromium(), "--headless", "--disable-gpu", "--disable-background-networking",
                    "--no-first-run", "--no-sandbox", "--no-proxy-server", "--user-data-dir=" + str(self.root/"profile"),
                    "--virtual-time-budget=20000", "--dump-dom", f"http://127.0.0.1:{server.server_port}/"],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=True)
            finally:
                server.shutdown()
                thread.join()
        parser = ResultParser()
        parser.feed(proc.stdout)
        self.assertEqual(parser.result, 'passed', parser.result or proc.stderr[-3000:])
        self.assertEqual(self.launches, [])
        self.assertIsNone(self.job("child"))
