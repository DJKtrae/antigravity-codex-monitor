"""Simulated protocol peers with real pipes, private files and the v9 reply database."""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_continue_dispatch as continuation

import codex_app_server
import dispatch_log
import dispatch_worker as worker
import routing

FIXTURES = Path(__file__).parent / "fixtures"


class LiveTransports(unittest.TestCase):
    setUp = continuation.ContinueTests.setUp
    parent = continuation.ContinueTests.parent
    job = continuation.ContinueTests.job

    def create(self, case, executor, *, resume="native"):
        self.parent("test", executor, resume, "running", resume=resume)
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET cwd=?,attempt_id='attempt',prompt=?,codex_speed='inherit' WHERE id='test'",
                       (str(self.cwd), case))
        return self.job("test")

    def questions(self):
        with routing.connection() as db:
            return [dict(q) for q in db.execute("SELECT * FROM questions ORDER BY created_ms,rowid")]

    def replies(self):
        with routing.connection() as db:
            return {r["reply_id"]: r["state"] for r in db.execute("SELECT * FROM question_replies")}

    def run_peer(self, case, executor, respond=None, *, resume="native"):
        job = self.create(case, executor, resume=resume)
        trace = dict(workdir=str(self.cwd), events=worker.EventJournal(), worker=os.getpid())
        def launch():
            with tempfile.TemporaryFile() as diagnostics:
                if executor == "codex":
                    with patch.object(routing, "executable", return_value=sys.executable), \
                            patch.object(codex_app_server, "codex_command", side_effect=lambda cli: [
                                cli, "-X", "utf8", "-u", str(FIXTURES/"app_server_peer.py")]):
                        status = worker.run_codex(job, trace, diagnostics)
                else:
                    with patch.object(worker, "dsh_command", return_value=[shutil.which("node"), str(FIXTURES/"dsh_peer.mjs")]):
                        status = worker.run_dsh(job, trace, diagnostics)
                diagnostics.seek(0)
                self.assertNotEqual(status, "failed", diagnostics.read().decode("utf-8", "replace"))
            worker.save(job, trace, status)
            return status

        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CODEX_TRANSPORT="app-server", PYTHONUTF8="1"), \
                concurrent.futures.ThreadPoolExecutor(1) as pool:
            task = pool.submit(launch)
            try:
                deadline = time.monotonic() + (45 if case == "series" else 15)
                while not task.done() and time.monotonic() < deadline:
                    for q in self.questions():
                        if respond and q["state"] == "open":
                            respond(q)
                    time.sleep(.025)
                self.assertTrue(task.done(), "peer timed out")
            finally:
                if not task.done():
                    with routing.connection(True) as db:
                        db.execute("UPDATE jobs SET cancel_requested=1 WHERE id='test'")
            status = task.result()
        return status, trace

    def submit(self, q, rid, answers):
        receipt = routing.submit_question_reply("chat", "test", q["question_id"], rid, answers, attempt_id="attempt")
        self.assertEqual(receipt["delivery_state"], "accepted")

    def test_rpc_forms_approval_and_projection(self):
        def respond(q):
            if q["state"] != "open" or q["rpc_id"] == "withdrawn":
                return
            data = json.loads(q["payload_json"])["questions"]
            if q["rpc_id"] == "50":
                self.assertTrue(data[0]["isOther"])
                self.assertEqual(data[0]["options"][0]["description"], "First")
                self.submit(q, "input", {"path": ["A"], "why": "reason"})
            else:
                self.assertIn("native details", data[0]["question"])
                with self.assertRaises(ValueError):
                    self.submit(q, "invalid", {"decision": "maybe allow"})
                self.submit(q, "approval-" + q["rpc_id"], {"decision": "允许本次操作" if q["rpc_id"] == "52" else "拒绝本次操作"})
        status, trace = self.run_peer("rpc", "codex", respond)
        self.assertEqual(status, "completed")
        job = self.job("test")
        self.assertEqual((job["transport_kind"], job["native_session_id"], job["native_turn_id"], job["native_rollout_path"]),
                         ("codex_app_server", "native", "turn-1", "rollout.jsonl"))
        self.assertEqual([q["state"] for q in self.questions()], ["delivered"] * 3 + ["expired"])
        self.assertEqual(set(self.replies().values()), {"delivered"})
        self.assertEqual(trace["final_message"], "OK")
        self.assertEqual(trace["tokens"]["total"], 6)
        context = trace["codex_context"]
        self.assertEqual((context["used"], context["window"], context["compactions"]), (6, 100, 1))
        self.assertFalse(context.get("compacting"))
        sessions = []
        routing.merge_sessions(sessions, 10, ["test"], lambda cwd: ("project", cwd, "dir", ""), str, "chat")
        self.assertEqual(sessions[0]["turns"][0]["codex_context"], context)
        with routing.connection() as db:
            saved = routing.job_trace(db, job)
        events = saved["events"]
        self.assertEqual([e["kind"] for e in events], ["command", "file_change", "commentary"])
        renamed = dict(path="old.txt", kind="rename", move_path="new.txt")
        self.assertEqual(events[1]["changes"][1], dict(renamed, diff="-before\n+after"))
        self.assertEqual(saved["files"], [dict(path="x", kind="add"), renamed])
        self.assertEqual((events[0]["output"], events[0]["phase"], events[1]["changes"][0]["diff"]),
                         ("output", "returned", "+hello"))

    def test_fresh_dispatch_answers_twenty_one_questions(self):
        def respond(q):
            self.submit(q, "reply-" + q["rpc_id"], {"go": ["yes"]})

        status, trace = self.run_peer("series", "codex", respond, resume="")
        self.assertEqual(status, "completed")
        self.assertEqual(trace["final_message"], "21 answers received")
        self.assertEqual(self.replies(), {f"reply-{n}": "delivered" for n in range(1, 22)})

    def test_steer_ack(self):
        _, trace = self.run_peer("steer", "codex", lambda q: self.submit(q, "r", ["choice"]))
        q, = self.questions()
        self.assertEqual((q["source"], q["state"]), ("codex_async", "delivered"))
        self.assertEqual(json.loads(q["payload_json"])["questions"][0]["question"], "Choose one")
        self.assertEqual(self.replies(), {"r": "delivered"})

    def test_steer_races_turn_completion(self):
        self.run_peer("race", "codex", lambda q: self.submit(q, "r", ["choice"]))
        self.assertEqual(self.replies(), {"r": "continued"})
        self.assertEqual(len(self.launches), 1)
        child = self.job(self.launches[0])
        self.assertEqual((child["resume"], child["parent_dispatch_id"], child["cwd"]), ("native", "test", str(self.cwd)))

    def test_unanswered_question_on_completed_turn(self):
        self.run_peer("buffered", "codex")
        q, = self.questions()
        self.assertEqual((q["state"], q["reply_route"]), ("open", "continue_session"))

    def test_continuation_worker_outlives_finishing_parent(self):
        self.create("race", "codex")
        with routing.connection(True) as db:
            child = subprocess.Popen([sys.executable, str(FIXTURES/"dispatch_runner.py"), "test", "attempt"],
                env=dict(os.environ, ANTIGRAVITY_MONITOR_CODEX_TRANSPORT="app-server",
                         ANTIGRAVITY_SCRATCH_DIR=str(self.root/"scratch"), PYTHONUTF8="1"),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            db.execute("UPDATE jobs SET trace=? WHERE id='test'", (json.dumps(dict(launch_pid=child.pid)),))
        try:
            deadline = time.monotonic() + 18
            while time.monotonic() < deadline:
                for q in self.questions():
                    if q["state"] == "open":
                        self.submit(q, "race-reply", ["choice"])
                with routing.connection() as db:
                    successor = db.execute("SELECT * FROM jobs WHERE parent_dispatch_id='test'").fetchone()
                if successor and successor["status"] in ("failed", "aborted", "completed"):
                    break
                time.sleep(.05)
            self.assertIsNotNone(successor, self.job("test"))
            self.assertEqual((self.replies(), self.job("test")["status"]), ({"race-reply": "delivered"}, "completed"))
            self.assertEqual(successor["status"], "completed", successor["trace"])
            self.assertEqual(json.loads(successor["trace"])["final_message"], "continued OK")
            self.assertEqual(successor["cwd"], str(self.cwd))
        finally:
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET cancel_requested=1 WHERE status='running'")
            child.wait(timeout=8)

    def interrupt(self, case):
        sent = False
        def cancel(q):
            nonlocal sent
            if sent:
                return
            entry, = dispatch_log.read(dispatch_log.log_path())
            if case == "stubborn":
                dispatch_log.request_stop("test", entry["run_token"], attempt_id="attempt")
            else:
                with routing.connection(True) as db:
                    db.execute("UPDATE jobs SET cancel_requested=1 WHERE id='test'")
            sent = True
        status, _ = self.run_peer(case, "codex", cancel)
        self.assertEqual(status, "aborted")
        self.assertTrue((self.cwd/"interrupted").is_file())
        self.assertEqual(self.questions()[0]["state"], "expired")
        entry, = dispatch_log.read(dispatch_log.log_path())
        self.assertEqual((entry["status"], entry["native_turn_id"]), ("aborted", "turn-1"))
        self.assertFalse(dispatch_log.active(dispatch_log.log_path(), entry))
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resource_leases").fetchone()[0], 0)

    def test_interrupt_db(self):
        self.interrupt("interrupt")

    def test_interrupt_lease_and_kill(self):
        self.interrupt("stubborn")

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_dsh_bridge_private_channel_and_ack(self):
        def reply(q):
            if q["source"] == "text":
                return
            self.assertEqual(q["source"], "dsh_question")
            self.assertTrue(json.loads(q["payload_json"])["questions"][0]["multiSelect"])
            self.submit(q, "r:1", {"path": ["A", "extra"]})
        self.run_peer("bridge", "dsh", reply)
        form, followup = self.questions()
        self.assertEqual((form["state"], followup["source"], followup["state"]), ("delivered", "text", "open"))
        self.assertEqual(self.replies(), {"r:1": "delivered"})
        self.assertEqual(self.job("test")["transport_kind"], "dsh_headless_bridge")

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_dsh_abort_unblocks(self):
        self.run_peer("abort", "dsh", lambda _: (self.cwd / "observed").touch())
        q, = self.questions()
        self.assertEqual(q["state"], "closed")

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_dsh_stale_and_stdout_ack_do_not_confirm_delivery(self):
        self.run_peer("no-ack", "dsh", lambda q: self.submit(q, "r", ["A"]) if q["source"] == "dsh_question" else None)
        self.assertEqual(self.replies(), {"r": "uncertain"})
        self.assertEqual(self.launches, [])

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_dsh_text_final(self):
        self.run_peer("text", "dsh")
        q, = self.questions()
        self.assertEqual((q["source"], q["reply_route"]), ("text", "continue_session"))

    def test_thread_params(self):
        job = dict(mode="write", resume="", cwd="project", codex_speed="fast")
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_WRITE_SANDBOX="full-access"):
            self.assertEqual(codex_app_server.thread_params(job, "selected"),
                dict(cwd="project", model="selected", serviceTier="fast", ephemeral=False,
                     sandbox="danger-full-access", approvalPolicy="never"))
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_WRITE_SANDBOX="workspace-write"):
            self.assertEqual(codex_app_server.thread_params(dict(job, codex_speed="standard"), ""),
                dict(cwd="project", serviceTier="default", ephemeral=False, sandbox="workspace-write"))
            self.assertNotIn("serviceTier", codex_app_server.thread_params(dict(job, codex_speed="inherit"), ""))
