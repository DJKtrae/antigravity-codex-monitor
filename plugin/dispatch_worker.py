"""Run one claimed dispatch outside the lifetime of its MCP panel."""
from monitor_language import localize
from contextlib import ExitStack, nullcontext
import json
import os
from pathlib import Path
import re
import queue
import subprocess
import sys
import tempfile
import time

from question_detect import detect_text_question
import dsh_control
from executables import npm_dsh_command
from dsh_bridge import QuestionBridge, SteerBridge
from interaction_io import stdout_queue
import dispatch_log
import dsh_file_changes
import dispatch_workspace
import context_pack
import workspace_names
import dsh_groups
import routing
import run_models


CODEX_MODEL = os.environ.get("ANTIGRAVITY_MONITOR_CODEX_MODEL", "").strip()


def launch_model(job):
    # Use the dispatch snapshot even if the panel or environment has since changed.
    if "codex_model_source" in job.keys() and job["codex_model_source"]:
        return job["launch_codex_model"] if job["codex_model_source"] != "cli" else None
    # Older running jobs may predate model snapshots.
    return CODEX_MODEL


class EventJournal(list):
    """Keep the live view in order and write only appended or changed entries."""
    def __init__(self):
        super().__init__()
        self.saved_length = 0
        self.changed = set()

    def persist(self, db, job_id):
        if len(self) < self.saved_length:
            db.execute("DELETE FROM job_events WHERE job_id=? AND seq>=?", (job_id, len(self)))
        indices = self.changed | set(range(self.saved_length, len(self)))
        db.executemany("INSERT OR REPLACE INTO job_events VALUES (?,?,?)",
                       ((job_id, i, json.dumps(self[i], ensure_ascii=False)) for i in indices if i < len(self)))


def edit_event(events, index):
    if isinstance(events, EventJournal):
        events.changed.add(index)
    return events[index]


def save(job, trace, status="running", *, native_session=None):
    events = trace.get("events")
    data = {k: v for k, v in trace.items() if k not in ("_text_question", "_ack_forwarded")}
    attempt = job["attempt_id"]
    stamp = routing.now_ms()
    compact = None
    if isinstance(events, EventJournal):
        data = {k: v for k, v in data.items() if k not in ("events", "pending_files", "files")}
        data["event_store"] = True
    with routing.connection(True) as db:
        saved = db.execute("""UPDATE jobs SET
            status=CASE WHEN cancel_requested AND ?!='running' THEN 'aborted' ELSE ? END,
            updated=?,ended_ms=?,trace=?,transport_kind=coalesce(?,transport_kind),
            native_turn_id=coalesce(?,native_turn_id),native_rollout_path=coalesce(?,native_rollout_path)
            WHERE id=? AND attempt_id IS ? AND status='running'""",
            (status, status, stamp, stamp if status != "running" else None,
             json.dumps(data, ensure_ascii=False), trace.get("transport_kind"), trace.get("native_turn_id"),
             trace.get("native_rollout_path"), job["id"], attempt))
        if not saved.rowcount:
            if native_session:
                raise Cancelled()
            return
        if native_session:
            routing.clean_leases(db)
            routing.recover_legacy_leases(db, job["id"])
            routing.claim_session(db, job, native_session)
            db.execute("UPDATE jobs SET native_session_id=? WHERE id=?", (native_session, job["id"]))
        if trace.pop('_ack_forwarded', False):
            routing.update_forwarded_answer(db, job, delivered=True)
        if status != "running":
            routing.release_resources(db, job["id"], attempt)
            candidate = trace.get("_text_question")
            if candidate:
                routing._record_question(db, job["conversation"], job["id"], None, attempt_id=attempt or "",
                    kind="text_question", source="text", source_event_key="final-text",
                    reply_route="continue_session", payload=[candidate])
            routing.finish_question_attempt(db, job["id"], attempt)
            # Persist the DSH-host notification in the same transaction as the
            # terminal state. The helper is idempotent per attempt/status and
            # ignores an explicit user cancellation.
            import dsh_followup
            final = db.execute("SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()
            if final is not None:
                dsh_followup.enqueue_terminal_in_transaction(db, job["id"], final[0])
            if trace.get("can_queue_compaction"):
                import manual_compaction
                compact = manual_compaction.take_queued(db, job["id"], attempt, trace)
        if isinstance(events, EventJournal):
            events.persist(db, job["id"])
    if isinstance(events, EventJournal):
        events.saved_length = len(events)
        events.changed.clear()
    if compact:
        # The original app-server has closed and the job is committed before
        # the independent compaction turn starts. Its result cannot fail the job.
        manual_compaction.run(job["id"], compact)


def current_assistant_message(trace, record, item=None):
    for message in (record, item or {}):
        session = message.get("thread_id") or message.get("sessionId")
        if (session and trace.get("session_id") and session != trace["session_id"]
                or message.get("role", "assistant") != "assistant" or message.get("phase") not in (None, "final_answer", "final")
                or message.get("source") in ("history", "replay", "subagent", "tool", "stdout", "stderr")
                or any(message.get(k) for k in ("is_replay", "replayed", "historical", "parent_tool_use_id",
                                                "parent_agent_id", "subagent", "is_history"))):
            return False
    return True


def capture_final_question(trace, record, item=None):
    if not current_assistant_message(trace, record, item):
        return
    trace.pop("_text_question", None)
    question = detect_text_question(trace["final_message"])
    if question:
        trace["_text_question"] = question


def project_event(trace, record, stamp, *, detect_final=True):
    kind = record.get("type")
    if kind == "session":
        trace["session_id"] = record.get("sessionId", "")
    elif kind == "tool_call":
        call_id = record.get("callId")
        if not call_id:
            return False
        args = record.get("input") or {}
        tool = str(record.get("tool", "tool"))
        args = args if isinstance(args, dict) else {}
        command = args.get("command")
        file_path = args.get("file_path")
        if tool in ("edit", "write", "apply_patch"):
            trace.setdefault("pending_files", {})[call_id] = {"input": args, "truncated": bool(record.get("truncated"))}
        trace["events"].append(dict(kind="command", call_id=call_id, tool=tool,
                                    cmd=command or (f"{tool} {file_path}" if file_path else tool), is_shell=isinstance(command, str), started_ms=stamp, phase="waiting",
                                    ts="", exit_code=None, duration_s=None, output=""))
    elif kind == "monitor_file_changes":
        pending = trace.get("pending_files", {}).get(record.get("callId"))
        if pending is not None and trace.get("session_id") == record.get("sessionId") and isinstance(record.get("changes"), list):
            pending["committed"] = record["changes"]
        return False  # Publish with the corresponding ordinary headless receipt.
    elif kind == "tool_result":
        events = trace["events"]
        event = next((edit_event(events, i) for i in range(len(events)-1, -1, -1)
                      if events[i].get("call_id") == record.get("callId") and events[i].get("phase") == "waiting"), None)
        if event is None:
            return False
        output = record.get("result") or ""
        if not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False)
        code = record.get("exit_code")
        if not isinstance(code, int) or isinstance(code, bool):
            marker = re.search(r"(?:^|\n)\[exit code: (-?\d+)\]\s*$", output)
            code = int(marker[1]) if marker else None
        failed = record.get("status") == "error"
        event.update(output=output or str((record.get("error") or {}).get("code", "")), exit_code=code,
                     phase="error" if failed else "returned", duration_s=round((stamp-event["started_ms"])/1000, 1))
        pending = trace.get("pending_files", {}).pop(event["call_id"], None)
        if pending and not failed and code in (None, 0):
            changes = dsh_file_changes.confirmed(pending, event["tool"], output, trace.get("workdir"), record.get("truncated"))
            if changes:
                trace["events"].append({"kind": "file_change", "ts": "", "changes": changes})
                trace.setdefault("files", []).extend({"path": row["path"], "kind": row["kind"]} for row in changes)
    elif kind == "text" and record.get("text"):
        trace["events"].append(dict(kind="commentary", ts="", text=str(record["text"])))
    elif kind == "final":
        trace["final_message"] = record.get("text") or ""
        if detect_final:
            capture_final_question(trace, record)
        trace["reason"] = (record.get("reason") or {}).get("kind")
        if trace["events"] and trace["events"][-1].get("text") == trace["final_message"]:
            trace["events"].pop()
    elif kind == "error":
        trace["events"].append(dict(kind="commentary", ts="", text=record.get("message") or localize("DSH 执行失败")))
    elif kind != "status":
        return False
    # Opening a Session alone is not an execution step.
    if kind != "session":
        trace["last_event_ms"] = stamp
    return True


def publish_session(job, trace, session):
    # Publish the ID and its lease together. Keep the last accepted ID if this one conflicts.
    save(job, dict(trace, session_id=session), native_session=session)
    trace["session_id"] = session


def project_claude_event(trace, record, stamp):
    kind = record.get("type")
    if kind == "result":
        if record.get("is_error") or record.get("subtype") != "success":
            message = record.get("result") or "; ".join(map(str, record.get("errors") or []))
            return project_event(trace, {"type": "error", "message": message or "Claude Code: " + str(record.get("subtype"))}, stamp)
        usage = record.get("usage") or {}
        cached = usage.get("cache_read_input_tokens") or 0
        total_input = (usage.get("input_tokens") or 0) + cached + (usage.get("cache_creation_input_tokens") or 0)
        output = usage.get("output_tokens") or 0
        if usage:
            trace["tokens"] = dict(input=total_input, output=output, cached=cached, total=total_input + output, scope="turn")
        return project_event(trace, {"type": "final", "text": record.get("result"), "reason": {"kind": "completed"}}, stamp)
    if kind not in ("assistant", "user") or record.get("isReplay"):
        return False
    message = record.get("message") or {}
    subagent = bool(record.get("parent_tool_use_id"))
    if kind == "assistant" and message.get("model") and not subagent and not record.get("error"):
        trace["model"] = message["model"]
    changed = False
    for block in message.get("content") or []:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if kind == "assistant" and block_type == "tool_use":
            event = {"type": "tool_call", "callId": block.get("id"),
                     "tool": str(block.get("name", "tool")).lower(), "input": block.get("input")}
        elif kind == "user" and block_type == "tool_result":
            content = block.get("content")
            if isinstance(content, list) and all(isinstance(item, dict) and item.get("type") == "text" for item in content):
                content = "\n".join(item.get("text", "") for item in content)
            event = {"type": "tool_result", "callId": block.get("tool_use_id"), "result": content,
                     "status": "error" if block.get("is_error") else "success"}
        elif kind == "assistant" and block_type == "text" and not subagent:
            event = {"type": "text", "text": block.get("text")}
        else:
            continue
        changed = project_event(trace, event, stamp) or changed
    return changed


AGY_TOOL_CALL_TYPES = ("tool_call", "tool_use", "function_call", "tool")
AGY_TOOL_RESULT_TYPES = ("tool_result", "tool_response", "function_response", "tool_output")


def _agy_usage(trace, usage):
    if not isinstance(usage, dict):
        return
    def count(key):
        value = usage.get(key)
        return value if type(value) is int and value >= 0 else 0
    input_tokens = count("input_tokens")
    output_tokens = count("output_tokens")
    thinking = count("thinking_tokens")
    total = count("total_tokens") or input_tokens + output_tokens
    if not any(key in usage for key in ("input_tokens", "output_tokens", "thinking_tokens", "total_tokens")):
        return
    tokens = dict(input=input_tokens, output=output_tokens, total=total, scope="turn")
    if thinking:
        tokens["reasoning"] = thinking
    trace["tokens"] = tokens


def _agy_call(step):
    for key in ("tool_call", "tool_use", "function_call", "call"):
        value = step.get(key)
        if isinstance(value, dict):
            return value
    return step


def _agy_call_id(step, call):
    for source in (call, step):
        for key in ("id", "call_id", "tool_call_id", "tool_use_id", "step_id"):
            value = source.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value):
                return str(value)
    return ""


def _agy_tool_name(step, call, step_type):
    for source in (call, step):
        for key in ("name", "tool", "tool_name", "function_name"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return step_type or "tool"


def _agy_tool_result(step):
    for key in ("tool_result", "tool_response", "function_response", "output", "result"):
        if key not in step:
            continue
        value = step[key]
        if isinstance(value, dict):
            for inner in ("output", "result", "content", "text"):
                if inner in value:
                    value = value[inner]
                    break
        return value
    return None


def project_agy_step(trace, step, stamp):
    step_type = str(step.get("step_type") or step.get("type") or "")
    state = str(step.get("state") or "").upper()
    _agy_usage(trace, step.get("usage"))
    if step_type in ("agent_response", "assistant_response", "response"):
        delta = step.get("text_delta")
        if delta is None:
            delta = step.get("text")
        if isinstance(delta, str) and delta:
            trace["final_message"] = trace.get("final_message", "") + delta
            trace["last_event_ms"] = stamp
            return True
        return False
    call = _agy_call(step)
    result = _agy_tool_result(step)
    # A single tool step may report ACTIVE first and DONE with its result later,
    # so treat any result payload as the completion of the existing call.
    result_like = (step_type in AGY_TOOL_RESULT_TYPES
                   or any(key in step for key in ("tool_result", "tool_response", "function_response", "output"))
                   or (step_type in AGY_TOOL_CALL_TYPES and result is not None))
    if result_like:
        call_id = _agy_call_id(step, call)
        if not call_id and step.get("step_index") is not None:
            call_id = f"agy-{step['step_index']}"
        if not call_id:
            return False
        if isinstance(result, str):
            output = result
        elif result is None:
            output = ""
        else:
            output = json.dumps(result, ensure_ascii=False)
        failed = state in ("FAILED", "ERROR", "CANCELLED") or bool(step.get("is_error")) or step.get("status") == "error"
        event = {"type": "tool_result", "callId": call_id, "result": output,
                 "status": "error" if failed else "success"}
        if type(step.get("exit_code")) is int:
            event["exit_code"] = step["exit_code"]
        return project_event(trace, event, stamp)
    if step_type in AGY_TOOL_CALL_TYPES or any(isinstance(step.get(key), dict)
                                               for key in ("tool_call", "tool_use", "function_call")):
        call_id = _agy_call_id(step, call)
        if not call_id and step.get("step_index") is not None:
            call_id = f"agy-{step['step_index']}"
        if not call_id:
            return False
        args = (call.get("args") or call.get("arguments") or call.get("input")
                or call.get("parameters") or step.get("input") or step.get("arguments"))
        if isinstance(args, str):
            args = {"command": args}
        elif not isinstance(args, dict):
            args = {}
        return project_event(trace, {"type": "tool_call", "callId": call_id,
                                     "tool": _agy_tool_name(step, call, step_type), "input": args}, stamp)
    for key in ("text_delta", "text", "message"):
        value = step.get(key)
        if isinstance(value, str) and value:
            return project_event(trace, {"type": "text", "text": value}, stamp)
    return False


def project_agy_event(job, trace, record, stamp):
    kind = record.get("event")
    if kind == "init":
        init = record.get("init") if isinstance(record.get("init"), dict) else {}
        session = record.get("conversation_id") or init.get("conversation_id")
        if not routing.is_identity(session) or (job["resume"] and session != job["resume"]):
            raise ValueError(localize("Antigravity 返回的原生会话与派单不符"))
        reported = init.get("model") or record.get("model")
        if isinstance(reported, str) and reported:
            trace["reported_model"] = reported
            display = init.get("model_display") or init.get("modelDisplayName")
            if isinstance(display, str) and display:
                trace["reported_model_display"] = display
        if trace.get("session_id") != session:
            publish_session(job, trace, session)
        return True
    if kind == "step_update":
        step = record.get("step_update")
        return isinstance(step, dict) and project_agy_step(trace, step, stamp)
    if kind == "result":
        result = record.get("result")
        if not isinstance(result, dict):
            return False
        _agy_usage(trace, result.get("usage"))
        reported = result.get("model")
        if isinstance(reported, str) and reported:
            trace["reported_model"] = reported
        status = str(result.get("status") or "").upper()
        response = result.get("response")
        response = response if isinstance(response, str) else None
        if status != "SUCCESS":
            trace["failure_status"] = status or "UNKNOWN"
            message = response or str(result.get("error") or result.get("message") or "")
            return project_event(trace, {"type": "error", "message": message or localize(
                "Antigravity 执行失败：{0}", status or "UNKNOWN")}, stamp)
        text = response if response else trace.get("final_message", "")
        return project_event(trace, {"type": "final", "text": text,
                                     "reason": {"kind": "completed"}}, stamp)
    return False


def run_agy(job, trace, diagnostics):
    cli = routing.executable("agy")
    if not cli:
        raise ValueError(localize("未找到可用的 Antigravity CLI"))
    sandbox = routing.dispatch_sandbox(job["mode"])
    if sandbox == "read-only":
        mode = "plan"
    elif sandbox == "full-access":
        mode = "accept-edits"
    else:
        raise ValueError(localize("Antigravity 不支持 Monitor 的工作区写入沙盒。请选择只读任务或切换执行器。"))
    if os.name == "nt" and len(job["prompt"]) > 30_000:
        raise ValueError(localize(
            "Antigravity 提示词需作为命令行参数传递，当前长度 {0} 字符，超过 Windows 约 32,000 字符的限制。请缩短提示词或改用其他执行器。",
            len(job["prompt"])))
    args = [cli, "--print", job["prompt"], "--output-format", "stream-json", "--mode", mode]
    if mode == "accept-edits":
        # Print mode has no one to answer permission prompts, so an otherwise
        # healthy write task would stop at its first tool call.
        args.append("--dangerously-skip-permissions")
    launch_model = job["launch_agy_model"] if "launch_agy_model" in job.keys() else None
    if launch_model:
        args += ["--model", launch_model]
    if job["resume"]:
        args += ["--conversation", job["resume"]]
    env = routing.codex_environment()
    trace.update(transport_kind="agy_stream_json", sending_prompt=True)
    if launch_model:
        trace.update(model=launch_model, model_source="specified")
    save(job, trace)
    with dsh_control.live_run() as (_, flag):
        with subprocess.Popen(dsh_control.command(args, flag), cwd=job["cwd"], env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=diagnostics,
                              encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child, \
                dsh_control.watch(child, flag) as stopped:
            lines = stdout_queue(child.stdout)
            next_poll = 0
            while True:
                now = time.monotonic()
                if now >= next_poll:
                    next_poll = now + .25
                    if routing.attempt_cancelled(job["id"], job["attempt_id"]):
                        raise Cancelled()
                try:
                    line = lines.get(timeout=.25)
                except queue.Empty:
                    continue
                if line is None:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if project_agy_event(job, trace, record, routing.now_ms()):
                    if (record.get("event") in ("step_update", "result")
                            and not trace.get("failure_status") and not trace.get("prompt_received")):
                        trace.update(prompt_received=True, _ack_forwarded=True)
                    save(job, trace)
            code = child.wait()
    if stopped.is_set() or trace.get("reason") in ("aborted", "cancelled"):
        return "aborted"
    return "completed" if code == 0 and trace.get("reason") == "completed" else "failed"


def _job_value(job, key):
    try:
        return job[key] if key in job.keys() else ""
    except AttributeError:
        return job.get(key) or ""


def claude_requested(job):
    return {"model": _job_value(job, "requested_claude_model"),
            "effort": _job_value(job, "requested_claude_effort"),
            "fallback": _job_value(job, "requested_claude_fallback")}


def claude_launch_values(requested, saved=(None, None, None)):
    """A one-off dispatch override wins over the conversation preset, then the CLI default."""
    model, effort, fallback = saved if saved else (None, None, None)
    return {"model": (requested.get("model") or "").strip() or model or "",
            "effort": (requested.get("effort") or "").strip() or effort or "",
            "fallback": (requested.get("fallback") or "").strip() or fallback or ""}


def claude_args(cli, job, sandbox, launch):
    args = [cli, "--print", "--output-format", "stream-json", "--verbose", "--permission-prompts", "none"]
    if sandbox == "read-only":
        args += ["--safe-mode", "--permission-mode", "plan", "--tools", "Read,Glob,Grep",
                 "--strict-mcp-config", "--disallowedTools", "mcp__*"]
    elif sandbox == "full-access":
        args += ["--permission-mode", "acceptEdits"]
        allowed = [tool.strip() for tool in os.environ.get(
            "ANTIGRAVITY_MONITOR_CLAUDE_ALLOWED_TOOLS", "Bash").split(",") if tool.strip()]
        if allowed:
            args += ["--allowedTools", ",".join(allowed)]
    else:
        raise ValueError(localize("Claude Code 不支持 Monitor 的工作区写入沙盒。请选择只读任务或切换执行器。"))
    for flag, key in (("--model", "model"), ("--effort", "effort"), ("--fallback-model", "fallback")):
        value = (launch.get(key) or "").strip()
        if value:
            args += [flag, value]
    if job["resume"]:
        args += ["--resume", job["resume"]]
    return args


def claude_conversation_values(job):
    try:
        with routing.connection() as db:
            return routing.claude_conversation_settings(db, _job_value(job, "conversation"))
    except Exception:
        # A read-only panel or an unmigrated ledger must not block the CLI default.
        return None, None, None


def run_claude(job, trace, diagnostics):
    cli = routing.executable("claude")
    if not cli:
        raise ValueError(localize("未找到可用的 Claude Code CLI"))
    sandbox = routing.dispatch_sandbox(job["mode"])
    launch = claude_launch_values(claude_requested(job), claude_conversation_values(job))
    args = claude_args(cli, job, sandbox, launch)
    env = routing.codex_environment()
    env.pop("CLAUDECODE", None)
    trace.update(transport_kind="claude_stream_json", sending_prompt=True,
                 claude_model=launch["model"], claude_effort=launch["effort"],
                 claude_fallback=launch["fallback"])
    save(job, trace)
    with tempfile.TemporaryFile() as task, dsh_control.live_run() as (_, flag):
        task.write(job["prompt"].encode("utf-8"))
        task.seek(0)
        with subprocess.Popen(dsh_control.command(args, flag), cwd=job["cwd"], env=env, stdin=task,
                              stdout=subprocess.PIPE, stderr=diagnostics, encoding="utf-8", errors="replace",
                              start_new_session=os.name != "nt",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child, dsh_control.watch(child, flag):
            lines = stdout_queue(child.stdout)
            next_poll = 0
            while True:
                now = time.monotonic()
                if now >= next_poll:
                    next_poll = now + .25
                    if routing.attempt_cancelled(job["id"], job["attempt_id"]):
                        raise Cancelled()
                try:
                    line = lines.get(timeout=.25)
                except queue.Empty:
                    continue
                if line is None:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("type") == "system" and record.get("subtype") == "init":
                    session = record.get("session_id")
                    if not routing.is_identity(session) or (job["resume"] and session != job["resume"]):
                        raise ValueError(localize("Claude Code 返回的原生会话与派单不符"))
                    if trace.get("session_id") != session:
                        publish_session(job, trace, session)
                    trace["model"] = record.get("model") or ""
                    save(job, trace)
                elif project_claude_event(trace, record, routing.now_ms()):
                    if record["type"] in ("assistant", "result") and not record.get("is_error") and not trace.get("prompt_received"):
                        trace.update(prompt_received=True, _ack_forwarded=True)
                    save(job, trace)
            code = child.wait()
    return "completed" if code == 0 and trace.get("reason") == "completed" else "failed"


def dsh_command(cwd, env):
    cli = routing.executable("dsh")
    if not cli:
        raise ValueError(localize("找不到 DSH 启动程序"))
    shim = Path(cli)
    if os.name == "nt" and shim.suffix.lower() in (".cmd", ".bat"):
        # Invoke the entry point of the bundled Windows shim without passing cwd through cmd.exe.
        if shim.as_posix().lower().endswith("/resources/runtime/cli/bin/dsh.cmd"):
            resources = shim.parents[3]
            electron = resources.parent / "DeepSeek Harness.exe"
            archive = resources / "app.asar"
            if electron.is_file() and archive.is_file():
                env["ELECTRON_RUN_AS_NODE"] = "1"
                entry = archive / "dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js"
                return [str(electron), "--expose-internals", str(entry)]
        if command := npm_dsh_command(cli, env):
            return command
        if str(cwd).startswith("\\\\"):
            raise ValueError(localize("当前 DSH 批处理启动器无法在 UNC 工作目录运行，请使用原生可执行文件"))
    return [cli]


def run_dsh(job, trace, diagnostics, control=None):
    cwd = dispatch_workspace.workspace_path(job["cwd"])
    env = {**routing.codex_environment(), "ANTIGRAVITY_MONITOR_DSH_EFFORT": job["effort"]}
    env["ANTIGRAVITY_MONITOR_DSH_MODEL_OVERRIDE"] = job.get("dsh_model") or ""
    env["ANTIGRAVITY_MONITOR_DSH_EFFORT_OVERRIDE"] = job.get("dsh_effort") or ""
    sandbox = routing.dispatch_sandbox(job["mode"])
    args = [*dsh_command(cwd, env), "headless"]
    if os.environ.get("ANTIGRAVITY_MONITOR_DSH_STORED_AUTH") == "1":
        args += ["--patch", str(routing.ROOT / "dsh-stored-auth.yml")]
    args += ["--patch", str(routing.ROOT / "dsh-effort.yml")]
    if job.get("dsh_allow_subagents") == 0:
        args += ["--patch", str(routing.ROOT / "dsh-no-subagent.yml")]
    # Fail closed when the packaged isolation patch is unavailable: silently
    # inheriting the desktop profile would let the dispatch register the chat
    # MCP and recursively dispatch more tasks.
    headless_patch = routing.ROOT / "dsh-headless.yml"
    if not headless_patch.is_file():
        raise ValueError(localize("DSH 缺少 headless 插件隔离配置，请升级 Monitor 包：{0}", headless_patch))
    args += ["--patch", str(headless_patch)]
    args += ["--json", "--permission-mode",
             "danger-full-access" if sandbox == "full-access" else sandbox, "--approval-policy", "never"]
    if job["resume"]:
        args += ["--session-id", job["resume"]]
    with (tempfile.TemporaryFile() as task, tempfile.TemporaryDirectory(prefix="dsh-questions-") as private,
          (nullcontext(control) if control else dsh_control.live_run()) as (_, flag)):
        bridge = QuestionBridge(private, job)
        steer_bridge = SteerBridge(private, job)
        env.update(AGCM_DSH_QDIR=private, AGCM_DSH_STEER_DIR=private, AGCM_DSH_ATTEMPT=job.get("attempt_id") or "",
                   AGCM_DSH_SESSION=job["resume"] or "")
        trace["transport_kind"] = "dsh_headless_bridge"
        save(job, trace)
        task.write(job["prompt"].encode("utf-8"))
        task.seek(0)
        if flag.stat().st_size:
            return "aborted"
        trace["sending_prompt"] = True
        save(job, trace)
        with subprocess.Popen(dsh_control.command([*args, "-"], flag), stdin=task, stdout=subprocess.PIPE, stderr=diagnostics, cwd=cwd,
                              env=env, start_new_session=os.name != "nt",
                              encoding="utf-8", errors="replace",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child, dsh_control.watch(child, flag) as stopped:
            lines = stdout_queue(child.stdout)
            next_poll = rescan_at = 0
            control_stamp = None
            cancelled = False
            while True:
                now = time.monotonic()
                if now >= next_poll:
                    next_poll = now + .12
                    session = trace.get("session_id")
                    # External SQLite commits and atomic bridge file publications wake
                    # the expensive checks. The deadline also covers in-place writes.
                    stamp = (session, routing.worker_change_stamp(), run_models.signature(bridge.dir))
                    if stamp != control_stamp or now >= rescan_at:
                        control_stamp, rescan_at = stamp, now + .8
                        if job.get("attempt_id") and routing.attempt_cancelled(job["id"], job["attempt_id"]):
                            cancelled = True
                            dsh_control.stop_tree(child)
                            break
                        bridge.poll(session)
                        if steer_bridge.poll(session, trace):
                            save(job, trace)
                try:
                    line = lines.get(timeout=.12)
                except queue.Empty:
                    continue
                if line is None:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("type") == "session":
                    if record.get("parent_agent_id") or record.get("source") == "subagent":
                        continue
                    session = record.get("sessionId", "")
                    if not session or (job["resume"] and session != job["resume"]):
                        raise ValueError(localize("DSH 返回的原生会话与派单不符"))
                    if trace.get("session_id") and trace["session_id"] != session:
                        continue
                    actual = record.get("cwd")
                    try:
                        correct = isinstance(actual, str) and cwd.samefile(actual)
                    except OSError:
                        correct = False
                    if not correct:
                        raise ValueError(localize("DSH 启动目录与派单不符：期望 {0}，实际 {1}", cwd, actual))
                    publish_session(job, trace, session)
                    if job.get("conversation"):
                        try:
                            names = workspace_names.WorkspaceNames([job["conversation"]])
                            title = names.for_dispatch(job["conversation"], cwd, job["prompt"])
                            dsh_groups.enqueue(trace["session_id"], cwd, title)
                            names.sync_title(cwd, title)
                        except OSError as error:
                            trace["events"].append(dict(kind="commentary", ts="", text=localize("DSH 工作区登记失败：{0}", error)))
                elif record.get("type") == "final" and not current_assistant_message(trace, record):
                    continue
                elif project_event(trace, record, routing.now_ms()):
                    if record.get("type") in ("text", "tool_call", "final") and not trace.get("prompt_received"):
                        trace.update(prompt_received=True, _ack_forwarded=True)
                    save(job, trace)
            code = child.wait()
            bridge.poll(trace.get("session_id"), exiting=True)
            if steer_bridge.poll(trace.get("session_id"), trace, exiting=True):
                save(job, trace)
            if (trace.get("_text_question") or {}).get("question", "").strip() in bridge.question_texts:
                trace.pop("_text_question", None)
            if job.get("attempt_id"):
                question = trace.pop("_text_question", None)
                if question:
                    routing.record_question(job["conversation"], job["id"], attempt_id=job["attempt_id"],
                        kind="text_question", source="text", source_event_key="final-text", reply_route="continue_session",
                        questions=[question], native_session_id=trace.get("session_id"))
                routing.close_open_questions_for_attempt(job["id"], job["attempt_id"], keep_text_for_continue=True)
    if cancelled or stopped.is_set() or trace.get("reason") in ("aborted", "cancelled"):
        return "aborted"
    return "completed" if code == 0 and trace.get("reason") == "completed" else "failed"


def project_codex_command(trace, record, stamp):
    kind = record.get("type")
    item = record.get("item") or {}
    if kind not in ("item.started", "item.updated", "item.completed") or not isinstance(item, dict) or item.get("type") != "command_execution":
        return False
    call_id = item.get("id")
    if not call_id:
        return False
    events = trace["events"]
    command = next((edit_event(events, i) for i in range(len(events)-1, -1, -1) if events[i].get("call_id") == call_id), None)
    saw_start = command is not None
    if command is None:
        command = dict(kind="command", call_id=call_id, is_shell=True, cmd=item.get("command") or "",
                       ts="", started_ms=stamp, phase="waiting", exit_code=None, duration_s=None, output="")
        events.append(command)
    elif command["phase"] != "waiting":
        return False
    output = str(item.get("aggregated_output") or "")
    if output:
        command["output"] = output[:4000] + ("\n... (truncated)" if len(output) > 4000 else "")
    if kind == "item.completed":
        code = item.get("exit_code")
        state = item.get("status")
        phase = ("interrupted" if state in ("cancelled", "interrupted", "aborted") else
                 "error" if state in ("failed", "declined") or code not in (0, None) else "returned")
        command.update(phase=phase, exit_code=code, duration_s=(stamp-command["started_ms"])/1000 if saw_start else None)
    return True


def run_codex(job, trace, diagnostics):
    cli = routing.executable("codex")
    if not cli:
        raise ValueError(localize("找不到 Codex 启动程序"))
    if os.environ.get("ANTIGRAVITY_MONITOR_CODEX_TRANSPORT") != "exec":
        import codex_app_server
        return codex_app_server.run(cli, job, trace, diagnostics, sys.modules[__name__])
    import model_catalog
    if job["effort"] in model_catalog.ADVANCED_EFFORTS:
        import asyncio
        from executables import codex_command
        model = launch_model(job)
        catalog = asyncio.run(asyncio.wait_for(model_catalog.query(codex_command(cli), Path(job["cwd"])),
                                                model_catalog.TIMEOUT))
        for row in catalog["models"]:
            if (model and row["model"] == model) or (not model and row.get("configured")):
                model_catalog.check_effort(row["model"], job["effort"], row["efforts"])
                break
    windows = os.name == "nt"
    script = routing.ROOT / "scripts" / ("run-codex.ps1" if windows else "run-codex.sh")
    args = (["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
            if windows else ["bash", str(script)])
    with tempfile.TemporaryDirectory() as folder:
        prompt = Path(folder)/"prompt.txt"
        prompt.write_text(job["prompt"], encoding="utf-8")
        for win, unix, value in [("-CodexPath", "--codex-path", cli),
                                 ("-DispatchId", "--dispatch-id", job["id"]), ("-TargetPath", "--target-path", job["cwd"]),
                                 ("-Model", "--model", launch_model(job)), ("-Speed", "--speed", job["codex_speed"]),
                                 ("-Sandbox", "--sandbox", routing.dispatch_sandbox(job["mode"])),
                                 ("-Mode", "--mode", job["mode"]), ("-Effort", "--effort", job["effort"]),
                                 ("-PromptFile", "--prompt-file", str(prompt)), ("-ResumeSessionId", "--resume", job["resume"])]:
            if value:
                args += [win if windows else unix, value]
        args.append("-InPlace" if windows else "--in-place")
        with subprocess.Popen(args, cwd=job["cwd"], stdout=subprocess.PIPE, stderr=diagnostics,
                              env={**routing.codex_environment(), "ANTIGRAVITY_MONITOR_PYTHON": sys.executable,
                                   "AGCM_WORKER_PID": str(os.getpid()),
                                   "AGCM_ATTEMPT_ID": (job["attempt_id"] or "") if "attempt_id" in job.keys() else ""},
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
            forwarded = "parent_dispatch_id" in job.keys() and bool(job["parent_dispatch_id"])
            started = f"MONITOR_CLI_STARTED: {job['attempt_id']}".encode() if forwarded else None
            error_message = ""
            for line in child.stdout:
                if not line.startswith(b"{"):
                    if started and line.rstrip() == started:
                        trace["sending_prompt"] = True
                        save(job, trace)
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if forwarded and isinstance(record, dict) and record.get("type") == "turn.started":
                    trace["_ack_forwarded"] = True
                    save(job, trace)
                if isinstance(record, dict) and record.get("type") in ("turn.failed", "error"):
                    error = record.get("error") or record
                    message = error.get("message") if isinstance(error, dict) else error
                    if isinstance(message, str) and message.strip():
                        error_message = message.strip()[-1600:]
                if isinstance(record, dict) and record.get("type") == "thread.started" and record.get("thread_id"):
                    try:
                        publish_session(job, trace, record["thread_id"])
                    except Exception:
                        dispatch_log.request_stop(job["id"], attempt_id=job["attempt_id"])
                        raise
                if isinstance(record, dict) and record.get("type") == "item.completed":
                    item = record.get("item")
                    if (isinstance(item, dict) and item.get("type") == "agent_message"
                            and item.get("phase") != "commentary" and isinstance(item.get("text"), str) and item["text"]):
                        trace["final_message"] = item["text"]
                        capture_final_question(trace, record, item)
                        save(job, trace)
                stamp = routing.now_ms()
                if isinstance(record, dict) and project_codex_command(trace, record, stamp):
                    trace["last_event_ms"] = stamp
                    save(job, trace)
            code = child.wait()
            if code:
                trace["events"].append(dict(kind="commentary", ts="",
                    text=error_message or localize("Codex CLI 退出，状态码 {0}。", code)))
    if code in (130, 137, 143, -1073741510, 3221225786) or code < 0:
        return "aborted"
    return "completed" if code == 0 else "failed"


def dsh_handoff(job, trace):
    # DSH binds a native session to its original cwd. Start its writable successor in the
    # checkout with the conversation's prior prompts and answers, without editing DSH history.
    recent = []
    remaining = 64_000
    with routing.connection() as db:
        turns = db.execute("""SELECT prompt, json_extract(trace,'$.final_message') AS reply FROM jobs
            WHERE conversation=? AND executor='dsh' AND json_extract(trace,'$.session_id')=?
            ORDER BY started DESC, rowid DESC""", (job["conversation"], job["resume"]))
        for turn in turns:
            entry = f"任务\n{turn['prompt']}\n回复\n{turn['reply'] or ''}"
            if len(entry) > remaining:
                recent.append("（较早内容已省略）" + entry[len(entry) - remaining:])
                break
            recent.append(entry)
            remaining -= len(entry) + 2
            if remaining <= 0:
                break
    history = "\n\n".join(reversed(recent))
    trace["handoff_from"] = job["resume"]
    trace["events"].append(dict(kind="commentary", ts="", text=localize("已在 Git 工作副本新开 DSH 会话，接续原会话的任务和回复。")))
    prompt = f"以下是原会话记录。本轮在当前 Git 工作副本内工作，历史项目路径对应副本中的同一位置。\n{history}\n\n本轮任务\n{job['prompt']}"
    return dict(job, resume="", prompt=prompt)


class Cancelled(Exception):
    pass


def main(job_id, attempt=None, ledger=None, frozen_scope=None):
    """Run one attempt under the scope frozen by its launcher.

    ``frozen_scope`` is the JSON snapshot passed as argv 4. Older launchers
    pass only a ledger path; that path still pins the database, while the
    remaining fields are reconstructed from the worker's own configuration.
    """
    import monitor_context
    scope = monitor_context.decode_scope(frozen_scope) if frozen_scope else None
    if scope is None:
        scope = monitor_context.scope_for_ledger(ledger) if ledger else monitor_context.current_scope()
    elif ledger and str(scope.ledger_path) != str(ledger):
        scope = scope.replace_ledger(ledger)
    with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
        return _run_job(job_id, attempt)


def _run_job(job_id, attempt):
    with routing.connection(True) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        allow_col = "d.allow_subagents" if version >= 15 else "1"
        job = db.execute(f"""SELECT jobs.*,d.model AS dsh_model,d.effort AS dsh_effort,{allow_col} AS dsh_allow_subagents FROM jobs
            LEFT JOIN dsh_launch_settings d USING(id) WHERE jobs.id=? AND status='running'""", (job_id,)).fetchone()
        launch_pids = {os.getpid()}
        if os.name == "nt" and sys.prefix != sys.base_prefix:
            # The Windows venv redirector can be the process returned by Popen.
            launch_pids.add(os.getppid())
        if (not job or (attempt is not None and job["attempt_id"] != attempt)
                or json.loads(job["trace"]).get("launch_pid") not in launch_pids):
            return
        attempt = job["attempt_id"]
        launch = json.loads(job["trace"])
        planned = launch.get("workspace_plan")
        parent = launch.get("wait_for_parent")
        worker_identity = dispatch_log.process_identity(os.getpid())
        db.execute("UPDATE jobs SET trace=? WHERE id=?",
                   (json.dumps({"worker": os.getpid(), "worker_identity": worker_identity}), job_id))
    def check_cancel():
        if routing.attempt_cancelled(job_id, attempt):
            raise Cancelled()

    trace = {"events": EventJournal(), "worker": os.getpid(),
             "worker_identity": worker_identity}
    with tempfile.TemporaryFile() as diagnostics, ExitStack() as resources:
        try:
            while parent:
                check_cancel()
                with routing.connection() as db:
                    active = db.execute("SELECT 1 FROM jobs WHERE id=? AND status='running'", (parent,)).fetchone()
                if not active:
                    break
                routing.reap_interrupted()
                time.sleep(0.25)
            check_cancel()
            if job["executor"] == "dsh":
                control = resources.enter_context(dsh_control.live_run())
                trace["dsh_control"] = control[0]
                save(job, trace)
            with routing.connection(True) as db:
                if not db.execute("""SELECT 1 FROM jobs WHERE id=? AND attempt_id IS ?
                        AND status='running' AND cancel_requested=0""", (job_id, attempt)).fetchone():
                    raise Cancelled()
                plan = dispatch_workspace.WorkspacePlan.from_record(planned) if planned else None
                plan = routing.claim_job_resources(db, job, plan)
            workdir = str(dispatch_workspace.working_directory(job, plan=plan))
            native_dir = plan.resume_source if job["mode"] == "write" else None
            trace["workdir"] = workdir
            if plan.parallel_source:
                trace["parallel_source"] = str(plan.parallel_source)
            check_cancel()
            if Path(workdir).is_relative_to(dispatch_workspace.scratch_root() / "worktrees"):
                trace["workspace_kind"] = "worktree"
            if native_dir and native_dir != Path(workdir):
                trace["source_workdir"] = str(native_dir)
                if job["executor"] == "dsh":
                    job = dsh_handoff(job, trace)
            save(job, trace)
            job = dict(job)
            if job["executor"] == "codex" and not job["resume"]:
                job["project_cwd"] = str(plan.repo / plan.relative) if plan.target else job["cwd"] or workdir
            project_cwd = job["cwd"] or workdir
            job["prompt"], pack_chars = context_pack.prompt_with_pack(
                job["prompt"], project_cwd, resume=bool(job.get("resume")),
                continuation=bool(job.get("parent_dispatch_id")))
            if pack_chars:
                trace["context_pack"] = {"chars": pack_chars}
            job["cwd"] = workdir
            check_cancel()
            if job["executor"] == "dsh":
                status = run_dsh(job, trace, diagnostics, control)
            elif job["executor"] == "claude":
                status = run_claude(job, trace, diagnostics)
            elif job["executor"] == "agy":
                status = run_agy(job, trace, diagnostics)
            else:
                status = run_codex(job, trace, diagnostics)
            if status == "failed":
                diagnostics.seek(max(0, diagnostics.seek(0, 2)-1600))
                message = diagnostics.read().decode("utf-8", errors="replace").strip()
                if message:
                    normalized = message.removeprefix("dsh: ").strip()
                    seen = {e.get("text", "").strip() for e in trace["events"] if e.get("kind") == "commentary"}
                    if message not in seen and not any(normalized and normalized in s for s in seen):
                        trace["events"].append(dict(kind="commentary", ts="", text=message))
                if job["executor"] == "dsh" and any(
                    "already owned by an active write handle" in text
                    for text in [message, *(e.get("text", "") for e in trace["events"] if e.get("kind") == "commentary")]
                ):
                    trace["events"].append(dict(kind="commentary", ts="", text=localize(
                        "该 DSH 会话正被 DeepSeek Harness 桌面端占用写锁，CLI 无法并发续写。请先关闭 DeepSeek Harness 桌面端后重试续跑，或直接在 DSH 桌面端内继续。")))
        except Cancelled:
            status = "aborted"
        except Exception as exc:
            if "workdir" not in trace:
                trace["failure_stage"] = "workspace"
                if planned:
                    trace["workspace_plan"] = planned
            trace["events"].append(dict(kind="commentary", ts="", text=str(exc)))
            status = "failed"
        for i, event in enumerate(trace["events"]):
            if event.get("phase") == "waiting":
                edit_event(trace["events"], i)["phase"] = "interrupted"
        if status == "aborted":
            with routing.connection() as db:
                if db is not None and db.execute("PRAGMA user_version").fetchone()[0] >= 15:
                    row = db.execute("SELECT cancel_reason FROM jobs WHERE id=?", (job_id,)).fetchone()
                    if row and row[0]:
                        trace["events"].append(dict(kind="commentary", ts="", text=localize("中止原因：{0}", row[0])))
        trace.pop("dsh_control", None)
        try:
            trace.update(run_models.labels(job, trace))
        finally:
            save(job, trace, status)


if __name__ == "__main__":
    main(*sys.argv[1:])
