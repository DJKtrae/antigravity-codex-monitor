from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Barrier, Thread
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))

import monitor_context
import monitor_runtime as runtime


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class MonitorRuntimeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT / "tests")))
        stack.enter_context(patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.home), "CODEX_HOME": str(self.home / "codex"),
        }))
        self.config = self.home / "CodexMonitor" / "runtime.json"

    def test_runtime_defaults_and_keeps_explicit_port(self):
        self.assertEqual(runtime.load_runtime(), {"port": 18424})
        self.assertFalse(self.config.exists())
        self.config.parent.mkdir()
        self.config.write_text('{"port": 20001, "custom": "keep"}', encoding="utf-8")
        with patch.object(runtime, "_probe", return_value=(None, None)) as probe, \
                patch.object(runtime, "_start", return_value=(None, "startup error")):
            runtime.ensure_running(sys.executable, "dashboard_server.py")
        probe.assert_called_once_with(20001)
        self.assertEqual(runtime.load_runtime()["custom"], "keep")
        self.assertEqual(runtime.load_runtime()["port"], 20001)

    def test_occupied_port_does_not_spawn_or_interrupt_listener(self):
        class LegacyHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_error(404)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), LegacyHandler) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            worker.start()
            try:
                port = server.server_port
                with patch.object(runtime, "_start") as start:
                    result = runtime.ensure_running(sys.executable, "dashboard_server.py", port)
                start.assert_not_called()
                self.assertEqual(result, {"started": False, "reused": False,
                                          "error": "port in use by HTTP 404 Not Found"})
                self.assertEqual(runtime._probe(port), (None, "HTTP 404 Not Found"))
            finally:
                server.shutdown()
                worker.join()

    def test_concurrent_launch_reuses_one_process_and_service_id_survives_restart(self):
        dashboard = ROOT / "plugin" / "dashboard_server.py"
        port = free_port()
        children = []
        real_popen = subprocess.Popen

        def spawn(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            self.addCleanup(child.wait, 5)
            self.addCleanup(child.kill)
            return child

        def health(result, port):
            with urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as response:
                payload = json.load(response)
            self.assertEqual(payload, {
                "ready": True, "service": "codex-monitor", "service_id": str(UUID(payload["service_id"])),
                "protocol": 1, "build": payload["build"], "data_root": str(self.home / "codex"),
                "port": port, "pid": result["pid"], "instance_id": payload["instance_id"],
                "ledger_id": payload["ledger_id"], "profile": os.environ.get("DSH_PROFILE", ""),
                "supports_write": True,
            })
            self.assertRegex(payload["instance_id"], r"^[0-9a-f]{32}$")
            self.assertTrue(payload["ledger_id"])
            self.assertTrue(payload["build"])
            self.assertTrue((self.home / "CodexMonitor" / "panel-credential.json").is_file())
            return payload["service_id"]

        barrier = Barrier(2)

        def ensure():
            barrier.wait(timeout=5)
            return runtime.ensure_running(sys.executable, dashboard, port)

        with patch.object(runtime.subprocess, "Popen", side_effect=spawn):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [pool.submit(ensure) for _ in range(2)]
                first, second = sorted((task.result() for task in results), key=lambda row: row["started"])
            self.assertEqual(len(children), 1, (first, second))
            self.assertEqual(first, {"started": False, "reused": True, "pid": children[0].pid})
            self.assertEqual(second, {"started": True, "reused": False, "pid": children[0].pid})
            identifier = health(second, port)
            children[0].kill()
            children[0].wait(5)
            restarted = runtime.ensure_running(sys.executable, dashboard, port)
            self.assertTrue(restarted["started"], restarted)
            self.assertEqual(health(restarted, port), identifier)
            self.assertEqual(json.loads(self.config.with_name("service.json").read_text())["service_id"], identifier)

    def test_start_failure_reports_stderr(self):
        script = self.home / "fail.py"
        script.write_text("import sys\nraise SystemExit('startup diagnostic')\n", encoding="utf-8")
        result = runtime.ensure_running(sys.executable, script, free_port())
        self.assertRegex(result["error"], "exited with code 1; stderr: startup diagnostic")

    def test_timeout_kills_spawned_process(self):
        with patch.object(runtime.subprocess, "Popen") as popen, \
                patch.object(runtime, "STARTUP_TIMEOUT", 0), \
                patch.object(runtime, "_probe", return_value=(None, None)):
            popen.return_value.poll.return_value = None
            result = runtime.ensure_running(sys.executable, "dashboard_server.py", 18424)
        self.assertIn("did not become healthy", result["error"])
        popen.return_value.kill.assert_called_once()
        popen.return_value.wait.assert_called_once()

    def test_persists_backoff_and_blocks_at_six_failures(self):
        now = 100
        with patch.object(runtime, "_probe", return_value=(None, None)) as probe, \
                patch.object(runtime.time, "time") as wall_time, \
                patch.object(runtime, "_start", return_value=(None, "crashed")) as start:
            for count, delay in enumerate((1, 2, 4, 8, 16, 30), 1):
                wall_time.return_value = now
                result = runtime.ensure_running(sys.executable, "dashboard_server.py")
                state = json.loads(self.config.read_text())
                self.assertEqual((state["failures"], state["retry_after"]), (count, now + delay))
                self.assertEqual(result.get("blocked", False), count == 6)
                if count < 6:
                    retry = runtime.ensure_running(sys.executable, "dashboard_server.py")
                    self.assertIn("backing off", retry["error"])
                self.assertEqual(start.call_count, count)
                now += delay
            wall_time.return_value = now + 100
            self.assertEqual(runtime.ensure_running(sys.executable, "dashboard_server.py"),
                             {"blocked": True, "error": "crashed"})
            start.assert_called_with(sys.executable, "dashboard_server.py", 18424)
            self.assertEqual(start.call_count, 6)
            probe.return_value = (1234, None)
            self.assertTrue(runtime.ensure_running(sys.executable, "dashboard_server.py")["reused"])
            self.assertEqual(runtime.load_runtime(), {"port": 18424})

    def test_daemon_log_rotates_and_redacts_after_startup_pipe_closes(self):
        import dashboard_server as dashboard

        log_path = self.home / "CodexMonitor" / "monitor.log"
        try:
            status = dashboard.configure_diagnostics_logging(path=log_path, max_bytes=256,
                                                             backup_count=3, force=True)
            self.assertFalse(status["degraded"], status)
            logger = logging.getLogger("monitor-runtime-test")
            for index in range(40):
                logger.info("rotation_probe index=%s payload=%s", index, "x" * 32)
            handler = dashboard._DIAGNOSTICS_HANDLER
            self.assertEqual(handler.maxBytes, 256)
            self.assertEqual(handler.backupCount, 3)
            handler.flush()
            self.assertTrue(log_path.is_file())
            self.assertTrue(log_path.with_name("monitor.log.1").is_file())
            rotated = log_path.with_name("monitor.log.1").read_text(encoding="utf-8")
            self.assertIn("rotation_probe", rotated)
        finally:
            root = logging.getLogger()
            if dashboard._DIAGNOSTICS_HANDLER is not None:
                root.removeHandler(dashboard._DIAGNOSTICS_HANDLER)
                dashboard._DIAGNOSTICS_HANDLER.close()
                dashboard._DIAGNOSTICS_HANDLER = None
            dashboard._DIAGNOSTICS_STATE.update(configured=False, degraded=False, reason="", path=None)

        # A blocked runtime directory degrades instead of aborting startup.
        blocker = self.home / "blocked"
        blocker.write_text("not a directory", encoding="utf-8")
        degraded = dashboard.configure_diagnostics_logging(path=blocker / "monitor.log", force=True)
        self.assertTrue(degraded["degraded"])
        self.assertEqual(degraded["reason"], "FileExistsError")
        self.assertEqual(dashboard.diagnostics_log_status()["degraded"], True)
        dashboard._DIAGNOSTICS_STATE.update(configured=False, degraded=False, reason="", path=None)

        dashboard_server = ROOT / "plugin" / "dashboard_server.py"
        port = free_port()
        credential = "runtime-test-credential"
        env = {**os.environ, "LOCALAPPDATA": str(self.home), "CODEX_HOME": str(self.home / "codex"),
               runtime.STARTUP_STDERR_ENV: "1", "PYTHONIOENCODING": "utf-8",
               "ANTIGRAVITY_MONITOR_HOST_CREDENTIAL": credential}
        child = subprocess.Popen([sys.executable, str(dashboard_server), "--port", str(port)], env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(child.stderr.close)
        self.addCleanup(child.wait, 10)
        self.addCleanup(child.kill)
        deadline = time.monotonic() + 15
        while True:
            try:
                with urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as response:
                    self.assertEqual(json.load(response)["ready"], True)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        secret = "SUPERSECRET_QUERY_AND_PROMPT"
        with urlopen(f"http://127.0.0.1:{port}/api/state?query={secret}&preview=1", timeout=5) as response:
            response.read()
        claim = Request(
            f"http://127.0.0.1:{port}/api/panel/session",
            data=json.dumps({"host_instance": "runtime-test", "profile_id": os.environ.get("DSH_PROFILE", ""),
                             "conversation_id": "chat", "scope_generation": 1}).encode(),
            headers={"Host": f"127.0.0.1:{port}", "X-Monitor-Action": "panel_session",
                     "Authorization": f"Bearer {credential}", "Content-Type": "application/json"},
            method="POST")
        with urlopen(claim, timeout=5) as response:
            ticket = json.load(response)["ticket"]
        post = Request(f"http://127.0.0.1:{port}/api/dispatch/compact",
                       data=json.dumps({"conversation_id": "chat", "dispatch_id": "d1",
                                        "prompt": secret}).encode(),
                       headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}",
                                "X-Monitor-Action": "compact", "Content-Type": "application/json",
                                "X-Monitor-Token": ticket},
                       method="POST")
        try:
            urlopen(post, timeout=5).read()
        except HTTPError:
            pass
        try:
            urlopen(f"http://127.0.0.1:{port}/api/unknown?token={secret}", timeout=5).read()
        except HTTPError:
            pass
        child.terminate()
        child.wait(10)
        text = (self.home / "CodexMonitor" / "monitor.log").read_text(encoding="utf-8")
        self.assertIn("http_request action=state", text)
        self.assertIn("http_request action=not_found", text)
        self.assertIn("request_failed action=compact", text)
        self.assertNotIn(secret, text)
        self.assertNotIn("/api/state?", text)

    def test_context_uses_host_override_and_home_resolvers(self):
        with patch.dict(os.environ, {"USERPROFILE": str(self.home), "HOME": str(self.home),
                                     "CODEX_HOME": "~/codex"}, clear=True):
            self.assertEqual(monitor_context.resolve(), {
                "host": "antigravity", "profile": "", "codex_home": self.home / "codex",
                "dsh_home": self.home / ".dsh", "data_mode": "shared",
            })
            with patch.dict(os.environ, {"DSH_PROFILE": "desktop", "DSH_HOME": "~/dsh"}):
                self.assertEqual(monitor_context.resolve()["host"], "dsh")
                self.assertEqual(monitor_context.resolve()["profile"], "desktop")
                self.assertEqual(monitor_context.resolve()["dsh_home"], self.home / "dsh")
                with patch.dict(os.environ, {"ANTIGRAVITY_MONITOR_HOST": "antigravity"}):
                    self.assertEqual(monitor_context.resolve()["host"], "antigravity")
