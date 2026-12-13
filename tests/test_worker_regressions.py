from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import codex_app_server
import dashboard_server
import dispatch_log
import dispatch_status
import dispatch_workspace
import dsh_control
import routing


class WorkerRegressions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(self.root / "codex"), DSH_HOME=str(self.root / "dsh"),
                         ANTIGRAVITY_SCRATCH_DIR=str(self.root / "scratch"),
                         ANTIGRAVITY_MONITOR_CONTEXT_PACK="0",
                         ANTIGRAVITY_MONITOR_CODEX_PATH=str(self.root / "no-codex"),
                         ANTIGRAVITY_MONITOR_CLAUDE_PATH=str(self.root / "no-claude"),
                         ANTIGRAVITY_MONITOR_AGY_PATH=str(self.root / "no-agy"))
        env.start()
        self.addCleanup(env.stop)
        self.workers = []
        popen = subprocess.Popen
        def capture(args, **kwargs):
            proc = popen(args, **kwargs)
            if len(args) > 1 and str(args[1]).endswith("dispatch_worker.py"):
                self.workers.append(proc)
            return proc
        capture_workers = patch.object(subprocess, "Popen", capture)
        capture_workers.start()
        self.addCleanup(capture_workers.stop)
        self.addCleanup(self.wait_for_workers)

    def wait_for_workers(self):
        for proc in self.workers:
            proc.wait(timeout=15)

    @unittest.skipUnless(sys.platform == "linux" and Path("/proc/self/stat").is_file(), "Linux procfs")
    def test_exited_unreaped_worker_is_not_alive(self):
        with subprocess.Popen([sys.executable, "-c", "pass"]) as proc:
            os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
            self.assertFalse(routing.worker_alive(proc.pid))

    def test_kqueue_observes_exit_and_closes_its_descriptor(self):
        # macOS kqueue provides close() but no context manager protocol.
        queue = Mock(spec=["control", "close"])
        event = object()
        api = SimpleNamespace(kqueue=lambda: queue, kevent=Mock(return_value=event), KQ_FILTER_PROC=-5,
                              KQ_EV_ADD=1, KQ_EV_ONESHOT=16, KQ_NOTE_EXIT=0x80000000)
        with patch.object(dsh_control, "os", SimpleNamespace()), patch.object(dsh_control, "select", api):
            queue.control.side_effect = [[], [], [event]]
            with dsh_control.exit_probe(123) as exited:
                self.assertFalse(exited())
                self.assertTrue(exited())
            queue.close.assert_called_once_with()
            queue.reset_mock()
            queue.control.side_effect = ProcessLookupError()
            with dsh_control.exit_probe(123) as exited:
                self.assertTrue(exited())
            queue.close.assert_called_once_with()

    @unittest.skipIf(os.name == "nt", "POSIX DSH supervisor")
    def test_dsh_supervisor_stops_when_signal_interrupts_a_condition(self):
        # Recreate a signal arriving with Event.wait's non-reentrant lock held.
        # Isolate the supervisor so an old implementation's deadlock fails a bounded test.
        script = """
from contextlib import nullcontext
import os, signal, sys, threading
from unittest.mock import patch
import dsh_control
event = threading.Event()
def interrupt():
    with event._cond:
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGTERM)
    return False
with patch.object(threading, 'Event', return_value=event), \\
     patch.object(dsh_control, 'exit_probe', return_value=nullcontext(interrupt)):
    status = dsh_control.supervise(os.getppid(), '', [sys.executable, '-c', 'import time; time.sleep(2)'])
    assert status == 130, status
"""
        subprocess.run([sys.executable, "-c", script], cwd=PLUGIN, check=True, timeout=5)

    def test_app_server_shutdown_after_oneshot_macos_exit(self):
        for stopped in (True, False):
            with self.subTest(stopped=stopped):
                child = Mock(pid=123)
                if not stopped:
                    child.wait.side_effect = subprocess.TimeoutExpired("fixture", 1.5)
                group_os = SimpleNamespace(killpg=Mock(side_effect=PermissionError(1, "EPERM")))
                # A Darwin kqueue exit notification can only be consumed once.
                probe = Mock(side_effect=[stopped])
                with patch.object(codex_app_server, "os", SimpleNamespace(name="posix")), \
                        patch.object(dsh_control, "os", group_os), patch.object(sys, "platform", "darwin"), \
                        patch.object(dsh_control, "signal", SimpleNamespace(SIGKILL=9)), \
                        patch.object(dsh_control, "exit_probe", return_value=nullcontext(probe)):
                    if stopped:
                        codex_app_server.shutdown(child, 0)
                    else:
                        with self.assertRaises(PermissionError):
                            codex_app_server.shutdown(child, 0)
                child.wait.assert_called_once_with(timeout=1.5)
                probe.assert_called_once_with()

    def test_overlapping_codex_resumes_match_only_the_owning_turn(self):
        native = self.root / "state.sqlite"
        rollout = self.root / "rollout.jsonl"
        start = 1767225600000
        with closing(sqlite3.connect(native)) as db:
            db.execute("CREATE TABLE threads(id,rollout_path,cwd,created_at,updated_at,model,reasoning_effort,tokens_used,source)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)",
                       ("shared", str(rollout), str(self.root), start // 1000, start // 1000 + 5, "", "", 0, "exec"))
            db.commit()
        with routing.connection(True) as db:
            for name, status in (("A", "failed"), ("B", "completed")):
                trace = dict(session_id="shared")
                if name == "B":
                    trace["final_message"] = "B answer"
                db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                    VALUES(?, 'chat', ?, '', 'read-only', 'low', 'shared', 'codex', ?, ?, ?, ?, ?)""",
                    (name, "question " + name, status, start, start, start + 5000, json.dumps(trace)))
        def native_turn(question):
            records = [
                ("session_meta", {"source": "exec", "id": "shared", "cwd": str(self.root)}),
                ("turn_context", {"turn_id": "turn-B", "model": "native-B"}),
                ("event_msg", {"type": "item_completed", "turn_id": "turn-B",
                               "item": {"type": "UserMessage", "content": [{"text": question}]}}),
                ("event_msg", {"type": "task_complete", "turn_id": "turn-B", "last_agent_message": "B answer"}),
            ]
            rollout.write_text("".join(json.dumps(dict(timestamp="2026-01-01T00:00:03Z", type=kind, payload=data)) + "\n"
                                       for kind, data in records), encoding="utf-8")
        with patch.object(dashboard_server, "STATE_DB", native):
            native_turn("question B")
            receipt = dispatch_status.summary("chat", "A")
            self.assertEqual((receipt["status"], receipt["model"], receipt["final_message"]), ("failed", None, ""))
            self.assertEqual(dispatch_status.summary("chat", "B")["model"], "native-B")
            for question in ("question B", ""):
                with routing.connection(True) as db:
                    db.execute("UPDATE jobs SET prompt='question B',status='completed' WHERE id='A'")
                native_turn(question)
                self.assertIsNone(dispatch_status.summary("chat", "A")["model"])
                self.assertEqual(dispatch_status.summary("chat", "A")["final_message"], "")
                self.assertEqual(dispatch_status.summary("chat", "B")["final_message"], "B answer")

    def install_fixture(self, script):
        fixture = self.root / "fixture.py"
        fixture.write_text("import sys\nif '--version' in sys.argv: print('dsh 1.0'); sys.exit(0)\n" + script, encoding="utf-8")
        cli = self.root / ("dsh.cmd" if os.name == "nt" else "dsh")
        wrapper = ('@"%FIXTURE_PYTHON%" "%FIXTURE_SCRIPT%" %*' if os.name == "nt" else
                   '#!/bin/sh\nexec "$FIXTURE_PYTHON" "$FIXTURE_SCRIPT" "$@"')
        cli.write_text(wrapper + "\n", encoding="utf-8")
        cli.chmod(0o755)
        env = patch.dict(os.environ, ANTIGRAVITY_MONITOR_DSH_PATH=str(cli), FIXTURE_PYTHON=sys.executable,
                         FIXTURE_SCRIPT=str(fixture), FIXTURE_PLUGIN=str(PLUGIN))
        env.start()
        self.addCleanup(env.stop)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.05)
        with routing.connection() as db:
            jobs = db.execute("SELECT conversation,id FROM jobs").fetchall() if db else []
        receipts = [dispatch_status.summary(row["conversation"], row["id"]) for row in jobs]
        self.fail("Timed out waiting for the local DSH fixture: " + json.dumps(receipts, ensure_ascii=False))

    def released(self, name):
        try:
            with dispatch_log.locked(self.root / (name + ".lock"), wait=False):
                return True
        except OSError:
            return False

    def test_dsh_cli_exit_cleans_children_holding_stdout_and_preserves_exit(self):
        self.install_fixture("""
import os, pathlib, subprocess, time
sys.path.insert(0, os.environ['FIXTURE_PLUGIN'])
import dispatch_log
if sys.argv[1] == 'child':
    name = sys.argv[2]
    with dispatch_log.locked(pathlib.Path(name + '.lock')):
        pathlib.Path(name + '.ready').touch()
        deadline = time.monotonic() + 15
        while not pathlib.Path('finish').exists() and time.monotonic() < deadline:
            time.sleep(.05)
else:
    name = sys.stdin.read().strip()
    subprocess.Popen([sys.executable, __file__, 'child', name])
    deadline = time.monotonic() + 5
    while not pathlib.Path(name + '.ready').exists() and time.monotonic() < deadline:
        time.sleep(.03)
    print('{"type":"final","reason":{"kind":"completed"},"text":"finished"}', flush=True)
    sys.exit(7 if name == 'failed' else 0)
""")
        try:
            for status in ("completed", "failed"):
                routing.prepare("chat", status, status, str(self.root), "read-only")
                self.wait_for(lambda: dispatch_status.summary("chat", status)["status"] == status)
                self.assertTrue((self.root / (status + ".ready")).is_file())
                self.assertTrue(self.released(status))
        finally:
            (self.root / "finish").touch()

    def test_retry_removes_events_from_failed_workspace_attempt(self):
        self.install_fixture("""print('{"type":"final","reason":{"kind":"completed"},"text":"success"}')\n""")
        project = self.root / "project"
        project.mkdir()
        subprocess.run(["git", "-C", str(project), "init", "-q"], check=True)
        # Planning succeeds, but preparation detects the invalid checkout.
        obstruction = dispatch_workspace.checkout_path(self.root / "scratch", "chat", project)
        obstruction.mkdir(parents=True)
        def run_until(status):
            routing.prepare("chat", "retry", "test", str(project))
            self.wait_for(lambda: dispatch_status.summary("chat", "retry")["status"] == status)
            with routing.connection() as db:
                row = db.execute("SELECT * FROM jobs WHERE id='retry'").fetchone()
                return routing.job_trace(db, row)
        self.assertTrue(run_until("failed")["events"])
        obstruction.rmdir()
        trace = run_until("completed")
        self.assertEqual(trace["final_message"], "success")
        self.assertEqual(trace["events"], [])

    def test_dsh_session_collision_stops_only_the_new_attempt(self):
        self.install_fixture("""
import json, os, pathlib, time
print(json.dumps(dict(type='session',sessionId='same-native',cwd=os.getcwd())), flush=True)
deadline = time.monotonic() + 15
while not pathlib.Path('finish').exists() and time.monotonic() < deadline:
    time.sleep(.05)
print('{"type":"final","reason":{"kind":"completed"},"text":"finished"}', flush=True)
""")
        try:
            routing.prepare("chat", "owner", "first", str(self.root), "read-only")
            self.wait_for(lambda: dispatch_status.summary("chat", "owner")["native_session_id"] == "same-native")
            routing.prepare("chat", "new", "second", str(self.root), "read-only")
            self.wait_for(lambda: dispatch_status.summary("chat", "new")["status"] == "failed")
            with routing.connection() as db:
                failed = db.execute("SELECT * FROM jobs WHERE id='new'").fetchone()
                trace = routing.job_trace(db, failed)
                self.assertIn("owner", trace["events"][-1]["text"])
                self.assertFalse(trace.get("session_id"))
                leases = db.execute("SELECT dispatch_id,kind FROM resource_leases").fetchall()
                self.assertEqual({tuple(row) for row in leases}, {("owner", "workspace"), ("owner", "session")})
        finally:
            (self.root / "finish").touch()
        self.wait_for(lambda: dispatch_status.summary("chat", "owner")["status"] == "completed")

    def start_dsh_tree(self):
        self.install_fixture("""
import os, pathlib, subprocess, time
sys.path.insert(0, os.environ['FIXTURE_PLUGIN'])
import dispatch_log
name = 'child' if sys.argv[1] == 'child' else 'parent'
with dispatch_log.locked(pathlib.Path(name + '.lock')):
    child = subprocess.Popen([sys.executable, __file__, 'child']) if name == 'parent' else None
    pathlib.Path(name + '.ready').touch()
    end = time.monotonic() + 15
    while time.monotonic() < end and not pathlib.Path('finish').exists():
        time.sleep(.05)
    if child:
        child.wait()
""")
        self.addCleanup((self.root / "finish").touch)
        routing.prepare("chat", "lost", "fixture", str(self.root), "read-only")
        for name in ("parent", "child"):
            self.wait_for((self.root / (name + ".ready")).is_file)
            self.assertFalse(self.released(name))
        with routing.connection() as db:
            return json.loads(db.execute("SELECT trace FROM jobs WHERE id='lost'").fetchone()[0])

    def test_dsh_worker_loss_releases_cli_and_descendant(self):
        trace = self.start_dsh_tree()
        worker, = self.workers
        # Windows venvs may use a redirector in front of the registered worker.
        if trace["worker"] != worker.pid and os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(trace["worker"]), "/F"], check=True, capture_output=True)
        else:
            worker.kill()
        worker.wait(timeout=10)
        self.wait_for(lambda: self.released("parent") and self.released("child"))

    def test_unavailable_dsh_stop_file_releases_cli_and_descendant(self):
        trace = self.start_dsh_tree()
        lease = dispatch_log.lease_path(dispatch_log.log_path(), trace["dsh_control"])
        lease.with_suffix(".dsh-stop").unlink()
        self.wait_for(lambda: dispatch_status.summary("chat", "lost")["status"] == "failed")
        self.assertTrue(self.released("parent") and self.released("child"))


if __name__ == "__main__":
    unittest.main()
