"""Atomic launcher records and per-run OS leases for directly launched Codex tasks."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import tempfile
import time
if __package__:
    from .monitor_language import localize
    from .codex_paths import codex_home
    from . import monitor_context
else:
    from monitor_language import localize
    from codex_paths import codex_home
    import monitor_context


DISPATCH_LOG_NAME = "codex-worker-dispatches.json"


def log_path(scope=None):
    """The dispatch log owned by a scope.

    The log sits next to its ledger, so host/profile ledgers never share
    receipts. Shared mode keeps the historical Codex-home location.
    """
    scope = scope if scope is not None else monitor_context.current_scope()
    return Path(scope.ledger_path).parent / DISPATCH_LOG_NAME


def legacy_log_path():
    """Read-only entry point for logs written before ownership was explicit."""
    return codex_home() / DISPATCH_LOG_NAME


def stamp():
    return datetime.now(timezone.utc).isoformat()


def process_identity(pid):
    """Return an opaque creation identity for a live process, or ``None``.

    Comparing this with :func:`worker_alive` prevents a recycled PID from being
    mistaken for the original worker. Unsupported platforms and permission
    errors return ``None`` so callers fall back to the conservative PID check.
    """
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            created = wintypes.FILETIME()
            exited = wintypes.FILETIME()
            kernel_time = wintypes.FILETIME()
            user_time = wintypes.FILETIME()
            if not kernel.GetProcessTimes(wintypes.HANDLE(handle), ctypes.byref(created),
                                          ctypes.byref(exited), ctypes.byref(kernel_time),
                                          ctypes.byref(user_time)):
                return None
            stamp = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return f"win:{stamp}"
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    if sys.platform == "linux":
        try:
            fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
            start = fields[19]  # field 22 (starttime); state is field 3
            boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        except (OSError, IndexError):
            return None
        return f"linux:{boot}:{start.decode('ascii', errors='replace')}"
    return None


def worker_alive(pid, identity=None):
    if identity is not None:
        current = process_identity(pid)
        if current is not None:
            return current == identity
        # Cannot inspect the process (unsupported platform or insufficient
        # permission): retain the conservative PID check below.
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        if sys.platform == "linux":
            # kill(0) also succeeds for an exited child awaiting its parent's wait().
            # The comm field can contain spaces and closing parentheses.
            try:
                fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split(maxsplit=1)
                if fields and fields[0] in (b"Z", b"X", b"x"):
                    return False
            except OSError:
                pass  # Restricted or unavailable procfs: retain the signal check.
        return True
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87
    try:
        return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) != 0
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


@contextmanager
def locked(path, *, wait=True, timeout=10):
    if os.name == "nt":
        import msvcrt
    else:
        import fcntl
    with path.open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (11, 13, 35, 36) or not wait or time.monotonic() >= deadline:
                    raise
                time.sleep(.025)
        yield handle


def retry_sharing(operation, *args, **kwargs):
    for attempt in range(30):
        try:
            return operation(*args, **kwargs)
        except PermissionError:
            if os.name != "nt" or attempt == 29:
                raise
            time.sleep(.025)


def cleanup_marker(path):
    # A terminal receipt is authoritative even if a reader still holds its marker.
    try:
        retry_sharing(path.unlink, missing_ok=True)
    except OSError:
        pass


def read(path):
    try:
        records = json.loads(retry_sharing(path.read_text, encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    if not isinstance(records, list):
        raise ValueError("Invalid dispatch log")
    return records


def write(path, records):
    fd, name = tempfile.mkstemp(prefix=".dispatch-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(records, stream, ensure_ascii=False)
        retry_sharing(os.replace, name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def lease_path(path, entry):
    token = entry.get("run_token")
    if (not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token)
            or entry.get("run_host") != socket.gethostname()):
        return None
    return path.parent / "antigravity-monitor-runs" / (token + ".lease")


def publish(path, entry, *, first=False):
    with locked(path.with_suffix(".json.os-lock")):
        database = path.with_name("antigravity-monitor.sqlite")
        if first and entry.get("session_id") and database.is_file():
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] >= 10 and db.execute(
                    "SELECT 1 FROM deleting_sessions WHERE executor='codex' AND native=?", (entry["session_id"],)
                ).fetchone():
                    raise ValueError(localize("正在删除这段原生会话，请等待删除完成"))
        if entry.get("session_id"):
            # A deletion or compaction reserved by another ledger must block a
            # launcher that would attach the same native session.  A same-ledger
            # handoff successor legitimately shares the ID, so only those two
            # exclusive operations participate here.
            import resource_arbitration as arbitration
            import routing
            key = routing.session_resource_key("codex", entry["session_id"])
            ledger_id = monitor_context.ledger_identity(database)
            owner = (ledger_id, str(entry["dispatch_id"]), str(entry.get("attempt_id") or ""))
            for row in arbitration.active_reservations():
                if row["resource_kind"] not in ("native-delete", "compact"):
                    continue
                if row["resource_key"] != key:
                    continue
                if (str(row["owner_ledger_id"]), str(row["dispatch_id"]),
                        str(row.get("attempt_id") or "")) == owner:
                    continue
                raise ValueError(localize("这段原生会话正被其他账本的删除或压缩占用，请等待完成"))
        rows = read(path)
        rows = [r for r in rows if isinstance(r, dict)]
        previous = next((r for r in rows if r.get("dispatch_id") == entry["dispatch_id"]), None)
        if previous and previous.get("run_token") != entry["run_token"]:
            if not first:
                return  # A late callback belongs to an earlier launch with the same public ID.
            if previous.get("status") == "running" and active(path, previous) is True:
                raise ValueError(localize("该派单编号仍在运行，请为新任务使用其他编号"))
        rows = [r for r in rows if r.get("dispatch_id") != entry["dispatch_id"]] + [entry]
        # Keep every live run and enough terminal history to fill the normal window.
        history = [i for i, r in enumerate(rows) if r.get("status") != "running"]
        remaining = max(0, 200 - (len(rows) - len(history)))
        keep = set(history[-remaining:]) if remaining else set()
        write(path, [r for i, r in enumerate(rows) if r.get("status") == "running" or i in keep])


def active(path, entry):
    lease = lease_path(path, entry)
    if lease is None:
        return None  # Older releases did not record a process identity.
    if not lease.is_file():
        return False
    try:
        with locked(lease, wait=False):
            return False
    except OSError as exc:
        return True if exc.errno in (11, 13, 35, 36) else None


@lru_cache(maxsize=4)
def _running(path, size, modified):
    return tuple(r for r in read(path) if isinstance(r, dict) and r.get("status") == "running")


def running(path):
    try:
        info = path.stat()
        return _running(path, info.st_size, info.st_mtime_ns)
    except (ValueError, OSError):
        return ()


def record_key(row):
    return row.get("dispatch_id"), row.get("session_id"), row.get("started_at")


def recover(path, *, historical=None):
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        return
    rows = running(path)
    def terminal(row):
        if row.get("status") == "running":
            if active(path, row) is False:
                return "aborted"
            if historical and not row.get("run_token"):
                return historical.get(record_key(row))
        return None
    if not any(terminal(r) for r in rows if isinstance(r, dict)):
        return
    with locked(path.with_suffix(".json.os-lock")):
        rows = read(path)
        changed = False
        for row in rows:
            if isinstance(row, dict) and (status := terminal(row)):
                row.update(status=status, ended_at=stamp())
                changed = True
                lease = lease_path(path, row)
                if lease:
                    cleanup_marker(lease)
                    cleanup_marker(lease.with_suffix(".cancel"))
        if changed:
            write(path, rows)


def request_stop(dispatch_id, expected_token="", path=None, *, attempt_id=None):
    path = path or log_path()
    with locked(path.with_suffix(".json.os-lock")):
        row = next((r for r in read(path) if isinstance(r, dict) and r.get("dispatch_id") == dispatch_id), None)
        if attempt_id and (not row or row.get("attempt_id") != attempt_id or row.get("status") != "running"):
            # The DB flag also covers the interval before this attempt publishes its lease.
            if expected_token:
                raise ValueError(localize("这笔任务已结束或已重新启动"))
            return
        if not row or row.get("status") != "running":
            raise ValueError(localize("这笔任务已结束或找不到记录"))
        if expected_token and row.get("run_token") != expected_token:
            raise ValueError(localize("这笔任务已经重新启动，请刷新后重试"))
        lease = lease_path(path, row)
        if not lease or active(path, row) is not True:
            raise ValueError(localize("这笔任务当前没有可确认的本机启动器"))
        # The owner watches its own random token and terminates only its own child.
        lease.with_suffix(".cancel").touch()


def mark_legacy_ended(dispatch_id, path=None):
    """Record a user-confirmed end for an old standalone entry with no process identity."""
    import routing
    path = path or log_path()
    with locked(path.with_suffix(".json.os-lock")):
        rows = read(path)
        row = next((r for r in rows if isinstance(r, dict) and r.get("dispatch_id") == dispatch_id), None)
        if not row or row.get("status") != "running" or row.get("run_token"):
            raise ValueError(localize("仅支持手动归档仍显示运行中的旧版记录"))
        with routing.connection() as db:
            job = db.execute("SELECT status,trace FROM jobs WHERE id=?", (dispatch_id,)).fetchone() if db else None
        if job and job["status"] == "running":
            trace = json.loads(job["trace"])
            pid = trace.get("worker") or trace.get("launch_pid")
            if not pid or routing.worker_alive(pid):
                raise ValueError(localize("派单后台仍在运行，请先确认任务已结束"))
        row.update(status="aborted", ended_at=stamp(), end_reason="user_confirmed")
        write(path, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Control a monitor-launched Codex task")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--cancel", metavar="DISPATCH_ID", help="request cancellation of a live monitored run")
    action.add_argument("--mark-ended", metavar="DISPATCH_ID", help="mark a verified-ended legacy record; does not signal processes")
    args = parser.parse_args()
    try:
        if args.cancel:
            request_stop(args.cancel)
            print(localize("已请求中止该任务"))
        else:
            mark_legacy_ended(args.mark_ended)
            print(localize("这笔旧记录已标记为已中止"))
    except (OSError, ValueError) as exc:
        parser.exit(1, str(exc) + "\n")
