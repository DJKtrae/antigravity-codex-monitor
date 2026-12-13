"""Antigravity (agy) discovery, dispatch arguments, stream projection, and cancellation."""
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

import dispatch_worker
import executables
import routing


class AgyDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        for manager in (patch.dict(os.environ, {"PATH": "", "ANTIGRAVITY_MONITOR_AGY_PATH": ""}),
                        patch.object(Path, "home", return_value=self.home),
                        patch.object(sys, "platform", "win32"),
                        patch.object(executables, "windows_path_dirs", return_value=[])):
            manager.start()
            self.addCleanup(manager.stop)
        executables.refresh()
        self.addCleanup(executables.refresh)

    def make_cli(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        path.chmod(0o755)
        return path

    def test_falls_back_to_gemini_user_bin_and_reports_version(self):
        cli = self.make_cli(self.home / ".gemini/bin/agy.exe")
        self.assertEqual(executables.executable("agy"), str(cli))

        result = subprocess.CompletedProcess([str(cli), "--version"], 0, b"1.5.30\n", b"")
        with patch.object(executables.subprocess, "run", return_value=result) as probe:
            self.assertEqual(executables._probe("agy", str(cli))["version"], "1.5.30")
        self.assertEqual(probe.call_args.args[0], [str(cli), "--version"])

    def test_path_wins_over_the_user_install_directory(self):
        self.make_cli(self.home / ".gemini/bin/agy.exe")
        cli = self.make_cli("path bin/agy.exe")
        with patch.dict(os.environ, {"PATH": str(cli.parent)}):
            self.assertEqual(executables.executable("agy"), str(cli))

    def test_explicit_override_must_be_an_executable_exe(self):
        cli = self.make_cli("custom/agy.exe")
        with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_AGY_PATH": str(cli)}):
            self.assertEqual(executables.executable("agy"), str(cli))
        with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_AGY_PATH": str(self.root / "missing.exe")}):
            self.assertIsNone(executables.executable("agy"))

    def test_dispatch_worker_honors_explicit_agy_path_outside_path(self):
        cli = self.make_cli("outside/agy.exe")
        # A real probe needs an executable; copy the interpreter and the
        # filtered dispatch environment must still carry the override.
        shutil.copyfile(sys.executable, cli)
        cli.chmod(0o755)
        with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_AGY_PATH": str(cli)}):
            env = routing.codex_environment()
        self.assertEqual(env["ANTIGRAVITY_MONITOR_AGY_PATH"], str(cli))
        with patch.dict(os.environ, env, clear=True), \
                patch.object(executables, "windows_path_dirs", return_value=[]):
            executables.refresh()
            # PATH has no usable agy; only the explicit env override resolves it.
            self.assertEqual(executables.executable("agy"), str(cli))

    def test_routing_reports_agy_availability(self):
        self.assertIn("agy", routing.EXECUTORS)
        with patch.object(routing, "executable",
                          side_effect=lambda name: "C:/tools/agy.exe" if name == "agy" else None):
            info = routing.availability()
        self.assertTrue(info["agy"]["available"])
        self.assertFalse(info["codex"]["available"])


class AgyWorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        manager = patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_WRITE_SANDBOX": "full-access"})
        manager.start()
        self.addCleanup(manager.stop)
        self.job = dict(id="one", attempt_id="attempt", conversation="room",
                        prompt="Return 42", cwd=str(self.root), mode="read-only", resume="")

    @contextmanager
    def fake_live_run(self):
        yield {"run_token": "test"}, MagicMock(name="flag")

    def run_agy(self, job, records=(), *, cancelled=False, stopped=False, code=0):
        lines = MagicMock()
        lines.get.side_effect = [json.dumps(record) for record in records] + [None]
        child = MagicMock()
        child.wait.return_value = code
        spawn = MagicMock()
        spawn.return_value.__enter__.return_value = child
        stopped_flag = MagicMock()
        stopped_flag.is_set.return_value = stopped
        trace = {"events": []}
        with patch.object(routing, "executable", return_value="agy"), \
                patch.object(routing, "attempt_cancelled", return_value=cancelled), \
                patch.object(dispatch_worker, "save"), \
                patch.object(dispatch_worker.dsh_control, "live_run", self.fake_live_run), \
                patch.object(dispatch_worker.dsh_control, "command", side_effect=lambda args, _: args), \
                patch.object(dispatch_worker.dsh_control, "watch", return_value=nullcontext(stopped_flag)), \
                patch.object(dispatch_worker.subprocess, "Popen", spawn), \
                patch.object(dispatch_worker, "stdout_queue", return_value=lines):
            status = dispatch_worker.run_agy(dict(job), trace, None)
        return status, trace, spawn

    def test_read_only_uses_plan_and_passes_prompt_as_argument(self):
        status, trace, spawn = self.run_agy(self.job)
        args = spawn.call_args.args[0]
        self.assertEqual(args[:3], ["agy", "--print", "Return 42"])
        self.assertEqual(args[args.index("--output-format") + 1], "stream-json")
        self.assertEqual(args[args.index("--mode") + 1], "plan")
        self.assertNotIn("--conversation", args)
        self.assertEqual(spawn.call_args.kwargs["cwd"], self.job["cwd"])
        self.assertIs(spawn.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(trace["transport_kind"], "agy_stream_json")
        self.assertEqual(status, "failed")  # No result event was received.

    def test_write_mode_uses_accept_edits_and_resumes_by_conversation(self):
        job = dict(self.job, mode="write", resume="conversation-1")
        _, _, spawn = self.run_agy(job)
        args = spawn.call_args.args[0]
        self.assertEqual(args[args.index("--mode") + 1], "accept-edits")
        self.assertEqual(args[args.index("--conversation") + 1], "conversation-1")

    def test_workspace_write_sandbox_is_rejected_like_claude(self):
        job = dict(self.job, mode="write")
        with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_WRITE_SANDBOX": "workspace-write"}):
            with self.assertRaisesRegex(ValueError, "工作区写入沙盒"):
                self.run_agy(job)

    def test_stream_json_projects_init_steps_and_result(self):
        records = [
            {"event": "init", "conversation_id": "conversation-1",
             "init": {"cwd": self.job["cwd"], "permission_mode": "request-review"}},
            {"event": "step_update", "step_update": {
                "conversation_id": "conversation-1", "step_index": 1, "state": "ACTIVE",
                "step_type": "agent_response", "text_delta": "42"}},
            {"event": "step_update", "step_update": {
                "conversation_id": "conversation-1", "step_index": 1, "state": "DONE",
                "step_type": "agent_response", "text_delta": "\n",
                "usage": {"input_tokens": 14079, "output_tokens": 497,
                          "thinking_tokens": 494, "total_tokens": 14576}}},
            {"event": "step_update", "step_update": {
                "conversation_id": "conversation-1", "step_index": 2, "state": "ACTIVE",
                "step_type": "tool_call",
                "tool_call": {"id": "call-1", "name": "run_command", "args": {"command": "echo hi"}}}},
            {"event": "step_update", "step_update": {
                "conversation_id": "conversation-1", "step_index": 2, "state": "DONE",
                "step_type": "tool_call", "tool_call_id": "call-1", "tool_result": "hi", "exit_code": 0}},
            {"event": "result", "result": {
                "conversation_id": "conversation-1", "status": "SUCCESS", "response": "42\n",
                "usage": {"input_tokens": 14079, "output_tokens": 497,
                          "thinking_tokens": 494, "total_tokens": 14576}}},
        ]
        status, trace, _ = self.run_agy(dict(self.job, resume="conversation-1"), records)
        self.assertEqual(status, "completed")
        self.assertEqual(trace["session_id"], "conversation-1")
        self.assertEqual(trace["final_message"], "42\n")
        self.assertEqual(trace["reason"], "completed")
        self.assertEqual(trace["tokens"], {"input": 14079, "output": 497, "reasoning": 494,
                                           "total": 14576, "scope": "turn"})
        command = next(event for event in trace["events"] if event["kind"] == "command")
        self.assertEqual(command["call_id"], "call-1")
        self.assertEqual(command["tool"], "run_command")
        self.assertEqual(command["cmd"], "echo hi")
        self.assertEqual(command["phase"], "returned")
        self.assertEqual(command["output"], "hi")

    def test_failed_result_is_recorded_in_the_trace(self):
        records = [
            {"event": "init", "conversation_id": "conversation-1", "init": {}},
            {"event": "result", "result": {"conversation_id": "conversation-1",
                                           "status": "ERROR", "response": "permission denied"}},
        ]
        status, trace, _ = self.run_agy(dict(self.job, resume="conversation-1"), records)
        self.assertEqual(status, "failed")
        self.assertEqual(trace["failure_status"], "ERROR")
        self.assertIn("permission denied", [event.get("text") for event in trace["events"]])

    def test_cancellation_raises_and_watcher_stop_aborts(self):
        with self.assertRaises(dispatch_worker.Cancelled):
            self.run_agy(self.job, cancelled=True)
        status, _, _ = self.run_agy(self.job, stopped=True)
        self.assertEqual(status, "aborted")

    def test_resumed_conversation_must_match_the_dispatch(self):
        records = [{"event": "init", "conversation_id": "different-session", "init": {}}]
        with self.assertRaisesRegex(ValueError, "原生会话与派单不符"):
            self.run_agy(dict(self.job, resume="conversation-1"), records)


if __name__ == "__main__":
    unittest.main()
