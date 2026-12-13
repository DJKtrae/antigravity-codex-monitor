"""Per-user launch coordination for the standalone Monitor process.

Both host entrypoints converge here.  ``ensure_running`` holds a user-level
start-up mutex, probes the configured user port, verifies the daemon identity
(service id, random instance id, PID identity, protocol, canonical data root,
core build id and schema compatibility) through an authenticated handshake,
and only then may it spawn one detached daemon.  A listener it cannot verify
is reported, never killed.
"""

import errno
import hashlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Timer


DEFAULT_PORT = 18424
DEFAULT_LEGACY_PORT = 18423
SERVICE = "codex-monitor"
PROTOCOL = 1
STARTUP_TIMEOUT = 10
STARTUP_STDERR_ENV = "ANTIGRAVITY_MONITOR_STARTUP_STDERR"
CREDENTIAL_ENV = "ANTIGRAVITY_MONITOR_HOST_CREDENTIAL"
_BACKOFF = (1, 2, 4, 8, 16, 30)
_INSTANCE = re.compile(r"^[0-9a-f]{32}$")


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


def _lock(handle, blocking=True):
    if os.name == "nt":
        import msvcrt

        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if not blocking:
                    return False
                time.sleep(0.05)
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return True
    except OSError:
        if blocking:
            raise
        return False


@contextmanager
def _file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        _lock(lock, blocking=True)
        yield  # Closing the descriptor releases the lock on both platforms.


@contextmanager
def lifecycle_lock():
    """Hold the daemon lifetime lock for as long as the process serves.

    Yields ``True`` when this process owns the lock and ``False`` when another
    daemon already holds it.  The descriptor stays open until the context exits.
    """
    path = _runtime_dir() / "daemon.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        acquired = _lock(handle, blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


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


def _canonical_root(value):
    if value is None:
        return ""
    try:
        return os.path.normcase(str(Path(value).expanduser().resolve()))
    except (OSError, ValueError):
        return os.path.normcase(str(value))


def process_identity(pid):
    """Opaque process-creation identity, or ``None`` when it is unavailable."""
    try:
        from dispatch_log import process_identity as identity
    except ImportError:
        return None
    return identity(pid)


def expected_build(dashboard_script=None):
    """The build id the daemon at ``dashboard_script`` reports."""
    script = Path(dashboard_script).resolve() if dashboard_script else Path(__file__).resolve().with_name("dashboard_server.py")
    try:
        manifest = json.loads((script.parent / "plugin.json").read_text(encoding="utf-8-sig"))
        if isinstance(manifest, dict) and manifest.get("name") == "antigravity-codex-monitor":
            return str(manifest.get("version") or "")
    except (OSError, ValueError):
        pass
    try:
        return hashlib.sha256(script.read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


def expected_schema():
    try:
        import routing
        return routing.SCHEMA_VERSION
    except (ImportError, AttributeError):
        return None


def expected_configuration(dashboard_script=None):
    from codex_paths import codex_home

    return {
        "service_id": service_id(),
        "data_root": _canonical_root(codex_home()),
        "build": expected_build(dashboard_script),
        "schema": expected_schema(),
        "protocol": PROTOCOL,
    }


def _health_request(port, timeout):
    deadline = time.monotonic() + timeout
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
        connection.connect()
        timer = Timer(max(0, deadline - time.monotonic()), _interrupt, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        try:
            connection.request("GET", "/api/health")
            with connection.getresponse() as response:
                status = response.status
                reason = response.reason
                body = response.read(16385)
        finally:
            timer.cancel()
    return status, reason, body


def probe(port, timeout=1, expected=None):
    """Inspect a user port without signalling the listener.

    Returns a status dictionary.  ``kind == "free"`` means the port can be
    claimed; every other kind carries a stable ``status`` string for the host
    UI.  An authenticated handshake is required before reuse.
    """
    expected = expected or {}
    deadline = time.monotonic() + timeout
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
        try:
            connection.connect()
        except (ConnectionRefusedError, TimeoutError):
            if _can_bind(port):
                return {"kind": "free"}
            return {"kind": "occupied", "status": "occupied",
                    "detail": "a local socket without an HTTP response"}
        except OSError as exc:
            return {"kind": "occupied", "status": "occupied", "detail": _summary(exc) or type(exc).__name__}
        timer = Timer(max(0, deadline - time.monotonic()), _interrupt, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        try:
            connection.request("GET", "/api/health")
            with connection.getresponse() as response:
                if response.status != 200:
                    return {"kind": "occupied", "status": "occupied",
                            "detail": f"HTTP {response.status} {_summary(response.reason)}".rstrip()}
                body = response.read(16385)
            if len(body) > 16384:
                return {"kind": "occupied", "status": "occupied", "detail": "oversized /api/health response"}
            health = json.loads(body)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return {"kind": "occupied", "status": "occupied", "detail": _summary(exc) or type(exc).__name__}
        finally:
            timer.cancel()

    if not isinstance(health, dict):
        return {"kind": "occupied", "status": "occupied", "detail": "unrecognized /api/health response"}
    protocol = health.get("protocol")
    pid = health.get("pid")
    if health.get("service") != SERVICE:
        detail = _summary(f"{health.get('service')} (protocol {protocol}, ready={health.get('ready')})")
        status = "legacy_monitor" if health.get("service") in (None, "") else "occupied"
        return {"kind": "occupied", "status": status, "detail": detail}
    if type(protocol) is not int or protocol != int(expected.get("protocol", PROTOCOL)):
        return {"kind": "occupied", "status": "protocol_incompatible",
                "detail": _summary(f"{SERVICE} (protocol {protocol}, ready={health.get('ready')})")}
    if health.get("ready") is not True or type(pid) is not int or pid <= 0:
        return {"kind": "occupied", "status": "incompatible_health",
                "detail": _summary(f"{SERVICE} (protocol {protocol}, ready={health.get('ready')})")}
    identifier = health.get("service_id")
    if not isinstance(identifier, str) or not identifier:
        return {"kind": "occupied", "status": "incompatible_health",
                "detail": "Monitor health is missing service_id"}
    if expected.get("service_id") and identifier != expected["service_id"]:
        return {"kind": "occupied", "status": "service_id_mismatch", "pid": pid,
                "detail": "another Monitor runtime owns the port"}
    instance = health.get("instance_id")
    if not isinstance(instance, str) or not _INSTANCE.fullmatch(instance):
        return {"kind": "occupied", "status": "incompatible_health", "pid": pid,
                "detail": "Monitor health is missing a running instance id"}
    schema = health.get("schema_version")
    if expected.get("schema") is not None and schema != expected["schema"]:
        return {"kind": "occupied", "status": "schema_incompatible", "pid": pid, "health": health,
                "detail": f"Monitor schema {schema!r} is not compatible with {expected['schema']}"}
    root = health.get("data_root")
    if expected.get("data_root") and _canonical_root(root) != expected["data_root"]:
        return {"kind": "occupied", "status": "data_root_mismatch", "pid": pid, "health": health,
                "detail": f"Monitor data root {root or 'unknown'} does not match the configured root"}
    build = health.get("build")
    if expected.get("build") and build != expected["build"]:
        return {"kind": "drift", "status": "build_drift", "pid": pid, "health": health,
                "detail": f"Monitor build {build or 'unknown'} differs from {expected['build']}"}
    return {"kind": "healthy", "status": "healthy", "pid": pid, "health": health}


def credential():
    try:
        import panel_auth
        return panel_auth.credential()
    except ImportError:
        return os.environ.get(CREDENTIAL_ENV, "").strip()


def handshake(port, timeout=2, secret=None):
    """Authenticate to the daemon with the current user's runtime credential."""
    secret = credential() if secret is None else secret
    if not secret:
        return {"error": "runtime credential is unavailable", "status": "unauthenticated"}
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
        try:
            connection.request("POST", "/api/runtime/handshake", body=b"{}", headers={
                "Host": f"127.0.0.1:{port}", "Content-Type": "application/json",
                "X-Monitor-Action": "runtime_handshake", "Authorization": f"Bearer {secret}",
            })
            with connection.getresponse() as response:
                if response.status != 200:
                    return {"status": "unauthenticated", "error": f"HTTP {response.status}"}
                data = json.loads(response.read(16385))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return {"status": "unauthenticated", "error": _summary(exc) or type(exc).__name__}
    return data if isinstance(data, dict) else {"status": "unauthenticated", "error": "invalid handshake"}


def verify(port, expected, timeout=2):
    """Full identity check used before reusing or reporting a daemon."""
    result = probe(port, timeout, expected)
    if result["kind"] not in ("healthy", "drift"):
        return result
    response = handshake(port, timeout)
    if response.get("status") != "ok":
        return {"kind": "occupied", "status": "unauthenticated", "pid": result.get("pid"),
                "error": response.get("error") or "runtime credential rejected"}
    health = result.get("health") or {}
    for key in ("service_id", "instance_id", "pid", "data_root", "build", "protocol"):
        if response.get(key) != health.get(key):
            return {"kind": "occupied", "status": "inconsistent_handshake", "pid": result.get("pid"),
                    "detail": f"health and authenticated handshake disagree on {key}"}
    identity = response.get("pid_identity")
    if identity:
        try:
            from dispatch_log import process_identity
            current = process_identity(health.get("pid"))
        except ImportError:
            current = None
        if current is not None and current != identity:
            return {"kind": "occupied", "status": "pid_identity_mismatch", "pid": result.get("pid"),
                    "detail": "the listening PID was replaced"}
    return result


def _start(python_exe, dashboard_script, port, expected=None):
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
                result = probe(port, min(1, remaining), expected)
                if result.get("pid") == child.pid and result["kind"] in ("healthy", "drift"):
                    if time.monotonic() <= deadline:
                        return child.pid, None
                    break
                if result.get("pid") is not None:
                    competing_pid = result["pid"]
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


def _legacy_status(port):
    """Describe a residual listener on the historical port, without touching it."""
    if not isinstance(port, int) or not 1 <= port <= 65535:
        return None
    try:
        result = probe(port, 0.5, {})
    except OSError:
        return None
    if result.get("kind") == "free":
        return None
    health = result.get("health") or {}
    return {"port": port, "status": result.get("status"),
            "detail": result.get("detail"), "pid": result.get("pid"),
            "service": health.get("service")}


def _failure(status, error, **extra):
    extra = {key: value for key, value in extra.items() if value is not None}
    return {"started": False, "reused": False, "status": status, "error": error, **extra}


def ensure_running(python_exe, dashboard_script, port=None, *, expected=None,
                   legacy_port=DEFAULT_LEGACY_PORT) -> dict:
    unavailable = {"started": False, "reused": False}
    expected = expected or None
    try:
        directory = _runtime_dir()
        with _file_lock(directory / "runtime.lock"):
            path = directory / "runtime.json"
            runtime = load_runtime()
            port = runtime["port"] if port is None else port
            if type(port) is not int or not 1 <= port <= 65535:
                return {**unavailable, "status": "invalid_port", "error": "invalid Monitor port"}
            expected = expected or expected_configuration(dashboard_script)
            legacy = _legacy_status(legacy_port) if legacy_port != port else None

            def with_legacy(result):
                if legacy:
                    result = {**result, "legacy": legacy}
                return result

            result = verify(port, expected)
            if result["kind"] == "free":
                pass
            elif result["kind"] in ("healthy", "drift"):
                _clear_failures(path, runtime)
                reused = {"started": False, "reused": True, "pid": result["pid"]}
                if result["kind"] == "drift":
                    reused.update(status="build_drift", warning=result.get("detail"))
                return with_legacy(reused)
            else:
                return with_legacy(_failure(
                    result.get("status", "occupied"),
                    f"port in use by {result.get('detail') or result.get('error') or 'an unknown listener'}",
                    pid=result.get("pid")))

            failures = runtime.get("failures", 0)
            if failures >= len(_BACKOFF):
                return with_legacy({"blocked": True, "status": "blocked", "error": runtime["error"]})
            if time.time() < runtime.get("retry_after", 0):
                return with_legacy({**unavailable, "status": "backoff",
                                    "error": f"Monitor startup is backing off: {runtime['error']}"})

            pid, error = _start(python_exe, dashboard_script, port, expected)
            if pid is not None:
                checked = verify(port, expected)
                if checked["kind"] not in ("healthy", "drift"):
                    return with_legacy(_failure(
                        checked.get("status", "unauthenticated"),
                        f"started Monitor failed identity verification: {checked.get('detail') or checked.get('error')}",
                        pid=pid))
                _clear_failures(path, runtime)
                return with_legacy({"started": True, "reused": False, "pid": pid})
            runtime.update(failures=failures + 1, retry_after=time.time() + _BACKOFF[failures], error=error)
            _write_json(path, runtime)
            if runtime["failures"] == len(_BACKOFF):
                return with_legacy({"blocked": True, "status": "blocked", "error": error})
            return with_legacy({**unavailable, "status": "start_failed", "error": error})
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {**unavailable, "status": "runtime_error", "error": f"Monitor runtime: {_summary(exc)}"}


def _parse_args(argv):
    import argparse
    parser = argparse.ArgumentParser(description="Start or reuse the per-user Monitor daemon.")
    parser.add_argument("--dashboard", required=True, help="Path to dashboard_server.py")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--port", type=int)
    parser.add_argument("--legacy-port", type=int, default=DEFAULT_LEGACY_PORT)
    parser.add_argument("--no-register", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    """Thin launcher used by the DSH host and by server.py's HTTP entry."""
    import monitor_context
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    registered = None
    if not args.no_register:
        try:
            registered = monitor_context.register_from_environment()
        except (OSError, ValueError) as exc:
            print(json.dumps({"started": False, "reused": False, "status": "registration_rejected",
                              "error": str(exc)}))
            return 1
    result = ensure_running(args.python, args.dashboard, args.port, legacy_port=args.legacy_port)
    if registered is not None:
        result["registered_profile"] = monitor_context.resolve().profile
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("started") or result.get("reused") else 1


if __name__ == "__main__":
    raise SystemExit(main())
