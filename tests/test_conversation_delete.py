from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
import conversation_delete as deletion
import dispatch_log
import manual_compaction as manual
import monitor_context
import resource_arbitration as arbitration
import routing


class ConversationDeletionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, CODEX_HOME=str(self.root / "codex"), DSH_HOME=str(self.root / "dsh"),
                         ANTIGRAVITY_MONITOR_RUNTIME_DIR=str(self.root / "runtime"),
                         ANTIGRAVITY_MONITOR_DATA_MODE="shared",
                         ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY="0")
        env.start()
        self.addCleanup(env.stop)
        # Older launch receipts are optional. Never consult a developer's live chat history.
        history = patch.object(deletion.legacy_dispatch, "history", return_value=())
        history.start()
        self.addCleanup(history.stop)

    def job(self, did, native, status="completed", *, executor="dsh", resume="", handoff="", cwd="", owner="owner"):
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,
                          created,started,updated,trace) VALUES(?,?,'same title',?,'read-only','low',?,?,?,
                          1,1,1,?)""", (did, owner, cwd, resume, executor, status,
                                         json.dumps({"session_id":native, "handoff_from":handoff})))
            db.execute("INSERT INTO job_events VALUES(?,1,'{}')", (did,))

    def call(self, did, token="", scope="owner"):
        return deletion.result(dispatch_id=did, session_id=did, conversation_id=scope, confirmation=token)

    def monitor_call(self, did, sid, token="", scope="owner"):
        return deletion.monitor_only_result(dispatch_id=did, session_id=sid, conversation_id=scope,
                                            confirmation=token, mode="monitor_only")

    def dsh_session(self, sid):
        folder = self.root / "dsh/sessions/project" / sid
        folder.mkdir(parents=True)
        transcript = folder / "session.v4.jsonl.zstd"
        transcript.write_bytes(b"native-session")
        return folder, transcript

    def profile(self, name):
        monitor_context.register_profile(
            name, codex_home=self.root / "codex", dsh_home=self.root / "dsh",
            worktree_root=self.root / "scratch", data_mode="profile")
        return monitor_context.resolve_profile(name)

    @contextmanager
    def owned(self, scope):
        with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
            yield scope

    def test_native_delete_reservation_blocks_cross_ledger_resume_and_compact(self):
        from unittest.mock import patch
        sid = "00000000-0000-4000-8000-000000000021"
        alpha, beta = self.profile("alpha"), self.profile("beta")
        with self.owned(beta):
            self.job("resume-b", sid, executor="codex", owner="owner-b")
            with routing.connection(True) as db:
                db.execute("""UPDATE jobs SET attempt_id='attempt-b',native_session_id=?,
                    native_turn_id='turn-b' WHERE id='resume-b'""", (sid,))
        with self.owned(alpha):
            self.job("delete-a", sid, executor="codex", owner="owner-a")
            preview = deletion.result(dispatch_id="delete-a", session_id="delete-a",
                                      conversation_id="owner-a")
            self.assertNotIn("error", preview)
            token = preview["confirmation"]

            def while_deleting(native):
                self.assertEqual(native, sid)
                with self.owned(beta):
                    with routing.connection(True) as db:
                        blocked = dict(id="cross-resume", conversation="room-b", executor="codex",
                                       attempt_id="attempt-cross", reservation_id="")
                        with self.assertRaises(routing.ResourceConflictError) as error:
                            routing.claim_session(db, blocked, sid)
                    self.assertIn("delete-a", str(error.exception))
                    # A separate ledger cannot compact the session while the
                    # native family is being deleted.
                    with self.assertRaises(ValueError):
                        manual.request("owner-b", "resume-b", sid, "turn-b", "start")
                self.assertTrue(arbitration.active_reservations("native-delete"))

            with patch.object(deletion, "delete_codex", side_effect=while_deleting):
                done = deletion.result(dispatch_id="delete-a", session_id="delete-a",
                                       conversation_id="owner-a", confirmation=token)
            self.assertTrue(done["deleted"])
        self.assertEqual(arbitration.active_reservations("native-delete"), [])

    def test_monitor_only_deletes_records_and_keeps_native_session(self):
        sid = "session-monitor-only"
        self.job("monitor-only", sid)
        folder, transcript = self.dsh_session(sid)
        state_db = self.root / "codex/state_5.sqlite"
        state_db.parent.mkdir(parents=True, exist_ok=True)
        state_db.write_bytes(b"native-state")
        plan = self.monitor_call("monitor-only", sid)
        self.assertEqual(plan["mode"], "monitor_only")
        self.assertEqual(plan["title"], "same title")
        self.assertEqual(plan["scope"], "owner")
        self.assertEqual(plan["count"], 1)
        self.assertTrue(plan["confirmation"])
        self.assertGreater(plan["expires_ms"], 0)
        reply = self.monitor_call("monitor-only", sid, plan["confirmation"])
        self.assertTrue(reply["deleted"])
        self.assertEqual(reply["dispatch_ids"], ["monitor-only"])
        self.assertTrue(folder.is_dir())
        self.assertEqual(transcript.read_bytes(), b"native-session")
        self.assertEqual(state_db.read_bytes(), b"native-state")
        with routing.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE id='monitor-only'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM job_events WHERE job_id='monitor-only'").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM deleted_monitor_associations WHERE dispatch_id='monitor-only'").fetchone())
        # The ticket is single-use: a replay must reopen the dialog.
        replayed = self.monitor_call("monitor-only", sid, plan["confirmation"])
        self.assertEqual(replayed.get("code"), "reopen_required")

    def test_monitor_only_rejects_expired_or_changed_token(self):
        sid = "session-expiring"
        self.job("expiring", sid)
        folder, _ = self.dsh_session(sid)
        plan = self.monitor_call("expiring", sid)
        with routing.connection(True) as db:
            db.execute("UPDATE deletion_tokens SET expires_ms=0 WHERE token=?", (plan["confirmation"],))
        expired = self.monitor_call("expiring", sid, plan["confirmation"])
        self.assertEqual(expired.get("code"), "reopen_required")
        self.assertEqual(expired.get("reason"), "expired")
        self.assertIn("过期", expired["error"])
        with routing.connection() as db:
            self.assertTrue(db.execute("SELECT 1 FROM jobs WHERE id='expiring'").fetchone())
        self.assertTrue(folder.is_dir())
        # A changed scope also invalidates the ticket before any ledger write.
        fresh = self.monitor_call("expiring", sid)
        mismatch = self.monitor_call("expiring", sid, fresh["confirmation"], scope="elsewhere")
        self.assertIn("error", mismatch)
        with routing.connection() as db:
            self.assertTrue(db.execute("SELECT 1 FROM jobs WHERE id='expiring'").fetchone())

    def test_monitor_only_rejects_activity_change_after_preview(self):
        sid = "session-active"
        self.job("activity", sid)
        self.dsh_session(sid)
        plan = self.monitor_call("activity", sid)
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='running' WHERE id='activity'")
        changed = self.monitor_call("activity", sid, plan["confirmation"])
        self.assertEqual(changed.get("code"), "reopen_required")
        self.assertEqual(changed.get("reason"), "active")
        with routing.connection() as db:
            self.assertTrue(db.execute("SELECT 1 FROM jobs WHERE id='activity'").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM deletion_tokens").fetchone()[0], 0)

    def test_monitor_only_rejects_a_family_with_another_owner(self):
        sid = "session-shared-family"
        self.job("mine", sid)
        self.job("foreign", sid, owner="other")
        plan = self.monitor_call("mine", sid)
        self.assertIn("error", plan)
        self.assertEqual(plan.get("reason"), "scope_mismatch")
        with routing.connection() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT id FROM jobs")}, {"mine", "foreign"})
            self.assertFalse(db.execute("SELECT 1 FROM deleted_monitor_associations").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM deletion_tokens").fetchone()[0], 0)

    def test_auto_hide_empty_probe_from_workspace_registry(self):
        import dashboard_server
        codex_home = self.root / "codex"
        workspace = self.root / "probe-workspace"
        workspace.mkdir()
        (workspace / ".git").mkdir()  # Keep the project key independent of any parent repo.
        registry = self.root / "dsh/storages/workspace.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({"tables": {"workspaces": {
            "w1": {"path": str(workspace), "title": "codex-probe-registry"}}}}), encoding="utf-8")
        (codex_home).mkdir(parents=True, exist_ok=True)
        state_db = codex_home / "state.sqlite"
        state_db.write_bytes(b"")
        key = dashboard_server._resolve_repo_identity(str(workspace))[0]
        with patch.multiple(dashboard_server, CODEX_HOME=codex_home, SESSIONS_DIR=codex_home / "sessions",
                            STATE_DB=state_db, DISPATCH_LOG=codex_home / "codex-worker-dispatches.json"), \
                patch.object(Path, "home", return_value=self.root):
            self.assertTrue(dashboard_server.auto_hide_empty_probe_projects())
            self.assertIn(key, routing.hidden_project_keys())
            self.assertFalse(dashboard_server.auto_hide_empty_probe_projects())
        self.assertIn(key, routing.hidden_project_keys())
        routing.restore_project(key)

    def test_hidden_probe_project_stays_hidden_after_rescan(self):
        import dashboard_server
        codex_home = self.root / "codex"
        project = self.root / "codex-probe-1234"
        project.mkdir()
        key = dashboard_server._resolve_repo_identity(str(project))[0]
        routing.hide_project(key, "codex-probe-1234", str(project), source="auto")
        # A later scan discovers a session for the same key. It must stay hidden.
        self.job("probe-job", "session-probe", cwd=str(project))
        self.dsh_session("session-probe")
        with patch.multiple(dashboard_server, CODEX_HOME=codex_home, SESSIONS_DIR=codex_home / "sessions",
                            STATE_DB=codex_home / "state.sqlite",
                            DISPATCH_LOG=codex_home / "codex-worker-dispatches.json"), \
                patch.object(Path, "home", return_value=self.root):
            first = dashboard_server.build_state(limit=50)
            self.assertIn(key, {item["key"] for item in first["hidden_projects"]})
            self.assertFalse(any(session.get("project_key") == key for session in first["sessions"]))
            # Rescanning must not silently drop or duplicate the hidden marker.
            second = dashboard_server.build_state(limit=50)
            self.assertEqual([item["key"] for item in first["hidden_projects"]],
                             [item["key"] for item in second["hidden_projects"]])
            self.assertFalse(any(session.get("project_key") == key for session in second["sessions"]))
        routing.restore_project(key)
        self.assertNotIn(key, routing.hidden_project_keys())
        # A manual restore is sticky: probe cleanup must not hide it again.
        self.assertFalse(dashboard_server.auto_hide_empty_probe_projects(
            index={key: {"key": key, "name": "codex-probe-1234", "root": str(project),
                         "tasks": 0, "native_sessions": 0}}))
        self.assertNotIn(key, routing.hidden_project_keys())

    def test_reopen_after_deleting_last_job_can_choose_new_chat_defaults(self):
        routing.save_new_chat_models("codex", policy="allow_override", model="local/before")
        self.job("only", "session-only")
        with patch.object(deletion, "delete_dsh"):
            self.assertTrue(self.call("only", self.call("only")["confirmation"])["deleted"])
        self.assertEqual(routing.overview_conversation(), "")
        self.assertEqual(routing.context_state("")["default_codex_model"], "local/before")
        routing.save_new_chat_models("codex", model="local/after")
        self.assertEqual(routing.context_state("next")["default_codex_model"], "local/after")

    def test_hiding_a_project_with_tasks_is_allowed(self):
        import dashboard_server
        codex_home = self.root / "codex"
        project = self.root / "codex-probe-5678"
        project.mkdir()
        key = dashboard_server._resolve_repo_identity(str(project))[0]
        self.job("busy-job", "session-busy", cwd=str(project))
        self.dsh_session("session-busy")
        with patch.multiple(dashboard_server, CODEX_HOME=codex_home, SESSIONS_DIR=codex_home / "sessions",
                            STATE_DB=codex_home / "state.sqlite",
                            DISPATCH_LOG=codex_home / "codex-worker-dispatches.json"), \
                patch.object(Path, "home", return_value=self.root):
            reply = dashboard_server.project_action({"action": "hide", "key": key,
                                                     "name": "codex-probe-5678", "root": str(project)})
            self.assertNotIn("error", reply)
            self.assertIn(key, {item["key"] for item in reply["hidden"]})
        self.assertIn(key, routing.hidden_project_keys())
        routing.restore_project(key)

    def test_hiding_covers_only_work_that_existed_at_that_moment(self):
        import dashboard_server
        hidden_ms = {"d:/probe": 1_000}
        old = {"session_id": "old", "project_key": "d:/probe", "status": "completed",
               "updated_ms": 999, "turns": []}
        self.assertFalse(dashboard_server._visible_under_hide(old, hidden_ms))
        fresh = dict(old, session_id="fresh", updated_ms=1_001)
        self.assertTrue(dashboard_server._visible_under_hide(fresh, hidden_ms))
        running = dict(old, session_id="running", status="running", updated_ms=500)
        self.assertTrue(dashboard_server._visible_under_hide(running, hidden_ms))
        self.assertTrue(dashboard_server._visible_under_hide(dict(old, session_id="focus"), hidden_ms, "focus"))
        self.assertTrue(dashboard_server._visible_under_hide({"project_key": "d:/other"}, hidden_ms))
        # A turn recorded after the hide keeps the project visible as well.
        self.assertTrue(dashboard_server._visible_under_hide(dict(old, turns=[{"started_ms": 2_000}]), hidden_ms))

    def project_fixture(self):
        """A project with every native shape the old cascade used to remove."""
        key = "c:/temp/codex-probe-delete"
        codex_sid = "01a1d8e7-af50-7f73-9814-5388f6a57a04"
        dsh_sid = "session-project-dsh"
        self.job("codex-job", codex_sid, executor="codex", cwd=key)
        self.job("dsh-job", dsh_sid, executor="dsh", cwd=key)
        # A native family shared by two conversations must be preserved too.
        self.job("shared-a", dsh_sid, executor="dsh", owner="owner", cwd=key)
        self.job("shared-b", dsh_sid, executor="dsh", owner="other", cwd=key)
        # A running task and a compaction reservation are both outside any delete snapshot.
        self.job("running-job", "session-running", status="running", executor="dsh", cwd=key)
        (self.root / "codex/sessions/2026/12/13").mkdir(parents=True, exist_ok=True)
        rollout = self.root / "codex/sessions/2026/12/13" / f"rollout-{codex_sid}.jsonl"
        rollout.write_bytes(b"native-codex-rollout")
        _, dsh_file = self.dsh_session(dsh_sid)
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET context_action=? WHERE id='running-job'",
                       (json.dumps({"state": "running", "ticket": "compact", "updated_ms": 1}),))
        return key, codex_sid, dsh_sid, rollout, dsh_file

    def test_project_delete_rejects_legacy_revision_without_touching_native_sessions(self):
        import dashboard_server
        key, codex_sid, dsh_sid, rollout, dsh_file = self.project_fixture()
        before_jobs = None
        with routing.connection() as db:
            before_jobs = [tuple(row) for row in db.execute("SELECT id,status,native_session_id,conversation FROM jobs ORDER BY id")]

        def unchanged():
            with routing.connection() as db:
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT id,status,native_session_id,conversation FROM jobs ORDER BY id")], before_jobs)
            self.assertEqual(rollout.read_bytes(), b"native-codex-rollout")
            self.assertEqual(dsh_file.read_bytes(), b"native-session")

        with patch.object(deletion, "delete_codex") as delete_codex, \
                patch.object(deletion, "delete_dsh") as delete_dsh, \
                patch.object(deletion, "deletion") as cascade:
            for body in ({"action": "delete", "key": key, "name": "probe"},
                         {"action": "delete", "key": key, "revision": "legacy-revision"},
                         {"action": "delete", "key": key, "revision": ""}):
                rejected = dashboard_server.project_action(body)
                self.assertEqual(rejected.get("code"), "project_delete_disabled")
                self.assertIn("隐藏", rejected["error"])
                self.assertIn("hint", rejected)
            delete_codex.assert_not_called()
            delete_dsh.assert_not_called()
            cascade.assert_not_called()
            unchanged()

    def test_project_hide_restore_preserves_ledger_and_native_sessions(self):
        import dashboard_server
        key, _, _, rollout, dsh_file = self.project_fixture()
        with routing.connection() as db:
            before = [tuple(row) for row in db.execute("SELECT id,status,native_session_id FROM jobs ORDER BY id")]
        hidden = dashboard_server.project_action({"action": "hide", "key": key, "name": "probe", "root": key})
        self.assertNotIn("error", hidden)
        self.assertIn(key, {item["key"] for item in hidden["hidden"]})
        self.assertIn(key, routing.hidden_project_keys())
        with routing.connection() as db:
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT id,status,native_session_id FROM jobs ORDER BY id")], before)
        self.assertEqual(rollout.read_bytes(), b"native-codex-rollout")
        self.assertEqual(dsh_file.read_bytes(), b"native-session")
        restored = dashboard_server.project_action({"action": "restore", "key": key})
        self.assertNotIn("error", restored)
        self.assertNotIn(key, routing.hidden_project_keys())
        self.assertIn("running-job", {row[0] for row in before})
        with routing.connection() as db:
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT id,status,native_session_id FROM jobs ORDER BY id")], before)

    def test_profile_ledger_codex_delete_uses_native_home_and_thread_family(self):
        import dashboard_server
        from io import StringIO
        codex_home = self.root / "codex"
        sid = "00000000-0000-4000-8000-000000000011"
        child = "00000000-0000-4000-8000-000000000012"
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DATA_MODE="profile", DSH_PROFILE="desk"):
            ledger = routing.database()
            self.assertNotEqual(ledger.parent, codex_home)
            self.job("profile-parent", sid, executor="codex")
            self.job("profile-child", child, executor="codex")
            state_db = codex_home / "state_5.sqlite"
            state_db.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(state_db)) as db, db:
                db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
                db.execute("INSERT INTO thread_spawn_edges VALUES(?,?)", (sid, child))
            with patch.object(dashboard_server, "state_database", return_value=state_db):
                self.assertEqual(deletion.codex_family(sid), {sid, child})
            # The family is registered and deleted together inside the profile ledger.
            with patch.object(dashboard_server, "state_database", return_value=state_db), \
                    patch.object(deletion, "delete_codex") as delete:
                plan = deletion.result(dispatch_id="profile-parent", session_id="profile-parent",
                                       conversation_id="owner")
                self.assertEqual(plan["count"], 2)
                done = deletion.result(dispatch_id="profile-parent", session_id="profile-parent",
                                       conversation_id="owner", confirmation=plan["confirmation"])
                self.assertTrue(done["deleted"])
                self.assertEqual(set(done["dispatch_ids"]), {"profile-parent", "profile-child"})
                delete.assert_called_once_with(sid)

        @contextmanager
        def peer(home, delete_error=None):
            messages = [json.dumps({"id": 1, "result": {"codexHome": str(home)}}),
                        json.dumps({"id": 2, **({"error": delete_error} if delete_error else {"result": {}})})]
            with patch.object(deletion.subprocess, "Popen") as spawn:
                proc = spawn.return_value.__enter__.return_value
                proc.stdout = StringIO("\n".join(messages) + "\n")
                yield spawn

        with patch.object(routing, "executable", return_value=sys.executable), \
                patch.object(deletion.dsh_control, "kill_posix_group"):
            with peer(self.root / "elsewhere"):
                with self.assertRaisesRegex(ValueError, "目录与监控面板不一致"):
                    deletion.delete_codex(sid)
            rollout = codex_home / "sessions/2026/12/13" / f"rollout-{sid}.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_bytes(b"zombie")
            with peer(codex_home, {"code": -32000, "message": f"thread {sid} not found"}):
                with self.assertRaisesRegex(ValueError, "删除失败"):
                    deletion.delete_codex(sid)
            rollout.unlink()
            # No rollout under the native home: the native delete already finished.
            with peer(codex_home, {"code": -32000, "message": f"thread {sid} not found"}):
                deletion.delete_codex(sid)

    def test_codex_deletion_uses_expanded_profile(self):
        from io import StringIO
        home = self.root / ".codex"
        home.mkdir()
        sid = "00000000-0000-4000-8000-000000000001"
        self.job("profile-test", sid, executor="codex")
        with patch.dict(os.environ, USERPROFILE=str(self.root), HOME=str(self.root), CODEX_HOME="~/.codex"), \
                patch.object(routing, "executable", return_value=sys.executable), \
                patch.object(deletion.dsh_control, "kill_posix_group"), patch.object(deletion.subprocess, "Popen") as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = StringIO(json.dumps({"id":1, "result":{"codexHome":str(home)}}) + "\n"
                                   + json.dumps({"id":2, "result":{}}) + "\n")
            deletion.delete_codex(sid)
            self.assertEqual(spawn.call_args.kwargs["env"]["CODEX_HOME"], str(home.resolve()))

    def test_native_deletion_leaves_unrelated_writes_and_launcher_lock_available(self):
        self.job("first", "session-1")
        token = self.call("first")["confirmation"]
        def while_deleting(native):
            self.assertEqual(native, "session-1")
            self.job("other", "session-2")
            with dispatch_log.locked(dispatch_log.log_path().with_suffix(".json.os-lock"), wait=False):
                with routing.connection() as db:
                    self.assertTrue(db.execute("SELECT 1 FROM deleting_sessions WHERE native=?", (native,)).fetchone())
        with patch.object(deletion, "delete_dsh", side_effect=while_deleting):
            self.assertTrue(self.call("first", token)["deleted"])
        with routing.connection() as db:
            self.assertTrue(db.execute("SELECT 1 FROM jobs WHERE id='other'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM deleting_sessions").fetchone())

    def test_confirm_rechecks_all_rounds_and_preserves_handoff_and_neighbor(self):
        sid = "session-one"
        self.job("first", sid)
        self.job("neighbor", "session-other")
        self.job("handoff", "session-successor", resume=sid, handoff=sid)
        folder = self.root / "dsh/sessions/project" / sid
        folder.mkdir(parents=True)
        (folder / "session.v4.jsonl.zstd").write_bytes(b"test")
        cache = self.root / "dsh/storages/session_projcache/sessions" / (sid + ".json")
        cache.parent.mkdir(parents=True)
        cache.write_text("test")
        old = self.call("first")["confirmation"]
        self.job("resumed", sid, status="running")
        self.assertIn("error", self.call("first", old))
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id='resumed'")
        self.assertIn("error", self.call("first", old))
        self.assertTrue(folder.is_dir())
        self.assertIn("error", self.call("first", scope="elsewhere"))
        with deletion.dsh_lease(folder):
            self.assertIn("error", self.call("first", self.call("first")["confirmation"]))
        token = self.call("first")["confirmation"]
        # Interrupted native cleanup leaves the ledger available for another confirmation.
        with patch.object(deletion.dsh_groups, "atomic_write", side_effect=OSError("busy")):
            self.assertIn("error", self.call("first", token))
        self.assertTrue(self.call("first", token)["deleted"])
        self.assertFalse(folder.exists())
        self.assertFalse(cache.exists())
        with routing.connection() as db:
            for table, column in (("jobs", "id"), ("job_events", "job_id")):
                self.assertEqual({r[0] for r in db.execute(f"SELECT {column} FROM {table}")}, {"neighbor", "handoff"})

    def test_reject_unowned_id_and_paths(self):
        self.job("bad-path", "session-../../private")
        self.assertIn("error", self.call("bad-path", self.call("bad-path")["confirmation"]))
        self.assertIn("error", self.call("not-a-dispatch"))
        self.job("never-started", "")
        with patch.object(deletion, "delete_dsh", side_effect=AssertionError("no native file")):
            self.assertTrue(self.call("never-started", self.call("never-started")["confirmation"])["deleted"])

    def test_launcher_cleanup_recovers_without_removing_a_reused_id(self):
        self.job("retired", "", executor="codex")
        path = dispatch_log.log_path()
        record = {"dispatch_id":"retired","status":"completed","started_at":"original"}
        dispatch_log.write(path, [record])
        token = self.call("retired")["confirmation"]
        with patch.object(dispatch_log, "write", side_effect=OSError("sharing violation")):
            self.assertIn("error", self.call("retired", token))
        later = {**record, "started_at":"later"}
        dispatch_log.write(path, [record, later])
        deletion.recover_launcher_cleanup(path)
        self.assertEqual(dispatch_log.read(path), [later])
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_launcher_only_and_spawned_dispatch(self):
        import dashboard_server
        routing.database().parent.mkdir(parents=True)
        native_db = routing.database().with_name("state_5.sqlite")
        with closing(sqlite3.connect(native_db)) as db, db:
            db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
            db.execute("INSERT INTO thread_spawn_edges VALUES('parent','child')")
        self.job("subtask", "child", executor="codex")
        path = dispatch_log.log_path()
        keep = dict(dispatch_id="other", session_id="unrelated", status="completed")
        dispatch_log.write(path, [dict(dispatch_id="older",session_id="parent",status="completed"), keep])
        args = dict(dispatch_id="older", session_id="parent", all_history=True)
        with patch.object(dashboard_server, "state_database", return_value=native_db), patch.object(deletion,"delete_codex") as delete:
            plan = deletion.result(**args)
            self.assertEqual(plan["count"], 2)
            self.assertTrue(deletion.result(**args, confirmation=plan["confirmation"])["deleted"])
            delete.assert_called_once_with("parent")
        self.assertEqual(dispatch_log.read(path), [keep])
