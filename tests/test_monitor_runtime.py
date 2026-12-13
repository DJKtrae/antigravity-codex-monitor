from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
from urllib.request import urlopen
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
                "port": port, "pid": result["pid"],
            })
            self.assertTrue(payload["build"])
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
