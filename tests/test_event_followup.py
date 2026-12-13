from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
import dsh_followup
import event_followup as events
import followup_hook
import monitor_context
import routing


class EventFollowupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, HOME=temp.name, USERPROFILE=temp.name, CODEX_HOME=temp.name,
                         DSH_HOME=temp.name, ANTIGRAVITY_MONITOR_HOST="antigravity")
        env.start()
        self.addCleanup(env.stop)
        self.owner = "case-a"
        self.brain = self.root / ".gemini/antigravity/brain"
        (self.brain / self.owner).mkdir(parents=True)
        self.host = self.brain.parent / "conversation_summaries.db"
        with closing(sqlite3.connect(self.host)) as db, db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id TEXT PRIMARY KEY,status TEXT)")
            db.execute("INSERT INTO conversation_summaries VALUES (?,?)", (self.owner, "CASCADE_RUN_STATUS_IDLE"))
        self.add_job("first")
        self.journal = self.root / "events"
        self.journal.mkdir()
        script = self.root / "fake_host.py"
        script.write_text("""import json, os, sys, uuid
from pathlib import Path
command, owner, prompt = sys.argv[1:]
assert command == 'send-message'
payload = {'sendMessage': {'recipientId': owner, 'content': prompt}}
journal = Path(__file__).parent / 'events'
record = journal / uuid.uuid4().hex
record.write_text(json.dumps({'error':'', 'payload':payload}))
os.replace(record, record.with_suffix('.json'))
print(json.dumps({'response':payload}))
""")
        self.agentapi = self.root / ("agentapi.cmd" if os.name == "nt" else "agentapi")
        if os.name == "nt":
            self.agentapi.write_text(f'@echo off\n"{sys.executable}" "{script}" %*\n')
        else:
            import shlex
            self.agentapi.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(script)]) + ' "$@"\n')
            self.agentapi.chmod(0o755)
        self.plugin = Path(events.__file__).parent
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                        ANTIGRAVITY_EXECUTABLE_DATA_DIR=str(self.root / "data"), PYTHONPATH=str(self.plugin))
        with routing.connection(True) as db:
            events.install_schema(db)

    def add_job(self, did, owner=None, parent=""):
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,parent_dispatch_id,prompt,cwd,mode,effort,executor,resume,
                attempt_id,status,created,updated) VALUES (?,?,?,'test',?,'read-only','low','codex','','try','pending',1,1)""",
                       (did, owner or self.owner, parent, str(self.root)))

    def set_host(self, status):
        with closing(sqlite3.connect(self.host)) as db, db:
            db.execute("UPDATE conversation_summaries SET status=?", (status,))

    def test_dsh_timer_receipt_uses_status_tool_and_preserves_antigravity_event(self):
        with patch.dict(os.environ, DSH_PROFILE="desk", ANTIGRAVITY_MONITOR_HOST="dsh"):
            timer = events.switch(self.owner, "first", "timer")
            self.assertEqual(timer["followup_mode"], "timer")
            self.assertEqual(timer["followup_channel"], "timer")
            self.assertNotIn("followup_artifact", timer)
            self.assertEqual(timer["followup_tool"], "get_dispatch_status")
            self.assertIn("get_dispatch_status", timer["followup_hint"])
            self.assertNotIn("followup_fallback", timer)
            fallback = events.switch(self.owner, "first", "event")
            self.assertEqual(fallback["followup_mode"], "timer")
            self.assertEqual(fallback["followup_channel"], "timer")
            self.assertEqual(fallback["followup_fallback"],
                             "Monitor event sidecar or App conversation status unavailable.")
            self.assertNotIn("followup_artifact", fallback)
            # Once the DSH host consumer is live, an auto/event selection uses
            # the host channel; an explicit timer keeps the status-tool receipt.
            with routing.connection(True) as db:
                self.assertTrue(dsh_followup.bind_in_transaction(db, self.owner, "first"))
            dsh_followup.claim(host_instance="event-host",
                               profile_scope=monitor_context.current_scope().profile,
                               ledger_id=dsh_followup._scope_identity()[1],
                               active_session_id=self.owner)
            hosted = events.switch(self.owner, "first", "auto")
            self.assertEqual(hosted["followup_mode"], "event")
            self.assertEqual(hosted["followup_channel"], "dsh_host")
            self.assertEqual(hosted["followup_kinds"], list(dsh_followup.TERMINAL))
            self.assertNotIn("followup_artifact", hosted)
            explicit = events.switch(self.owner, "first", "timer")
            self.assertEqual(explicit["followup_mode"], "timer")
            self.assertEqual(explicit["followup_channel"], "timer")
            self.assertNotIn("followup_artifact", explicit)
            # The MCP receipt uses the same channel and never promises a timer.
            import panel_auth
            import server
            runtime = self.root / "runtime"
            with patch.dict(os.environ, ANTIGRAVITY_MONITOR_RUNTIME_DIR=str(runtime)):
                panel_auth.write_trusted_scope({
                    "version": 1, "host_instance": "receipt-host", "profile_id": "desk",
                    "ledger_id": panel_auth.ledger_id(), "conversation_id": self.owner,
                    "scope_generation": 1, "allowed_actions": sorted(panel_auth.BOUND_ACTIONS),
                    "expires_at_ms": int(time.time() * 1000) + 60_000,
                })
                self.addCleanup(panel_auth.clear_trusted_scope, runtime / panel_auth.SCOPE_FILE)
                with patch.object(server, "_panel_context", return_value={}), \
                        patch.object(server, "_compact_state",
                                     side_effect=lambda **options: {
                                         "route_executor": None,
                                         **(options.get("context") or {})}):
                    receipt = lambda: {"dispatch_id": "first", "executor": "dsh",
                                       "status": "running", "replayed": False}
                    result = server._route_result(receipt, self.owner, followup_mode="auto")
                    explicit = server._route_result(receipt, self.owner, followup_mode="timer")
                state = result.structured_content
                self.assertEqual(state["followup_channel"], "dsh_host")
                self.assertIn("通知到这条 DSH 对话", result.content[0].text)
                self.assertNotIn("get_dispatch_status", result.content[0].text)
                self.assertEqual(explicit.structured_content["followup_mode"], "timer")
                self.assertIn("get_dispatch_status", explicit.content[0].text)
        with patch.dict(os.environ, DSH_PROFILE="", ANTIGRAVITY_MONITOR_HOST="antigravity"):
            antigravity = events.switch(self.owner, "first", "timer")
        self.assertEqual(antigravity["followup_mode"], "timer")
        self.assertIn("followup_artifact", antigravity)
        self.assertNotIn("followup_tool", antigravity)

    def eventually(self, check, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if value := check():
                return value
            time.sleep(.04)
        self.fail("Expected sidecar transition did not arrive")

    def launch(self, crash=False):
        args = [sys.executable, str(self.plugin / "event_followup.py")]
        if crash:
            args = [sys.executable, "-c", "import os,event_followup as e; from pathlib import Path; "
                    "e.acknowledge=lambda key:os._exit(33); "
                    "e.serve(e.shutil.which('agentapi'),Path(os.environ['ANTIGRAVITY_EXECUTABLE_DATA_DIR']).parent/'events')"]
        p = subprocess.Popen(args, env=self.env)
        def close():
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)
        self.addCleanup(close)
        def ready():
            if p.poll() is not None:
                self.fail(f"sidecar exited {p.returncode}")
            with routing.connection() as db:
                return db.execute("SELECT 1 FROM event_listeners WHERE pid=?", (p.pid,)).fetchone()
        self.eventually(ready)
        return p

    def journal_entries(self):
        return [json.loads(p.read_bytes())["payload"]["sendMessage"] for p in self.journal.glob("*.json")]

    def test_retained_server_arms_only_the_requested_conversation_and_dispatch(self):
        self.launch()
        self.assertTrue(events.arm_upgrade_call(self.owner, "from-old"))
        self.add_job("unrelated")
        self.add_job("from-old")
        with routing.connection() as db:
            self.assertTrue(events.watched(db, "from-old"))
            self.assertFalse(events.watched(db, "unrelated"))
        schedule = {"hookEventName":"PreToolUse", "conversationId":self.owner,
                    "artifactDirectoryPath":str(self.brain/self.owner),
                    "toolCall":{"name":"schedule","args":{"DurationSeconds":30,"Prompt":"Monitor-Dispatch: from-old"}}}
        self.assertEqual(followup_hook.deliver(schedule)["decision"], "deny")
        schedule["toolCall"]["args"]["Prompt"] = "Monitor-Dispatch: unrelated"
        self.assertEqual(followup_hook.deliver(schedule)["decision"], "allow")
        self.assertEqual(events.upgrade_notices("other"), [])
        self.assertEqual(len(events.upgrade_notices(self.owner)), 1)
        self.assertEqual(events.upgrade_notices(self.owner), [])
        with patch.object(routing, "executable", return_value="executor"):
            self.assertTrue(events.arm_upgrade_call(self.owner, "from-new"))
            routing.prepare(self.owner, "from-new", "test", str(self.root), followup_mode="timer")
        with routing.connection() as db:
            self.assertFalse(events.watched(db, "from-new"))

    def test_persistent_sidecar_routes_after_idle_and_inherits_child(self):
        self.set_host("CASCADE_RUN_STATUS_RUNNING")
        self.launch()
        self.assertTrue(events.register(self.owner, "first"))
        self.add_job("unrelated", "case-b")
        routing.cancel_pending("case-b", "unrelated")
        routing.cancel_pending(self.owner, "first")
        time.sleep(1)
        self.assertFalse(self.journal_entries())
        self.set_host("CASCADE_RUN_STATUS_IDLE")
        self.eventually(self.journal_entries)
        self.add_job("child", parent="first")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='failed' WHERE id='child'")
        self.eventually(lambda: len(self.journal_entries()) == 2)
        for dispatch, state in (("first", "aborted"), ("child", "failed")):
            prompt, = [m["content"] for m in self.journal_entries()
                       if m["recipientId"] == self.owner and f"Dispatch {dispatch} is {state}." in m["content"]]
            filename = followup_hook.receipt_filename(dispatch)
            self.assertIn(filename, prompt)
            self.assertEqual(json.loads((self.brain/self.owner/filename).read_bytes())["status"], state)

    def test_reconcile_crash_between_host_acceptance_and_local_confirmation(self):
        p = self.launch(crash=True)
        events.register(self.owner, "first")
        routing.cancel_pending(self.owner, "first")
        self.assertEqual(p.wait(timeout=10), 33)
        sent, = self.journal_entries()
        with routing.connection() as db:
            row, = db.execute("SELECT * FROM event_outbox")
            self.assertGreater(row["attempted_ms"], 0)
            self.assertIn(row["id"], sent["content"])
        self.assertFalse(events.accepted(self.journal, "other-chat", sent["content"]))
        p = self.launch()
        def confirmed():
            with routing.connection() as db:
                return db.execute("SELECT count(*) FROM event_confirmations").fetchone()[0]
        self.eventually(confirmed)
        p.kill()
        p.wait(timeout=5)
        self.launch()
        self.assertEqual(events.switch(self.owner, "first", "timer")["followup_mode"], "timer")
        self.assertTrue(events.register(self.owner, "first"))
        def consumed():
            with routing.connection() as db:
                return db.execute("SELECT dirty=0 FROM event_watches").fetchone()[0]
        self.eventually(consumed)
        self.assertEqual(self.journal_entries(), [sent])

    def test_question_reply_and_completion_after_more_than_twenty_changes(self):
        # Exercise the same durable staging and host command without 25 idle grace periods.
        with routing.connection(True) as db:
            db.execute("INSERT INTO event_listeners VALUES ('*',1,?)", (os.getpid(),))
            db.execute("UPDATE jobs SET status='running' WHERE id='first'")
        events.register(self.owner, "first")
        for i in range(25):
            qid = "q" + str(i)
            routing.record_question(self.owner, "first", qid, attempt_id="try", kind="user_input",
                                    source="codex_rpc", source_event_key=qid, reply_route="live_rpc",
                                    payload={"questions":[{"id":"k","question":"Continue?","allow_free_text":True}]})
            with routing.connection(True) as db:
                events.stage(db, self.owner, self.brain / self.owner)
            events.deliver_one(self.owner, str(self.agentapi), self.journal)
            routing.submit_question_reply(self.owner, "first", qid, "r"+qid, {"k":"yes"}, attempt_id="try")
            routing.claim_pending_reply("first", "try")
            routing.mark_reply_delivered("r"+qid)
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id='first'")
            events.stage(db, self.owner, self.brain / self.owner)
        events.deliver_one(self.owner, str(self.agentapi), self.journal)
        messages = {m["content"] for m in self.journal_entries()}
        self.assertEqual(len(messages), 26)
        self.assertEqual(sum("awaiting_user" in m for m in messages), 25)
        self.assertEqual(sum("completed" in m for m in messages), 1)

    @patch.object(routing, "executable", return_value="test-executor")
    def test_auto_submission_chooses_once_and_reports_actual_method(self, _executable):
        import server
        def submit(dispatch, **options):
            result = server.open_codex_monitor(conversation_id=self.owner, prompt="check", dispatch_id=dispatch,
                                               cwd=str(self.root), **options)
            response = result.model_dump(by_alias=True)
            self.assertFalse(response["isError"], response["content"])
            return response["structuredContent"]

        os.environ.pop("ANTIGRAVITY_MONITOR_FOLLOWUP_MODE", None)
        routing.cancel_pending(self.owner, "first")
        initial = submit("fallback")
        self.assertEqual(initial["followup_mode"], "timer")
        self.assertEqual(initial["pending_choice"]["followup_mode"], "timer")
        with routing.connection(True) as db:
            db.execute("INSERT INTO event_listeners VALUES ('*',1,?)", (os.getpid(),))
        self.assertEqual(submit("fallback")["followup_mode"], "timer")
        self.assertEqual(submit("ready")["followup_mode"], "event")
        self.assertEqual(submit("forced", followup_mode="timer")["followup_mode"], "timer")
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_FOLLOWUP_MODE="timer"):
            self.assertEqual(submit("policy")["followup_mode"], "timer")
            self.assertEqual(submit("override", followup_mode="auto")["followup_mode"], "event")
        self.assertEqual(events.switch(self.owner, "fallback", "auto")["followup_mode"], "event")
        with routing.connection() as db:
            modes = dict(db.execute(f"SELECT id, {routing.followup_mode_column(db)} FROM jobs"))
        self.assertEqual(modes["ready"], "event")
        self.assertEqual(modes["forced"], "timer")
        with routing.connection(True) as db:
            db.execute("DELETE FROM event_listeners")
            db.execute("UPDATE jobs SET executor='codex', status='completed', started=1, trace=? WHERE id='ready'",
                       (json.dumps({"session_id":"native-ready","workdir":str(self.root)}),))
        result = server.open_codex_monitor(conversation_id=self.owner, dispatch_id="ready")
        panel = result.model_dump(by_alias=True)["structuredContent"]
        turn, = [t for session in panel["sessions"] for t in session["turns"] if t.get("dispatch_id") == "ready"]
        self.assertEqual(turn["followup_mode"], "event")
        with patch.object(routing, "start_job"):
            routing.continue_dispatch(self.owner, "ready", "child", "continue")
        with routing.connection() as db:
            self.assertFalse(events.watched(db, "child"))
            self.assertTrue(events.watched(db, "ready"))

    def test_first_dispatch_waits_for_delayed_sidecar_without_blocking_registration(self):
        folder = self.root / ".gemini/config/plugins" / "antigravity-codex-monitor"
        folder.mkdir(parents=True)
        (folder.parent.parent / "config.json").write_text(json.dumps({
            "sidecars": {folder.name + "/followup": {"enabled": True}}}))
        waiting = threading.Event()
        original = events.listener_ready
        def observe(db):
            value = original(db)
            if not value:
                waiting.set()
            return value
        def start_listener():
            if waiting.wait(5):
                with routing.connection(True) as db:
                    db.execute("INSERT INTO event_listeners VALUES ('*',1,?)", (os.getpid(),))
        worker = threading.Thread(target=start_listener)
        worker.start()
        try:
            with patch.object(events, "__file__", str(folder/"event_followup.py")), \
                    patch.object(events, "listener_ready", side_effect=observe), \
                    patch.object(routing, "executable", return_value="test-executor"):
                receipt = routing.prepare(self.owner, "cold-first", "go", str(self.root), followup_mode="auto")
            with routing.connection() as db:
                self.assertTrue(events.watched(db, receipt["dispatch_id"]))
        finally:
            worker.join(6)

    def test_mode_switch_and_unavailable_sidecar(self):
        import server
        def switch(mode):
            result = server.open_codex_monitor(conversation_id=self.owner, dispatch_id="first", followup_mode=mode)
            return result.model_dump(by_alias=True)["structuredContent"]
        self.assertEqual(switch("event")["followup_mode"], "timer")
        listener = self.launch()
        self.assertEqual(switch("event")["followup_mode"], "event")
        self.assertEqual(switch("timer")["followup_mode"], "timer")
        self.assertEqual(switch("event")["followup_mode"], "event")
        listener.kill()
        listener.wait(timeout=5)
        self.assertEqual(switch("event")["followup_mode"], "timer")
        self.assertEqual(events.host_state("case-b"), (None, None))
        with self.assertRaises(ValueError):
            events.switch("case-b", "first", "event")
        with patch.object(followup_hook, "use_server_home"):
            followup_hook.deliver(dict(conversationId=self.owner, artifactDirectoryPath=str(self.brain/self.owner),
                hookEventName="PostToolUse", toolCall={"name":"schedule","args":{
                    "DurationSeconds":30,"Prompt":"Monitor-Dispatch: first"}}))
        with routing.connection() as db:
            self.assertFalse(events.watched(db, "first"))
        marker = self.brain / self.owner / ".monitor-followup" / (followup_hook.key("first") + ".json")
        self.assertEqual(json.loads(marker.read_bytes())["id"], "first")

