from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
import dispatch_worker
import dispatch_workspace as workspace
import monitor_context
import resource_arbitration as arbitration
import routing


class ResourceLeaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "Project"
        self.project.mkdir()
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch.dict(os.environ, CODEX_HOME=str(self.root / "home"),
            ANTIGRAVITY_SCRATCH_DIR=str(self.root / "scratch"),
            ANTIGRAVITY_MONITOR_RUNTIME_DIR=str(self.root / "runtime"), GIT_CONFIG_COUNT="0"))
        contexts.enter_context(patch.object(routing, "executable", side_effect=lambda name: name == "codex"))
        contexts.enter_context(patch.object(routing, "discover_executable", return_value=None))
        self.spawn = Mock()
        self.spawn.return_value.pid = os.getpid()
        popen = subprocess.Popen
        def launch(args, **kwargs):
            if len(args) > 1 and str(args[1]).endswith("dispatch_worker.py"):
                return self.spawn(args, **kwargs)
            return popen(args, **kwargs)
        contexts.enter_context(patch.object(subprocess, "Popen", launch))

    def submit(self, did, path=None, mode="write", conversation="room", resume=""):
        cwd = str(self.project if path is None else path)
        return routing.prepare(conversation, did, "task", cwd, mode, resume=resume)

    def job(self, did):
        with routing.connection() as db:
            return db.execute("SELECT * FROM jobs WHERE id=?", (did,)).fetchone()

    def leases(self, did):
        with routing.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM resource_leases WHERE dispatch_id=?", (did,))]

    def denied(self, did, owner, **params):
        before = self.spawn.call_count
        with self.assertRaises(routing.ResourceConflictError) as error:
            self.submit(did, **params)
        self.assertEqual(error.exception.code, "resource_conflict")
        self.assertIn(owner, str(error.exception))
        self.assertIsNone(self.job(did))
        self.assertEqual(self.leases(did), [])
        self.assertEqual(self.spawn.call_count, before)
        return next(row for row in error.exception.conflicts if row["dispatch_id"] == owner)

    def finish(self, did, trace=None, status="completed"):
        dispatch_worker.save(self.job(did), trace or {}, status)
        self.assertEqual(self.leases(did), [])

    def test_readers_and_same_session_resumes(self):
        for mode in ("read-only", "write"):
            with self.subTest(mode=mode):
                self.submit("seed-" + mode, mode="read-only")
                self.finish("seed-" + mode, {"session_id": "native"})
                self.submit("owner-" + mode, mode=mode, resume="native")
                for other in ("read-only", "write"):
                    conflict = self.denied("blocked", "owner-" + mode, mode=other, resume="native")
                    self.assertEqual((conflict["kind"], conflict["access_mode"], conflict["path"],
                                      conflict["executor"], conflict["conversation_id"]),
                                     ("session", "exclusive", "native", "codex", "room"))
                self.finish("owner-" + mode, status="aborted")
        self.assertEqual(self.submit("blocked", mode="read-only", resume="native")["status"], "running")
        self.submit("another-seed", mode="read-only")
        self.finish("another-seed", {"session_id": "other"})
        self.assertEqual(self.submit("reader", mode="read-only", resume="other")["status"], "running")
        self.assertEqual({r["access_mode"] for r in self.leases("reader")}, {"exclusive", "shared"})
        with patch.object(routing, "executable", side_effect=lambda name: name == "dsh"):
            self.submit("dsh-seed", mode="read-only")
            self.finish("dsh-seed", {"session_id": "native"})
            self.assertEqual(self.submit("dsh-reader", mode="read-only", resume="native")["executor"], "dsh")

    def test_codex_chats_write_distinct_files_in_one_plain_folder(self):
        tasks = [("frontend", "chat-a"), ("backend", "chat-b")]
        both_running = Barrier(2, timeout=15)
        for module, chat in tasks:
            (self.project / module).mkdir()
            (self.project / module / "status.txt").write_text("BASE")
            self.assertEqual(self.submit(module, conversation=chat)["status"], "running")
        def write(job, trace, diagnostics):
            directory = Path(job["cwd"])
            self.assertEqual(directory, self.project)
            module = job["id"]
            (directory / module / "status.txt").write_text(module)
            both_running.wait()
            for other, _ in tasks:
                self.assertEqual((directory / other / "status.txt").read_text(), other)
            return "completed"
        with patch.object(dispatch_worker, "run_codex", side_effect=write), ThreadPoolExecutor(2) as pool:
            list(pool.map(dispatch_worker.main, [module for module, _ in tasks]))
        for module, _ in tasks:
            self.assertEqual(self.job(module)["status"], "completed", self.job(module)["trace"])
            self.assertEqual((self.project / module / "status.txt").read_text(), module)

    def test_new_chat_can_write_when_scratch_is_inside_git(self):
        subprocess.run(["git", "-C", str(self.project), "init", "-q"], check=True)

        def write(job, trace, diagnostics):
            (Path(job["cwd"]) / "result").write_text("done")
            return "completed"

        for name, scratch, access in (("nested", self.project / "scratch", "exclusive"),
                                      ("plain", self.root / "scratch", "in-place-write")):
            with self.subTest(name=name), patch.dict(os.environ, ANTIGRAVITY_SCRATCH_DIR=str(scratch)):
                receipt = self.submit(name, path="", conversation=name)
                self.assertEqual(receipt["status"], "running")
                lease, = self.leases(name)
                directory = scratch / "conversations" / ("chat-" + workspace.digest(name))
                self.assertEqual(Path(lease["resource_path"]), directory)
                self.assertEqual(lease["access_mode"], access)
                self.assertFalse(directory.exists())
                with patch.object(dispatch_worker, "run_codex", side_effect=write) as cli:
                    dispatch_worker.main(name, self.job(name)["attempt_id"])
                    cli.assert_called_once()
                self.assertEqual(self.job(name)["status"], "completed")
                self.assertEqual((directory / "result").read_text(), "done")

    def test_plain_workspace_overlap_and_disjoint_siblings(self):
        sub = self.project / "src"
        sub.mkdir()
        sibling = self.root / "Project2"
        sibling.mkdir()
        with patch.object(routing, "executable", side_effect=lambda name: name == "dsh"):
            self.submit("parent", conversation="dsh-chat")
        for path in (self.project, sub):
            for mode in ("write", "read-only"):
                conflict = self.denied("other", "parent", path=path, mode=mode, conversation="foreign")
                self.assertEqual((conflict["kind"], conflict["access_mode"], Path(conflict["path"])),
                                 ("workspace", "exclusive", self.project))
        self.assertEqual(self.submit("sibling", sibling)["status"], "running")
        self.finish("parent")
        self.submit("nested", sub, "read-only")
        self.assertEqual(self.submit("other", conversation="foreign")["status"], "running")
        self.assertEqual(self.submit("extra-reader", mode="read-only")["status"], "running")

    @unittest.skipUnless(os.name == "nt", "Win32 namespace and case aliases")
    def test_windows_aliases_share_the_physical_key(self):
        self.submit("owner")
        alias = "\\\\?\\" + str(self.project).swapcase()
        self.assertEqual(workspace.canonical_key(alias), workspace.canonical_key(self.project))
        self.submit("other", path=alias)
        self.assertEqual(self.leases("owner")[0]["resource_key"], self.leases("other")[0]["resource_key"])

    def test_directory_link_aliases_share_a_lease(self):
        link = self.root / "alias"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.project)],
                           check=True, capture_output=True)
        else:
            link.symlink_to(self.project, target_is_directory=True)
        self.submit("owner", link)
        self.submit("other")
        self.assertEqual(self.leases("owner")[0]["resource_key"], self.leases("other")[0]["resource_key"])

    def test_git_checkout_lease_and_serial_read_of_uncommitted_result(self):
        subprocess.run(["git", "-C", str(self.project), "init", "-q"], check=True)
        repo2 = self.root / "repo2"
        repo2.mkdir()
        subprocess.run(["git", "-C", str(repo2), "init", "-q"], check=True)
        self.submit("writer")
        job = self.job("writer")
        plan = workspace.plan_working_directory(job)
        self.assertFalse(plan.target.parent.exists())
        with patch.object(routing, "executable", return_value=True):
            routing.choose("room", "dsh")
            self.denied("dsh-writer", "writer")
            routing.choose("room", "codex")
        self.assertFalse(plan.target.parent.exists())
        self.assertEqual(self.submit("other-repo", repo2)["status"], "running")
        checkout = workspace.working_directory(job, plan=plan)
        (checkout / "result").write_bytes(b"uncommitted")
        self.submit("source-reader", mode="read-only")
        self.assertEqual(Path(self.leases("source-reader")[0]["resource_path"]), self.project)
        self.denied("checkout-reader", "writer", path=checkout, mode="read-only")
        self.finish("writer", {"workdir": str(checkout)})
        def read(job, trace, diagnostics):
            self.assertEqual((Path(job["cwd"]) / "result").read_bytes(), b"uncommitted")
            return "completed"
        self.submit("followup", mode="read-only")
        with patch.object(dispatch_worker, "run_codex", side_effect=read) as cli:
            dispatch_worker.main("followup", self.job("followup")["attempt_id"])
            cli.assert_called_once()
        self.assertEqual(self.job("followup")["status"], "completed")
        self.assertFalse((self.project / "result").exists())
        self.assertEqual(self.submit("second")["status"], "running")

    def test_same_chat_parallel_codex_workers_and_continuations(self):
        subprocess.run(["git", "-C", str(self.project), "init", "-q"], check=True)
        modules = ("frontend", "backend")
        for module in modules:
            source = self.project / module
            source.mkdir()
            (source / "input").write_text(module)

        with ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(lambda m: self.submit(m, self.project / m), modules))
        self.assertEqual([r["status"] for r in receipts], ["running", "running"])
        roots = {m: Path(self.leases(m)[0]["resource_path"]) for m in modules}
        self.assertNotEqual(roots["frontend"], roots["backend"])
        self.assertTrue(self.submit("frontend", self.project / "frontend")["replayed"])
        self.assertEqual(self.spawn.call_count, 2)

        both_wrote = Barrier(2, timeout=15)
        def write(job, trace, diagnostics):
            module = job["id"]
            directory = Path(job["cwd"])
            self.assertEqual(directory, roots[module] / module)
            self.assertEqual((directory / "input").read_text(), module)
            (directory / "result").write_text(module)
            both_wrote.wait()
            other = next(m for m in modules if m != module)
            self.assertFalse((directory.parent / other / "result").exists())
            trace["session_id"] = "native-" + module
            dispatch_worker.save(job, trace, native_session=trace["session_id"])
            return "completed"

        with patch.object(dispatch_worker, "run_codex", side_effect=write), ThreadPoolExecutor(2) as pool:
            list(pool.map(dispatch_worker.main, modules))
        for module in modules:
            job = self.job(module)
            self.assertEqual(job["status"], "completed", job["trace"])
            self.assertFalse((self.project / module / "result").exists())
            child = module + "-next"
            routing.continue_dispatch("room", module, child, "keep working")
            self.assertEqual(self.job(child)["resume"], "native-" + module)
            workspace_lease, = [row for row in self.leases(child) if row["kind"] == "workspace"]
            self.assertEqual(Path(workspace_lease["resource_path"]), roots[module])
            self.assertEqual((Path(self.job(child)["cwd"]) / "result").read_text(), module)

    def test_concurrent_claim_has_one_winner_and_pending_confirmation_is_clean(self):
        def compete(did):
            try:
                return self.submit(did)["dispatch_id"]
            except routing.ResourceConflictError as error:
                return error.conflicts[0]["dispatch_id"]
        with patch.object(routing, "executable", side_effect=lambda name: name == "dsh"), ThreadPoolExecutor(2) as pool:
            first, second = pool.map(compete, ("a", "b"))
        self.assertEqual(first, second)
        self.assertEqual(self.spawn.call_count, 1)
        with patch.object(routing, "executable", return_value=True):
            self.assertEqual(self.submit("pending", conversation="foreign")["status"], "pending")
            with self.assertRaises(routing.ResourceConflictError):
                routing.choose("foreign", "dsh", "pending")
            self.assertIsNone(self.job("pending"))
        self.finish(first)
        self.assertEqual(self.submit("pending", conversation="foreign")["status"], "running")

    def test_worker_reclaims_before_preparation_and_reaper_releases_native_session(self):
        self.submit("prior", mode="read-only")
        job = self.job("prior")
        with routing.connection(True) as db:
            routing.release_resources(db, job["id"], job["attempt_id"])
        prepare = workspace.working_directory
        def check_lease(*args, **kwargs):
            self.assertEqual([(r["kind"], r["attempt_id"]) for r in self.leases("prior")],
                             [("workspace", job["attempt_id"])])
            return prepare(*args, **kwargs)
        with patch.object(workspace, "working_directory", side_effect=check_lease) as prep, \
             patch.object(dispatch_worker, "run_codex", return_value="completed"):
            dispatch_worker.main("prior", job["attempt_id"])
            prep.assert_called_once()
        self.assertEqual(self.job("prior")["status"], "completed")
        self.submit("lost")
        job = self.job("lost")
        dispatch_worker.save(job, {"worker": 123, "session_id": "native"}, native_session="native")
        self.assertEqual({r["kind"] for r in self.leases("lost")}, {"workspace", "session"})
        self.denied("next", "lost", resume="native")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET updated=0 WHERE id='lost'")
        with patch.object(routing, "worker_alive", return_value=False):
            routing.reap_interrupted()
        self.assertEqual(self.job("lost")["status"], "aborted")
        self.assertEqual(self.leases("lost"), [])
        self.assertEqual(self.submit("next", resume="native")["status"], "running")

    def test_worker_recheck_refuses_before_preparing_a_conflicting_worktree(self):
        subprocess.run(["git", "-C", str(self.project), "init", "-q"], check=True)
        self.submit("owner")
        owner = self.job("owner")
        target = workspace.plan_working_directory(owner).target
        with routing.connection(True) as db:
            # Simulate a launcher from before workspace leases existed.
            db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,
                executor,status,created,updated,started,attempt_id,trace)
                VALUES('late','room','task',?,'write','low','','codex','running',1,1,1,'late',?)""",
                (str(self.project), json.dumps({"launch_pid": os.getpid()})))
        with patch.object(workspace, "working_directory") as prepare:
            dispatch_worker.main("late", "late")
            prepare.assert_not_called()
        self.assertEqual(self.job("late")["status"], "failed")
        self.assertEqual(self.job("owner")["status"], "running")
        self.assertEqual(self.leases("late"), [])
        self.assertFalse(target.exists())

    @unittest.skipUnless(routing.process_identity(os.getpid()) is not None,
                         "process creation identity is unavailable on this platform")
    def test_reaper_distinguishes_pid_reuse_and_keeps_unknown_owner(self):
        self.submit("reused")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET updated=0,trace=? WHERE id='reused'",
                       (json.dumps({"worker": os.getpid(), "worker_identity": "stale:identity"}),))
        routing.reap_interrupted()
        self.assertEqual(self.job("reused")["status"], "aborted")
        self.assertEqual(self.leases("reused"), [])

        # A trace from an older build has no creation identity: keep it.
        self.submit("unknown")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET updated=0,trace=? WHERE id='unknown'",
                       (json.dumps({"worker": os.getpid()}),))
        routing.reap_interrupted()
        self.assertEqual(self.job("unknown")["status"], "running")
        self.assertTrue(self.leases("unknown"))

    def profile(self, name, codex_home=None):
        monitor_context.register_profile(
            name, codex_home=codex_home or (self.root / "home"), dsh_home=self.root / "dsh",
            worktree_root=self.root / "scratch", data_mode="profile")
        return monitor_context.resolve_profile(name)

    @contextmanager
    def owned(self, scope):
        with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
            yield scope

    def test_cross_ledger_workspace_and_native_conflicts_preserve_parallel_rules(self):
        alpha = self.profile("alpha")
        beta = self.profile("beta")
        # Same dispatch ID in a different ledger is still a conflict on one
        # exclusive workspace (the Codex plain-folder exception stays separate).
        with self.owned(alpha), patch.object(routing, "executable", side_effect=lambda name: name == "dsh"):
            self.assertEqual(self.submit("same-id", conversation="room-a")["status"], "running")
        with self.owned(beta):
            before = self.spawn.call_count
            with self.assertRaises(routing.ResourceConflictError) as error:
                self.submit("same-id", conversation="room-b")
            self.assertEqual(error.exception.conflicts[0]["dispatch_id"], "same-id")
            self.assertIsNone(self.job("same-id"))
            self.assertEqual(self.spawn.call_count, before)
            # Distinct Git worktrees from the same repository stay parallel.
            subprocess.run(["git", "-C", str(self.project), "init", "-q"], check=True)
            (self.project / "readme").write_text("base")
            subprocess.run(["git", "-C", str(self.project), "add", "readme"], check=True)
            subprocess.run(["git", "-C", str(self.project), "-c", "user.name=T",
                            "-c", "user.email=t@example.invalid", "commit", "-qm", "base"], check=True)
        with self.owned(alpha):
            self.finish("same-id")
            self.assertEqual(self.submit("git-a", conversation="room-a")["status"], "running")
            git_alpha = Path(self.leases("git-a")[0]["resource_path"])
        with self.owned(beta):
            self.assertEqual(self.submit("git-b", conversation="room-b")["status"], "running")
            git_beta = Path(self.leases("git-b")[0]["resource_path"])
        self.assertNotEqual(git_alpha, git_beta)
        # Two Codex workers may share one plain (non-Git) folder across ledgers.
        plain = self.root / "Plain"
        plain.mkdir()
        with self.owned(alpha):
            self.finish("git-a")
            self.assertEqual(self.submit("plain-a", path=plain, conversation="room-a")["status"], "running")
        with self.owned(beta):
            self.finish("git-b")
            self.assertEqual(self.submit("plain-b", path=plain, conversation="room-b")["status"], "running")
        # Read-only workers also run in parallel.
        with self.owned(alpha):
            self.finish("plain-a")
            self.assertEqual(self.submit("read-a", path=plain, conversation="room-a", mode="read-only")["status"], "running")
        with self.owned(beta):
            self.finish("plain-b")
            self.assertEqual(self.submit("read-b", path=plain, conversation="room-b", mode="read-only")["status"], "running")
        with self.owned(alpha):
            self.finish("read-a")
        with self.owned(beta):
            self.finish("read-b")

        # A native session belongs to executor + actual home.  The same home
        # arbitrates across ledgers; a different home stays independent.
        with self.owned(alpha):
            self.submit("seed-native", conversation="room-a", mode="read-only")
            self.finish("seed-native", {"session_id": "native-x"})
            self.assertEqual(self.submit("resume-a", conversation="room-a", mode="read-only",
                                         resume="native-x")["status"], "running")
            self.assertTrue(any(row["kind"] == "session" for row in self.leases("resume-a")))
        with self.owned(beta):
            with routing.connection(True) as db:
                blocked = dict(id="resume-b", conversation="room-b", executor="codex",
                               attempt_id="attempt-b", reservation_id="")
                with self.assertRaises(routing.ResourceConflictError) as error:
                    routing.claim_session(db, blocked, "native-x")
            self.assertIn("resume-a", str(error.exception))
        other = self.profile("other-home", codex_home=self.root / "second-home")
        with self.owned(other):
            with routing.connection(True) as db:
                allowed = dict(id="resume-other", conversation="room-c", executor="codex",
                               attempt_id="attempt-c", reservation_id="")
                routing.claim_session(db, allowed, "native-x")
        with self.owned(alpha):
            self.finish("resume-a")
            self.finish("seed-native")

    def insert_running_job(self, did, attempt, reservation="", *, status="running", trace=None):
        with routing.connection(True) as db:
            db.execute("""INSERT OR REPLACE INTO jobs
                (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,
                 attempt_id,trace,reservation_id)
                VALUES(?,?,'task',?,'write','low','','codex',?,1,1,1,?,?,?)""",
                (did, "room", str(self.project), status, attempt,
                 json.dumps(trace if trace is not None else {}), reservation or None))

    def reserve_shared(self, discovery, *, phase="reserved", ledger_path=None, path=None):
        ledger_id, ledger_path = routing._ledger_identity()
        return arbitration.reserve(
            [{"resource_kind": "workspace", "resource_key": "workspace:" + str(path or self.project),
              "mode": "exclusive", "executor": "codex", "conversation_id": "room",
              "resource_path": str(path or self.project)}],
            dispatch_id=discovery, attempt_id="attempt-" + discovery, ledger_id=ledger_id,
            ledger_path=ledger_path, phase=phase, worker_pid=os.getpid())

    def test_reservation_recovery_at_each_commit_boundary(self):
        with routing.connection(True):
            pass
        ledger_id, ledger_path = routing._ledger_identity()
        identity = routing.process_identity(os.getpid())

        # Reserved before the ledger transaction: no job row means the commit
        # never happened, so recovery must release the shared rows.
        ghost = self.reserve_shared("ghost")
        with arbitration.connection(True) as wrapped:
            wrapped.db.execute("UPDATE reservations SET acquired_ms=1 WHERE reservation_id=?", (ghost,))
        result = routing.recover_shared_reservations()
        self.assertIn(ghost, {item["reservation_id"] for item in result["released"]})
        self.assertEqual(arbitration.reservation(ghost), [])

        # A concurrent launcher may still be inside its ledger transaction.  A
        # fresh reserved row is kept conservatively rather than released.
        in_flight = self.reserve_shared("in-flight")
        result = routing.recover_shared_reservations()
        reasons = {item["reservation_id"]: item["reason"] for item in result["kept"]}
        self.assertEqual(reasons.get(in_flight), "reserved_in_flight")
        arbitration.release(in_flight)

        # Ledger committed attempt + reservation but the process died before
        # marking the shared row committed: keep it and promote the phase.
        self.insert_running_job("committed", "attempt-committed", "reservation-committed",
                                trace={"launch_pid": os.getpid(), "launch_identity": identity})
        committed = arbitration.reserve(
            [{"resource_kind": "workspace", "resource_key": "workspace:" + str(self.project),
              "mode": "exclusive", "executor": "codex", "conversation_id": "room",
              "resource_path": str(self.project)}],
            reservation_id="reservation-committed", dispatch_id="committed",
            attempt_id="attempt-committed", ledger_id=ledger_id, ledger_path=ledger_path, phase="reserved")
        result = routing.recover_shared_reservations()
        self.assertIn(committed, {item["reservation_id"] for item in result["kept"]})
        self.assertEqual(arbitration.reservation(committed)[0]["phase"], "committed")
        arbitration.release(committed)

        # A registered running attempt whose worker is gone is released.
        self.insert_running_job("dead", "attempt-dead", "reservation-dead",
                                trace={"worker": 424242, "worker_identity": "stale"})
        dead = arbitration.reserve(
            [{"resource_kind": "workspace", "resource_key": "workspace:" + str(self.project),
              "mode": "exclusive", "executor": "codex", "conversation_id": "room",
              "resource_path": str(self.project)}],
            reservation_id="reservation-dead", dispatch_id="dead", attempt_id="attempt-dead",
            ledger_id=ledger_id, ledger_path=ledger_path, phase="committed")
        with patch.object(routing, "worker_alive", return_value=False):
            result = routing.recover_shared_reservations()
        self.assertIn(dead, {item["reservation_id"] for item in result["released"]})
        self.assertEqual(arbitration.reservation(dead), [])

        # An alive worker keeps its reservation.
        self.insert_running_job("alive", "attempt-alive", "reservation-alive",
                                trace={"worker": os.getpid(), "worker_identity": identity})
        alive = arbitration.reserve(
            [{"resource_kind": "workspace", "resource_key": "workspace:" + str(self.project),
              "mode": "exclusive", "executor": "codex", "conversation_id": "room",
              "resource_path": str(self.project)}],
            reservation_id="reservation-alive", dispatch_id="alive", attempt_id="attempt-alive",
            ledger_id=ledger_id, ledger_path=ledger_path, phase="committed")
        with patch.object(routing, "worker_alive", return_value=True):
            result = routing.recover_shared_reservations()
        self.assertIn(alive, {item["reservation_id"] for item in result["kept"]})
        arbitration.release(alive)

        # Terminal, superseded attempts and an unreadable/missing ledger are
        # distinct boundaries: the first two release, the last is kept.
        self.insert_running_job("terminal", "attempt-terminal", "reservation-terminal", status="completed")
        terminal = self.reserve_shared("terminal")
        result = routing.recover_shared_reservations()
        self.assertIn(terminal, {item["reservation_id"] for item in result["released"]})

        self.insert_running_job("superseded", "attempt-new", "reservation-old")
        old = arbitration.reserve(
            [{"resource_kind": "workspace", "resource_key": "workspace:" + str(self.project),
              "mode": "exclusive", "executor": "codex", "conversation_id": "room",
              "resource_path": str(self.project)}],
            reservation_id="reservation-old", dispatch_id="superseded", attempt_id="attempt-old",
            ledger_id=ledger_id, ledger_path=ledger_path, phase="committed")
        result = routing.recover_shared_reservations()
        self.assertIn(old, {item["reservation_id"] for item in result["released"]})

        missing = arbitration.reserve(
            [{"resource_kind": "workspace", "resource_key": "workspace:" + str(self.root / "absent"),
              "mode": "exclusive", "executor": "codex", "conversation_id": "room",
              "resource_path": str(self.root / "absent")}],
            reservation_id="reservation-missing", dispatch_id="missing", attempt_id="attempt-missing",
            ledger_id="missing-ledger", ledger_path=self.root / "missing.sqlite", phase="committed")
        result = routing.recover_shared_reservations()
        kept = {item["reservation_id"]: item["reason"] for item in result["kept"]}
        self.assertEqual(kept.get(missing), "ledger_missing")
        # Duplicate release is idempotent and never resurrects a group.
        self.assertEqual(arbitration.release(missing), 1)
        self.assertEqual(arbitration.release(missing), 0)

    def test_new_dsh_install_defaults_to_profile_and_existing_shared_stays(self):
        fresh = self.root / "fresh-home"
        with patch.dict(os.environ, {"CODEX_HOME": str(fresh), "DSH_PROFILE": "desk",
                                     "ANTIGRAVITY_MONITOR_HOST": "dsh"}):
            os.environ.pop("ANTIGRAVITY_MONITOR_DATA_MODE", None)
            scope = monitor_context.resolve()
            self.assertEqual(scope.policy["data_mode"], "profile")
            self.assertEqual(scope.ledger_path,
                             fresh / "monitor/ledgers/dsh/desk" / monitor_context.LEDGER_NAME)
            # Once a shared ledger exists this is an upgraded install: never move
            # its data by silently switching the default.
            fresh.mkdir(parents=True, exist_ok=True)
            (fresh / monitor_context.LEDGER_NAME).write_bytes(b"shared")
            self.assertEqual(monitor_context.resolve().policy["data_mode"], "shared")

    def test_stale_attempt_and_v6_running_worker(self):
        self.submit("old")
        with routing.connection(True) as db:
            db.execute("DROP TABLE resource_leases")
            db.execute("PRAGMA user_version=6")
            db.execute("UPDATE jobs SET attempt_id=NULL,trace=? WHERE id='old'",
                       (json.dumps({"workdir": str(self.project), "session_id": "legacy"}),))
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
        self.denied("new", "old", mode="read-only", resume="legacy")
        self.denied("new", "old", conversation="elsewhere")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='failed' WHERE id='old'")
        self.submit("new")
        self.assertEqual(self.leases("old"), [])
        with routing.connection(True) as db:
            db.execute("""INSERT INTO resource_leases VALUES
                ('session:codex:stale','new','former','room','session','exclusive','stale',1)""")
        self.submit("sibling", path=self.root / "home")
        self.assertEqual({r["attempt_id"] for r in self.leases("new")}, {self.job("new")["attempt_id"]})
