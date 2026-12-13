"""Per-user launch coordination for the standalone Monitor process."""

import errno
import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Timer


DEFAULT_PORT = 18424
SERVICE = "codex-monitor"
PROTOCOL = 1
STARTUP_TIMEOUT = 10
STARTUP_STDERR_ENV = "ANTIGRAVITY_MONITOR_STARTUP_STDERR"
_BACKOFF = (1, 2, 4, 8, 16, 30)


def _runtime_dir():
    override = os.environ.get("ANTIGRAVITY_MONITOR_RUNTIME_DIR", "").strip()
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "CodexMonitor"


def runtime_dir() -> Path:
    """The per-user directory that holds runtime state and the diagnostics log."""
    return _runtime_dir()


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}


def _write_json(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def _file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            # Windows permits byte-range locking beyond the end of the file.
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield  # Closing the descriptor releases the lock on both platforms.


def load_runtime() -> dict:
    data = _read_json(_runtime_dir() / "runtime.json")
    if not isinstance(data, dict):
        raise ValueError("Monitor runtime.json must contain an object")
    return {"port": DEFAULT_PORT, **data}


def service_id():
    path = _runtime_dir() / "service.json"
    if identifier := _read_json(path).get("service_id"):
        return str(uuid.UUID(identifier))
    # The launcher holds runtime.lock while the child starts.
    with _file_lock(path.with_suffix(".lock")):
        if identifier := _read_json(path).get("service_id"):
            return str(uuid.UUID(identifier))
        identifier = str(uuid.uuid4())
        _write_json(path, {"service_id": identifier})
        return identifier


def _summary(message):
    return " ".join(str(message).split())[-500:]


def _interrupt(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _can_bind(port):
    # Windows may report a connect timeout before it reports a refused connection.
    with socket.socket() as listener:
        try:
            if os.name == "nt":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


def _probe(port, timeout=1):
    """Return (healthy pid, listener summary), or (None, None) for a free port."""
    deadline = time.monotonic() + timeout
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
        try:
            connection.connect()
        except (ConnectionRefusedError, TimeoutError):
            return (None, None) if _can_bind(port) else (None, "a local socket without an HTTP response")
        except OSError as exc:
            return None, _summary(exc) or type(exc).__name__
        # A socket timeout alone restarts whenever a listener sends more data.
        timer = Timer(max(0, deadline - time.monotonic()), _interrupt, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        try:
            connection.request("GET", "/api/health")
            with connection.getresponse() as response:
                if response.status != 200:
                    return None, f"HTTP {response.status} {_summary(response.reason)}".rstrip()
                body = response.read(16385)
            if len(body) > 16384:
                return None, "oversized /api/health response"
            health = json.loads(body)
            if isinstance(health, dict):
                protocol = health.get("protocol")
                pid = health.get("pid")
                if (health.get("ready") is True and health.get("service") == SERVICE
                        and type(protocol) is int and protocol == PROTOCOL and type(pid) is int and pid > 0):
                    return pid, None
                if health.get("service"):
                    return None, _summary(f"{health['service']} (protocol {protocol}, ready={health.get('ready')})")
            return None, "unrecognized /api/health response"
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return None, _summary(exc) or type(exc).__name__
        finally:
            timer.cancel()


def _start(python_exe, dashboard_script, port):
    options = {"start_new_session": True}
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        options = {
            "startupinfo": startup,
            "creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        }
    env = {**os.environ, STARTUP_STDERR_ENV: "1", "PYTHONIOENCODING": "utf-8"}
    with tempfile.TemporaryFile() as stderr:
        try:
            child = subprocess.Popen([python_exe, dashboard_script, "--port", str(port)], env=env,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr, **options)
        except (OSError, ValueError) as exc:
            return None, f"could not start Monitor: {_summary(exc)}"
        deadline = time.monotonic() + STARTUP_TIMEOUT
        competing_pid = None
        try:
            while child.poll() is None and (remaining := deadline - time.monotonic()) > 0:
                pid, _ = _probe(port, min(1, remaining))
                if pid == child.pid:
                    if time.monotonic() <= deadline:
                        return pid, None
                    break
                if pid is not None:
                    competing_pid = pid
                    break
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        except BaseException:
            child.kill()
            child.wait()
            raise
        reason = "Monitor did not become healthy within 10 seconds"
        if child.poll() is not None:
            reason = f"Monitor exited with code {child.returncode}"
        else:
            child.kill()
            child.wait()
            if competing_pid is not None:
                reason = f"port in use by {SERVICE} (pid {competing_pid})"
        stderr.seek(max(0, stderr.seek(0, os.SEEK_END) - 4096))
        if details := _summary(stderr.read().decode("utf-8", errors="replace")):
            reason += f"; stderr: {details}"
        return None, reason


def _clear_failures(path, runtime):
    if any(key in runtime for key in ("failures", "retry_after", "error")):
        for key in ("failures", "retry_after", "error"):
            runtime.pop(key, None)
        _write_json(path, runtime)


def ensure_running(python_exe, dashboard_script, port=None) -> dict:
    unavailable = {"started": False, "reused": False}
    try:
        directory = _runtime_dir()
        with _file_lock(directory / "runtime.lock"):
            path = directory / "runtime.json"
            runtime = load_runtime()
            port = runtime["port"] if port is None else port
            if type(port) is not int or not 1 <= port <= 65535:
                return {**unavailable, "error": "invalid Monitor port"}
            pid, listener = _probe(port)
            if pid is not None:
                _clear_failures(path, runtime)
                return {"started": False, "reused": True, "pid": pid}
            if listener is not None:
                return {**unavailable, "error": f"port in use by {listener}"}

            failures = runtime.get("failures", 0)
            if failures >= len(_BACKOFF):
                return {"blocked": True, "error": runtime["error"]}
            if time.time() < runtime.get("retry_after", 0):
                return {**unavailable, "error": f"Monitor startup is backing off: {runtime['error']}"}

            pid, error = _start(python_exe, dashboard_script, port)
            if pid is not None:
                _clear_failures(path, runtime)
                return {"started": True, "reused": False, "pid": pid}
            runtime.update(failures=failures + 1, retry_after=time.time() + _BACKOFF[failures], error=error)
            _write_json(path, runtime)
            if runtime["failures"] == len(_BACKOFF):
                return {"blocked": True, "error": error}
            return {**unavailable, "error": error}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {**unavailable, "error": f"Monitor runtime: {_summary(exc)}"}
