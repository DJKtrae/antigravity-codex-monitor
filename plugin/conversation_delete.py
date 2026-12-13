"""Delete the native conversation identified by a monitor launch and its dispatch history."""
from monitor_language import localize
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import queue
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import NamedTuple

import dispatch_log
import codex_context
import dsh_control
import dispatch_workspace
from executables import codex_command
from interaction_io import stdout_queue
import dsh_groups
import followup_hook
import legacy_dispatch
import resource_arbitration as arbitration
import routing


class Dispatch(NamedTuple):
    executor: str | None
    native: str
    owner: str
    status: str | None
    stamp: int | str | None
    title: str = ""


class ReopenRequiredError(ValueError):
    """The confirmation ticket can no longer be applied; the user must reopen the dialog."""

    code = "reopen_required"

    def __init__(self, message, reason=""):
        super().__init__(message)
        self.reason = reason or None


def _failure(message, reason=""):
    error = ValueError(message)
    error.reason = reason or None
    return error


MONITOR_ONLY_MODES = ("monitor_only",)
MONITOR_ONLY_CONFIRM_TTL_MS = 120_000


def delete_codex(sid):
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", sid):
        raise ValueError(localize("Codex 会话编号无效"))
    cli = routing.executable("codex")
    if not cli:
        raise ValueError(localize("请安装支持删除会话的 Codex CLI 后再试"))
    command = [*codex_command(cli), "app-server"]
    if os.name == "nt":
        command = [sys._base_executable, "-I", str(Path(__file__).with_name("windows_job.py")), *command]
    with subprocess.Popen(command, env=routing.codex_environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        lines = stdout_queue(proc.stdout)
        deadline = time.monotonic() + 25
        def send(method, params, request_id=None):
            msg = {"method": method, "params": params}
            if request_id is not None:
                msg["id"] = request_id
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def response(request_id):
            while time.monotonic() < deadline:
                try:
                    line = lines.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    break
                if line is None:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
            raise ValueError(localize("Codex 删除服务未返回结果，请刷新后重试"))
        try:
            send("initialize", {"clientInfo": {"name": "antigravity-monitor", "version": "1"},
                                "capabilities": {"experimentalApi": True}}, 1)
            init = response(1)
            if Path(init.get("result", {}).get("codexHome", "")).resolve() != routing.codex_home().resolve():
                raise ValueError(localize("Codex 会话目录与监控面板不一致"))
            send("initialized", {})
            send("thread/delete", {"threadId": sid}, 2)
            reply = response(2)
            if "result" not in reply:
                error = reply.get("error", {})
                if error.get("code") == -32601:
                    raise ValueError(localize("此版本 Codex CLI 尚不支持永久删除，请更新后再试"))
                # A retry can arrive after native deletion but before the monitor commit.
                detail = str(error.get("message", ""))
                if not (sid in detail and ("not found" in detail.lower() or "no rollout found" in detail.lower())
                        and not any(p.name.endswith((".jsonl", ".jsonl.zst")) for name in ("sessions", "archived_sessions")
                                    for p in (routing.codex_home() / name).rglob(f"*{sid}.jsonl*"))):
                    raise ValueError(localize("Codex 删除失败：") + (detail or localize("请刷新后重试")))
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            if os.name == "nt":
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    dsh_control.kill_windows_tree(proc)
            else:
                dsh_control.kill_posix_group(proc)


@contextmanager
def dsh_lease(directory):
    path = directory / "session.lock"
    busy = localize("DSH 正在使用这段对话，请先结束会话再删除")
    if os.name != "nt":
        try:
            with dispatch_log.locked(path, wait=False):
                yield
        except BlockingIOError as exc:
            raise ValueError(busy) from exc
        return
    # DSH hashes the lexical absolute path. A short name or junction in DSH_HOME
    # can name the same session as its fully resolved path with a different semaphore.
    names = {os.path.abspath(path).lower(), str(directory.resolve() / path.name).lower()}
    with ExitStack() as held:
        for name in sorted(names):
            held.enter_context(windows_dsh_lease(name, busy))
        yield


@contextmanager
def windows_dsh_lease(name, busy):
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateSemaphoreW.argtypes = [ctypes.c_void_p, wintypes.LONG, wintypes.LONG, wintypes.LPCWSTR]
    api.CreateSemaphoreW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.ReleaseSemaphore.argtypes = [wintypes.HANDLE, wintypes.LONG, ctypes.c_void_p]
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    digest = hashlib.sha256(name.encode()).hexdigest()
    handle = api.CreateSemaphoreW(None, 1, 1, "Local\\dsh-session-lock-" + digest)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if api.WaitForSingleObject(handle, 0) != 0:
            raise ValueError(busy)
        try:
            yield
        finally:
            api.ReleaseSemaphore(handle, 1, None)
    finally:
        api.CloseHandle(handle)


def safe_child(root, path):
    if path.resolve() != root.resolve() / path.relative_to(root):
        raise ValueError(localize("会话目录包含重定向路径，已停止删除"))
    return path


def delete_dsh(sid):
    if not re.fullmatch(r"session-[A-Za-z0-9_-]{1,128}", sid):
        raise ValueError(localize("DSH 会话编号无效"))
    home = Path(os.path.abspath(dsh_groups.home()))
    sessions = safe_child(home, home / "sessions")
    folders = list(sessions.glob("*/" + sid))
    if len(folders) > 1:
        raise ValueError(localize("找到多个同编号的 DSH 会话目录，请核对后重试"))
    pending = safe_child(home, home / "antigravity-monitor/pending")
    pending.mkdir(parents=True, exist_ok=True)
    cache = safe_child(home, home / "storages/session_projcache/sessions" / (sid + ".json"))
    if folders:
        directory = safe_child(sessions, folders[0])
        safe_child(directory, directory / "session.lock")
        with dsh_lease(directory):
            shutil.rmtree(directory)
    cache.unlink(missing_ok=True)
    (pending / (sid + ".json")).unlink(missing_ok=True)
    # WorkspaceRegistry is owned by the desktop process. Consume this even after an offline deletion.
    dsh_groups.atomic_write(pending / ("removed-" + sid + ".json"), json.dumps({"session": sid}).encode())


def codex_family(sid):
    from dashboard_server import state_database
    path = state_database()
    if path.parent.resolve() != routing.codex_home().resolve() or not path.is_file():
        return {sid}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='thread_spawn_edges'").fetchone():
            return {sid}
        rows = db.execute("""WITH RECURSIVE family(id) AS (
            VALUES (?) UNION SELECT e.child_thread_id FROM thread_spawn_edges e JOIN family ON e.parent_thread_id=family.id)
            SELECT id FROM family""", (sid,))
        return {row[0] for row in rows}


def launcher_key(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def finish_launcher_cleanup(db, path):
    keys = {row[0] for row in db.execute("SELECT record FROM deleted_launchers")}
    if keys:
        launches = dispatch_log.read(path)
        remaining = [r for r in launches if launcher_key(r) not in keys]
        if len(remaining) != len(launches):
            dispatch_log.write(path, remaining)
        db.execute("DELETE FROM deleted_launchers")


def recover_launcher_cleanup(path):
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        return
    with routing.connection() as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='deleted_launchers'").fetchone():
            return
        if not db.execute("SELECT 1 FROM deleted_launchers LIMIT 1").fetchone():
            return
    with routing.connection(True) as db, dispatch_log.locked(path.with_suffix(".json.os-lock")):
        finish_launcher_cleanup(db, path)


def deletion(dispatch_id, session_id, conversation_id="", all_history=False, confirmation=""):
    """Reserve the confirmed native family before releasing the ledger for slow native I/O."""
    routing.identity(dispatch_id)
    routing.identity(session_id)
    scope = "" if all_history else routing.identity(conversation_id)
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        raise ValueError(localize("当前面板处于只读验证模式"))
    path = dispatch_log.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    recover_launcher_cleanup(path)
    # A process lock serializes confirmations without blocking unrelated dispatches.
    if not confirmation:
        with routing.connection(True) as db, dispatch_log.locked(path.with_suffix(".json.os-lock")):
            _, group, executor, native, _, revision, _ = deletion_plan(db, path, dispatch_id, session_id, scope)
        return {"confirmation": revision, "count": len(group), "executor": executor,
                "native": bool(native) and executor not in ("claude", "agy")}
    with dispatch_log.locked(path.with_suffix(".deletion.lock")):
        reservation_id = ""
        attempt_id = ""
        family = set()
        executor = ""
        with routing.connection(True) as db, dispatch_log.locked(path.with_suffix(".json.os-lock")):
            launches, group, executor, native, family, revision, _ = deletion_plan(db, path, dispatch_id, session_id, scope)
            if confirmation != revision:
                raise ValueError(localize("这段对话已有变化，请重新打开删除菜单确认"))
            for sid in family:
                db.execute("INSERT OR IGNORE INTO deleting_sessions VALUES (?,?,?)", (executor, sid, revision))
                owner = db.execute("SELECT revision FROM deleting_sessions WHERE executor=? AND native=?", (executor, sid)).fetchone()[0]
                if owner != revision:
                    raise ValueError(localize("这段原生会话的删除正在进行，请刷新后重试"))
            if native and executor not in ("claude", "agy"):
                # Reserve the complete native family in the user-level database
                # before the ledger write lock is released for slow native I/O.
                row = db.execute("SELECT attempt_id FROM jobs WHERE id=?", (dispatch_id,)).fetchone()
                attempt_id = (row[0] if row else "") or ""
                ledger_id, ledger_path = routing._ledger_identity()
                resources = [{
                    "resource_kind": "native-delete",
                    "resource_key": routing.session_resource_key(executor, sid),
                    "mode": "exclusive",
                    "executor": executor,
                    "conversation_id": scope,
                    "resource_path": sid,
                } for sid in family]
                try:
                    reservation_id = arbitration.reserve(
                        resources, dispatch_id=dispatch_id, attempt_id=attempt_id,
                        ledger_id=ledger_id, ledger_path=ledger_path, worker_pid=os.getpid())
                except arbitration.ReservationConflict as exc:
                    raise ValueError(localize("这段原生会话仍被其他账本的任务、压缩或删除占用，请等待完成")) from exc
                routing.defer_reservation(reservation_id, attempt_id)
        try:
            if native and executor not in ("claude", "agy"):
                (delete_codex if executor == "codex" else delete_dsh)(native)
        except Exception:
            with routing.connection(True) as db:
                db.execute("DELETE FROM deleting_sessions WHERE revision=?", (revision,))
            arbitration.release(reservation_id)
            raise
        try:
            with routing.connection(True) as db:
                targets = _workspace_targets(db, group)
                finish_deletion(db, group, launches)
                db.execute("DELETE FROM deleting_sessions WHERE revision=?", (revision,))
            recover_launcher_cleanup(path)
            _release_workspaces(targets)
        finally:
            # A partial native cleanup still reopens the entry for a retry; the
            # next confirmation rescans the family and revision.
            arbitration.release(reservation_id)
    return {"deleted": True, "dispatch_ids": list(group)}


def _prompt_title(text):
    first = next((line.strip() for line in str(text or "").splitlines() if line.strip()), "")
    return first[:180]


def _workspace_targets(db, group):
    """Checkouts recorded by the tasks about to be deleted, grouped by owner."""
    if not group:
        return {}
    placeholders = ",".join("?" for _ in group)
    targets = {}
    for row in db.execute(f"SELECT id,conversation,trace FROM jobs WHERE id IN ({placeholders})",
                          tuple(group)):
        try:
            trace = json.loads(row["trace"] or "{}")
        except ValueError:
            continue
        target = dispatch_workspace.plan_target(trace)
        if target:
            targets.setdefault(row["conversation"], set()).add(target)
    return targets


def _release_workspaces(targets):
    """Remove checkouts for conversations that no longer have any task."""
    if not targets:
        return []
    results = []
    with routing.connection() as db:
        for owner, paths in targets.items():
            if db is not None and db.execute(
                    "SELECT 1 FROM jobs WHERE conversation=? LIMIT 1", (owner,)).fetchone():
                continue
            results.extend(dispatch_workspace.release_checkouts(paths))
    return results


def deletion_plan(db, path, dispatch_id, session_id, scope, *, monitor_only=False):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    deleted = set()
    if version >= 18 and db.execute("SELECT 1 FROM sqlite_master WHERE name='deleted_monitor_associations'").fetchone():
        deleted = {row[0] for row in db.execute("SELECT dispatch_id FROM deleted_monitor_associations")}
    launches = [r for r in dispatch_log.read(path)
                if not (isinstance(r, dict) and r.get("dispatch_id") in deleted)]
    launch_by_id = {r["dispatch_id"]: r for r in launches if isinstance(r, dict) and r.get("dispatch_id")
                    and r.get("direction", "ag_to_codex") == "ag_to_codex"}
    records = {}
    for row in db.execute("""SELECT id,conversation,executor,status,updated,resume,prompt,
            json_extract(trace,'$.session_id') AS native, json_extract(trace,'$.resume_session_id') AS resumed,
            json_extract(trace,'$.handoff_from') AS handoff FROM jobs"""):
        if row["id"] in deleted:
            continue
        launch = launch_by_id.get(row["id"], {}) if row["executor"] == "codex" else {}
        sid = row["native"] or launch.get("session_id") or row["resumed"] or ("" if row["handoff"] else row["resume"])
        records[row["id"]] = Dispatch(row["executor"], sid or "", row["conversation"], row["status"],
                                      row["updated"], _prompt_title(row["prompt"]))
    for did, r in launch_by_id.items():
        records.setdefault(did, Dispatch("codex", r.get("session_id") or "", "", r.get("status"),
                                         r.get("started_at"), _prompt_title(r.get("prompt_preview"))))
    # Releases predating the job database may only have a native ID in the host's launch receipt.
    selected = records.get(dispatch_id)
    if selected and scope and selected.owner and selected.owner != scope:
        raise _failure(localize("这条派发记录不属于当前对话"), "scope_mismatch")
    if not selected or (not selected.owner and scope) or (not selected.native and session_id != dispatch_id):
        history = legacy_dispatch.conversation_launches(scope) if scope else legacy_dispatch.history()
        proof = next((item for item in history if item.dispatch == dispatch_id and
                      (not selected or not selected.native or not item.session or selected.native == item.session)), None)
        if proof:
            selected = records[dispatch_id] = Dispatch("codex", (selected and selected.native) or proof.session,
                proof.conversation, selected.status if selected else "completed", selected.stamp if selected else proof.started,
                selected.title if selected else "")
    if monitor_only and not scope:
        raise ValueError(localize("缺少当前对话，无法删除 Monitor 记录"))
    if not selected or (scope and selected.owner != scope) or session_id not in (dispatch_id, selected.native):
        raise ValueError(localize("找不到所选对话的派发记录，请刷新面板"))
    executor, native = selected.executor, selected.native
    family = {native} if native else set()
    if native and executor == "codex":
        family = codex_family(native)
    if native and not monitor_only:
        family.update(r[0] for r in db.execute("""SELECT native FROM deleting_sessions WHERE executor=? AND revision=(
            SELECT revision FROM deleting_sessions WHERE executor=? AND native=?)""", (executor, executor, native)))
    if not monitor_only and executor == "codex" and version >= 16:
        for sid in family:
            codex_context.require_idle(db, sid, routing.now_ms())
    group = {did: entry for did, entry in records.items() if did == dispatch_id
             or (entry.executor == executor and entry.native in family)}
    if monitor_only and any(entry.owner != scope for entry in group.values()):
        # A native family can merge jobs from different owners. Never let one
        # owner's confirmation delete another owner's dispatch history.
        raise _failure(localize("任务归属已变化，请刷新历史并重新选择"), "scope_mismatch")
    if any(entry.executor is None and entry.native in family and entry.status == "pending" for entry in records.values()):
        raise _failure(localize("这段对话还有待派任务，请等任务结束再删除"), "active")
    if any(entry.status not in ("completed", "failed", "aborted") for entry in group.values()) or any(
            launch_by_id.get(did, {}).get("status") == "running" for did in group):
        raise _failure(localize("这段对话仍有未结束的派单，请等任务结束再删除"), "active")
    if executor not in routing.EXECUTORS:
        raise ValueError(localize("无法确定这段对话使用的执行器"))
    revision = hashlib.sha256(json.dumps(sorted(group.items()), ensure_ascii=True).encode()).hexdigest()
    title = selected.title or next((entry.title for entry in group.values() if entry.title), "")
    return launches, group, executor, native, family, revision, title


def finish_deletion(db, group, launches):
    followup_hook.remove_receipts(db, group)
    retired = [(launcher_key(r),) for r in launches if isinstance(r, dict) and r.get("dispatch_id") in group]
    if retired:
        db.execute("CREATE TABLE IF NOT EXISTS deleted_launchers(record TEXT PRIMARY KEY)")
        db.executemany("INSERT OR IGNORE INTO deleted_launchers VALUES(?)", retired)
    ids = [(did,) for did in group]
    db.execute("CREATE TABLE IF NOT EXISTS retained_route_owners(conversation TEXT PRIMARY KEY)")
    db.executemany("""INSERT OR IGNORE INTO retained_route_owners
        SELECT conversation FROM jobs JOIN routes USING(conversation) WHERE id=? AND started IS NOT NULL""", ids)
    for table, key in (("job_events", "job_id"), ("jobs", "id")):
        db.executemany(f"DELETE FROM {table} WHERE {key}=?", ids)
    if followup_hook.has_directory_index(db):
        db.executemany("""DELETE FROM followup_directories WHERE conversation=? AND
            NOT EXISTS (SELECT 1 FROM jobs WHERE conversation=followup_directories.conversation)""",
                       [(owner,) for owner in {entry.owner for entry in group.values()}])


def finish_monitor_deletion(db, group, launches, scope, native):
    """Remove ledger rows and remember the association, leaving native data untouched."""
    finish_deletion(db, group, launches)
    routing.mark_monitor_association_deleted(db, list(group), native=native, scope=scope)


def _issue_monitor_token(db, scope, dispatch_id, session_id, revision):
    now = routing.now_ms()
    db.execute("DELETE FROM deletion_tokens WHERE expires_ms<=?", (now,))
    token = secrets.token_urlsafe(24)
    expires = now + MONITOR_ONLY_CONFIRM_TTL_MS
    db.execute("""INSERT INTO deletion_tokens(token,scope,dispatch_id,session_id,revision,issued_ms,expires_ms)
                  VALUES(?,?,?,?,?,?,?)""",
               (token, scope, dispatch_id, session_id, revision, now, expires))
    return token, expires


def monitor_only_deletion(dispatch_id, session_id, conversation_id="", confirmation="", mode="monitor_only",
                          all_history=False):
    """Delete only Monitor dispatch records for a conversation, never native sessions.

    The first call returns a short-lived confirmation ticket. The second call
    re-validates scope, revision and task activity before touching the ledger.
    """
    if mode not in MONITOR_ONLY_MODES:
        raise ValueError(localize("此入口仅支持删除 Monitor 记录"))
    routing.identity(dispatch_id)
    routing.identity(session_id)
    scope = routing.identity(conversation_id)
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        raise ValueError(localize("当前面板处于只读验证模式"))
    path = dispatch_log.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    recover_launcher_cleanup(path)
    if not confirmation:
        with routing.connection(True) as db, dispatch_log.locked(path.with_suffix(".json.os-lock")):
            _, group, executor, native, _, revision, title = deletion_plan(
                db, path, dispatch_id, session_id, scope, monitor_only=True)
            token, expires = _issue_monitor_token(db, scope, dispatch_id, session_id, revision)
        return {"confirmation": token, "revision": revision, "count": len(group), "title": title,
                "scope": scope, "scope_kind": "all_history" if all_history else "conversation",
                "mode": "monitor_only", "executor": executor, "native": bool(native),
                "expires_ms": expires}
    if not isinstance(confirmation, str) or not confirmation or len(confirmation) > 256:
        raise ReopenRequiredError(localize("确认已失效，请重新打开删除菜单确认"), "expired")
    rejection = ""
    reason = ""
    with dispatch_log.locked(path.with_suffix(".deletion.lock")):
        with routing.connection(True) as db, dispatch_log.locked(path.with_suffix(".json.os-lock")):
            now = routing.now_ms()
            row = db.execute("""SELECT scope,dispatch_id,session_id,revision,expires_ms
                                FROM deletion_tokens WHERE token=?""", (confirmation,)).fetchone()
            if row is None:
                rejection = localize("确认已失效，请重新打开删除菜单确认")
                reason = "expired"
            elif row["expires_ms"] <= now:
                db.execute("DELETE FROM deletion_tokens WHERE token=?", (confirmation,))
                rejection = localize("确认已过期，请重新打开删除菜单确认")
                reason = "expired"
            elif (row["scope"] != scope or row["dispatch_id"] != dispatch_id or row["session_id"] != session_id):
                db.execute("DELETE FROM deletion_tokens WHERE token=?", (confirmation,))
                rejection = localize("确认与当前对话不匹配，请重新打开删除菜单确认")
                reason = "scope_mismatch"
            else:
                try:
                    launches, group, executor, native, family, revision, title = deletion_plan(
                        db, path, dispatch_id, session_id, scope, monitor_only=True)
                except ValueError as exc:
                    # Activity, ownership or record changes invalidate the preview.
                    db.execute("DELETE FROM deletion_tokens WHERE token=?", (confirmation,))
                    rejection = str(exc)
                    reason = getattr(exc, "reason", None) or ""
                else:
                    if revision != row["revision"]:
                        db.execute("DELETE FROM deletion_tokens WHERE token=?", (confirmation,))
                        rejection = localize("这段对话已有变化，请重新打开删除菜单确认")
                        reason = "revision_changed"
                    else:
                        db.execute("DELETE FROM deletion_tokens WHERE token=?", (confirmation,))
                        finish_monitor_deletion(db, group, launches, scope, native)
        if not rejection:
            recover_launcher_cleanup(path)
    if rejection:
        raise ReopenRequiredError(rejection, reason)
    return {"deleted": True, "mode": "monitor_only", "dispatch_ids": list(group)}


def monitor_only_result(**args):
    try:
        return monitor_only_deletion(**args)
    except (ValueError, OSError, sqlite3.Error) as exc:
        result = {"error": str(exc)}
        if getattr(exc, "code", None):
            result["code"] = exc.code
        if getattr(exc, "reason", None):
            result["reason"] = exc.reason
        return result


def result(**args):
    try:
        return deletion(**args)
    except (ValueError, OSError, sqlite3.Error) as exc:
        return {"error": str(exc)}
