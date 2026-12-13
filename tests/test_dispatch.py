from contextlib import closing
import concurrent.futures
import json
import sqlite3
import shutil
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import dashboard_server
import dispatch_worker
import dispatch_workspace
import workspace_names
import legacy_dispatch
import routing
import run_models


class DispatchTests(unittest.TestCase):
    def test_one_off_model_uses_task_effort_and_leaves_chat_preset_intact(self):
        routing.save_model_settings("chat", policy="allow_override", model="gpt-6.3-astra", effort="persistent")
        def submit():
            return routing.prepare("chat", "one", "review", self.cwd, "read-only", effort="high", codex_model="gpt-6.2-sol")
        submit()
        self.assertEqual(routing.context_state("chat")["pending_choice"]["effort"], "high")
        with self.assertRaises(ValueError):
            routing.save_model_settings("other", dispatch_id="one", effort="low")
        routing.save_model_settings("chat", dispatch_id="one", effort="low")
        self.assertEqual(routing.context_state("chat")["pending_choice"]["effort"], "low")
        routing.save_model_settings("chat", dispatch_id="one", effort="")
        self.assertEqual(routing.context_state("chat")["pending_choice"]["effort"], "high")
        routing.choose("chat", "codex", "one")
        self.assertTrue(submit()["replayed"])
        with self.assertRaises(ValueError):
            routing.save_model_settings("chat", dispatch_id="one", effort="low")
        routing.prepare("chat", "two", "reply", self.cwd, "read-only", effort="low", codex_model="gpt-6.2-sol")
        self.prepare("chat", "ordinary")
        with routing.connection() as db:
            jobs = [tuple(r) for r in db.execute("SELECT launch_codex_model,effort FROM jobs ORDER BY rowid")]
        self.assertEqual(jobs, [("gpt-6.2-sol", "high"), ("gpt-6.2-sol", "low"), ("gpt-6.3-astra", "persistent")])

    def test_pending_effort_edit_replays_original_submission(self):
        routing.save_model_settings("chat", policy="allow_override", model="A", effort="persistent")
        def submit():
            return routing.prepare("chat", "custom", "review", self.cwd, "read-only", effort="high", codex_model="B")
        submit()
        routing.save_model_settings("chat", dispatch_id="custom", effort="low")
        routing.save_model_settings("chat", dispatch_id="custom", effort="xhigh")
        self.assertTrue(submit()["replayed"])
        routing.choose("chat", "codex", "custom")
        self.assertTrue(submit()["replayed"])
        self.assertEqual(self.spawn.call_count, 1)
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT effort FROM jobs WHERE id='custom'").fetchone()[0], "xhigh")
        self.assertEqual(routing.context_state("chat")["next_codex_effort"], "persistent")

    def test_configured_model_and_persistent_tier_survive_dispatch(self):
        self.prepare("chat", "new-model")
        routing.save_model_settings("chat", policy="allow_override", model="gpt-6.3-astra", effort="persistent")
        routing.choose("chat", "codex", "new-model")
        with routing.connection() as db:
            actual = db.execute("SELECT launch_codex_model,effort FROM jobs WHERE id='new-model'").fetchone()
        self.assertEqual(tuple(actual), ("gpt-6.3-astra", "persistent"))

    def test_first_dispatch_snapshots_both_new_chat_model_presets(self):
        routing.save_new_chat_models("codex", policy="allow_override", model="local/one", effort="high")
        routing.save_new_chat_models("dsh", policy="allow_override", model="deepseek-flash", effort="off")
        self.assertEqual(routing.context_state("fresh")["default_codex_model"], "local/one")
        self.prepare("choice", "pending")
        routing.save_new_chat_models("dsh", model="deepseek-v4-pro")
        routing.choose("choice", "dsh", "pending")
        with patch.object(routing, "executable", side_effect=lambda key: key if key == "codex" else None):
            self.prepare("automatic", "single")
        with routing.connection() as db:
            self.assertEqual(tuple(db.execute("SELECT model,effort FROM dsh_launch_settings WHERE id='pending'").fetchone()),
                             ("deepseek-flash", "off"))
            self.assertEqual(tuple(db.execute("SELECT launch_codex_model,effort FROM jobs WHERE id='single'").fetchone()),
                             ("local/one", "high"))
        routing.save_model_settings("automatic", model="local/override")
        routing.save_new_chat_models("codex", model="local/two")
        self.assertEqual(routing.context_state("choice")["default_codex_model"], "local/one")
        self.assertEqual(routing.context_state("automatic")["default_codex_model"], "local/override")
        self.assertEqual(routing.context_state("fresh")["default_codex_model"], "local/two")

    def test_confirm_model_settings_is_atomic_and_only_updates_requested_fields(self):
        def settings(chat):
            ctx = routing.context_state(chat)
            return ctx["codex_model_policy"], ctx["default_codex_model"], ctx["next_codex_effort"]

        with self.assertRaisesRegex(ValueError, "档位"):
            routing.save_model_settings("A", policy="allow_override", model="local/A", effort="invalid")
        self.assertEqual(settings("A"), ("inherit_only", None, None))
        routing.save_model_settings("A", policy="allow_override", model="local/A", effort="ultra")
        self.assertEqual(settings("A"), ("allow_override", "local/A", "ultra"))
        self.assertEqual(settings("B"), ("inherit_only", None, None))
        routing.save_model_settings("A", policy="inherit_only", effort="")
        self.assertEqual(settings("A"), ("inherit_only", "local/A", None))

    def test_dsh_picker_is_conversation_scoped_and_frozen_at_dispatch(self):
        routing.save_model_settings("A", policy="allow_override", model="custom/A", effort="ultra")
        routing.save_dsh_model_settings("A", policy="allow_override", model="deepseek-v4-pro", effort="off")
        self.prepare("A", "first")
        routing.choose("A", "dsh", "first")
        routing.save_dsh_model_settings("A", policy="inherit_only", effort="")
        self.prepare("A", "second")
        with routing.connection() as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT id,model,effort FROM dsh_launch_settings ORDER BY id")],
                             [("first", "deepseek-v4-pro", "off"), ("second", None, None)])
        ctx = routing.context_state("A")
        self.assertEqual((ctx["default_codex_model"], ctx["next_codex_effort"]), ("custom/A", "ultra"))
        self.assertEqual((ctx["dsh_model_policy"], ctx["next_dsh_effort"]), ("inherit_only", None))
        self.assertIsNone(routing.context_state("B")["default_dsh_model"])

    def test_write_policy_matches_authorized_executor_and_launch_snapshot(self):
        read_only_workspace = tempfile.TemporaryDirectory(dir=Path(self.cwd).parent)
        self.addCleanup(read_only_workspace.cleanup)
        read_only_workspace = read_only_workspace.name
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_WRITE_SANDBOX="workspace-write"):
            self.assertEqual(routing.dispatch_sandbox("write"), "workspace-write")
            routing.prepare("A", "snap", "task", self.cwd, "write")
            routing.choose("A", "codex", "snap")
            with routing.connection() as db:
                trace = json.loads(db.execute("SELECT trace FROM jobs WHERE id='snap'").fetchone()[0])
            self.assertEqual(trace["write_policy"], "workspace-write")
            self.assertTrue(trace["executor_support"]["workspace_write"])
            self.assertEqual(trace["executor_support"]["executor"], "codex")
            launches = self.spawn.call_count

            # Claude cannot enforce the authorized workspace-write sandbox.
            routing.prepare("B", "denied", "task", self.cwd, "write")
            with self.assertRaises(ValueError) as error:
                routing.choose("B", "claude", "denied")
            self.assertEqual(error.exception.code, "sandbox_unsupported")
            self.assertEqual(self.spawn.call_count, launches)

            # The launch snapshot does not widen when the environment changes.
            with patch.dict(os.environ, ANTIGRAVITY_MONITOR_WRITE_SANDBOX="full-access"):
                self.assertEqual(routing.dispatch_sandbox("write"), "full-access")
                with routing.connection() as db:
                    frozen = json.loads(db.execute("SELECT trace FROM jobs WHERE id='snap'").fetchone()[0])
            self.assertEqual(frozen["write_policy"], "workspace-write")
            self.assertEqual(frozen["executor_support"], trace["executor_support"])

            # A read-only dispatch keeps the same support bits but no write policy.
            routing.prepare("C", "readonly", "task", read_only_workspace, "read-only")
            routing.choose("C", "claude", "readonly")
            with routing.connection() as db:
                readonly = json.loads(db.execute("SELECT trace FROM jobs WHERE id='readonly'").fetchone()[0])
            self.assertEqual(readonly["write_policy"], "read-only")
            self.assertFalse(readonly["executor_support"]["workspace_write"])
            self.assertEqual(readonly["executor_support"]["executor"], "claude")

    def test_confirm_first_dispatch_and_remember_settings_for_this_conversation(self):
        def actual(job):
            with routing.connection() as db:
                return tuple(db.execute("SELECT launch_codex_model,effort,codex_speed FROM jobs WHERE id=?",
                                        (job,)).fetchone())

        self.prepare("A", "first")
        routing.save_model_settings("A", policy="allow_override", model="custom/A", effort="ultra")
        routing.choose("A", "codex", "first", codex_speed="fast", conversation_speed="fast")
        self.prepare("A", "second")
        self.assertEqual(actual("first"), ("custom/A", "ultra", "fast"))
        self.assertEqual(actual("second"), actual("first"))

        self.prepare("B", "fresh")
        routing.choose("B", "codex", "fresh")
        self.assertEqual(actual("fresh"), (None, "medium", "inherit"))
        routing.save_model_settings("B", policy="allow_override", model="custom/B", effort="low")
        routing.set_speed("B", "standard")
        self.prepare("B", "changed")
        self.assertEqual(actual("changed"), ("custom/B", "low", "standard"))
        self.prepare("A", "third")
        self.assertEqual(actual("third"), actual("first"))

        routing.save_model_settings("A", policy="inherit_only", effort="")
        routing.set_speed("A", "inherit")
        routing.choose("A", "codex", "first", codex_speed="fast", conversation_speed="fast")
        self.prepare("A", "reset")
        self.assertEqual(actual("reset"), (None, "medium", "inherit"))

    def test_migrate_existing_conversation_settings_and_start_new_chats_clean(self):
        self.prepare("A", "old-job")
        with routing.connection(True) as db:
            db.execute("DROP TABLE conversation_settings")
            db.execute("INSERT INTO model_policy VALUES (1,'allow_override','previous/A')")
            db.execute("INSERT INTO next_codex_speed VALUES ('A','fast')")
            db.execute("INSERT INTO next_codex_effort VALUES ('A','high')")
            db.execute("PRAGMA user_version=11")
        routing.migrate_existing_database()
        for chat, expected in [("A", ("allow_override", "previous/A", "high", "fast")),
                               ("new", ("inherit_only", None, None, "inherit"))]:
            state = routing.context_state(chat)
            self.assertEqual(tuple(state[key] for key in ("codex_model_policy", "default_codex_model",
                                                          "next_codex_effort", "next_codex_speed")), expected)

    def test_long_terminal_receipt_delivery_and_refresh(self):
        import followup_hook as hook
        import dispatch_status
        self.prepare("A", "long")
        folder = Path(self.cwd) / "A"
        folder.mkdir()
        event = dict(conversationId="A", artifactDirectoryPath=str(folder))
        timer = dict(event, hookEventName="PostToolUse", toolCall=dict(name="schedule", args=dict(
            DurationSeconds=30, Prompt="Monitor-Dispatch: long")))
        wake = dict(event, hookEventName="PreInvocation", lastUserInput="Monitor-Dispatch: long")
        text = "中文正文" * 1500
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET executor='dsh',status='completed',trace=? WHERE id='long'",
                       (json.dumps({"final_message": text}),))
        hook.deliver(timer)
        notice = str(hook.deliver(wake))
        result, = folder.glob("monitor-result-*.json")
        receipt = json.loads(result.read_text(encoding="utf-8"))
        filename = hook.full_message_filename("long")
        self.assertEqual(receipt["final_message"], text[:4000])
        self.assertEqual((receipt["truncated"], receipt["final_message_file"], receipt["final_message_length"]),
                         (True, filename, len(text)))
        self.assertEqual((folder / filename).read_text(encoding="utf-8"), text)
        self.assertIn(filename, notice)
        self.assertNotIn(text[:20], notice)
        self.assertEqual(dispatch_status.summary("A", "long")["revision"], dispatch_status.summary("A", "long")["revision"])

        # 单独唤醒的 timer_pending 分支也要恢复完整正文文件。
        receipt["timer_pending"] = True
        result.write_text(json.dumps(receipt), encoding="utf-8")
        (folder / filename).unlink()
        self.assertIn(filename, str(hook.deliver(wake)))
        self.assertEqual((folder / filename).read_text(encoding="utf-8"), text)
        receipt = json.loads(result.read_text(encoding="utf-8"))
        receipt["timer_pending"] = True
        result.write_text(json.dumps(receipt), encoding="utf-8")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET trace=? WHERE id='long'", (json.dumps({"final_message": "短" * 4000}),))
        hook.deliver(wake)
        self.assertFalse((folder / filename).exists())
        self.assertNotIn("final_message_file", json.loads(result.read_text(encoding="utf-8")))
        result.write_text(json.dumps({"dispatch_id": "long", "timer_pending": True}), encoding="utf-8")
        (folder / filename).write_text(text, encoding="utf-8")
        with patch.object(dispatch_status, "summary", side_effect=ValueError("missing")):
            notice = hook.read_watches(folder, folder / ".monitor-followup", "A", "long")
        self.assertIn("unavailable", str(notice))
        self.assertFalse(result.exists())
        self.assertFalse((folder / filename).exists())

    def test_long_panel_receipt_and_symlink(self):
        import followup_hook as hook
        self.prepare("A", "panel")
        folder = Path(self.cwd) / "A"
        folder.mkdir()
        text = "长" * 5001
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET executor='dsh',status='completed',origin='panel',panel_notified=0,parent_dispatch_id='parent',trace=? WHERE id='panel'",
                       (json.dumps({"final_message": text}),))
        hook.panel_notifications("A", folder)
        path = folder / hook.full_message_filename("panel")
        self.assertEqual(path.read_text(encoding="utf-8"), text)
        path.unlink()
        target = folder / "other.txt"
        target.write_text("untouched")
        try:
            path.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unavailable")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET panel_notified=0 WHERE id='panel'")
        hook.panel_notifications("A", folder)
        receipt = json.loads((folder / hook.receipt_filename("panel")).read_text(encoding="utf-8"))
        self.assertNotIn("final_message_file", receipt)
        self.assertEqual(target.read_text(), "untouched")
        self.assertTrue(path.is_symlink())

    def test_final_message_pagination_and_validation(self):
        import dispatch_status
        import runpy
        from types import SimpleNamespace
        from tests.test_monitor import MonitorTests
        modules = MonitorTests.server_modules(SimpleNamespace(dashboard=dashboard_server))
        with patch.dict(sys.modules, modules):
            get_status = runpy.run_path(str(PLUGIN / "server.py"))["get_dispatch_status"]
        self.prepare("A", "pages")
        text = "甲乙丙" * 2001
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET executor='dsh',status='completed',trace=? WHERE id='pages'",
                       (json.dumps({"final_message": text}),))
        default = dispatch_status.summary("A", "pages")
        self.assertEqual((default["final_message"], default["final_message_length"]), (text[:4000], len(text)))
        self.assertNotIn("has_more", default)
        for offset, limit in ((0, 4000), (0, 1), (1, 16000), (4000, 4000), (len(text), 1), (len(text) + 2, 4)):
            result = dispatch_status.summary("A", "pages", final_message_offset=offset, final_message_limit=limit)
            self.assertEqual(result["final_message"], text[offset:offset + limit])
            self.assertEqual(result["has_more"], offset + len(result["final_message"]) < len(text))
            self.assertEqual(result["final_message_length"], len(text))
            self.assertTrue(result["truncated"])
        result = get_status("pages", "A", final_message_offset=4000, final_message_limit=1000)
        self.assertEqual(result.structuredContent["final_message"], text[4000:5000])
        for args in (dict(final_message_offset=-1), dict(final_message_offset=True), dict(final_message_offset=1.0),
                     dict(final_message_limit=0), dict(final_message_limit=16001), dict(final_message_limit=False)):
            with self.assertRaises(ValueError):
                dispatch_status.summary("A", "pages", **args)
            self.assertTrue(get_status("pages", "A", **args).isError)
        with self.assertRaises(ValueError):
            dispatch_status.full_final_message("B", "pages")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET trace=? WHERE id='pages'", (json.dumps({"final_message": "abcd"}),))
        part = dispatch_status.summary("A", "pages", final_message_limit=2)
        self.assertEqual((part["final_message"], part["has_more"], part["truncated"]), ("ab", True, True))
        last = dispatch_status.summary("A", "pages", final_message_offset=2, final_message_limit=2)
        self.assertEqual((last["final_message"], last["has_more"]), ("cd", False))
        self.assertNotIn("truncated", last)

    def test_codex_rollout_fallback_pagination(self):
        import dispatch_status
        self.prepare("A", "fallback")
        text = "回退" * 2600
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET executor='codex',status='completed',started=1,trace=? WHERE id='fallback'",
                       (json.dumps({"session_id": "native"}),))
        with patch.object(dispatch_status, "_codex_turn", return_value={"final_message": text}):
            default = dispatch_status.summary("A", "fallback")
            self.assertEqual(default["final_message_length"], len(text))
            self.assertEqual(default["final_message"], text[:4000])
            self.assertEqual(dispatch_status.full_final_message("A", "fallback"), text)
            self.assertEqual(dispatch_status.summary("A", "fallback", final_message_offset=4000)["final_message"], text[4000:])

    def test_host_timer_delivers_only_its_conversations_receipt(self):
        import followup_hook as hook
        self.prepare("A", "watched")
        for cid in ("A", "B"):
            folder = Path(self.cwd) / cid
            folder.mkdir()
            event = {"conversationId": cid, "artifactDirectoryPath": str(folder)}
            wake = dict(event, hookEventName="PreInvocation", lastUserInput="Monitor-Dispatch: watched\nCheck 1")
            timer = dict(event, hookEventName="PostToolUse", toolCall={"name": "schedule", "args": {
                "DurationSeconds": 30, "Prompt": json.dumps("Monitor-Dispatch: watched\nRead the receipt.")}})
            self.assertEqual(hook.deliver(wake), {})
            self.assertEqual(hook.deliver(dict(timer, error="cancelled")), {})
            self.assertEqual(hook.deliver(wake), {})
            hook.deliver(timer)
            notice = hook.deliver(wake)["injectSteps"][0]["systemMessage"]["systemMessage"]
            if cid == "B":
                self.assertIn("unavailable", notice)
                self.assertFalse(list(folder.glob("monitor-result-*.json")))
                continue
            self.assertIn("pending", notice)
            self.assertEqual(hook.deliver(wake), {})
            routing.choose(cid, "codex", "watched")
            self.assertIn("running", str(hook.deliver(wake)))
            hook.deliver(timer)  # Host re-arms the same one-shot timer while the job runs.
            result, = folder.glob("monitor-result-*.json")
            before = json.loads(result.read_text(encoding="utf-8"))
            self.assertIsNone(before["resume_session_id"])
            with routing.connection(True) as db:
                db.execute("""UPDATE jobs SET trace=json_set(trace,'$.session_id','native') WHERE id='watched'""")
            self.assertEqual(hook.deliver(wake), {})
            after = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual((after["native_session_id"], after["resume_session_id"]), ("native", "native"))
            self.assertNotEqual(before["revision"], after["revision"])
            self.assertEqual(hook.deliver(wake), {})
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET status='completed', trace=? WHERE id='watched'",
                           (json.dumps({"final_message": "executor output"}),))
            final = str(hook.deliver(wake))
            self.assertIn("completed", final)
            self.assertNotIn("executor output", final)
            result, = folder.glob("monitor-result-*.json")
            self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["final_message"], "executor output")
            self.assertEqual(hook.deliver(wake), {})

    def test_separate_wakes_and_host_and_worker_home_paths(self):
        import followup_hook as hook
        root = Path(self.cwd)
        profile_key = "USERPROFILE" if os.name == "nt" else "HOME"
        host = root / "host"
        worker = root / "worker"
        artifacts = host / "brain" / "A"
        artifacts.mkdir(parents=True)
        entry = {"env": {profile_key: str(worker), "CODEX_HOME": "~/.codex"}}
        (root / "mcp_config.json").write_text(json.dumps({"mcpServers": {"monitor": entry}}))
        with patch.dict(os.environ, CODEX_HOME=str(worker / ".codex")):
            for name in ("alpha", "beta"):
                self.prepare("A", name)
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET status='running'")
        event = dict(conversationId="A", artifactDirectoryPath="~/brain/A")
        def wake(prompt):
            return hook.deliver(dict(event, hookEventName="PreInvocation", lastUserInput=prompt))
        def arm(name):
            timer = dict(name="schedule", args=dict(DurationSeconds=30, Prompt="Monitor-Dispatch: " + name))
            hook.deliver(dict(event, hookEventName="PostToolUse", toolCall=timer))
        with patch.object(hook, "ROOT", root), patch.dict(os.environ, {profile_key: str(host)}):
            arm("alpha")
            arm("beta")
            self.assertEqual(wake("ordinary message"), {})
            self.assertEqual(json.loads((artifacts / hook.receipt_filename("alpha")).read_text(encoding="utf-8"))["status"], "running")
            self.assertIn("alpha: running", str(wake("Monitor-Dispatch: alpha")))
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET status='completed',trace=? WHERE id='beta'",
                           (json.dumps({"final_message": "result for beta"}),))
            arm("alpha")
            self.assertNotIn("beta", str(wake("Monitor-Dispatch: alpha")))
            self.assertEqual(wake("ordinary message"), {})
            self.assertEqual(json.loads((artifacts / hook.receipt_filename("beta")).read_text(encoding="utf-8"))["final_message"], "result for beta")
            self.assertIn("beta: completed", str(wake("Monitor-Dispatch: beta")))
            self.assertEqual(wake("Monitor-Dispatch: beta"), {})

    def test_single_dispatch_status_is_scoped_bounded_and_read_only(self):
        import dispatch_status
        self.prepare("A", "watch")
        with self.assertRaises(ValueError):
            dispatch_status.summary("B", "watch")
        self.assertEqual(dispatch_status.summary("A", "watch")["status"], "pending")
        with routing.connection(True) as db:
            db.execute("""UPDATE jobs SET executor='codex', status='completed', started=1, trace=? WHERE id='watch'""",
                       (json.dumps({"final_message":"好"*5000,"workdir":self.cwd,"events":[{"text":"private log"}]}),))
        result = dispatch_status.summary("A", "watch")
        self.assertEqual((result["status"], result["workdir"], len(result["final_message"])), ("completed", self.cwd, 4000))
        self.assertTrue(result["truncated"])
        self.assertNotIn("private log", json.dumps(result))
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='running', updated=0, trace=? WHERE id='watch'", ('{"worker":1234}',))
        with patch.object(routing, "worker_alive", return_value=False):
            self.assertEqual(dispatch_status.summary("A", "watch")["status"], "aborted")
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='watch'").fetchone()[0], "aborted")

    def test_resume_receipts_track_confirmed_native_session_and_handoff(self):
        import dispatch_status
        for executor in ("codex", "dsh"):
            chat = executor
            self.prepare(chat, executor + "-first")
            first = routing.choose(chat, executor, executor + "-first")
            prior = dict(id=first["dispatch_id"], attempt_id=first["attempt_id"])
            dispatch_worker.save(prior, {"session_id": "old"}, "completed")
            did = executor + "-next"
            receipt = routing.prepare(chat, did, "continue", self.cwd, resume="old")
            get = lambda: dispatch_status.summary(chat, did)
            before = get()
            self.assertEqual(before["conversation_id"], chat)
            self.assertEqual(before["attempt_id"], receipt["attempt_id"])
            self.assertIsNone(before["native_session_id"])
            self.assertIsNone(before["resume_session_id"])
            self.assertFalse(before["can_resume"])
            self.assertTrue(before["resume_unavailable_reason"])
            trace = {"events": []}
            job = dict(id=did, attempt_id=receipt["attempt_id"], conversation=chat, resume="old", prompt="continue")
            native = "old"
            if executor == "dsh":
                dispatch_worker.dsh_handoff(job, trace)
                native = "new"
            trace["session_id"] = native
            for status in ("running", "completed"):
                dispatch_worker.save(job, trace, status)
                result = get()
                self.assertEqual((result["native_session_id"], result["resume_session_id"]), (native, native))
                self.assertTrue(result["can_resume"])
                self.assertIsNone(result["resume_unavailable_reason"])
                self.assertEqual(result["handoff_from"], "old" if executor == "dsh" else None)
                self.assertNotEqual(result["revision"], before["revision"])
                self.assertEqual(result["revision"], get()["revision"])
                before = result
            replay = routing.prepare(chat, did, "continue", self.cwd, resume="old")
            self.assertTrue(replay["replayed"])
            for field in ("attempt_id", "native_session_id", "resume_session_id", "can_resume"):
                self.assertEqual(replay[field], result[field])

    def test_stale_attempt_cannot_write_status_or_journal(self):
        self.prepare("A", "retry")
        receipt = routing.choose("A", "codex", "retry")
        old = dict(id="retry", attempt_id=receipt["attempt_id"])
        dispatch_worker.save(old, {"failure_stage": "workspace"}, "failed")
        retry = self.prepare("A", "retry")
        current = dict(id="retry", attempt_id=retry["attempt_id"])
        self.assertNotEqual(current, old)
        late = dispatch_worker.EventJournal()
        late.append({"kind": "commentary", "text": "stale"})
        dispatch_worker.save(old, {"events": late}, "failed")
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT status FROM jobs").fetchone()[0], "running")
        dispatch_worker.save(current, {"final_message": "done"}, "completed")
        for worker in (old, current):
            for status in ("running", "aborted"):
                dispatch_worker.save(worker, {"events": late}, status)
        with routing.connection() as db:
            row = db.execute("SELECT * FROM jobs").fetchone()
            self.assertEqual((row["status"], row["ended_ms"], json.loads(row["trace"])),
                             ("completed", row["updated"], {"final_message": "done"}))
            self.assertEqual(db.execute("SELECT count(*) FROM job_events").fetchone()[0], 0)

    def test_stop_before_and_during_workspace_preparation(self):
        import dispatch_log
        with patch.object(dashboard_server, "DISPATCH_LOG", dispatch_log.log_path()):
            for phase in ("before", "during"):
                self.prepare(phase, phase)
                receipt = routing.choose(phase, "codex", phase)
                attempt = receipt["attempt_id"]
                def stop():
                    self.assertTrue(dashboard_server.stop_dispatch(phase, attempt, phase)["requested"])
                    return self.cwd
                if phase == "before":
                    stop()
                with patch.object(dispatch_workspace, "working_directory", side_effect=lambda *a, **kw: stop()) as prep, \
                     patch.object(dispatch_worker, "run_codex") as cli:
                    dispatch_worker.main(phase, attempt)
                    self.assertEqual(prep.call_count, int(phase == "during"))
                    cli.assert_not_called()
                with routing.connection() as db:
                    row = db.execute("SELECT * FROM jobs WHERE id=?", (phase,)).fetchone()
                    self.assertEqual((row["status"], row["cancel_requested"], row["ended_ms"]),
                                     ("aborted", 1, row["updated"]))

    def test_monitor_hook_binds_direct_and_wrapped_calls(self):
        import runpy
        bind = runpy.run_path(str(PLUGIN / 'scripts/conversation.py'))['bind']
        hook = json.loads((PLUGIN / 'hooks.json').read_text())['monitor-conversation']['PreToolUse'][0]
        for tool in ('open_codex_monitor', 'set_monitor_executor', 'get_dispatch_status', 'continue_monitor_dispatch'):
            direct = 'mcp_antigravity-codex-monitor_monitor_' + tool
            self.assertIsNotNone(re.search(hook['matcher'], direct))
            event = dict(conversationId='chat-a', toolCall=dict(name=direct, args={}))
            self.assertEqual(bind(event)['overwrite'], {'conversation_id': 'chat-a'})
            self.assertIsNotNone(re.search(hook['matcher'], 'call_mcp_tool'))
            for encoded in (True, False):
                params = dict(dispatch_id='job', prompt='只读测试', conversation_id='stale')
                args = dict(ServerName='antigravity-codex-monitor_monitor', ToolName=tool, Arguments=params)
                if encoded:
                    args = {key: json.dumps(value, ensure_ascii=False) for key, value in args.items()}
                event['toolCall'] = dict(name='call_mcp_tool', args=args)
                result = bind(event)['overwrite']['Arguments']
                self.assertEqual(json.loads(result) if encoded else result, dict(params, conversation_id='chat-a'))
                args['ServerName'] = 'other-monitor'
                self.assertEqual(bind(event), {'decision': 'allow'})

    def test_names_use_host_title_then_first_task_and_respect_native_rename(self):
        root = Path(self.cwd) / "scratch"
        self.enter_context(patch.dict(os.environ, ANTIGRAVITY_SCRATCH_DIR=str(root), DSH_HOME=self.cwd))
        host = Path(self.cwd) / "titles.db"
        self.enter_context(patch.object(workspace_names, "summary_db", return_value=host))
        title = "示例项目 🌱"
        with closing(sqlite3.connect(host)) as db:
            db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT)")
            db.execute("INSERT INTO conversation_summaries VALUES ('A', ?)", (title,))
            db.commit()
        routing.prepare("A", "first", "整理实验笔记", self.cwd, "read-only")
        cwd = root / "conversations/chat-1234567890abcdef"
        names = workspace_names.WorkspaceNames(["A"])
        self.assertEqual(names.for_dispatch("A", cwd), title)
        with closing(sqlite3.connect(host)) as db:
            db.execute("UPDATE conversation_summaries SET title='���'")
            db.commit()
        names = workspace_names.WorkspaceNames(["A"])
        self.assertEqual(names.for_dispatch("A", cwd, "later task"), "整理实验笔记")
        folder = Path(self.cwd) / "storages"
        folder.mkdir()
        native = {"tables": {"workspaces": {"custom": {"path": str(cwd), "title": "我起的名字"}}}}
        (folder / "workspace.json").write_text(json.dumps(native, ensure_ascii=False), encoding="utf8")
        names = workspace_names.WorkspaceNames(["A"])
        self.assertEqual(names.for_dispatch("A", cwd), "我起的名字")
        self.assertEqual(workspace_names.readable("中文项目".encode("utf8").decode("latin1")), "中文项目")
        self.assertEqual(names.for_dispatch("A", Path(self.cwd) / "Données été"), "Données été")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cwd = str(Path(folder.name).resolve())
        self.enter_context(patch.object(Path, "home", return_value=Path(self.cwd)))
        self.enter_context(patch.dict(os.environ, CODEX_HOME=self.cwd,
                                      ANTIGRAVITY_MONITOR_RUNTIME_DIR=str(Path(self.cwd) / "runtime"),
                                      ANTIGRAVITY_MONITOR_DATA_MODE="shared",
                                      ANTIGRAVITY_MONITOR_CODEX_TRANSPORT="exec"))
        self.enter_context(patch.object(routing, "executable", side_effect=lambda ex: ex))
        self.enter_context(patch.object(routing, "discover_executable", return_value=None))
        # Planning probes Git before spawning a worker. Only mock the launchers.
        real_popen = subprocess.Popen
        self.spawn = MagicMock()
        def launch(args, **kwargs):
            return (real_popen if args[0] == "git" else self.spawn)(args, **kwargs)
        self.enter_context(patch.object(subprocess, "Popen", launch))
        self.spawn.return_value.pid = os.getpid()

    def enter_context(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def prepare(self, conversation, dispatch):
        return routing.prepare(conversation, dispatch, "test task", self.cwd, "read-only")

    def test_partial_and_bom_workspace_naming_settings(self):
        policy = Path(self.cwd) / "workspace-names.json"
        policy.write_text(json.dumps({"summary_length": 3, "shared_scratch": "自定义", "untitled_project": []}), encoding="utf-8-sig")
        with patch.object(workspace_names, "__file__", str(policy.with_suffix(".py"))):
            workspace_names.policy.cache_clear()
            self.addCleanup(workspace_names.policy.cache_clear)
            self.assertEqual(workspace_names.prompt_title("测试一二"), "测试一…")
            self.assertEqual(workspace_names.policy()["shared_scratch"], "自定义")
            self.assertEqual(workspace_names.policy()["untitled_project"], "未命名项目")
            policy.write_text('{"conversation_sources":[{}, "first_dispatch"],"summary_length":null}', encoding="utf-8-sig")
            workspace_names.policy.cache_clear()
            self.assertEqual(workspace_names.policy()["conversation_sources"], ["first_dispatch"])
            self.assertEqual(workspace_names.policy()["summary_length"], 32)

    def test_resume_uses_native_directory_with_original_or_omitted_project(self):
        project = Path(self.cwd)
        checkout = project / "isolated"
        checkout.mkdir()
        self.prepare("owner", "first")
        routing.choose("owner", "dsh", "first")
        trace = {"session_id": "session-real", "workdir": str(checkout)}
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET trace=?, status='completed' WHERE id='first'", (json.dumps(trace),))
        job = dict(id="next", conversation="owner", executor="dsh", mode="read-only", resume="session-real")
        for path in ("", str(checkout), self.cwd):
            self.assertEqual(dispatch_workspace.working_directory(dict(job, cwd=path)), checkout)
        with self.assertRaisesRegex(ValueError, "所选项目"):
            dispatch_workspace.working_directory(dict(job, cwd=str(project.parent)))
        checkout.rmdir()
        with self.assertRaisesRegex(ValueError, "不存在"):
            dispatch_workspace.working_directory(dict(job, cwd=self.cwd))

    def test_legacy_codex_resume_uses_native_checkout_even_with_original_project(self):
        project = Path(self.cwd)
        checkout = project / "legacy-worktree"
        checkout.mkdir()
        with closing(sqlite3.connect(project / "state_5.sqlite")) as db:
            db.execute("CREATE TABLE threads(id TEXT, cwd TEXT)")
            db.execute("INSERT INTO threads VALUES (?, ?)", ("legacy-session", str(checkout)))
            db.commit()
        launcher = routing.database().with_name("codex-worker-dispatches.json")
        launcher.write_text(json.dumps([dict(session_id="legacy-session", target_root=self.cwd)]), encoding="utf-8")
        job = dict(id="retry", executor="codex", conversation="owner", resume="legacy-session", mode="read-only")
        for cwd in (self.cwd, ""):
            self.assertEqual(dispatch_workspace.working_directory(dict(job, cwd=cwd)), checkout)
        checkout.rmdir()
        with self.assertRaisesRegex(ValueError, "不存在"):
            dispatch_workspace.working_directory(dict(job, cwd=self.cwd))

    def test_dsh_usage_preserves_known_counts_without_cache_measurement(self):
        path = Path(self.cwd) / "session.jsonl"
        records = [{"type": "turn/start", "time": 10}]
        for usage in ({"inputTokens": 5, "outputTokens": 1, "totalTokens": 6},
                      {"inputTokens": 3, "outputTokens": 2, "cacheReadTokens": 1}):
            records.append({"type": "assistant/message", "data": {"usage": usage}})
        path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
        turn, = run_models._dsh_turns(path, run_models.signature(path))
        self.assertEqual(turn[4], {"scope": "turn", "input": 9, "output": 3, "total": 12})

    def test_failed_git_probe_blocks_repository_writes_only(self):
        base = Path(self.cwd)
        project = base / "项目"
        nested = project / "src"
        nested.mkdir(parents=True)
        plain = base / "plain"
        plain.mkdir()
        job = dict(id="job", executor="codex", cwd=str(nested), conversation="chat", mode="write", resume="")
        marker = project / ".git"
        for missing in (True, False):
            failed = subprocess.CompletedProcess([], 128, b"", b"")
            with self.subTest(missing=missing), patch.object(dispatch_workspace, "git", return_value=failed,
                    side_effect=FileNotFoundError if missing else None):
                marker.mkdir()
                with self.assertRaisesRegex(ValueError, "Git"):
                    dispatch_workspace.working_directory(job)
                self.assertEqual(dispatch_workspace.working_directory(dict(job, mode="read-only")), nested)
                self.assertEqual(dispatch_workspace.working_directory(dict(job, cwd=str(plain))), plain)
                marker.rmdir()
                marker.write_text("gitdir: linked-worktree", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Git"):
                    dispatch_workspace.working_directory(dict(job, executor="dsh", resume="session"))
                marker.unlink()

        with patch.object(dispatch_workspace, "git", side_effect=FileNotFoundError):
            (project / "HEAD").touch()
            (project / "objects").mkdir()
            (project / "refs").mkdir()
            with self.assertRaisesRegex(ValueError, "Git"):
                dispatch_workspace.working_directory(job)
            with patch.dict(os.environ, GIT_DIR=str(project)), self.assertRaisesRegex(ValueError, "Git"):
                dispatch_workspace.working_directory(dict(job, cwd=str(plain)))

    def test_scratch_reuse_across_executors_and_legacy_groups(self):
        root = Path(self.cwd) / "scratch"
        self.enter_context(patch.dict(os.environ, ANTIGRAVITY_SCRATCH_DIR=str(root)))
        job = dict(id="one", executor="codex", cwd="", conversation="same", mode="read-only", resume="")
        path = dispatch_workspace.working_directory(job)
        (path / "first.txt").touch()
        next_job = dict(job, id="two", executor="dsh")
        self.assertTrue((dispatch_workspace.working_directory(next_job) / "first.txt").exists())
        self.assertNotEqual(path, dispatch_workspace.working_directory(dict(job, conversation="other")))
        old = root / "codex-tasks/task-previous"
        old.mkdir(parents=True)
        self.prepare("legacy", "old-job")
        routing.choose("legacy", "codex", "old-job")
        log = routing.database().with_name("codex-worker-dispatches.json")
        log.write_text(json.dumps([dict(dispatch_id="old-job", session_id="old-sid", target_root=str(old))]))
        self.assertEqual(dispatch_workspace.working_directory(dict(next_job, conversation="legacy")), old)
        external = Path(self.cwd) / "task-external"
        external.mkdir()
        with patch.object(dispatch_workspace, "git_root", return_value=None):
            self.assertEqual(dispatch_workspace.working_directory(dict(next_job, cwd=str(external))), external)
        sessions = [dict(cwd=p, conversation_id="same", project_key=str(p)) for p in (path, old, external)]
        workspace_names.apply_titles(sessions)
        self.assertEqual(sessions[0]["project_key"], sessions[1]["project_key"])
        self.assertNotEqual(sessions[1]["project_key"], sessions[2]["project_key"])

    def test_conversation_selection_and_concurrent_replay(self):
        self.prepare("A", "one")
        self.prepare("B", "two")
        self.assertEqual(routing.context_state("A")["pending_choice"]["dispatch_id"], "one")
        self.assertEqual(self.spawn.call_count, 0)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: routing.choose("A", "codex", "one"), range(4)))
        routing.choose("B", "dsh", "two")
        self.prepare("A", "one")
        self.prepare("A", "three")
        self.prepare("B", "four")
        self.assertEqual(self.spawn.call_count, 4)
        routing.choose("A", "dsh")
        self.prepare("A", "five")
        old = dashboard_server.build_state()["sessions"]
        by_id = {s["session_id"]: s for s in old}
        self.assertEqual(by_id["one"]["turns"][0]["executor"], "codex")
        self.assertEqual(by_id["five"]["turns"][0]["executor"], "dsh")
        self.assertEqual(by_id["two"]["conversation_id"], "B")
        self.assertEqual(routing.context_state("A")["route_executor"], "dsh")
        self.assertIsNone(routing.context_state("B")["pending_choice"])
        with self.assertRaises(ValueError):
            routing.choose("B", "dsh", "one")
        with self.assertRaises(ValueError):
            routing.prepare("A", "five", "changed payload", self.cwd)

    def test_unavailable_executor_and_spawn_failure_preserve_pending(self):
        self.prepare("A", "one")
        with patch.object(routing, "executable", return_value=None):
            with self.assertRaises(ValueError):
                routing.choose("A", "dsh", "one")
            self.assertFalse(routing.context_state("A")["executors"]["dsh"]["available"])
        self.spawn.side_effect = OSError("start failed")
        with self.assertRaises(OSError):
            routing.choose("A", "codex", "one")
        state = routing.context_state("A")
        self.assertIsNone(state["route_executor"])
        self.assertEqual(state["pending_choice"]["dispatch_id"], "one")

    def test_prepare_and_confirm_do_not_hold_the_writer_while_probing(self):
        with routing.connection(True):
            pass
        def probe(name):
            with closing(sqlite3.connect(routing.database(), timeout=0)) as other_worker:
                other_worker.execute("BEGIN IMMEDIATE")
            return name
        with patch.object(routing, "executable", side_effect=probe):
            self.prepare("chat", "job")
            self.assertEqual(routing.choose("chat", "codex", "job")["status"], "running")

    def test_single_executor_starts_once_and_is_remembered_per_conversation(self):
        for executor in routing.EXECUTORS:
            with self.subTest(executor=executor):
                chat = "only-" + executor
                job = "job-" + executor

                def submit():
                    return routing.prepare(chat, job, "test task", self.cwd, "read-only")

                before = self.spawn.call_count
                with patch.object(routing, "executable", side_effect=lambda name: name == executor):
                    with concurrent.futures.ThreadPoolExecutor(2) as pool:
                        attempts = [pool.submit(submit) for _ in range(2)]
                        receipts = [attempt.result() for attempt in attempts]
                    self.assertEqual(sorted(r["replayed"] for r in receipts), [False, True])
                    self.assertTrue(all((r["status"], r["executor"]) == ("running", executor) for r in receipts))
                    self.assertIsNone(routing.context_state(chat)["pending_choice"])
                # Both executors are now installed. Only a new chat should prompt.
                followup = routing.prepare(chat, job + "-next", "next task", self.cwd, "read-only")
                self.assertEqual(followup["executor"], executor)
                self.assertEqual(routing.context_state(chat)["route_executor"], executor)
                self.assertEqual(self.spawn.call_count, before + 2)
        self.prepare("new-chat", "both")
        self.assertEqual(routing.context_state("new-chat")["pending_choice"]["dispatch_id"], "both")

    def test_no_executor_reports_installation_and_allows_retry(self):
        with patch.object(routing, "executable", return_value=None):
            with self.assertRaisesRegex(ValueError, "未检测到 Codex、DSH、Claude Code 或 Antigravity"):
                self.prepare("A", "first")
            self.assertIsNone(routing.context_state("A")["pending_choice"])
            self.spawn.assert_not_called()
        with patch.object(routing, "executable", side_effect=lambda name: name == "dsh"):
            self.prepare("A", "first")
        self.assertEqual(routing.context_state("A")["route_executor"], "dsh")
        self.spawn.assert_called_once()

    def test_pending_first_dispatch_recovers_when_only_one_executor_remains(self):
        self.prepare("A", "first")
        self.prepare("A", "second")
        with patch.object(routing, "executable", side_effect=lambda name: name == "codex"):
            self.prepare("A", "first")
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(routing.context_state("A")["route_executor"], "codex")
        self.assertEqual(routing.context_state("A")["pending_choice"]["dispatch_id"], "second")

    def test_missing_saved_executor_switches_for_fresh_tasks_only(self):
        self.prepare("A", "first")
        routing.choose("A", "codex", "first")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET trace=? WHERE id='first'", (json.dumps({"session_id":"codex-session"}),))
        with patch.object(routing, "executable", side_effect=lambda name: name == "dsh"):
            with self.assertRaisesRegex(ValueError, "续接原会话需要 codex"):
                routing.prepare("A", "resume", "continue", self.cwd, resume="codex-session")
            self.assertEqual(routing.context_state("A")["route_executor"], "dsh")
            with routing.connection() as db:
                self.assertEqual(routing.saved_executor(db, "A"), "codex")
            self.prepare("A", "fresh")
        self.assertEqual(routing.context_state("A")["route_executor"], "dsh")
        self.assertEqual(self.spawn.call_count, 2)

    def test_resume_checks_native_owner_before_launch(self):
        self.prepare("A", "one")
        routing.choose("A", "codex", "one")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='completed',trace=? WHERE id='one'",
                       (json.dumps({"session_id": "native-one"}),))
        routing.choose("A", "dsh")
        with self.assertRaisesRegex(ValueError, "codex"):
            routing.prepare("A", "wrong", "continue", self.cwd, resume="native-one")
        self.prepare("B", "two")
        routing.choose("B", "codex", "two")
        with self.assertRaisesRegex(ValueError, "当前对话"):
            routing.prepare("B", "foreign", "continue", self.cwd, resume="native-one")
        self.assertEqual(self.spawn.call_count, 2)
        routing.choose("A", "codex")
        self.assertEqual(routing.prepare("A", "right", "continue", self.cwd, "read-only", resume="native-one")["status"], "running")

    def test_event_journal_appends_updates_and_recovers_without_rewriting_history(self):
        self.prepare("A", "log")
        receipt = routing.choose("A", "dsh", "log")
        trace = {"worker": 12345, "events": dispatch_worker.EventJournal()}
        def emit(record):
            self.assertTrue(dispatch_worker.project_event(trace, record, 2000))
            dispatch_worker.save({"id": "log", "attempt_id": receipt["attempt_id"]}, trace)
        emit(dict(type="tool_call", callId="first", tool="bash", input={"command":"sample"}))
        emit(dict(type="tool_call", callId="later", tool="edit", input={"file_path":"a", "old_string":"a", "new_string":"b"}))
        emit(dict(type="tool_result", callId="later", result="ok"))
        emit(dict(type="text", text="done"))
        emit(dict(type="final", text="done", reason={"kind":"completed"}))
        with routing.connection(True) as db:
            row = db.execute("SELECT * FROM jobs WHERE id='log'").fetchone()
            self.assertLess(len(row["trace"]), 200)
            hydrated = routing.job_trace(db, row)
            self.assertEqual(len(hydrated["events"]), 3)
            self.assertEqual(hydrated["files"][0]["path"], "a")
            db.execute("UPDATE jobs SET updated=1 WHERE id='log'")
        with patch.object(routing, "worker_alive", return_value=False):
            routing.reap_interrupted()
        with routing.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE id='log'").fetchone()
            self.assertEqual(row["status"], "aborted")
            self.assertEqual(routing.job_trace(db, row)["events"][0]["phase"], "interrupted")

    def test_only_prelaunch_failures_can_replay_the_same_dispatch(self):
        self.prepare("A", "one")
        routing.choose("A", "codex", "one")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='failed',trace=? WHERE id='one'",
                       (json.dumps({"failure_stage": "workspace"}),))
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(lambda _: routing.prepare("A", "one", "test task", self.cwd, "read-only"), range(2)))
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(sorted(r["replayed"] for r in receipts), [False, True])
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='failed',trace=? WHERE id='one'", ('{"workdir":"project"}',))
        receipt = routing.prepare("A", "one", "test task", self.cwd, "read-only")
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(self.spawn.call_count, 2)

    def test_v2_workspace_failure_retries_with_the_original_codex_speed(self):
        self.prepare("A", "one")
        routing.set_speed("A", "fast", "one")
        routing.choose("A", "codex", "one")
        routing.set_speed("A", "standard")
        command = ["git", "-C", self.cwd, "worktree", "add", "--detach", "checkout", "HEAD"]
        message = str(subprocess.CalledProcessError(128, command))
        trace = {"events": [{"kind": "commentary", "text": message}]}
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='failed',trace=? WHERE id='one'", (json.dumps(trace),))

        receipt = routing.prepare("A", "one", "test task", self.cwd, "read-only")
        self.assertFalse(receipt["replayed"])
        self.assertEqual(receipt["status"], "running")
        self.assertEqual(self.spawn.call_count, 2)
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT codex_speed FROM jobs WHERE id='one'").fetchone()[0], "fast")
            self.assertEqual(db.execute("SELECT speed FROM conversation_settings WHERE conversation='A'").fetchone()[0], "standard")

    def test_windows_venv_worker_can_claim_its_redirector_once(self):
        self.prepare("A", "one")
        self.spawn.return_value.pid = 9001
        routing.choose("A", "dsh", "one")
        with patch.object(dispatch_worker, "os") as host, patch.object(sys, "prefix", "test-venv"), \
             patch.object(dispatch_workspace, "working_directory", return_value=self.cwd), \
             patch.object(dispatch_worker, "run_dsh", return_value="completed") as execute:
            host.name = "nt"
            host.getpid.return_value = 9002
            host.getppid.return_value = 9000
            dispatch_worker.main("one")
            execute.assert_not_called()
            host.getppid.return_value = 9001
            dispatch_worker.main("one")
            dispatch_worker.main("one")
            execute.assert_called_once()
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='one'").fetchone()[0], "completed")

    def test_first_choice_is_dispatch_scoped_and_recovered_without_a_chat_picker(self):
        self.assertEqual(routing.overview_conversation(), "")
        with self.assertRaises(ValueError):
            routing.choose("A", "dsh")
        with routing.connection(True) as db:
            db.execute("INSERT OR REPLACE INTO routes VALUES ('A','codex')")  # Previous UI preselection
        self.prepare("A", "first")
        self.prepare("A", "second")
        self.prepare("B", "other")
        self.assertEqual(self.spawn.call_count, 0)
        self.assertEqual(routing.overview_conversation(), "A")
        routing.choose("A", "dsh", "first")
        routing.choose("A", "dsh", "first")
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.prepare("A", "second")["status"], "pending")
        self.assertEqual(routing.context_state("A")["pending_choice"]["dispatch_id"], "second")
        routing.choose("A", "dsh", "second")
        self.assertEqual(routing.overview_conversation(), "B")
        routing.choose("B", "codex", "other")
        self.prepare("A", "later")
        self.assertEqual(self.spawn.call_count, 4)
        self.assertEqual(routing.overview_conversation(), "A")
        self.assertEqual(routing.context_state("A")["route_executor"], "dsh")
        self.assertEqual(routing.context_state("B")["route_executor"], "codex")

    def test_fast_switch_sets_per_task_override(self):
        self.prepare("A", "first")
        routing.set_speed("A", "standard", "first")
        self.assertEqual(routing.context_state("A")["pending_choice"]["codex_speed"], "standard")

    def test_pre_router_sessions_restore_original_conversation_and_next_executor(self):
        for i, conversation in enumerate(("chat-A", "chat-B")):
            path = Path(self.cwd) / ".gemini/antigravity/brain" / conversation / ".system_generated/logs"
            path.mkdir(parents=True)
            did, sid = f"job-{i}", f"session-{i}"
            command = f'bash run-codex.sh --dispatch-id "{did}"'
            records = [
                dict(source="MODEL", model="gemini-4-neon-high", created_at="2026-11-28T04:00:00Z",
                     tool_calls=[dict(name="run_command", args=dict(CommandLine=json.dumps(command)))]),
                dict(type="SYSTEM_MESSAGE", content=f"=== CODEX-WORKER DISPATCH ===\nDISPATCH_ID: {did}\n=== CODEX-WORKER RESULT ===\nSESSION_ID: {sid}\n"),
            ]
            (path / "transcript.jsonl").write_text("\n".join(map(json.dumps, records)), encoding="utf8")
        sessions = [dict(session_id=f"session-{i}", dispatch_ids=[], turns=[dict(prompt="same", started_ms=4)])
                    for i in range(3)]
        legacy_dispatch.attach(sessions)
        self.assertEqual([s.get("conversation_id") for s in sessions], ["chat-A", "chat-B", None])
        self.assertEqual(sessions[0]["turns"][0]["dispatcher_effort"], "high")
        self.assertEqual(routing.context_state("chat-A")["route_executor"], "codex")
        routing.choose("chat-A", "dsh")
        self.assertEqual(self.spawn.call_count, 0)
        self.assertEqual(routing.context_state("chat-A")["route_executor"], "dsh")
        self.assertEqual(routing.context_state("chat-B")["route_executor"], "codex")
        self.prepare("chat-A", "next-A")
        self.prepare("chat-B", "next-B")
        self.prepare("new-chat", "first-new")
        with routing.connection() as db:
            jobs = {row[0]: row[1] for row in db.execute("select id,executor from jobs")}
        self.assertEqual(jobs, {"next-A": "dsh", "next-B": "codex", "first-new": None})

    def test_turn_metadata_uses_dispatch_id_and_native_request_header(self):
        home = Path(self.cwd)
        logs = home / ".gemini/antigravity/brain/A/.system_generated/logs"
        logs.mkdir(parents=True)
        def call(did, model):
            args = {"dispatch_id": did, "prompt": "a task"}
            return {"model": model, "created_at": "2026-01-01T00:00:00Z", "tool_calls": [
                {"name": "call_mcp_tool", "args": {"ToolName": "open_codex_monitor",
                 "ServerName": "antigravity-codex-monitor_monitor", "Arguments": json.dumps(args)}}]}
        (logs / "transcript.jsonl").write_text("\n".join(json.dumps(x) for x in (
            call("first", "gemini-4-hydrogen-medium"), call("second", "gemini-4-hydrogen-xhigh"))), encoding="utf8")
        session = home / "sessions/workspace/session-local"
        session.mkdir(parents=True)
        records = []
        for stamp, model, effort in [(10, "deepseek-flash", "high"), (20, "deepseek-v4-pro", "max")]:
            records.extend([
                {"type": "turn/start", "time": stamp},
                {"type": "request/header", "data": {"header": {"config": {
                    "provider": "deepseek-official", "model": model, "reasoningEffort": effort}}}},
                {"type": "session/title-llm-request", "data": {"reasoningEffort": "off"}},
                {"type": "assistant/message", "data": {"usage": {"inputTokens": stamp, "cacheReadTokens": 70,
                    "cacheWriteTokens": 20, "outputTokens": 5, "totalTokens": stamp + 95}}},
                {"type": "assistant/message", "data": {"usage": {"inputTokens": 8, "cacheReadTokens": 2,
                    "outputTokens": 4, "totalTokens": 14}}}])
        (session / "session.v4.jsonl").write_text("\n".join(map(json.dumps, records)), encoding="utf8")
        job = dict(id="first", conversation="A", created=0, executor="dsh", started=9, updated=19, status="completed")
        with patch.object(Path, "home", return_value=home), patch.dict(os.environ, DSH_HOME=str(home)):
            result = run_models.labels(job, {"session_id": "session-local"})
            self.assertEqual((result["dispatcher_model"], result["dispatcher_effort"]), ("gemini-4-hydrogen", "medium"))
            self.assertEqual((result["model_display"], result["effort"]), ("DeepSeek-V4.1-Flash", "high"))
            self.assertEqual(result["tokens"], {"scope":"turn", "input":110, "cached":72, "output":9, "total":119})
            job.update(id="second", started=20, updated=25)
            result = run_models.labels(job, {"session_id": "session-local"})
            self.assertEqual((result["model_display"], result["effort"], result["dispatcher_effort"]),
                             ("DeepSeek-V4-Pro", "max", "xhigh"))
            self.assertEqual(result["tokens"]["total"], 129)

    def test_history_keeps_executor_after_switch(self):
        self.prepare("A", "first")
        routing.choose("A", "codex", "first")
        routing.choose("A", "dsh")
        self.prepare("A", "second")
        turns = [{"dispatch_id": did, "events": []} for did in ("first", "second")]
        session = {"dispatch_ids": ["first", "second"], "turns": turns}
        routing.merge_sessions([session], 0, (), None, None)
        self.assertEqual([turn["executor"] for turn in turns], ["codex", "dsh"])

    def test_live_codex_commands_survive_rollout_attachment(self):
        self.prepare("A", "job")
        receipt = routing.choose("A", "codex", "job")
        trace = {"events": []}
        def record(kind, key, stamp, **fields):
            item = dict(type="command_execution", id=key, command="python check.py", **fields)
            self.assertTrue(dispatch_worker.project_codex_command(trace, dict(type=kind, item=item), stamp))
            dispatch_worker.save({"id": "job", "attempt_id": receipt["attempt_id"]}, trace)
        def merged(native):
            turn = dict(dispatch_id="job", events=native)
            session = dict(turns=[turn], dispatch_ids=["job"])
            routing.merge_sessions([session], 5, (), None, None)
            return turn
        record("item.started", "a", 10)
        record("item.started", "b", 12)
        turn = merged([])
        self.assertEqual([e["phase"] for e in turn["events"]], ["waiting", "waiting"])
        record("item.completed", "b", 1012, exit_code=3, status="failed", aggregated_output="bad")
        record("item.completed", "a", 4010, exit_code=0, status="completed", aggregated_output="ok")
        turn = merged([dict(kind="commentary", started_ms=11), dict(kind="command", call_id="rollout-id")])
        self.assertEqual(turn["cmd_count"], 2)
        first, note, second = turn["events"]
        self.assertEqual((first["phase"], first["duration_s"], first["output"]), ("returned", 4.0, "ok"))
        self.assertEqual((note["kind"], second["phase"], second["exit_code"]), ("commentary", "error", 3))

    def test_codex_stdout_answer_survives_missing_rollout(self):
        self.prepare("room", "job")
        routing.choose("room", "codex", "job")
        with routing.connection() as db:
            job = db.execute("SELECT * FROM jobs WHERE id='job'").fetchone()
        child = self.spawn.return_value.__enter__.return_value
        def stream():
            yield b'{"type":"thread.started","thread_id":"native-live"}'
            with routing.connection() as db:
                lease = db.execute("SELECT dispatch_id,attempt_id FROM resource_leases WHERE resource_key=?",
                                   ("session:codex:native-live",)).fetchone()
                self.assertEqual(tuple(lease), ("job", job["attempt_id"]))
            for text, phase in [("thinking", "commentary"), ("stream answer", "final_answer")]:
                yield json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=text, phase=phase))).encode()
        child.stdout = stream()
        child.wait.return_value = 0
        trace = {"events": dispatch_worker.EventJournal()}
        with tempfile.TemporaryFile() as diagnostics:
            status = dispatch_worker.run_codex(job, trace, diagnostics)
        dispatch_worker.save(job, trace, status)
        sessions = []
        routing.merge_sessions(sessions, 10, (), lambda cwd: ("project", cwd, "project", False), str)
        self.assertEqual(sessions[0]["turns"][0]["final_message"], "stream answer")
        for native, expected in [("", "stream answer"), ("native answer", "native answer")]:
            turn = dict(dispatch_id="job", events=[], final_message=native, status="completed")
            routing.merge_sessions([dict(dispatch_ids=["job"], turns=[turn])], 1, (), None, str)
            self.assertEqual(turn["final_message"], expected)

    def test_dsh_handoff_carries_only_the_selected_session_into_the_checkout(self):
        for chat, did, sid, answer in [("room", "original", "session-a", "first finding"),
                                       ("room", "next", "session-a", "second finding"),
                                       ("room", "other", "session-b", "unrelated answer")]:
            self.prepare(chat, did)
            routing.choose(chat, "dsh", did)
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET status='completed',trace=? WHERE id=?",
                           (json.dumps(dict(session_id=sid, final_message=answer)), did))
        trace = dict(events=[])
        job = dict(conversation="room", resume="session-a", prompt="apply the findings")
        successor = dispatch_worker.dsh_handoff(job, trace)
        self.assertEqual(successor["resume"], "")
        self.assertIn("first finding", successor["prompt"])
        self.assertIn("second finding", successor["prompt"])
        self.assertNotIn("unrelated answer", successor["prompt"])
        self.assertTrue(successor["prompt"].endswith(job["prompt"]))
        self.assertEqual(trace["handoff_from"], "session-a")

    def test_dispatch_sandbox_exposes_policy_without_changing_defaults(self):
        variable = "ANTIGRAVITY_MONITOR_WRITE_SANDBOX"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(variable, None)
            self.assertEqual(routing.dispatch_sandbox("write"), "full-access")
            self.assertEqual(routing.dispatch_sandbox("read-only"), "read-only")
            state = routing.dispatch_sandbox_state()
            self.assertEqual(state["write"], "full-access")
            self.assertEqual(state["default"], "full-access")
            self.assertTrue(state["executors"]["codex"]["workspace_write"])
            self.assertTrue(state["executors"]["dsh"]["workspace_write"])
            self.assertFalse(state["executors"]["claude"]["workspace_write"])
            self.assertFalse(state["executors"]["agy"]["workspace_write"])

        with patch.dict(os.environ, {variable: "workspace-write"}):
            state = routing.dispatch_sandbox_state()
            self.assertEqual(state["write"], "workspace-write")
            rejection = routing.sandbox_rejection("claude", "workspace-write")
            self.assertEqual(rejection["code"], "sandbox_unsupported")
            self.assertEqual(rejection["executor"], "claude")
            self.assertIn("工作区写入", rejection["reason"])
            self.assertEqual(routing.sandbox_rejection("agy", "workspace-write")["executor"], "agy")
            self.assertIsNone(routing.sandbox_rejection("codex", "workspace-write"))
            self.assertIsNone(routing.sandbox_rejection("dsh", "workspace-write"))
            # Read-only and the default full-access policy never reject an executor.
            self.assertIsNone(routing.sandbox_rejection("claude", "read-only"))
            self.assertIsNone(routing.sandbox_rejection("agy", "full-access"))

        with patch.dict(os.environ, {variable: "invalid"}):
            self.assertEqual(routing.dispatch_sandbox_state()["error"], "invalid_configuration")
            with self.assertRaises(ValueError):
                routing.dispatch_sandbox("write")

    def test_write_sandbox_reaches_both_executors_on_launch_and_resume(self):
        variable = "ANTIGRAVITY_MONITOR_WRITE_SANDBOX"
        for configured in (None, "workspace-write", "full-access"):
            for mode in ("write", "read-only"):
                for resume in ("", "prior"):
                    with self.subTest(configured=configured, mode=mode, resume=resume), patch.dict(os.environ):
                        if configured is None:
                            os.environ.pop(variable, None)
                        else:
                            os.environ[variable] = configured
                        expected = (configured or "full-access") if mode == "write" else "read-only"
                        job = dict(id="job", prompt="task", cwd=self.cwd, mode=mode, effort="low",
                                   codex_speed="fast", resume=resume)
                        with patch.object(dispatch_worker, "CODEX_MODEL", ""), patch.object(subprocess, "Popen") as launcher:
                            launcher.return_value.__enter__.return_value.wait.return_value = 0
                            dispatch_worker.run_codex(job, {"events": []}, None)
                            args = launcher.call_args.args[0]
                            self.assertEqual(args[args.index("-Sandbox" if os.name == "nt" else "--sandbox") + 1], expected)
                            self.assertNotIn("-Model" if os.name == "nt" else "--model", args)
                            self.assertEqual(launcher.call_args.kwargs["cwd"], self.cwd)
                        with patch.object(dispatch_worker, "save"):
                            dispatch_worker.run_dsh(job, {}, None)
                            args = self.spawn.call_args.args[0]
                            self.assertEqual(args[args.index("--permission-mode") + 1],
                                             "danger-full-access" if expected == "full-access" else expected)
                            self.assertEqual(args[args.index("--approval-policy") + 1], "never")

    def test_dsh_stored_auth_only_applies_when_enabled_for_monitor(self):
        job = dict(id="job", prompt="task", cwd=self.cwd, mode="read-only", resume="", effort="medium")
        for opt_in in ("", "1"):
            with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DSH_STORED_AUTH=opt_in), patch.object(dispatch_worker, "save"):
                dispatch_worker.run_dsh(job, {}, None)
                args = self.spawn.call_args.args[0]
                if opt_in:
                    start = args.index("headless") + 1
                    self.assertEqual(args[start:start+2], ["--patch", str(PLUGIN / "dsh-stored-auth.yml")])
                    self.assertTrue(Path(args[start+1]).is_file())
                else:
                    self.assertNotIn(str(PLUGIN / "dsh-stored-auth.yml"), args)
                self.assertIn(str(PLUGIN / "dsh-effort.yml"), args)
                self.assertEqual(self.spawn.call_args.kwargs["env"]["ANTIGRAVITY_MONITOR_DSH_EFFORT"], "medium")

    def test_dsh_headless_disables_monitor_plugins_and_preserves_bridge_inputs(self):
        job = dict(id="job", prompt="task", cwd=self.cwd, mode="read-only", resume="session-prior",
                   effort="medium", dsh_model="deepseek-v4-pro", dsh_effort="high",
                   conversation="", dsh_allow_subagents=0)
        trace = {"events": []}
        dsh_home = Path(self.cwd) / "dsh"
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DSH_STORED_AUTH="1",
                        DSH_PROFILE="desk", DSH_HOME=str(dsh_home)), \
                patch.object(dispatch_worker, "save"):
            dispatch_worker.run_dsh(job, trace, None)
        args = self.spawn.call_args.args[0]
        headless = PLUGIN / "dsh-headless.yml"
        self.assertIn(str(headless), args)
        self.assertEqual(args[args.index(str(headless)) - 1], "--patch")
        content = headless.read_text("utf-8")
        self.assertIn("- id: codex-monitor\n  disabled: true", content)
        self.assertIn("- id: mcp-codex-monitor\n  disabled: true", content)
        for name in ("dsh-effort.yml", "dsh-stored-auth.yml", "dsh-no-subagent.yml"):
            self.assertIn(str(PLUGIN / name), args)
        self.assertEqual(args[args.index("--session-id") + 1], "session-prior")
        self.assertEqual(args[args.index("--permission-mode") + 1], "read-only")
        self.assertEqual(args[args.index("--approval-policy") + 1], "never")
        env = self.spawn.call_args.kwargs["env"]
        self.assertEqual(env["DSH_PROFILE"], "desk")
        self.assertEqual(env["DSH_HOME"], str(dsh_home))
        self.assertEqual(env["ANTIGRAVITY_MONITOR_DSH_EFFORT"], "medium")
        self.assertEqual(env["ANTIGRAVITY_MONITOR_DSH_MODEL_OVERRIDE"], "deepseek-v4-pro")
        self.assertEqual(env["ANTIGRAVITY_MONITOR_DSH_EFFORT_OVERRIDE"], "high")
        # The question/steer bridge and its resume identity stay available.
        self.assertEqual(env["AGCM_DSH_SESSION"], "session-prior")
        self.assertIn("AGCM_DSH_QDIR", env)
        self.assertIn("AGCM_DSH_STEER_DIR", env)
        self.assertEqual(trace["transport_kind"], "dsh_headless_bridge")

    def test_dsh_headless_fails_closed_without_the_isolation_patch(self):
        job = dict(id="job", prompt="task", cwd=self.cwd, mode="read-only", resume="",
                   effort="medium")
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(dispatch_worker.routing, "ROOT", Path(temporary)):
            with self.assertRaisesRegex(ValueError, "headless"):
                dispatch_worker.run_dsh(job, {"events": []}, None)
        self.assertFalse(self.spawn.called)

    def test_model_contract_and_managed_policy(self):
        for empty in (None, "", " \t\n"):
            self.assertIsNone(routing.normalize_model(empty))
        self.assertEqual(routing.normalize_model(" Vendor/M:1.2_test-3 "), "Vendor/M:1.2_test-3")
        for invalid in (False, "-flag", "x y", "x\n", "x\x00", "a" * 129, "a&b", "Ａ", "$(x)"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                routing.normalize_model(invalid)
        def submit():
            return routing.prepare("A", "model", "inspect", self.cwd, codex_model="Vendor/A")
        with self.assertRaises(routing.ModelPolicyError) as error:
            submit()
        self.assertEqual(error.exception.code, "model_override_locked")
        self.assertFalse(self.spawn.called)
        routing.save_model_settings("A", policy="allow_override")
        self.assertEqual(routing.context_state("B")["codex_model_policy"], "inherit_only")
        with patch.dict(os.environ, {routing.POLICY_ENV: "inherit_only"}):
            self.assertTrue(routing.context_state("A")["model_policy_managed"])
            with self.assertRaisesRegex(ValueError, "由环境配置管理"):
                routing.save_model_settings("A", policy="allow_override")
            with self.assertRaises(routing.ModelPolicyError):
                submit()
        submit()
        self.assertEqual(routing.context_state("A")["pending_choice"]["requested_codex_model"], "Vendor/A")
        with self.assertRaisesRegex(ValueError, "新.*dispatch_id"):
            routing.prepare("A", "model", "inspect", self.cwd, codex_model="Vendor/B")
        with self.assertRaises(routing.ModelPolicyError) as error:
            routing.choose("A", "dsh", "model")
        self.assertEqual(error.exception.code, "model_requires_codex")
        with patch.dict(os.environ, {routing.POLICY_ENV: "inherit_only"}), self.assertRaises(routing.ModelPolicyError):
            routing.choose("A", "codex", "model")
        self.assertFalse(self.spawn.called)
        routing.choose("A", "codex", "model")
        routing.choose("A", "dsh")
        with self.assertRaises(routing.ModelPolicyError) as error:
            routing.prepare("A", "new", "inspect", self.cwd, codex_model="Vendor/A")
        self.assertEqual(error.exception.code, "model_requires_codex")
        with patch.dict(os.environ, {routing.POLICY_ENV: "inherit_only"}):
            self.assertTrue(submit()["replayed"])
        self.assertEqual(self.spawn.call_count, 1)

    def test_model_persists_within_conversation_and_workspace_retry(self):
        routing.save_model_settings("A", policy="allow_override")
        routing.save_model_settings("A", model="Panel")
        self.prepare("A", "first")
        routing.choose("A", "dsh", "first")
        self.assertEqual(routing.context_state("A")["default_codex_model"], "Panel")
        self.assertIsNone(routing.context_state("B")["default_codex_model"])
        routing.choose("A", "codex")
        with patch.object(subprocess, "Popen", side_effect=OSError), self.assertRaises(OSError):
            self.prepare("A", "second")
        self.assertEqual(routing.context_state("A")["default_codex_model"], "Panel")
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CODEX_MODEL="  Env Model  "):
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda i: self.prepare("A", i), ["one", "two"]))
        with routing.connection() as db:
            rows = db.execute("SELECT id,launch_codex_model,codex_model_source FROM jobs WHERE executor='codex'").fetchall()
        self.assertEqual({tuple(row) for row in rows}, {("one", "Panel", "panel"), ("two", "Panel", "panel")})
        self.prepare("A", "followup")
        self.prepare("B", "three")
        routing.choose("B", "codex", "three")
        with routing.connection() as db:
            rows = db.execute("SELECT id,launch_codex_model,codex_model_source FROM jobs WHERE id IN ('followup','three')")
            self.assertEqual({tuple(row) for row in rows}, {("followup", "Panel", "panel"), ("three", None, "cli")})
        did = "one"
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='failed',trace=? WHERE id=?", ('{"failure_stage":"workspace"}', did))
        routing.save_model_settings("A", model="Next")
        self.prepare("A", did)
        self.assertEqual(routing.context_state("A")["default_codex_model"], "Next")
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT launch_codex_model FROM jobs WHERE id=?", (did,)).fetchone()[0], "Panel")
        routing.prepare("A", "explicit", "inspect", self.cwd, "read-only", codex_model="User")
        self.assertEqual(routing.context_state("A")["default_codex_model"], "Next")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='completed',trace=? WHERE id='explicit'", ('{"session_id":"native"}',))
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CODEX_MODEL=""):
            routing.prepare("A", "resume", "again", self.cwd, "read-only", resume="native")
        with routing.connection() as db:
            original, resumed = [db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
                                  for key in ("explicit", "resume")]
        self.assertEqual(original["codex_model_source"], "request")
        self.assertEqual(resumed["codex_model_source"], "panel")
        for job, model in ((original, "User"), (resumed, "Next")):
            with patch.object(dispatch_worker, "CODEX_MODEL", "Changed"), patch.object(subprocess, "Popen") as cli:
                cli.return_value.__enter__.return_value.wait.return_value = 0
                dispatch_worker.run_codex(job, {"events": []}, None)
                argv = cli.call_args.args[0]
                flag = "-Model" if os.name == "nt" else "--model"
                self.assertEqual(argv[argv.index(flag) + 1], model)
                if job["resume"]:
                    self.assertIn("native", argv)

    def test_follow_configuration_suspends_saved_model_and_restores_it(self):
        routing.save_model_settings("A", policy="allow_override")
        routing.save_model_settings("A", model="Panel")
        routing.save_model_settings("A", policy="inherit_only")
        env = "ANTIGRAVITY_MONITOR_CODEX_MODEL"
        with patch.dict(os.environ, {env: "Env"}):
            self.prepare("A", "env")
            routing.choose("A", "codex", "env")
        with patch.dict(os.environ, {env: ""}):
            self.prepare("A", "cli")
        routing.save_model_settings("A", policy="allow_override")
        self.prepare("A", "restored")
        routing.save_model_settings("A", model="")
        with patch.dict(os.environ, {env: "Env"}):
            self.prepare("A", "cleared")
        with routing.connection() as db:
            rows = db.execute("SELECT id,launch_codex_model,codex_model_source FROM jobs")
            self.assertEqual({tuple(row) for row in rows}, {
                ("env", "Env", "env"), ("cli", None, "cli"), ("restored", "Panel", "panel"), ("cleared", "Env", "env")})
            cli_job = db.execute("SELECT * FROM jobs WHERE id='cli'").fetchone()
        with patch.object(dispatch_worker, "CODEX_MODEL", "Changed"):
            self.assertIsNone(dispatch_worker.launch_model(cli_job))

    def test_turn_model_native_and_requested_survive_summary_and_compaction(self):
        from state_payload import _fit_state
        path = Path(self.cwd) / "native.jsonl"
        events = [("turn_context", dict(turn_id="one", model="A")),
                  ("event_msg", dict(type="task_complete", turn_id="one")),
                  ("event_msg", dict(type="task_started", turn_id="two"))]
        def turns(summary):
            path.write_text("\n".join(json.dumps(dict(type=k, payload=v)) for k,v in events), encoding="utf-8")
            return dashboard_server.parse_rollout(str(path), summary_only=summary)
        routing.save_model_settings("A", policy="allow_override")
        routing.prepare("A", "job", "inspect", self.cwd, codex_model="B")
        routing.choose("A", "codex", "job")
        for summary in (False, True):
            self.assertEqual([t["model"] for t in turns(summary)], ["A", ""])
        events.append(("turn_context", dict(turn_id="two", model="C")))
        for summary in (False, True):
            native = turns(summary)
            native[-1].update(dispatch_id="job", prompt="x" * 20000)
            session = dict(dispatch_ids=["job"], turns=native)
            routing.merge_sessions([session], 1, (), None, str, summary_only=summary)
            compact = _fit_state({"sessions": [session]}, 1500, dispatch_id="job")
            turn = compact["sessions"][0]["turns"][-1]
            self.assertEqual((turn["launch_codex_model"], turn["model"], turn["requested_codex_model"]), ("B", "C", "B"))
            self.assertEqual(native[0]["model"], "A")

    def test_codex_speed_persists_until_reset_and_can_be_overridden_per_request(self):
        self.prepare("A", "first")
        routing.set_speed("A", "fast", "first")
        routing.choose("A", "codex", "first")
        routing.choose("A", "dsh")
        routing.set_speed("A", "standard")
        self.prepare("A", "deep")
        self.assertEqual(routing.context_state("A")["next_codex_speed"], "standard")
        self.assertEqual(routing.context_state("B")["next_codex_speed"], "inherit")
        routing.choose("A", "codex")
        self.prepare("A", "normal")
        routing.set_speed("A", "fast")
        self.prepare("A", "normal")  # replay of a launched job leaves the next choice untouched
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='completed',trace=? WHERE id='normal'", (json.dumps({"session_id": "prior"}),))
        routing.prepare("A", "resumed", "task", self.cwd, "read-only", resume="prior", codex_speed="standard")
        self.prepare("A", "still-fast")
        routing.set_speed("A", "inherit")
        self.prepare("A", "default")
        routing.set_speed("A", "fast")
        self.prepare("A", "quick")
        turns = {s["session_id"]: s["turns"][0] for s in dashboard_server.build_state()["sessions"]}
        for did, speed in [("first","fast"), ("normal","standard"), ("resumed","standard"),
                           ("still-fast","fast"), ("default","inherit"), ("quick","fast")]:
            self.assertEqual(turns[did]["codex_speed"], speed)
        self.assertNotIn("codex_speed", turns["deep"])
        with self.assertRaises(ValueError):
            routing.set_speed("A", "fast", "normal")

    def test_legacy_db_reads_before_migration_and_speed_survives_restart(self):
        with closing(sqlite3.connect(routing.database())) as db, db:
            db.execute("CREATE TABLE routes (conversation TEXT PRIMARY KEY, executor TEXT NOT NULL)")
            db.execute("""CREATE TABLE jobs (id TEXT PRIMARY KEY,conversation TEXT,prompt TEXT,cwd TEXT,
                mode TEXT,effort TEXT,resume TEXT,executor TEXT,status TEXT,created INTEGER,started INTEGER,
                updated INTEGER,trace TEXT NOT NULL DEFAULT '{}')""")
            db.execute("INSERT INTO jobs (id,conversation,prompt,cwd,status,created) VALUES ('job','A','task',?,'pending',1)",
                       (self.cwd,))
        self.assertEqual(routing.context_state("A")["pending_choice"]["dispatch_id"], "job")
        self.assertEqual(routing.context_state("A")["codex_model_policy"], "inherit_only")
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
        import dispatch_status
        self.assertIsNone(dispatch_status.summary("A", "job")["attempt_id"])
        routing.set_speed("A", "fast", "job")
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
        self.assertEqual(routing.context_state("A")["pending_choice"]["codex_speed"], "fast")
        routing.choose("A", "codex", "job")
        self.assertEqual(dashboard_server.build_state()["sessions"][0]["turns"][0]["codex_speed"], "fast")

    def test_rollout_tiers_stay_with_the_correct_turn(self):
        stream = [
            ("turn_context", {"turn_id": "old"}),
            ("event_msg", {"type": "task_complete", "turn_id": "old"}),
            ("event_msg", {"type": "thread_settings_applied", "thread_settings": {"service_tier": "priority"}}),
            ("turn_context", {"turn_id": "fast"}),
            ("event_msg", {"type": "task_complete", "turn_id": "fast"}),
            ("turn_context", {"turn_id": "standard", "service_tier": "default"}),
        ]
        rollout = Path(self.cwd) / "example.jsonl"
        rollout.write_text("\n".join(json.dumps({"type": t, "payload": p}) for t, p in stream), encoding="utf8")
        turns = dashboard_server.parse_rollout(str(rollout))
        self.assertEqual([t.get("service_tier") for t in turns], [None, "priority", "default"])

    def test_future_schema_rejected_before_any_write_or_journal_change(self):
        path = routing.database()
        path.parent.mkdir(parents=True, exist_ok=True)
        future = routing.SCHEMA_VERSION + 1
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE sentinel (value TEXT)")
            db.execute("INSERT INTO sentinel VALUES ('keep')")
            db.execute(f"PRAGMA user_version={future}")
            db.execute("PRAGMA journal_mode=DELETE")
        before = path.read_bytes()
        with self.assertRaises(routing.SchemaTooNew) as rejected:
            routing.set_speed("A", "fast")
        self.assertEqual(rejected.exception.code, "schema_too_new")
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], future)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(db.execute("SELECT value FROM sentinel").fetchone()[0], "keep")
        self.assertFalse(path.with_name(path.name + "-wal").exists())
        self.assertFalse(path.with_name(path.name + "-shm").exists())
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(routing.SchemaTooNew):
            routing.migrate_existing_database()
        with self.assertRaises(routing.SchemaTooNew):
            with routing.worker_database():
                self.fail("a future schema must not enter the worker fast path")
        # Another writer may upgrade after our pre-check but before the write
        # transaction. _ensure_schema re-checks inside BEGIN IMMEDIATE.
        with closing(sqlite3.connect(path)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(f"PRAGMA user_version={future + 1}")
            with self.assertRaises(routing.SchemaTooNew):
                routing._ensure_schema(db)
            db.rollback()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], future)

    def test_shared_sqlite_rejects_old_writer_and_preserves_pre_constraint_rows(self):
        routing.save_model_settings("A", policy="allow_override")
        routing.prepare("A", "explicit", "inspect", self.cwd, codex_model="A")
        insert = """INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,status,
                    created,updated,requested_codex_model,executor,launch_codex_model)
                    VALUES (?, 'A','task','','read-only','low','',?,1,1,'A',?,?)"""
        with closing(sqlite3.connect(routing.database())) as old, old:
            for name in ("insert", "update"):
                old.execute("DROP TRIGGER jobs_model_" + name)
            old.execute("PRAGMA user_version=4")
            old.execute(insert, ("historical", "completed", "dsh", None))
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY="1"):
            routing.migrate_existing_database()
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
        routing.migrate_existing_database()
        with closing(sqlite3.connect(routing.database())) as old, old:
            self.assertEqual(old.execute("SELECT executor FROM jobs WHERE id='historical'").fetchone(), ("dsh",))
            for status, executor, launch in (("pending", "dsh", "A"), ("running", "codex", None)):
                with self.assertRaises(sqlite3.IntegrityError):
                    old.execute(insert, ("invalid", status, executor, launch))
                with self.assertRaises(sqlite3.IntegrityError):
                    old.execute("UPDATE jobs SET status=?,executor=?,launch_codex_model=? WHERE id='explicit'",
                                (status, executor, launch))
            old.execute("UPDATE jobs SET status='running', executor='codex', launch_codex_model='A' WHERE id='explicit'")
            with self.assertRaises(sqlite3.IntegrityError):
                old.execute("UPDATE jobs SET launch_codex_model=NULL WHERE id='explicit'")

    def test_withdraw_pending_after_relock_and_executor_loss(self):
        routing.save_model_settings("A", policy="allow_override")
        routing.prepare("A", "first", "task", self.cwd, codex_model="A")
        self.prepare("A", "next")
        routing.save_model_settings("A", policy="inherit_only")
        with patch.object(routing, "executable", return_value=None):
            with self.assertRaises(ValueError):
                routing.cancel_pending("B", "first")
            receipt = routing.cancel_pending("A", "first")
            self.assertEqual(receipt["status"], "aborted")
            self.assertEqual(routing.context_state("A")["pending_choice"]["dispatch_id"], "next")
            self.assertEqual(dashboard_server.build_state(conversation="A")["sessions"], [])
        self.assertTrue(routing.prepare("A", "first", "task", self.cwd, codex_model="A")["replayed"])
        with self.assertRaises(ValueError):
            routing.choose("A", "codex", "first")
        self.spawn.assert_not_called()
        routing.choose("A", "dsh", "next")
        with self.assertRaises(ValueError):
            routing.cancel_pending("A", "next")

    def test_model_compaction_preserves_bounded_native_names(self):
        from state_payload import _fit_state, _payload_size
        name = "树" * 10000
        turn = dict(model=name, model_display=name, launch_codex_model="requested")
        state = {"sessions": [dict(model=name, turns=[turn])]}
        result = _fit_state(state, 2000)
        self.assertLessEqual(_payload_size(result), 2000)
        self.assertEqual(result["sessions"][0]["model"], name[:159] + "…")
        self.assertEqual(turn, dict(model=name[:159] + "…", model_display=name[:159] + "…", launch_codex_model="requested"))

    def test_rollout_thread_default_does_not_replace_turn_context(self):
        path = Path(self.cwd) / "models.jsonl"
        records = [
            ("event_msg", dict(type="thread_settings_applied", thread_settings={"model": "initial"})),
            ("turn_context", dict(turn_id="first", model="native")),
            ("event_msg", dict(type="thread_settings_applied", thread_settings={"model": "new"})),
            ("event_msg", dict(type="task_complete", turn_id="first")),
            ("event_msg", dict(type="task_started", turn_id="second")),
        ]
        path.write_text("\n".join(json.dumps(dict(type=t, payload=p)) for t,p in records), encoding="utf-8")
        for summary in (True, False):
            turns = dashboard_server.parse_rollout(str(path), summary_only=summary)
            self.assertEqual([t["model"] for t in turns], ["native", "new"])

    def test_relative_and_tilde_home_agree_across_worker_and_project_cwd(self):
        import runpy
        import dispatch_log
        import model_catalog
        parent = Path(self.cwd)
        project = parent / "project"
        project.mkdir()
        original = Path.cwd()
        os.chdir(parent)
        try:
            for value in ("local-home", "~/tilde-home"):
                with patch.dict(os.environ, CODEX_HOME=value, HOME=self.cwd, USERPROFILE=self.cwd), \
                     patch.object(model_catalog.executables, "executable", return_value=sys.executable):
                    home = parent / Path(value).name
                    self.assertEqual(routing.database().parent, home)
                    self.assertEqual(dispatch_log.log_path().parent, home)
                    dashboard = runpy.run_path(str(PLUGIN / "dashboard_server.py"))
                    self.assertEqual(dashboard["CODEX_HOME"], home)
                    routing.prepare("A", "job", "task", str(project))
                    key, _, cwd, env = model_catalog._configuration("A")
                    self.assertEqual((key[3], cwd, env["CODEX_HOME"]), (home, project, str(home)))
                    routing.choose("A", "codex", "job")
                    self.assertEqual(self.spawn.call_args.kwargs["env"]["CODEX_HOME"], str(home))
                    with routing.connection() as db:
                        job = db.execute("SELECT * FROM jobs").fetchone()
                    self.spawn.return_value.__enter__.return_value.wait.return_value = 0
                    dispatch_worker.run_codex(job, {"events": []}, None)
                    self.assertEqual(self.spawn.call_args.kwargs["env"]["CODEX_HOME"], str(home))
                    self.assertEqual(self.spawn.call_args.kwargs["cwd"], str(project))
        finally:
            os.chdir(original)

    def test_dsh_events_pair_by_call_id_and_preserve_observed_exit(self):
        trace = {"events": []}
        for i in ("a", "b"):
            dispatch_worker.project_event(trace, {"type": "tool_call", "tool": "pwsh", "callId": i,
                                                  "input": {"command": i}}, 1000)
        dispatch_worker.project_event(trace, {"type": "tool_result", "callId": "b", "result": "ok"}, 2000)
        self.assertEqual(trace["events"][0]["phase"], "waiting")
        self.assertIsNone(trace["events"][1]["exit_code"])
        dispatch_worker.project_event(trace, {"type": "tool_result", "callId": "a",
                                              "result": "failed\n[exit code: 17]"}, 9000)
        self.assertEqual(trace["events"][0]["exit_code"], 17)
        self.assertEqual(trace["events"][0]["duration_s"], 8)
        dispatch_worker.project_event(trace, {"type": "tool_call", "tool": "edit", "callId": "edit",
             "input": {"file_path": "a.py", "old_string": "before", "new_string": "after"}}, 9100)
        dispatch_worker.project_event(trace, {"type": "tool_result", "callId": "edit", "result": "ok"}, 9200)
        self.assertIn("+after", trace["events"][-1]["changes"][0]["diff"])
        self.assertEqual(trace["files"][0]["path"], "a.py")


@unittest.skipUnless(shutil.which("git"), "requires Git")
class GitWorkspaceTests(unittest.TestCase):
    def test_staged_module_layout_matches_git_after_add_rename_remove_and_expansion(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                GIT_ALLOW_PROTOCOL="file", ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()
            library, repo = root / "library", root / "parent"
            def commit(path):
                git(path, "add", ".")
                git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
            for path in (library, repo):
                path.mkdir()
                git(path, "init", "-q")
                (path / "entry").write_bytes(b"content")
            commit(library)
            docs = repo / "docs"
            docs.mkdir()
            (docs / "guide").touch()
            for name in ("old", "removed"):
                git(repo, "submodule", "add", "-q", library, "libs/" + name)
            commit(repo)
            git(repo, "mv", "libs/old", "libs/renamed module")
            git(repo, "rm", "-q", "libs/removed")
            git(repo, "submodule", "add", "-q", library, "libs/新模块")
            # git records the staged manifest separately from its working copy.
            with (repo / ".gitmodules").open("ab") as f:
                f.write(b"\n# locally edited manifest\n")
            expected_files = git(repo, "ls-files", "--stage", "-z", "--", "libs", ".gitmodules").stdout
            expected_status = git(repo, "submodule", "status").stdout
            visit = ("submodule", "foreach", "--quiet", 'echo "$sm_path"')
            expected_visited = git(repo, *visit).stdout
            for chat, scope in (("fresh", repo), ("expand", docs), ("subdir", repo / "libs")):
                job = dict(id="test", conversation=chat, executor="codex", cwd=str(scope), mode="write", resume="")
                folder = dispatch_workspace.working_directory(job)
                checkout = folder if scope == repo else folder.parent
                if scope == docs:
                    (folder / "guide").write_bytes(b"worker")
                    dispatch_workspace.working_directory(dict(job, cwd=str(repo / "libs")))
                    self.assertEqual((folder / "guide").read_bytes(), b"worker")
                self.assertEqual(git(checkout, "ls-files", "--stage", "-z", "--", "libs", ".gitmodules").stdout,
                                 expected_files)
                self.assertEqual(git(checkout, "submodule", "status").stdout, expected_status)
                self.assertEqual(git(checkout, *visit).stdout, expected_visited)
                self.assertIn("locally edited manifest", (checkout / ".gitmodules").read_text(encoding="utf-8"))
                self.assertEqual((checkout / "libs/新模块/entry").read_bytes(), b"content")
            self.assertEqual(git(repo, "ls-files", "--stage", "-z", "--", "libs", ".gitmodules").stdout,
                             expected_files)

            # Registering a later submodule must not discard a worker's staged files under that path.
            future = repo / "future"
            future.mkdir()
            (future / "entry").write_bytes(b"base")
            commit(repo)
            job = dict(job, conversation="overlap", cwd=str(docs))
            copy = dispatch_workspace.working_directory(job).parent
            (copy / "future/entry").write_bytes(b"staged by worker")
            git(copy, "add", "future/entry")
            git(repo, "rm", "-rq", "future")
            git(repo, "submodule", "add", "-q", library, "future")
            with self.assertRaisesRegex(ValueError, "已暂存"):
                dispatch_workspace.working_directory(dict(job, cwd=str(repo / "libs")))
            self.assertEqual(git(copy, "show", ":future/entry").stdout, b"staged by worker")

    def test_snapshot_keeps_patch_paths_when_git_hides_prefixes(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            repo = Path(tmp).resolve() / "project"
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "config", "diff.noprefix", "true")
            for directory in (repo, repo / "first", repo / "second"):
                directory.mkdir(exist_ok=True)
                (directory / "note.txt").write_bytes(b"same base\n")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
            for name in ("first", "second"):
                source = repo / name
                (source / "note.txt").write_bytes(name.encode())
                job = dict(id=name, conversation="room", cwd=str(source), mode="write", resume="")
                result = dispatch_workspace.working_directory(job)
                self.assertEqual((result / "note.txt").read_bytes(), name.encode())
                self.assertEqual((result.parent / "note.txt").read_text(), "same base\n")
            self.assertEqual((result.parent / "first/note.txt").read_bytes(), b"first")

    def test_local_submodule_snapshots_and_retry(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                GIT_ALLOW_PROTOCOL="file",
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()
            leaf, library, project = (root / n for n in ("leaf", "library", "project"))
            def commit(directory):
                git(directory, "add", ".")
                git(directory, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
            for repo in (leaf, library, project):
                repo.mkdir()
                git(repo, "init", "-q")
                (repo / "tracked").write_bytes(b"base")
            commit(leaf)
            git(library, "submodule", "add", "-q", leaf, "nested")
            commit(library)
            (project / "docs").mkdir()
            (project / "docs/readme").touch()
            git(project, "submodule", "add", "-q", library, "libs/my module")
            commit(project)
            module = project / "libs/my module"
            (module / "tracked").write_bytes(b"edited locally")
            (module / "new").write_bytes(b"untracked")
            self.assertTrue((module / ".git").is_file())
            job = dict(id="docs", conversation="room", cwd=str(project / "docs"), mode="write", resume="")
            checkout = dispatch_workspace.working_directory(job).parent
            whole = dict(job, id="root", cwd=str(project))
            with self.assertRaisesRegex(ValueError, "nested"):
                dispatch_workspace.working_directory(whole)
            git(module, "submodule", "update", "--init", "nested")
            (module / "nested/tracked").write_bytes(b"nested working edit")
            git(module, "mv", "nested", "renamed nested")
            self.assertEqual(dispatch_workspace.working_directory(whole), checkout)
            copy = checkout / "libs/my module"
            self.assertEqual((copy / "tracked").read_bytes(), b"edited locally")
            self.assertEqual((copy / "new").read_bytes(), b"untracked")
            self.assertEqual((copy / "renamed nested/tracked").read_bytes(), b"nested working edit")
            self.assertEqual(git(checkout, "submodule", "status", "--recursive").stdout,
                             git(project, "submodule", "status", "--recursive").stdout)
            self.assertTrue((copy / ".git").is_dir())
            self.assertFalse(git(copy, "remote").stdout.strip())
            (copy / "tracked").write_bytes(b"worker edit")
            (copy / "new").unlink()
            self.assertEqual(dispatch_workspace.working_directory(whole), checkout)
            self.assertFalse((copy / "new").exists())
            self.assertEqual((copy / "tracked").read_bytes(), b"worker edit")
            self.assertEqual((module / "tracked").read_bytes(), b"edited locally")
            self.assertEqual((module / "new").read_bytes(), b"untracked")

            # Resume directly in an older worktree that has only the empty submodule placeholder.
            legacy = checkout.parent / dispatch_workspace.digest("old\0" + os.path.normcase(str(project)))
            dispatch_workspace.create_checkout(project, legacy)
            self.assertFalse((legacy / "libs/my module/tracked").exists())
            (legacy / "tracked").write_bytes(b"legacy worker edit")
            resumed = dict(whole, conversation="old", executor="codex", resume="native", mode="read-only")
            self.assertEqual(dispatch_workspace.working_directory(resumed, resume_directory=legacy), legacy)
            self.assertEqual((legacy / "libs/my module/tracked").read_bytes(), b"edited locally")
            self.assertEqual((legacy / "tracked").read_bytes(), b"legacy worker edit")
            self.assertEqual(git(legacy, "submodule", "foreach", "--recursive", "--quiet", 'echo "$sm_path"').stdout,
                             git(project, "submodule", "foreach", "--recursive", "--quiet", 'echo "$sm_path"').stdout)

            # A preview that had already copied files must not undo subsequent worker edits during migration.
            with closing(sqlite3.connect(checkout.parent / "worktrees.sqlite")) as db:
                db.execute("DELETE FROM submodule_layouts WHERE target=?", (str(checkout),))
                db.commit()
            (copy / "renamed nested").rename(copy / "archived-by-worker")
            (copy / "renamed nested").mkdir()
            self.assertEqual(dispatch_workspace.working_directory(whole), checkout)
            self.assertFalse((copy / "renamed nested/tracked").exists())
            self.assertEqual((copy / "archived-by-worker/tracked").read_bytes(), b"nested working edit")
            self.assertEqual((copy / "tracked").read_bytes(), b"worker edit")

    def test_promotion_and_sibling_scopes_preserve_source_and_worker_edits(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            repo = Path(tmp).resolve() / "worktrees" / "user-selected" / "project"
            a, b = repo / "a", repo / "b [new]"
            a.mkdir(parents=True)
            b.mkdir()
            for path in (a / "readme", b / "readme", b / "removed", b / "worker-edit"):
                path.write_bytes(b"committed")
            dispatch_workspace.git(repo, "init", "-q")
            dispatch_workspace.git(repo, "add", ".")
            dispatch_workspace.git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                   "commit", "-qm", "init")
            (a / "readme").write_bytes(b"local a")
            (b / "readme").write_bytes(b"local b")
            (b / "new").write_bytes(b"new")
            (b / "removed").unlink()
            (b / "worker-edit").write_bytes(b"source edit")
            job = dict(id="read", conversation="room", executor="dsh", cwd=str(a), mode="read-only", resume="")
            self.assertEqual(dispatch_workspace.working_directory(job), a)
            write = dict(job, id="write", mode="write", resume="native")
            first = dispatch_workspace.working_directory(write, resume_directory=a)
            self.assertNotEqual(first, a)
            self.assertEqual(dispatch_workspace.working_directory(dict(write, executor="codex"), resume_directory=a), first)
            self.assertEqual((first / "readme").read_bytes(), b"local a")
            (first / "readme").write_bytes(b"worker a")
            other = first.parent / b.name
            (other / "worker-edit").write_bytes(b"worker b")
            self.assertFalse((other / "new").exists())
            next_job = dict(job, id="sibling", cwd=str(b), mode="write")
            self.assertEqual(dispatch_workspace.working_directory(next_job), other)
            self.assertEqual((other / "readme").read_bytes(), b"local b")
            self.assertEqual((other / "new").read_bytes(), b"new")
            self.assertFalse((other / "removed").exists())
            self.assertEqual((other / "worker-edit").read_bytes(), b"worker b")
            (other / "new").unlink()
            (repo / "new-at-root").write_bytes(b"root")
            full = dispatch_workspace.working_directory(dict(next_job, cwd=str(repo)))
            self.assertEqual((full / "new-at-root").read_bytes(), b"root")
            self.assertFalse((other / "new").exists())
            self.assertEqual((first / "readme").read_bytes(), b"worker a")
            self.assertEqual((a / "readme").read_bytes(), b"local a")

    def test_pre_upgrade_checkout_keeps_visited_scope_when_opening_parent(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            repo = Path(tmp).resolve() / "source"
            sub = repo / "first"
            sub.mkdir(parents=True)
            (sub / "tracked").write_text("base")
            dispatch_workspace.git(repo, "init", "-q")
            dispatch_workspace.git(repo, "add", ".")
            dispatch_workspace.git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                   "commit", "-qm", "base")
            (sub / "untracked").touch()
            (repo / "next").touch()
            parent = dispatch_workspace.scratch_root() / "worktrees"
            parent.mkdir(parents=True)
            checkout = parent / dispatch_workspace.digest("chat\0" + os.path.normcase(str(repo)))
            dispatch_workspace.create_checkout(repo, checkout, Path("first"))
            (checkout / "first" / "untracked").unlink()
            trace = json.dumps({"workdir": str(checkout / "first")})
            with routing.connection(True) as db:
                db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,status,created,started,updated,trace)
                    VALUES('old','chat','test',?,'write','low','','completed',1,1,1,?)""", (str(sub), trace))
            job = dict(id="next", conversation="chat", mode="write", cwd=str(repo), resume="")
            self.assertEqual(dispatch_workspace.working_directory(job), checkout)
            self.assertTrue((checkout / "next").exists())
            self.assertFalse((checkout / "first" / "untracked").exists())

    def test_copied_asset_link_resolves_to_the_isolated_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "project"
            repo.mkdir()
            (repo / "frames").mkdir()
            (repo / "frames/input").write_bytes(b"frame")
            try:
                (repo / "preview").symlink_to(Path("frames") / "input")
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("Windows requires permission to create symbolic links")
                raise
            self.assertEqual((repo / "preview").resolve(strict=True), repo / "frames/input")
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            copy = repo.parent / "copy"
            dispatch_workspace.copy_project_files(repo, copy, Path("."))
            self.assertTrue((copy / "preview").is_symlink())
            self.assertEqual((copy / "preview").resolve(), copy / "frames/input")

    def test_unborn_project_files_and_empty_folders_are_isolated(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GIT_CONFIG_COUNT="0",
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            repo = Path(tmp) / "未提交项目"
            sub = repo / "子目录"
            sub.mkdir(parents=True)
            (repo / ".gitignore").write_text("ignore.me\n", encoding="utf-8")
            (repo / "ignore.me").touch()
            (sub / "input").write_bytes(b"initial")
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            job = dict(id="one", conversation="test", mode="write", cwd=str(sub), resume="")
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                first, second = pool.map(dispatch_workspace.working_directory, [job, dict(job, id="two")])
            self.assertEqual(first, second)
            self.assertEqual((first / "input").read_bytes(), b"initial")
            self.assertFalse((first.parent / "ignore.me").exists())
            (first / "input").write_bytes(b"edited")
            self.assertEqual((sub / "input").read_bytes(), b"initial")
            self.assertNotEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"]).returncode, 0)
            empty = repo / "新建目录"
            empty.mkdir()
            checkout = dispatch_workspace.working_directory(dict(job, cwd=str(empty)))
            self.assertEqual(checkout, first.parent / empty.name)
            self.assertTrue(checkout.is_dir())

    def test_selected_untracked_subdirectory_of_committed_repo_is_seeded(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            repo = Path(tmp).resolve() / "project"
            repo.mkdir()

            def git(*args):
                subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True)

            git("init", "-q")
            (repo / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
            git("add", ".gitignore")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
            sub = repo / "new [assets]"
            sub.mkdir()
            (sub / "frame.png").write_bytes(b"source")
            (sub / "preview.tmp").touch()
            (repo / "other.txt").touch()
            job = dict(id="one", conversation="test", mode="write", cwd=str(sub), resume="")
            checkout = dispatch_workspace.working_directory(job)
            self.assertEqual((checkout / "frame.png").read_bytes(), b"source")
            self.assertFalse((checkout / "preview.tmp").exists())
            self.assertFalse((checkout.parent / "other.txt").exists())
            (checkout / "frame.png").write_bytes(b"edited")
            followup = dispatch_workspace.working_directory(dict(job, id="two", mode="read-only"))
            self.assertEqual((followup / "frame.png").read_bytes(), b"edited")
            self.assertEqual((sub / "frame.png").read_bytes(), b"source")

    def test_first_write_snapshots_live_files_and_then_keeps_worker_changes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp,
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch"), GIT_CONFIG_COUNT="0"):
            repo = Path(tmp).resolve() / "project"
            repo.mkdir()
            def git(*args):
                return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout
            git("init", "-q")
            (repo / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
            for name in ("staged", "mixed", "removed"):
                (repo / name).write_bytes(b"original")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
            (repo / "staged").write_bytes(b"staged")
            (repo / "mixed").write_bytes(b"index")
            git("add", "staged", "mixed")
            (repo / "mixed").write_bytes(b"working directory")
            (repo / "removed").unlink()
            (repo / "素材.bin").write_bytes(bytes(range(256)))
            (repo / "private.tmp").touch()
            original_status = git("status", "--porcelain=v1", "-z")
            job = dict(id="task", conversation="same", cwd=str(repo), mode="read-only", resume="")
            self.assertEqual(dispatch_workspace.working_directory(job), repo)
            snapshot = dispatch_workspace.working_directory(dict(job, mode="write"))
            self.assertNotEqual(snapshot, repo)
            for name in ("staged", "mixed", "素材.bin"):
                self.assertEqual((snapshot / name).read_bytes(), (repo / name).read_bytes())
            self.assertFalse((snapshot / "removed").exists())
            self.assertFalse((snapshot / "private.tmp").exists())
            (snapshot / "mixed").write_bytes(b"worker")
            self.assertEqual((dispatch_workspace.working_directory(job) / "mixed").read_bytes(), b"worker")
            self.assertEqual(git("status", "--porcelain=v1", "-z"), original_status)

    def test_concurrent_checkout_preparation_and_followup_read_share_checkout(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            repo = Path(tmp) / "repo"
            sub = repo / "src"
            sub.mkdir(parents=True)
            (sub / "tracked").touch()
            for args in (["init", "-q"], ["add", "."],
                         ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init"]):
                init = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
                self.assertEqual(init.returncode, 0, init.stderr.decode("utf8", "replace"))
            job = dict(id="one", conversation="same", mode="write", cwd=str(sub), resume="")
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                first, second = pool.map(dispatch_workspace.working_directory, [job, dict(job, id="two")])
            self.assertEqual(first, second)
            self.assertNotEqual(first, sub)
            (first / "result.txt").touch()
            self.assertTrue((dispatch_workspace.working_directory(dict(job, mode="read-only")) / "result.txt").is_file())
            self.assertFalse((sub / "result.txt").exists())

    def test_sparse_cone_submodule_inherits_worktree_config_and_local_changes(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                GIT_ALLOW_PROTOCOL="file", ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()
            upstream, parent = root / "upstream", root / "parent"
            upstream.mkdir()
            git(upstream, "init", "-q")
            blob = git(upstream, "hash-object", "-w", "--stdin", input_data=b"base\n").stdout.strip().decode("ascii")
            excl_tree = git(upstream, "mktree", "-z", input_data=f"100644 blob {blob}\tbad:file.log\x00".encode("ascii")).stdout.strip().decode("ascii")
            keep_tree = git(upstream, "mktree", "-z", input_data=(
                f"100644 blob {blob}\tkeep.txt\x00100644 blob {blob}\tdel.txt\x00"
            ).encode("ascii")).stdout.strip().decode("ascii")
            root_tree = git(upstream, "mktree", "-z", input_data=(
                f"100644 blob {blob}\tREADME.md\x00"
                f"040000 tree {keep_tree}\tbenchmarks\x00"
                f"040000 tree {excl_tree}\tprototype\x00"
            ).encode("ascii")).stdout.strip().decode("ascii")
            rev = git(upstream, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                      "commit-tree", root_tree, input_data=b"base\n").stdout.strip().decode("ascii")
            git(upstream, "update-ref", "refs/heads/main", rev)
            git(upstream, "symbolic-ref", "HEAD", "refs/heads/main")

            parent.mkdir()
            git(parent, "init", "-q")
            (parent / ".gitmodules").write_text(
                f'[submodule "testcases/CirFix"]\n\tpath = testcases/CirFix\n\turl = {upstream.as_uri()}\n',
                encoding="utf-8",
            )
            git(parent, "add", ".gitmodules")
            git(parent, "update-index", "--add", "--cacheinfo", f"160000,{rev},testcases/CirFix")
            git(parent, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")

            module_git = parent / ".git/modules/testcases/CirFix"
            module_git.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "-q", "--bare", str(upstream), str(module_git)], check=True, capture_output=True)
            git(module_git, "config", "--bool", "core.bare", "false")
            module = parent / "testcases/CirFix"
            module.mkdir(parents=True)
            (module / ".git").write_text("gitdir: ../../.git/modules/testcases/CirFix\n", encoding="utf-8")
            git(module, "config", "core.worktree", "../../../../testcases/CirFix")
            git(module, "sparse-checkout", "set", "--cone", "--sparse-index", "benchmarks")
            git(module, "checkout", "-q", rev)
            git(parent, "submodule", "init", "testcases/CirFix")

            (module / "benchmarks/keep.txt").write_bytes(b"edited")
            (module / "benchmarks/del.txt").unlink()
            (module / "benchmarks/new.txt").write_bytes(b"untracked")

            job = dict(id="sparse-sub", conversation="room", executor="codex", cwd=str(parent), mode="write", resume="")
            checkout = dispatch_workspace.working_directory(job)
            copy = checkout / "testcases/CirFix"
            self.assertFalse((copy / "prototype").exists())
            self.assertEqual((copy / "benchmarks/keep.txt").read_bytes(), b"edited")
            self.assertFalse((copy / "benchmarks/del.txt").exists())
            self.assertEqual((copy / "benchmarks/new.txt").read_bytes(), b"untracked")
            self.assertEqual(git(copy, "sparse-checkout", "list").stdout, git(module, "sparse-checkout", "list").stdout)
            self.assertEqual(git(copy, "status", "--porcelain=v1", "-z").stdout,
                             git(module, "status", "--porcelain=v1", "-z").stdout)
            self.assertIn(b"S prototype/\x00", git(copy, "ls-files", "--sparse", "-t", "-z").stdout)

    def test_sparse_nocone_and_legacy_submodules_keep_skip_worktree_status(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                GIT_ALLOW_PROTOCOL="file", ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()
            upstream, parent = root / "upstream", root / "parent"
            upstream.mkdir()
            git(upstream, "init", "-q")
            for rel in ("README.md", "included/keep.txt", "included/del.txt", "excluded/secret.txt"):
                p = upstream / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(rel, encoding="utf-8")
            git(upstream, "add", ".")
            git(upstream, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
            rev = git(upstream, "rev-parse", "HEAD").stdout.decode("ascii").strip()

            parent.mkdir()
            git(parent, "init", "-q")
            git(parent, "submodule", "add", "-q", str(upstream), "mods/nocone")
            git(parent, "submodule", "add", "-q", str(upstream), "mods/cone_no_si")
            git(parent, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "parent")

            nocone = parent / "mods/nocone"
            git(nocone, "sparse-checkout", "set", "--no-cone", "/README.md", "/included/")
            (nocone / "included/keep.txt").write_bytes(b"staged-and-local")
            git(nocone, "add", "included/keep.txt")
            (nocone / "included/del.txt").unlink()
            (nocone / "included/new.txt").write_bytes(b"untracked")

            cone_no_si = parent / "mods/cone_no_si"
            git(cone_no_si, "config", "core.sparseCheckout", "true")
            git(cone_no_si, "config", "core.sparseCheckoutCone", "true")
            sparse_file = cone_no_si / git(cone_no_si, "rev-parse", "--git-path", "info/sparse-checkout").stdout.decode().strip()
            sparse_file.parent.mkdir(parents=True, exist_ok=True)
            sparse_file.write_text("/*\n!/*/\n/included/\n", encoding="utf-8")
            git(cone_no_si, "read-tree", "-mu", rev)

            job = dict(id="nocone", conversation="room", executor="codex", cwd=str(parent), mode="write", resume="")
            checkout = dispatch_workspace.working_directory(job)
            for name in ("mods/nocone", "mods/cone_no_si"):
                copy = checkout / name
                self.assertFalse((copy / "excluded").exists())
                self.assertIn(b"S excluded/secret.txt\x00", git(copy, "ls-files", "-t", "-z").stdout)
            copy_nc = checkout / "mods/nocone"
            self.assertEqual((copy_nc / "included/keep.txt").read_bytes(), b"staged-and-local")
            self.assertFalse((copy_nc / "included/del.txt").exists())
            self.assertEqual((copy_nc / "included/new.txt").read_bytes(), b"untracked")
            self.assertNotIn(b"excluded/secret.txt", git(copy_nc, "status", "--porcelain=v1", "-z").stdout)
            self.assertEqual(git(checkout / "mods/cone_no_si", "status", "--porcelain=v1", "-z").stdout, b"")

    def test_nested_sparse_submodules_and_excluded_gitlinks(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                GIT_ALLOW_PROTOCOL="file", ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()
            leaf_sparse, leaf_excl, wrapper, parent = (root / n for n in ("leaf_sparse", "leaf_excl", "wrapper", "parent"))

            # Inner sparse repo containing an NTFS-invalid path in its excluded tree.
            leaf_sparse.mkdir()
            git(leaf_sparse, "init", "-q")
            blob = git(leaf_sparse, "hash-object", "-w", "--stdin", input_data=b"leaf").stdout.strip().decode("ascii")
            bad_tree = git(leaf_sparse, "mktree", "-z", input_data=f"100644 blob {blob}\tbad:leaf.log\x00".encode("ascii")).stdout.strip().decode("ascii")
            good_tree = git(leaf_sparse, "mktree", "-z", input_data=f"100644 blob {blob}\tcode.v\x00".encode("ascii")).stdout.strip().decode("ascii")
            leaf_root = git(leaf_sparse, "mktree", "-z", input_data=(
                f"040000 tree {bad_tree}\tignored_dir\x00"
                f"040000 tree {good_tree}\tsrc\x00"
            ).encode("ascii")).stdout.strip().decode("ascii")
            leaf_rev = git(leaf_sparse, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "commit-tree", leaf_root, input_data=b"leaf\n").stdout.strip().decode("ascii")
            git(leaf_sparse, "update-ref", "refs/heads/main", leaf_rev)
            git(leaf_sparse, "symbolic-ref", "HEAD", "refs/heads/main")

            leaf_excl.mkdir()
            git(leaf_excl, "init", "-q")
            (leaf_excl / "excl.txt").write_bytes(b"excl")
            git(leaf_excl, "add", ".")
            git(leaf_excl, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "excl")

            # Wrapper has one nested submodule inside its included tree and one inside its sparse-excluded tree.
            wrapper.mkdir()
            git(wrapper, "init", "-q")
            (wrapper / "included").mkdir()
            (wrapper / "included/app.txt").write_bytes(b"app")
            git(wrapper, "add", "included/app.txt")
            git(wrapper, "submodule", "add", "-q", str(leaf_excl), "excluded_pkg/child_b")
            (wrapper / ".gitmodules").write_text(
                f'[submodule "excluded_pkg/child_b"]\n\tpath = excluded_pkg/child_b\n\turl = {leaf_excl.as_uri()}\n'
                f'[submodule "included/child_a"]\n\tpath = included/child_a\n\turl = {leaf_sparse.as_uri()}\n',
                encoding="utf-8",
            )
            git(wrapper, "add", ".gitmodules")
            git(wrapper, "update-index", "--add", "--cacheinfo", f"160000,{leaf_rev},included/child_a")
            git(wrapper, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "wrapper")

            parent.mkdir()
            git(parent, "init", "-q")
            (parent / "docs").mkdir()
            (parent / "docs/note.txt").write_bytes(b"note")
            git(parent, "add", "docs")
            git(parent, "submodule", "add", "-q", str(wrapper), "libs/wrapper")
            git(parent, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "parent")

            mod_wrapper = parent / "libs/wrapper"
            git(mod_wrapper, "sparse-checkout", "set", "--cone", "--sparse-index", "included")
            child_a_git = parent / ".git/modules/libs/wrapper/modules/included/child_a"
            child_a_git.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "-q", "--bare", str(leaf_sparse), str(child_a_git)], check=True, capture_output=True)
            git(child_a_git, "config", "--bool", "core.bare", "false")
            child_a = mod_wrapper / "included/child_a"
            child_a.mkdir(parents=True, exist_ok=True)
            (child_a / ".git").write_text(f"gitdir: {Path(os.path.relpath(child_a_git, child_a)).as_posix()}\n", encoding="utf-8")
            git(child_a, "config", "core.worktree", Path(os.path.relpath(child_a, child_a_git)).as_posix())
            git(child_a, "sparse-checkout", "set", "--cone", "--sparse-index", "src")
            git(child_a, "checkout", "-q", leaf_rev)
            git(mod_wrapper, "submodule", "init", "included/child_a")

            job = dict(id="nested", conversation="room", executor="codex", cwd=str(parent), mode="write", resume="")
            checkout = dispatch_workspace.working_directory(job)
            wrapper_copy = checkout / "libs/wrapper"
            self.assertFalse((wrapper_copy / "excluded_pkg").exists())
            self.assertEqual((wrapper_copy / "included/child_a/src/code.v").read_bytes(), b"leaf")
            self.assertFalse((wrapper_copy / "included/child_a/ignored_dir").exists())
            self.assertIn(b"S excluded_pkg/\x00", git(wrapper_copy, "ls-files", "--sparse", "-t", "-z").stdout)
            self.assertEqual(git(wrapper_copy, "status", "--porcelain=v1", "-z").stdout,
                             git(mod_wrapper, "status", "--porcelain=v1", "-z").stdout)
            # Re-running working_directory (e.g., expanding scope or second dispatch) must keep excluded gitlink intact.
            self.assertEqual(dispatch_workspace.working_directory(dict(job, id="two")), checkout)
            self.assertIn(b"S excluded_pkg/\x00", git(wrapper_copy, "ls-files", "--sparse", "-t", "-z").stdout)
            self.assertEqual(git(wrapper_copy, "status", "--porcelain=v1", "-z").stdout,
                             git(mod_wrapper, "status", "--porcelain=v1", "-z").stdout)

    def test_sparse_main_repo_preserves_excluded_gitlink_across_sparsity_changes(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                GIT_ALLOW_PROTOCOL="file", ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()
            leaf, repo = root / "leaf", root / "repo"
            leaf.mkdir()
            git(leaf, "init", "-q")
            (leaf / "item.txt").write_bytes(b"v1")
            git(leaf, "add", ".")
            git(leaf, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "v1")

            repo_src = root / "repo_src"
            repo_src.mkdir()
            git(repo_src, "init", "-q")
            for name in ("app/main.txt", "docs/readme.md"):
                p = repo_src / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(name, encoding="utf-8")
            git(repo_src, "add", ".")
            git(repo_src, "submodule", "add", "-q", str(leaf), "excluded_pkg/child")
            git(repo_src, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
            (leaf / "item.txt").write_bytes(b"v2")
            git(leaf, "add", ".")
            git(leaf, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "v2")
            v2 = git(leaf, "rev-parse", "HEAD").stdout.decode("ascii").strip()

            subprocess.run(["git", "clone", "-q", "--no-checkout", str(repo_src), str(repo)], check=True, capture_output=True)
            git(repo, "sparse-checkout", "set", "--cone", "--sparse-index", "app")
            git(repo, "checkout", "-q")
            self.assertIn(b"S excluded_pkg/\x00", git(repo, "ls-files", "--sparse", "-t", "-z").stdout)

            job = dict(id="one", conversation="room", executor="codex", cwd=str(repo / "app"), mode="write", resume="")
            checkout = dispatch_workspace.working_directory(job).parent
            # Worker expands checkout and advances the submodule commit locally.
            git(checkout, "sparse-checkout", "disable")
            git(checkout, "submodule", "update", "--init", "excluded_pkg/child")
            git(checkout, "update-index", "--cacheinfo", f"160000,{v2},excluded_pkg/child")
            # Source repo widens sparse-checkout without modifying the submodule commit.
            git(repo, "sparse-checkout", "add", "excluded_pkg")

            second = dispatch_workspace.working_directory(dict(job, id="two", cwd=str(repo)))
            self.assertEqual(second, checkout)
            self.assertIn(f"160000 {v2} 0\texcluded_pkg/child".encode("ascii"),
                          git(checkout, "ls-files", "--stage", "-z", "--", "excluded_pkg/child").stdout)

    def test_sparse_growth_keeps_other_directories_pending_and_initializes_new_gitlinks(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                GIT_ALLOW_PROTOCOL="file", ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()
            repo, lib = root / "repo", root / "lib"
            for folder in (lib, repo):
                folder.mkdir()
                git(folder, "init", "-q")
                for name in ("app", "docs", "tools"):
                    (folder / name).mkdir()
                    (folder / name / "file").write_bytes(b"base")
                if folder == repo:
                    git(repo, "submodule", "add", "-q", lib, "tools/lib")
                git(folder, "add", ".")
                git(folder, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
            git(repo, "submodule", "deinit", "-f", "tools/lib")
            git(repo, "sparse-checkout", "set", "--cone", "--sparse-index", "app")
            job = dict(id="first", conversation="room", executor="codex", cwd=str(repo), mode="write", resume="")
            checkout = dispatch_workspace.working_directory(job)
            git(repo, "sparse-checkout", "add", "docs", "tools")
            git(repo, "submodule", "update", "--init", "tools/lib")
            (repo / "tools/file").write_bytes(b"local tools")
            (repo / "tools/lib/app/file").write_bytes(b"local module")
            docs = dispatch_workspace.working_directory(dict(job, id="second", cwd=str(repo / "docs")))
            self.assertEqual((docs / "file").read_bytes(), b"base")
            self.assertFalse((checkout / "tools/file").exists())
            tools = dispatch_workspace.working_directory(dict(job, id="third", cwd=str(repo / "tools")))
            self.assertEqual((tools / "file").read_bytes(), b"local tools")
            self.assertEqual((tools / "lib/app/file").read_bytes(), b"local module")
            self.assertEqual(git(tools / "lib", "remote").stdout, b"")

    def test_sparse_scope_growth_in_reused_checkout(self):
        git = dispatch_workspace.git
        for cone, initial in ((True, "app"), (False, "."), (True, ".")):
            with self.subTest(cone=cone, initial=initial), tempfile.TemporaryDirectory() as tmp, patch.dict(
                    os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0", ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
                repo = Path(tmp).resolve() / "project"
                for rel in ("app/code", "app/deleted", "docs/guide", "docs/staged", "docs/removed",
                            "docs/worker", "docs/nested/指南 [1].txt", "docs/gone", "private/secret"):
                    p = repo / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"base")
                git(repo, "init", "-q")
                git(repo, "add", ".")
                git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
                options = ("--cone", "--sparse-index", "app") if cone else ("--no-cone", "/app/")
                git(repo, "sparse-checkout", "set", *options)
                job = dict(id="first", conversation="same", executor="codex", cwd=str(repo / initial),
                           mode="write", resume="")
                output = dispatch_workspace.working_directory(job)
                checkout = output.parent if initial == "app" else output
                self.assertFalse((checkout / "docs").exists())
                (checkout / "app/code").write_bytes(b"staged by worker")
                git(checkout, "add", "app/code")
                (checkout / "app/code").write_bytes(b"worker")
                (checkout / "app/deleted").unlink()
                (checkout / "docs").mkdir()
                (checkout / "docs/worker").write_bytes(b"worker")
                git(repo, "sparse-checkout", "add", "docs" if cone else "/docs/")
                (repo / "docs/staged").write_bytes(b"source")
                git(repo, "add", "docs/staged")
                (repo / "docs/removed").unlink()
                git(repo, "rm", "-q", "docs/gone")
                (repo / "docs/new").write_bytes(b"new")
                (repo / "docs/worker").write_bytes(b"source")
                before = git(repo, "status", "--porcelain", "-z").stdout
                second = dict(job, id="second", cwd=str(repo / "docs"))
                docs = dispatch_workspace.working_directory(second)
                self.assertEqual(docs, checkout / "docs")
                self.assertEqual((docs / "guide").read_bytes(), b"base")
                self.assertEqual((docs / "nested/指南 [1].txt").read_bytes(), b"base")
                self.assertEqual((docs / "staged").read_bytes(), b"source")
                self.assertEqual((docs / "new").read_bytes(), b"new")
                self.assertFalse((docs / "removed").exists())
                self.assertFalse((docs / "gone").exists())
                self.assertEqual((docs / "worker").read_bytes(), b"worker")
                self.assertFalse((checkout / "private/secret").exists())
                self.assertEqual((checkout / "app/code").read_bytes(), b"worker")
                self.assertEqual(git(checkout, "show", ":app/code").stdout, b"staged by worker")
                self.assertFalse((checkout / "app/deleted").exists())
                self.assertIn(b"H docs/guide\0", git(checkout, "ls-files", "-t", "-z").stdout)
                (docs / "guide").unlink()
                (docs / "new").unlink()
                self.assertEqual(dispatch_workspace.working_directory(second), docs)
                self.assertFalse((docs / "guide").exists())
                self.assertFalse((docs / "new").exists())
                self.assertEqual(git(repo, "status", "--porcelain", "-z").stdout, before)
                if cone and initial == ".":
                    git(repo, "sparse-checkout", "disable")
                    (repo / "private/secret").write_bytes(b"full source")
                    full = dispatch_workspace.working_directory(dict(job, id="full", cwd=str(repo)))
                    self.assertEqual(full, checkout)
                    self.assertEqual((full / "private/secret").read_bytes(), b"full source")
                    self.assertFalse((docs / "guide").exists())
                    self.assertFalse((docs / "new").exists())
                    self.assertEqual((full / "app/code").read_bytes(), b"worker")
                    self.assertEqual(git(full, "show", ":app/code").stdout, b"staged by worker")

    def test_sparse_main_repo_create_and_extend_checkout(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()

            # 1. Cone + sparse-index main repo with NTFS-invalid path in excluded dir.
            cone_repo = root / "cone_repo"
            cone_repo.mkdir()
            git(cone_repo, "init", "-q")
            blob = git(cone_repo, "hash-object", "-w", "--stdin", input_data=b"base").stdout.strip().decode("ascii")
            bad_tree = git(cone_repo, "mktree", "-z", input_data=f"100644 blob {blob}\tbad:file.log\x00".encode("ascii")).stdout.strip().decode("ascii")
            bench_tree = git(cone_repo, "mktree", "-z", input_data=(
                f"100644 blob {blob}\tkeep.txt\x00100644 blob {blob}\tdel.txt\x00"
            ).encode("ascii")).stdout.strip().decode("ascii")
            docs_tree = git(cone_repo, "mktree", "-z", input_data=f"100644 blob {blob}\tguide.md\x00".encode("ascii")).stdout.strip().decode("ascii")
            root_tree = git(cone_repo, "mktree", "-z", input_data=(
                f"100644 blob {blob}\tREADME.md\x00"
                f"040000 tree {bench_tree}\tbenchmarks\x00"
                f"040000 tree {docs_tree}\tdocs\x00"
                f"040000 tree {bad_tree}\tprototype\x00"
            ).encode("ascii")).stdout.strip().decode("ascii")
            rev = git(cone_repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                      "commit-tree", root_tree, input_data=b"base").stdout.strip().decode("ascii")
            git(cone_repo, "update-ref", "refs/heads/main", rev)
            git(cone_repo, "symbolic-ref", "HEAD", "refs/heads/main")
            git(cone_repo, "sparse-checkout", "set", "--cone", "--sparse-index", "benchmarks", "docs")
            git(cone_repo, "read-tree", "-mu", "HEAD")
            (cone_repo / "benchmarks/keep.txt").write_bytes(b"source-edit")
            (cone_repo / "benchmarks/del.txt").unlink()
            (cone_repo / "docs/new.txt").write_bytes(b"new-doc")

            job = dict(id="bench", conversation="main-sparse", executor="codex",
                       cwd=str(cone_repo / "benchmarks"), mode="write", resume="")
            bench_out = dispatch_workspace.working_directory(job)
            checkout = bench_out.parent
            self.assertFalse((checkout / "prototype").exists())
            self.assertEqual((bench_out / "keep.txt").read_bytes(), b"source-edit")
            self.assertFalse((bench_out / "del.txt").exists())
            self.assertIn(b"S prototype/\x00", git(checkout, "ls-files", "--sparse", "-t", "-z").stdout)
            (bench_out / "keep.txt").write_bytes(b"worker-edit")

            docs_out = dispatch_workspace.working_directory(dict(job, id="docs", cwd=str(cone_repo / "docs")))
            self.assertEqual(docs_out, checkout / "docs")
            self.assertEqual((bench_out / "keep.txt").read_bytes(), b"worker-edit")
            self.assertEqual((docs_out / "new.txt").read_bytes(), b"new-doc")
            full_out = dispatch_workspace.working_directory(dict(job, id="root", cwd=str(cone_repo)))
            self.assertEqual(full_out, checkout)
            self.assertFalse((checkout / "prototype").exists())
            self.assertEqual((bench_out / "keep.txt").read_bytes(), b"worker-edit")

            # 2. Legacy non-worktreeConfig no-cone sparse repo must not mutate shared repo config.
            legacy = root / "legacy_nocone"
            legacy.mkdir()
            git(legacy, "init", "-q")
            for rel in ("included/a.txt", "excluded/secret.txt"):
                p = legacy / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(rel, encoding="utf-8")
            git(legacy, "add", ".")
            git(legacy, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
            git(legacy, "config", "core.sparseCheckout", "true")
            legacy_patterns = legacy / ".git/info/sparse-checkout"
            legacy_patterns.parent.mkdir(parents=True, exist_ok=True)
            legacy_patterns.write_text("/included/\n", encoding="utf-8")
            git(legacy, "read-tree", "-mu", "HEAD")

            leg_out = dispatch_workspace.working_directory(
                dict(id="leg", conversation="legacy-sparse", executor="codex", cwd=str(legacy / "included"), mode="write", resume=""))
            leg_checkout = leg_out.parent
            self.assertFalse((leg_checkout / "excluded").exists())
            self.assertIn(b"S excluded/secret.txt\x00", git(leg_checkout, "ls-files", "-t", "-z").stdout)
            self.assertEqual(git(leg_checkout, "status", "--porcelain=v1", "-z").stdout, b"")
            self.assertEqual(git(legacy, "config", "--get", "extensions.worktreeConfig", check=False).returncode, 1)

            # 3. Unborn main repo with sparse-checkout rules retains its sparse configuration.
            unborn = root / "unborn_sparse"
            unborn.mkdir()
            git(unborn, "init", "-q")
            git(unborn, "sparse-checkout", "set", "--cone", "--sparse-index", "included")
            (unborn / "included").mkdir()
            (unborn / "included/draft.txt").write_bytes(b"draft")
            unborn_out = dispatch_workspace.working_directory(
                dict(id="unborn", conversation="unborn-sparse", executor="codex", cwd=str(unborn / "included"), mode="write", resume=""))
            self.assertEqual((unborn_out / "draft.txt").read_bytes(), b"draft")
            self.assertEqual(git(unborn_out.parent, "sparse-checkout", "list").stdout,
                             git(unborn, "sparse-checkout", "list").stdout)

    def test_sparse_nocone_with_ntfs_invalid_excluded_path_and_safety_guard(self):
        git = dispatch_workspace.git
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp, GIT_CONFIG_COUNT="0",
                GIT_ALLOW_PROTOCOL="file", ANTIGRAVITY_SCRATCH_DIR=str(Path(tmp) / "scratch")):
            root = Path(tmp).resolve()
            upstream, parent = root / "upstream", root / "parent"
            upstream.mkdir()
            git(upstream, "init", "-q")
            blob = git(upstream, "hash-object", "-w", "--stdin", input_data=b"ok").stdout.strip().decode("ascii")
            amber = git(upstream, "mktree", "-z",
                        input_data=f"100644 blob {blob}\trepair_2020-08-31-14:39:42.log\x00".encode("ascii")).stdout.strip().decode("ascii")
            logs = git(upstream, "mktree", "-z", input_data=f"040000 tree {amber}\tamber\x00".encode("ascii")).stdout.strip().decode("ascii")
            proto = git(upstream, "mktree", "-z", input_data=f"040000 tree {logs}\trepair_logs\x00".encode("ascii")).stdout.strip().decode("ascii")
            bench = git(upstream, "mktree", "-z", input_data=f"100644 blob {blob}\tkeep.txt\x00".encode("ascii")).stdout.strip().decode("ascii")
            root_tree = git(upstream, "mktree", "-z", input_data=(
                f"100644 blob {blob}\tLICENSE\x00"
                f"040000 tree {bench}\tbenchmarks\x00"
                f"040000 tree {proto}\tprototype\x00"
            ).encode("ascii")).stdout.strip().decode("ascii")
            rev = git(upstream, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                      "commit-tree", root_tree, input_data=b"base").stdout.strip().decode("ascii")
            git(upstream, "update-ref", "refs/heads/master", rev)
            git(upstream, "symbolic-ref", "HEAD", "refs/heads/master")

            def attach_sparse_module(name, cone):
                mod_git = parent / ".git/modules" / name
                mod_git.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "clone", "-q", "--bare", str(upstream), str(mod_git)], check=True, capture_output=True)
                git(mod_git, "config", "--bool", "core.bare", "false")
                mod_dir = parent / name
                mod_dir.mkdir(parents=True, exist_ok=True)
                rel_gitdir = Path(os.path.relpath(mod_git, mod_dir)).as_posix()
                (mod_dir / ".git").write_text(f"gitdir: {rel_gitdir}\n", encoding="utf-8")
                git(mod_dir, "config", "core.worktree", Path(os.path.relpath(mod_dir, mod_git)).as_posix())
                git(mod_dir, "config", "extensions.worktreeConfig", "true")
                git(mod_dir, "config", "--worktree", "core.sparseCheckout", "true")
                git(mod_dir, "config", "--worktree", "core.sparseCheckoutCone", cone)
                sp = mod_dir / git(mod_dir, "rev-parse", "--git-path", "info/sparse-checkout").stdout.decode().strip()
                sp.parent.mkdir(parents=True, exist_ok=True)
                sp.write_text("/*\n!/*/\n/benchmarks/\n", encoding="utf-8")
                git(mod_dir, "-c", "core.protectNTFS=false", "read-tree", "-m", rev)
                git(mod_dir, "-c", "core.protectNTFS=false", "sparse-checkout", "reapply")
                git(mod_dir, "checkout-index", "-a")
                return mod_dir

            parent.mkdir()
            git(parent, "init", "-q")
            (parent / ".gitmodules").write_text(
                f'[submodule "testcases/CirFix"]\n\tpath = testcases/CirFix\n\turl = {upstream.as_uri()}\n'
                f'[submodule "testcases/CirFixCone"]\n\tpath = testcases/CirFixCone\n\turl = {upstream.as_uri()}\n',
                encoding="utf-8",
            )
            git(parent, "add", ".gitmodules")
            git(parent, "update-index", "--add", "--cacheinfo", f"160000,{rev},testcases/CirFix")
            git(parent, "update-index", "--add", "--cacheinfo", f"160000,{rev},testcases/CirFixCone")
            git(parent, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "parent")

            mod_nocone = attach_sparse_module("testcases/CirFix", "false")
            mod_cone_nosi = attach_sparse_module("testcases/CirFixCone", "true")
            git(parent, "submodule", "init", "testcases/CirFix", "testcases/CirFixCone")
            (mod_nocone / "benchmarks/keep.txt").write_bytes(b"edited")

            job = dict(id="nocone-ntfs", conversation="room-ntfs", executor="codex", cwd=str(parent), mode="write", resume="")
            checkout = dispatch_workspace.working_directory(job)
            for name in ("testcases/CirFix", "testcases/CirFixCone"):
                copy = checkout / name
                self.assertFalse((copy / "prototype").exists())
                self.assertTrue((copy / "LICENSE").is_file())
                self.assertIn(b"S prototype/repair_logs/amber/repair_2020-08-31-14:39:42.log\x00",
                              git(copy, "ls-files", "-t", "-z").stdout)
            self.assertEqual((checkout / "testcases/CirFix/benchmarks/keep.txt").read_bytes(), b"edited")
            self.assertEqual(git(checkout / "testcases/CirFix", "status", "--porcelain=v1", "-z").stdout,
                             git(mod_nocone, "status", "--porcelain=v1", "-z").stdout)
            self.assertEqual(git(checkout / "testcases/CirFixCone", "status", "--porcelain=v1", "-z").stdout, b"")

            # A no-cone sparse main repo with excluded NTFS-invalid paths must also succeed.
            main_nocone = root / "main_nocone"
            subprocess.run(["git", "clone", "-q", "--no-checkout", str(upstream), str(main_nocone)], check=True, capture_output=True)
            git(main_nocone, "config", "core.sparseCheckout", "true")
            git(main_nocone, "config", "core.sparseCheckoutCone", "false")
            main_sp = main_nocone / git(main_nocone, "rev-parse", "--git-path", "info/sparse-checkout").stdout.decode().strip()
            main_sp.parent.mkdir(parents=True, exist_ok=True)
            main_sp.write_text("/*\n!/*/\n/benchmarks/\n", encoding="utf-8")
            git(main_nocone, "-c", "core.protectNTFS=false", "read-tree", "-m", rev)
            git(main_nocone, "-c", "core.protectNTFS=false", "sparse-checkout", "reapply")
            git(main_nocone, "checkout-index", "-a")

            main_out = dispatch_workspace.working_directory(
                dict(id="main-nc", conversation="main-nc", executor="codex", cwd=str(main_nocone), mode="write", resume=""))
            self.assertFalse((main_out / "prototype").exists())
            self.assertTrue((main_out / "benchmarks/keep.txt").is_file())
            self.assertEqual(git(main_out, "status", "--porcelain=v1", "-z").stdout, b"")

            # NTFS protection must still reject invalid paths that are NOT excluded by sparse rules.
            if os.name == "nt":
                bad_bench = git(upstream, "mktree", "-z",
                                input_data=f"100644 blob {blob}\tbad:included.log\x00".encode("ascii")).stdout.strip().decode("ascii")
                bad_root = git(upstream, "mktree", "-z", input_data=(
                    f"040000 tree {bad_bench}\tbenchmarks\x00040000 tree {proto}\tprototype\x00"
                ).encode("ascii")).stdout.strip().decode("ascii")
                bad_rev = git(upstream, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                              "commit-tree", bad_root, input_data=b"bad").stdout.strip().decode("ascii")
                bad_repo = root / "bad_included"
                subprocess.run(["git", "clone", "-q", "--no-checkout", str(upstream), str(bad_repo)], check=True, capture_output=True)
                git(bad_repo, "update-ref", "--no-deref", "HEAD", bad_rev)
                git(bad_repo, "config", "core.sparseCheckout", "true")
                git(bad_repo, "config", "core.sparseCheckoutCone", "false")
                bad_sp = bad_repo / git(bad_repo, "rev-parse", "--git-path", "info/sparse-checkout").stdout.decode().strip()
                bad_sp.parent.mkdir(parents=True, exist_ok=True)
                bad_sp.write_text("/*\n!/*/\n/benchmarks/\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    dispatch_workspace.working_directory(
                        dict(id="bad-inc", conversation="bad-inc", executor="codex", cwd=str(bad_repo), mode="write", resume=""))

                # Submodule safety guard: non-excluded GIT~1 alias must also be rejected.
                git1_bench = git(upstream, "mktree", "-z",
                                 input_data=f"100644 blob {blob}\tGIT~1\x00".encode("ascii")).stdout.strip().decode("ascii")
                git1_root = git(upstream, "mktree", "-z", input_data=(
                    f"040000 tree {git1_bench}\tbenchmarks\x00040000 tree {proto}\tprototype\x00"
                ).encode("ascii")).stdout.strip().decode("ascii")
                git1_rev = git(upstream, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "commit-tree", git1_root, input_data=b"git1").stdout.strip().decode("ascii")
                bad_parent = root / "bad_sub_parent"
                bad_parent.mkdir()
                git(bad_parent, "init", "-q")
                (bad_parent / ".gitmodules").write_text(
                    f'[submodule "mod"]\n\tpath = mod\n\turl = {upstream.as_uri()}\n', encoding="utf-8")
                git(bad_parent, "add", ".gitmodules")
                git(bad_parent, "update-index", "--add", "--cacheinfo", f"160000,{git1_rev},mod")
                git(bad_parent, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "bad sub")
                mod_git = bad_parent / ".git/modules/mod"
                mod_git.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "clone", "-q", "--bare", str(upstream), str(mod_git)], check=True, capture_output=True)
                git(mod_git, "config", "--bool", "core.bare", "false")
                bad_mod = bad_parent / "mod"
                bad_mod.mkdir()
                (bad_mod / ".git").write_text("gitdir: ../.git/modules/mod\n", encoding="utf-8")
                git(bad_mod, "config", "core.worktree", "../../../mod")
                git(bad_mod, "update-ref", "--no-deref", "HEAD", git1_rev)
                git(bad_mod, "config", "core.sparseCheckout", "true")
                bad_mod_sp = bad_mod / git(bad_mod, "rev-parse", "--git-path", "info/sparse-checkout").stdout.decode().strip()
                bad_mod_sp.parent.mkdir(parents=True, exist_ok=True)
                bad_mod_sp.write_text("/*\n!/*/\n/benchmarks/\n", encoding="utf-8")
                git(bad_parent, "submodule", "init", "mod")
                with self.assertRaises(ValueError):
                    dispatch_workspace.working_directory(
                        dict(id="bad-sub", conversation="bad-sub", executor="codex", cwd=str(bad_parent), mode="write", resume=""))


@unittest.skipUnless(os.name == "nt", "Windows batch shims")
class DshCommandTests(unittest.TestCase):
    """Start npm's DSH entry point directly so a console-free worker keeps stdin."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = {"PATH": ""}

    def make(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def command(self, cli, cwd=None, env=None):
        with patch.object(dispatch_worker.routing, "executable", return_value=str(cli)):
            return dispatch_worker.dsh_command(cwd or self.root, env or self.env)

    def npm(self):
        shim = self.make("npm/dsh.cmd")
        shim.write_text('@ECHO off\nGOTO start\n:find_dp0\nSET dp0=%~dp0\nEXIT /b\n:start\n'
                        'SETLOCAL\nCALL :find_dp0\n'
                        r'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
                        r'"%dp0%\node_modules\@deepseek-ai\dsh\lib\bin.js" %*' + '\n', encoding="ascii")
        return shim, self.make("npm/node_modules/@deepseek-ai/dsh/lib/bin.js")

    def test_windows_npm_shim_uses_colocated_node_and_entry(self):
        shim, entry = self.npm()
        node = self.make("npm/node.exe")
        other = self.make("nodejs/node.exe")
        self.assertEqual(self.command(shim, env={"PATH": str(other.parent)}), [str(node), str(entry)])

    def test_windows_npm_shim_falls_back_to_absolute_path_node_only(self):
        shim, entry = self.npm()
        project = self.make("project/node.exe").parent
        batch = self.make("other/node.cmd")
        node = self.make("nodejs/node.exe")
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(project)
        env = {"PATH": os.pathsep.join((".", str(batch.parent), str(node.parent)))}
        self.assertEqual(self.command(shim, env=env), [str(node), str(entry)])
        self.assertEqual(self.command(shim, cwd=Path(r"\\server\share\project"), env=env), [str(node), str(entry)])
        with self.assertRaisesRegex(ValueError, "node.exe"):
            self.command(shim, env={"PATH": "."})

    def test_windows_npm_shim_without_entry_and_custom_wrappers(self):
        shim, entry = self.npm()
        self.make("npm/node.exe")
        entry.unlink()
        self.assertEqual(self.command(shim), [str(shim)])
        entry.touch()
        for wrapper in (shim, self.make("npm/my-dsh.bat")):
            wrapper.write_text(r'@node "%~dp0node_modules\@deepseek-ai\dsh\lib\bin.js" --profile custom %*')
            with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DSH_PATH=str(wrapper)):
                self.assertEqual(self.command(wrapper), [str(wrapper)])
                with self.assertRaises(ValueError):
                    self.command(wrapper, cwd=Path(r"\\server\share\project"))

    @unittest.skipUnless(shutil.which("node.exe"), "requires Node.js")
    def test_npm_task_survives_console_free_supervisor(self):
        shim, entry = self.npm()
        entry.write_text('const fs = require("node:fs"); process.stdout.write(fs.readFileSync(0));')
        node = Path(shutil.which("node.exe")).resolve()
        command = self.command(shim, env={"PATH": str(node.parent)})
        payload = "任务 & 测试 | %USERPROFILE%\nsecond line 🌱".encode("utf-8")
        control = dispatch_worker.dsh_control
        with (patch.dict(os.environ, CODEX_HOME=str(self.root)), control.live_run() as (_, flag),
              tempfile.TemporaryFile() as task):
            task.write(payload)
            task.seek(0)
            result = subprocess.run(control.command([*command, "headless", "-"], flag),
                                    cwd=self.root, stdin=task, capture_output=True, timeout=15,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, payload)

    def test_windows_desktop_shim_still_uses_its_electron_entry(self):
        shim = self.make("DSH/resources/runtime/cli/bin/dsh.cmd")
        electron = self.make("DSH/DeepSeek Harness.exe")
        archive = self.make("DSH/resources/app.asar")
        self.assertEqual(self.command(shim), [str(electron), "--expose-internals",
                                              str(archive / "dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js")])
        self.assertEqual(self.env["ELECTRON_RUN_AS_NODE"], "1")
