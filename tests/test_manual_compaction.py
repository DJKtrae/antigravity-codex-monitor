"""Manual compaction is scoped to a native turn and never sends a chat prompt."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
import dashboard_server as dashboard
import dispatch_worker
import manual_compaction as manual
import routing
import updates


class ManualCompactionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for mock in (patch.dict(os.environ, CODEX_HOME=str(self.root), DSH_HOME=str(self.root),
                                ANTIGRAVITY_MONITOR_DATA_MODE="shared",
                                ANTIGRAVITY_MONITOR_RUNTIME_DIR=str(self.root / "runtime")),
                     patch.multiple(dashboard, CODEX_HOME=self.root, STATE_DB=self.root / "state.sqlite",
                                    SESSIONS_DIR=self.root / "sessions", DISPATCH_LOG=self.root / "launches.json"),
                     # Never start a real Codex app-server or create its state DB
                     # from a panel state read in a unit test.
                     patch.object(dashboard, "latest_codex_quota", return_value=None)):
            mock.start()
            self.addCleanup(mock.stop)
        self.trace = dict(session_id="native", native_turn_id="turn", workdir=str(self.root),
                          can_queue_compaction=True, final_message="original answer",
                          codex_context=dict(used=87, window=100, updated_ms=10))
        self.job = dict(id="first", attempt_id="attempt", conversation="chat", executor="codex")
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,status,attempt_id,
                created,started,updated,ended_ms,trace,native_session_id,native_turn_id)
                VALUES ('first','chat','task',?,'read-only','high','','codex','completed','attempt',10,10,20,20,
                ?,'native','turn')""", (str(self.root), json.dumps(self.trace)))

    def start(self):
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='running', ended_ms=NULL, context_action=NULL")

    def action(self, name):
        return manual.request("chat", "first", "native", "turn", name)

    def turn(self):
        state = dashboard.build_state(limit=1, include_dispatch_id="first", conversation="chat")
        return state["sessions"][0]["turns"][-1]

    def test_upgrade_offers_compaction_before_any_new_dispatch_or_schema_write(self):
        # The timer follow-up mode doesn't start a sidecar to migrate an idle database.
        with routing.connection(True) as db:
            db.execute("ALTER TABLE jobs DROP COLUMN context_action")
            db.execute("PRAGMA user_version=15")
            trace = dict(session_id="native", native_turn_id="turn", workdir=str(self.root),
                         final_message="original answer")
            db.execute("UPDATE jobs SET trace=?", (json.dumps(trace),))
        first = self.turn()
        self.assertTrue(first["can_continue"])
        self.assertEqual(first["compact_action"], dict(state="idle", turn_id="turn", error=""))
        self.assertEqual(first["final_message"], "original answer")
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
        with patch.object(manual.subprocess, "Popen") as launch:
            self.assertEqual(self.action("start"), {"state": "running"})
            launch.assert_called_once()
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
        self.assertEqual(self.turn()["compact_action"]["state"], "running")
        self.assertEqual(self.turn()["final_message"], "original answer")

    def test_idle_targets_single_head_and_protects_result_until_completion(self):
        before = dashboard.conversation_fingerprint("chat")
        with self.assertRaises(ValueError):
            self.action("queue")
        with patch.object(manual.subprocess, "Popen") as launch:
            for bad in (("other", "first", "native", "turn"), ("chat", "first", "wrong", "turn"),
                        ("chat", "first", "native", "old")):
                with self.assertRaises(ValueError):
                    manual.request(*bad, "start")
            self.assertEqual(self.action("start"), {"state": "running"})
            with self.assertRaises(ValueError):
                self.action("start")
            launch.assert_called_once()
            ticket = launch.call_args.args[0][3]
        during = dashboard.conversation_fingerprint("chat")
        self.assertNotEqual(before, during)
        self.assertFalse(self.turn()["can_continue"])
        with routing.connection(True) as db, self.assertRaises(ValueError):
            routing.claim_session(db, dict(self.job, id="child"), "native")
        with patch.object(manual, "compact", return_value=dict(used=15, window=100, compactions=1, updated_ms=80)) as run:
            manual.run("first", "wrong-ticket")
            run.assert_not_called()
            manual.run("first", ticket)
            manual.run("first", ticket)
            run.assert_called_once()
        self.assertNotEqual(during, dashboard.conversation_fingerprint("chat"))
        turn = self.turn()
        self.assertEqual(turn["compact_action"]["state"], "completed")
        self.assertEqual(turn["codex_context"]["used"], 15)
        self.assertEqual(turn["final_message"], "original answer")
        self.assertTrue(turn["can_continue"])
        self.assertEqual(self.action("start"), {"state": "completed"})

    def test_queue_can_be_cancelled_and_runs_only_after_successful_close(self):
        self.start()
        with patch.object(manual, "compact", return_value=dict(used=11, window=100, compactions=1)) as run:
            with self.assertRaises(ValueError):
                self.action("start")
            self.assertEqual(self.action("queue")["state"], "queued")
            dispatch_worker.save(self.job, self.trace)
            self.assertEqual(self.action("cancel")["state"], "idle")
            run.assert_not_called()
            self.action("queue")
            run.assert_not_called()
            dispatch_worker.save(self.job, self.trace, "completed")
            run.assert_called_once()
            self.assertEqual(self.turn()["compact_action"]["state"], "completed")

    def test_abort_or_automatic_compaction_supersedes_queued_request(self):
        with patch.object(manual, "compact") as run:
            for status in ("aborted", "failed", "completed"):
                self.start()
                self.action("queue")
                if status == "completed":
                    self.trace["codex_context"]["compactions"] = 1
                dispatch_worker.save(self.job, self.trace, status)
                self.assertEqual(self.turn()["compact_action"]["state"], "idle")
            run.assert_not_called()

    def test_expired_worker_cannot_hold_the_session(self):
        with patch.object(manual.subprocess, "Popen"):
            self.action("start")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET context_action=json_set(context_action,'$.updated_ms',1)")
            manual.codex_context.require_idle(db, "native", routing.now_ms())
        self.assertEqual(self.turn()["compact_action"]["state"], "failed")
        self.assertTrue(self.turn()["can_continue"])

    def test_updates_wait_for_compaction_even_after_the_dispatch_ends(self):
        with patch.object(manual.subprocess, "Popen") as launch:
            self.action("start")
            ticket = launch.call_args.args[0][3]
        self.assertTrue(updates.active_jobs())
        with self.assertRaises(updates.TasksRunning), updates.idle_dispatches(self.root):
            self.fail("an update entered during compaction")
        with patch.object(manual, "compact", return_value=dict(compactions=1)):
            manual.run("first", ticket)
        self.assertFalse(updates.active_jobs())
        with updates.idle_dispatches(self.root):
            pass
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET context_action=?", (json.dumps(dict(state="running", updated_ms=1)),))
        self.assertFalse(updates.active_jobs())

    def test_failure_releases_session_and_keeps_previous_measurement(self):
        with patch.object(manual.subprocess, "Popen") as launch:
            self.action("start")
            ticket = launch.call_args.args[0][3]
        with patch.object(manual, "compact", side_effect=ValueError("unsupported")):
            manual.run("first", ticket)
        turn = self.turn()
        self.assertEqual(turn["compact_action"]["error"], "unsupported")
        self.assertEqual(turn["codex_context"]["used"], 87)
        self.assertTrue(turn["can_continue"])
        self.assertEqual(turn["status"], "completed")

    def test_idle_compaction_child_uses_selected_ledger_and_native_home(self):
        with routing.connection() as db:
            shared_before = db.execute("SELECT context_action FROM jobs WHERE id='first'").fetchone()[0]
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DATA_MODE="profile", DSH_PROFILE="desk"):
            ledger = routing.database()
            self.assertNotEqual(ledger.parent, self.root)
            # The same dispatch/session IDs also exist in the shared ledger.
            with routing.connection(True) as db:
                db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,status,
                    created,started,updated,ended_ms,trace,native_session_id,native_turn_id)
                    VALUES ('first','chat','profile task',?,'read-only','high','','codex','completed',10,10,20,20,
                    ?,'native','turn')""", (str(self.root), json.dumps(self.trace)))
            with patch.object(manual.subprocess, "Popen") as launch:
                self.assertEqual(self.action("start"), {"state": "running"})
                command = launch.call_args.args[0]
            self.assertEqual(command[:3], [sys.executable, manual.__file__, "first"])
            self.assertEqual(Path(command[4]).is_absolute(), True)
            self.assertEqual(Path(command[4]), ledger)
            with routing.connection() as db:
                item = json.loads(db.execute("SELECT context_action FROM jobs WHERE id='first'").fetchone()[0])
            ticket = item["ticket"]
            self.assertEqual(command[3], ticket)
            # An old ticket from another run must not touch the selected ledger.
            manual.run("first", "stale-ticket", str(ledger))
            with routing.connection() as db:
                self.assertEqual(json.loads(db.execute(
                    "SELECT context_action FROM jobs WHERE id='first'").fetchone()[0]), item)

            # Run the real child process against a fake app-server. A copied
            # interpreter named codex.exe receives "app-server" as its script.
            fake_cli = self.root / ("codex.exe" if os.name == "nt" else "codex")
            shutil.copyfile(sys.executable, fake_cli)
            fake_cli.chmod(0o755)
            (self.root / "fake-app-server.json").write_text(
                json.dumps({"sid": "native", "tid": "turn"}), encoding="utf-8")
            (self.root / "app-server").write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "cfg = json.loads(Path(__file__).with_name('fake-app-server.json').read_text())\n"
                "sid, tid = cfg['sid'], cfg['tid']\n"
                "def send(msg):\n"
                "    sys.stdout.write(json.dumps(msg) + '\\n'); sys.stdout.flush()\n"
                "for line in sys.stdin:\n"
                "    message = json.loads(line)\n"
                "    method, rid = message.get('method'), message.get('id')\n"
                "    if method == 'initialize':\n"
                "        send({'id': rid, 'result': {'codexHome': os.environ['CODEX_HOME']}})\n"
                "    elif method == 'thread/resume':\n"
                "        send({'id': rid, 'result': {'thread': {'id': sid, 'status': {'type': 'idle'}, 'turns': []}}})\n"
                "    elif method == 'thread/turns/list':\n"
                "        send({'id': rid, 'result': {'data': [{'id': tid, 'status': 'completed'}]}})\n"
                "    elif method == 'thread/compact/start':\n"
                "        send({'id': rid, 'result': {}})\n"
                "        send({'method': 'turn/started', 'params': {'threadId': sid, 'turn': {'id': 'compact'}}})\n"
                "        send({'method': 'item/completed', 'params': {'threadId': sid, 'turnId': 'compact',"
                " 'item': {'type': 'contextCompaction'}}})\n"
                "        send({'method': 'turn/completed', 'params': {'threadId': sid,"
                " 'turn': {'id': 'compact', 'status': 'completed'}}})\n",
                encoding="utf-8")
            env = {**routing.codex_environment(), "ANTIGRAVITY_MONITOR_CODEX_PATH": str(fake_cli)}
            result = subprocess.run([sys.executable, manual.__file__, "first", ticket, str(ledger)],
                                    env=env, cwd=str(self.root), capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            with routing.connection() as db:
                completed = json.loads(db.execute(
                    "SELECT context_action FROM jobs WHERE id='first'").fetchone()[0])
                self.assertEqual(completed["state"], "completed")
                self.assertEqual(completed["context"]["compactions"], 1)
        # The shared ledger kept the same-ID job untouched.
        with routing.connection() as db:
            shared_after = db.execute("SELECT context_action FROM jobs WHERE id='first'").fetchone()[0]
        self.assertEqual(shared_after, shared_before)

    def peer(self, events, tid="turn", status="idle"):
        replies = [dict(id=1, result=dict(codexHome=str(self.root))),
                   dict(id=2, result=dict(thread=dict(id="native", status=dict(type=status), turns=[]))),
                   dict(id=3, result=dict(data=[dict(id=tid, status="completed")])), *events]
        return SimpleNamespace(stdin=io.StringIO(), stdout=io.StringIO("".join(json.dumps(m) + "\n" for m in replies)))

    def test_rpc_waits_for_new_turn_and_recomputed_usage(self):
        def event(method, **params):
            return dict(method=method, params=dict(threadId="native", **params))

        def usage(tid, n):
            return event("thread/tokenUsage/updated", turnId=tid, tokenUsage=dict(last=dict(totalTokens=n)))

        peer = self.peer([event("turn/started", turn=dict(id="compact")), dict(id=4, result={}),
                         usage("compact", 87), usage("compact", 15), usage("foreign", 80),
                         event("item/completed", turnId="compact", item=dict(type="contextCompaction")),
                         event("turn/completed", turn=dict(id="compact", status="completed"))])
        result = manual.exchange(peer, "native", "turn", self.trace["codex_context"])
        self.assertEqual((result["used"], result["window"], result["compactions"]), (15, 100, 1))
        sent = [json.loads(line) for line in peer.stdin.getvalue().splitlines()]
        self.assertEqual([m["method"] for m in sent], ["initialize", "initialized", "thread/resume",
                                                        "thread/turns/list", "thread/compact/start"])
        self.assertEqual(sent[-1]["params"], {"threadId": "native"})

    def test_no_false_completion_on_ack_error_stale_or_busy_threads(self):
        for peer in (self.peer([], tid="different"), self.peer([], status="active")):
            with self.assertRaises(ValueError):
                manual.exchange(peer, "native", "turn", {})
            self.assertNotIn("thread/compact/start", peer.stdin.getvalue())
        for message in (dict(id=4, result={}), dict(id=4, error=dict(code=-32601, message="unsupported"))):
            with self.assertRaises(ValueError):
                manual.exchange(self.peer([message]), "native", "turn", {})
