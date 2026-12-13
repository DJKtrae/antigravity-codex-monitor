"""Explicit, panel-only compaction for the current Monitor-owned Codex turn."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import time
import uuid

import codex_app_server
import codex_context
from executables import codex_command
from interaction_io import stdout_queue
from monitor_language import localize
import resource_arbitration as arbitration
import routing


def _store(db, did, action):
    db.execute("UPDATE jobs SET context_action=? WHERE id=?", (json.dumps(action) if action else None, did))


def request(conversation_id, dispatch_id, session_id, turn_id, action):
    for value in (conversation_id, dispatch_id, session_id, turn_id):
        routing.identity(value)
    if action not in ("start", "queue", "cancel"):
        raise ValueError(localize("无效的压缩请求"))
    with routing.connection(True) as db:
        row = db.execute("""SELECT status,attempt_id,cancel_requested,context_action,trace,conversation,
            reservation_id FROM jobs
            WHERE id=? AND conversation=? AND executor='codex' AND native_session_id=? AND native_turn_id=?""",
            (dispatch_id, conversation_id, session_id, turn_id)).fetchone()
        head = routing.native_session_head(db, "codex", session_id)
        if not row or not head or head["id"] != dispatch_id:
            raise ValueError(localize("会话已更新，请在最新任务中压缩"))
        previous = json.loads(row["context_action"] or "{}")
        if action == "cancel":
            if previous.get("state") != "queued":
                raise ValueError(localize("没有可取消的压缩请求"))
            _store(db, dispatch_id, None)
            arbitration.release_kinds(previous.get("reservation_id"), ("compact",))
            return {"state": "idle"}
        if db.execute("SELECT 1 FROM deleting_sessions WHERE executor='codex' AND native=?", (session_id,)).fetchone():
            raise ValueError(localize("正在删除这段原生会话，请等待删除完成"))
        if previous.get("state") == "completed":
            return {"state": "completed"}
        codex_context.require_idle(db, session_id, routing.now_ms())
        trace = json.loads(row["trace"])
        ctx = trace.get("codex_context") or {}
        running = row["status"] == "running"
        if (row["status"] not in ("completed", "running", "aborted", "failed") or
                running != (action == "queue") or
                (running and (row["cancel_requested"] or not trace.get("can_queue_compaction") or ctx.get("compacting")))):
            raise ValueError(localize("当前任务暂时无法压缩，请稍后重试"))
        if running and previous.get("state") == "queued":
            return {"state": "queued"}
        job = dict(id=dispatch_id, attempt_id=row["attempt_id"], executor="codex",
                   conversation=row["conversation"], reservation_id=row["reservation_id"] or "")
        try:
            reservation_id = routing._reserve_native(db, job, ("compact",), session_id)
        except routing.ResourceConflictError as exc:
            raise ValueError(localize("这段原生会话仍被其他账本的任务或删除占用，请等待完成")) from exc
        state = "queued" if running else "running"
        ticket = uuid.uuid4().hex
        item = dict(state=state, ticket=ticket, updated_ms=routing.now_ms(), count=ctx.get("compactions", 0),
                    reservation_id=reservation_id)
        _store(db, dispatch_id, item)
        if not running:
            # The child checks its ticket after the transaction commits. No CLI
            # call or network wait holds the dispatch ledger's write lock.
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), dispatch_id, ticket, str(routing.database())],
                             env=routing.codex_environment(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return {"state": state}


def take_queued(db, did, attempt, trace):
    row = db.execute("SELECT context_action,status FROM jobs WHERE id=? AND attempt_id IS ?", (did, attempt)).fetchone()
    if not row or not row["context_action"]:
        return None
    item = json.loads(row["context_action"])
    if item["state"] != "queued":
        return None
    # Skip duplicate summarization after an automatic compaction, and never
    # launch work from an interrupted, failed or superseded attempt.
    sid = trace.get("session_id")
    head = routing.native_session_head(db, "codex", sid)
    if (row["status"] != "completed" or not head or head["id"] != did
            or (trace.get("codex_context") or {}).get("compactions", 0) > item["count"]):
        arbitration.release_kinds(item.get("reservation_id"), ("compact",))
        _store(db, did, None)
        return None
    item.update(state="running", updated_ms=routing.now_ms())
    _store(db, did, item)
    return item["ticket"]


def run(did, ticket, ledger=""):
    with routing.use_ledger(ledger):
        return _run(did, ticket)


def _run(did, ticket):
    # BEGIN IMMEDIATE synchronizes with request() even on a very fast child.
    with routing.connection(True) as db:
        row = db.execute("""SELECT native_session_id,native_turn_id,trace,context_action FROM jobs
                          WHERE id=? AND executor='codex' AND status!='running'""", (did,)).fetchone()
        item = json.loads(row["context_action"] or "{}") if row else {}
        if item.get("ticket") != ticket or item.get("state") != "running":
            return
        sid, tid = row["native_session_id"], row["native_turn_id"]
        trace = json.loads(row["trace"])
        head = routing.native_session_head(db, "codex", sid)
        reservation_id = item.get("reservation_id")
    try:
        if not head or head["id"] != did or routing.now_ms() - item["updated_ms"] > 20_000:
            raise ValueError(localize("会话已更新，请在最新任务中压缩"))
        context = compact(sid, tid, trace)
        item.update(state="completed", context=context)
    except Exception as exc:
        item.update(state="failed", error=str(exc)[:360] or localize("压缩失败，请稍后重试"))
    try:
        with routing.connection(True) as db:
            item.update(updated_ms=routing.now_ms())
            db.execute("""UPDATE jobs SET context_action=? WHERE id=?
                       AND json_extract(context_action,'$.ticket')=?""", (json.dumps(item), did, ticket))
    finally:
        # A partial compaction still releases the exclusive native reservation;
        # the next request revalidates the session head before starting again.
        arbitration.release_kinds(reservation_id, ("compact",))


def compact(sid, tid, trace):
    cli = routing.executable("codex")
    if not cli:
        raise ValueError(localize("未找到 Codex CLI"))
    command = [*codex_command(cli), "app-server", "--listen", "stdio://"]
    if os.name == "nt":
        command = [sys._base_executable, "-I", str(Path(__file__).with_name("windows_job.py")), *command]
    with subprocess.Popen(command, cwd=trace.get("workdir"), env=routing.codex_environment(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        try:
            return exchange(child, sid, tid, trace.get("codex_context") or {})
        finally:
            codex_app_server.shutdown(child, 3)


def exchange(child, sid, tid, initial, timeout=180):
    """Acknowledge only the matching compaction turn, never the empty RPC receipt."""
    lines = stdout_queue(child.stdout)
    deadline = time.monotonic() + timeout

    def send(rid, method, **params):
        message = dict(method=method, params=params)
        if rid is not None:
            message["id"] = rid
        child.stdin.write(json.dumps(message) + "\n")
        child.stdin.flush()

    def receive():
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                raise ValueError(localize("Codex 压缩连接已关闭，请刷新后检查"))
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if "method" in msg and "id" in msg:
                raise ValueError(localize("压缩需要额外交互，请在 Codex 中处理"))
            if "error" in msg:
                error = msg["error"] or {}
                if error.get("code") == -32601:
                    raise ValueError(localize("当前 Codex CLI 不支持手动压缩，请升级后再试"))
                raise ValueError(error.get("message") or localize("压缩失败，请稍后重试"))
            return msg
        raise ValueError(localize("压缩超时，请刷新会话后重试"))

    def reply(rid):
        while True:
            message = receive()
            if message.get("id") == rid:
                return message["result"]

    send(1, "initialize", clientInfo=dict(name="dispatch_monitor", version="1"), capabilities={})
    home = reply(1).get("codexHome")
    if not home or Path(home).resolve() != routing.codex_home().resolve():
        raise ValueError(localize("Codex 会话目录与监控面板不一致"))
    send(None, "initialized")
    send(2, "thread/resume", threadId=sid, excludeTurns=True)
    thread = reply(2)["thread"]
    if thread["id"] != sid or (thread.get("status") or {}).get("type") == "active":
        raise ValueError(localize("会话已更新，请在最新任务中压缩"))
    turns = thread.get("turns") or []
    if not turns:
        send(3, "thread/turns/list", threadId=sid, limit=1)
        turns = reply(3)["data"]
    if not turns or turns[-1]["id"] != tid or turns[-1].get("status") not in ("completed", "interrupted", "failed"):
        raise ValueError(localize("会话已更新，请在最新任务中压缩"))

    send(4, "thread/compact/start", threadId=sid)
    turn = None
    acknowledged = compacted = finished = False
    result = {"codex_context": {"compactions": initial.get("compactions", 0) + 1}}
    if initial.get("window"):
        result["codex_context"]["window"] = initial["window"]
    while not (acknowledged and finished):
        msg = receive()
        if msg.get("id") == 4 and "result" in msg:
            acknowledged = True
            continue
        method, params = msg.get("method"), msg.get("params") or {}
        if params.get("threadId") != sid:
            continue
        event = params.get("turn") or {}
        current = params.get("turnId") or event.get("id")
        if not current or current == tid:
            continue
        if method == "turn/started" and not turn:
            turn = current
        if current != turn:
            continue
        if method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") or {}
            codex_context.record_usage(result, (usage.get("last") or {}).get("totalTokens"),
                                       usage.get("modelContextWindow"), routing.now_ms())
        elif method == "thread/compacted" or (method == "item/completed" and
                                               (params.get("item") or {}).get("type") == "contextCompaction"):
            compacted = True
        elif method == "error" and not params.get("willRetry"):
            raise ValueError((params.get("error") or {}).get("message") or localize("压缩失败，请稍后重试"))
        elif method == "turn/completed":
            if event["status"] != "completed":
                raise ValueError((event.get("error") or {}).get("message") or localize("压缩失败，请稍后重试"))
            compacted |= any(i.get("type") == "contextCompaction" for i in event.get("items", []))
            finished = True
    if not compacted:
        raise ValueError(localize("Codex 未确认压缩完成，请刷新会话后检查"))
    result["codex_context"].setdefault("updated_ms", routing.now_ms())
    return result["codex_context"]


if __name__ == "__main__":
    run(*sys.argv[1:])
