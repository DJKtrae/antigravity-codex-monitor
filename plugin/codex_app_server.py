"""A single Monitor attempt owns one stdio app-server and one native turn."""
from monitor_language import localize
from collections import deque
import json
import os
import queue
import re
import socket
import subprocess
import time
import uuid

import codex_context
import codex_sidebar
import dispatch_log
import dsh_control
from executables import codex_command
from interaction_io import APPROVAL_OPTIONS, answer_values, approval_decision, stdout_queue
from question_detect import detect_text_question
import routing
from model_catalog import ADVANCED_EFFORTS, check_effort, effective_setting, service_tier, supported_efforts


def text_input(value):
    return [{"type": "text", "text": value, "text_elements": []}]


def thread_params(job, model):
    sandbox = routing.dispatch_sandbox(job["mode"])
    params = {"cwd": job["cwd"], "ephemeral": False, "sandbox": sandbox}
    if sandbox == "full-access":
        params.update(sandbox="danger-full-access", approvalPolicy="never")
    if model:
        params["model"] = model
    if job["codex_speed"] in ("fast", "standard"):
        params["serviceTier"] = "default" if job["codex_speed"] == "standard" else "fast"
    if job["resume"]:
        params["threadId"] = job["resume"]
    return params


class RpcError(ValueError):
    def __init__(self, method, error):
        super().__init__(f"{method}: {error}")
        self.code = error.get("code")
        self.message = error.get("message", "")

    def rejects_project_id(self, project_id):
        if self.code not in (-32600, -32602):
            return False
        message = self.message.casefold()
        if message == f"project not found: {project_id}".casefold():
            return True
        return ("projectid" in message and any(reason in message for reason in
                ("requires experimentalapi capability", "unknown field", "unrecognized field", "unsupported parameter")))


def check_advanced_effort(job, model, rpc):
    """Use the already running CLI, before creating a thread or sending any user input."""
    if job["effort"] not in ADVANCED_EFFORTS:
        return
    if not model:
        config = rpc("config/read", {"cwd": job["cwd"], "includeLayers": False})["config"]
        model = effective_setting(config, "model")
    cursor = None
    for _ in range(32):
        page = rpc("model/list", {"cursor": cursor, "limit": 100, "includeHidden": False})
        for item in page["data"]:
            if (model and item.get("model") == model) or (not model and item.get("isDefault")):
                return check_effort(item["model"], job["effort"], supported_efforts(item))
        cursor = page.get("nextCursor")
        if not cursor:
            break


def open_thread(job, model, rpc, project_api):
    params = thread_params(job, model)
    if job["resume"]:
        if not model or "serviceTier" not in params:
            config = rpc("config/read", {"cwd": job["cwd"], "includeLayers": False})["config"]
            if "serviceTier" not in params:
                params["serviceTier"] = service_tier(config)
            if not model:
                default = effective_setting(config, "model")
                cursor = None
                if not default:
                    for _ in range(32):
                        page = rpc("model/list", {"limit": 100, "cursor": cursor, "includeHidden": False})
                        default = next((m["model"] for m in page["data"] if m.get("isDefault")), None)
                        cursor = page.get("nextCursor")
                        if default or not cursor:
                            break
                if not default:
                    raise ValueError(localize("无法读取 Codex 当前默认模型，请检查模型配置后再续跑"))
                params["model"] = default
        return rpc("thread/resume", params)["thread"]
    if project_api:
        source = job["project_cwd"] if "project_cwd" in job.keys() else job["cwd"]
        project_id = codex_sidebar.project_for_start(source, rpc)
        if project_id:
            params["projectId"] = project_id
    try:
        return rpc("thread/start", params)["thread"]
    except RpcError as exc:
        if "projectId" not in params or not exc.rejects_project_id(params["projectId"]):
            raise
    # The server rejected the optional field or explicitly reported a deleted project
    # before creating any thread. Never replay a start after an ambiguous response.
    del params["projectId"]
    return rpc("thread/start", params)["thread"]


class Turn:
    def __init__(self, child, job, trace, entry, path, cancel, worker):
        self.child = child
        self.lines = stdout_queue(child.stdout)
        self.worker = worker
        self.job, self.trace = job, trace
        self.entry, self.path, self.cancel = entry, path, cancel
        self.seq = 0
        self.thread = self.turn = None
        self.pending = {}  # Monitor question id -> (typed RPC id, native method, questions)
        self.steers = {}   # outbound request id -> claimed reply
        self.live_steers = {}  # outbound request id -> claimed dispatch_steer
        self.items = {}
        self.event_index = {}
        self.last_final_item = None
        self.asked = set()
        self.active_questions = set()
        self.early = deque()
        self.end = None
        self.stop_deadline = self.finish_deadline = None
        self.next_poll = 0
        self.next_flush = 0
        self.dirty = False

    def send(self, message):
        self.child.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.child.stdin.flush()

    def call(self, method, params):
        self.seq += 1
        self.send(dict(id=self.seq, method=method, params=params))
        return self.seq

    def read(self, timeout=.08):
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            return {}
        if line is None:
            raise EOFError(localize("Codex app-server 在轮次结束前关闭了连接"))
        try:
            value = json.loads(line)
            return value if isinstance(value, dict) else {}
        except ValueError:
            return {}

    def cancelled(self):
        return self.cancel.exists() or routing.attempt_cancelled(self.job["id"], self.job["attempt_id"])

    def startup(self, method, params, *, timeout=60):
        rid = self.call(method, params)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.cancelled():
                if self.turn:
                    # Stop optional sidebar work; the active-turn loop owns the interrupt.
                    raise TimeoutError(method)
                if method != "turn/start":
                    raise self.worker.Cancelled()
                # A turn/start write is already on the wire. Give the server time to
                # return its turn id so the normal interrupt handshake can target it.
                deadline = min(deadline, time.monotonic() + 2)
            msg = self.read()
            if not msg:
                continue
            if msg.get("id") == rid and "method" not in msg:
                if "error" in msg:
                    raise RpcError(method, msg["error"])
                return msg["result"]
            if self.turn or method == "turn/start" or "id" in msg:
                self.early.append(msg)
        if not self.turn and self.cancelled():
            raise self.worker.Cancelled()
        raise TimeoutError(localize("{0} 超时", method))

    def persist(self, **fields):
        self.trace.update(fields)
        self.entry.update(fields)
        if self.thread and self.trace.get("session_id") != self.thread:
            self.worker.publish_session(self.job, self.trace, self.thread)
            self.entry.update(session_id=self.thread, native_session_id=self.thread)
        else:
            self.worker.save(self.job, self.trace)
        dispatch_log.publish(self.path, self.entry)

    def ask(self, source, key, kind, route, payload, item=None, rpc=None):
        row = routing.record_question(self.job["conversation"], self.job["id"],
            attempt_id=self.job["attempt_id"], kind=kind, source=source, source_event_key=key,
            reply_route=route, payload=payload, native_session_id=self.thread, native_turn_id=self.turn,
            native_item_id=item, is_blocking=rpc is not None, rpc_id=str(rpc) if rpc is not None else None)
        self.active_questions.add(row["question_id"])
        return row["question_id"]

    def request(self, method, params, rid):
        item = params.get("itemId")
        if method == "item/tool/requestUserInput":
            source, kind, form = "codex_rpc", "user_input", params
        elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            source, kind = "codex_approval", "approval"
            details = dict(self.items.get(item, {}), **params)
            lines = ["是否允许 Codex 执行这条命令？" if "commandExecution" in method else "是否允许 Codex 修改文件？"]
            label_lines = []
            next_line = 1
            for field, label in (("command", "命令"), ("cwd", "工作目录"), ("reason", "原因"),
                                 ("grantRoot", "请求授权的目录"), ("networkApprovalContext", "网络访问"),
                                 ("changes", "文件变更"), ("itemId", "操作 ID")):
                if value := details.get(field):
                    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                    label_lines.append(next_line)
                    next_line += 1 + text.count("\n")
                    lines.append(label + "：" + text)
            form = {**details, "questions": [{"id": "decision", "header": "Codex 原生审批",
                    "question": "\n".join(lines), "approval_label_lines": label_lines,
                    "options": [{"label": label, "description": ""} for label in APPROVAL_OPTIONS]}]}
        else:
            self.send(dict(id=rid, error={"code": -32601, "message": "Unsupported server request"}))
            return
        if self.stop_deadline:
            self.reject(rid, kind)
            return
        qid = self.ask(source, "rpc:" + json.dumps(rid), kind, "live_rpc", form, item, rid)
        self.pending[qid] = (rid, kind, form["questions"])

    def reject(self, rid, kind):
        if kind == "approval":
            self.send(dict(id=rid, result={"decision": "decline"}))
        else:
            self.send(dict(id=rid, error={"code": -32800, "message": "Turn interrupted"}))

    def detect(self, item):
        key = item["id"]
        if key in self.asked or item.get("phase") == "commentary":
            return
        questions = item.get("questions")
        if item.get("delivery") == "async" and questions:
            form = []
            for i, q in enumerate(questions):
                options = [{"label": opt, "description": ""} if isinstance(opt, str) else opt
                           for opt in q.get("options") or []]
                form.append({**q, "id": q.get("id", str(i + 1)), "question": q.get("question") or q.get("title"),
                             "options": options, "allow_free_text": True})
            self.ask("codex_async", "async:" + key, "user_input", "live_steer",
                     {"questions": form, "native_questions": questions}, key)
        else:
            question = detect_text_question(item.get("text"))
            if not question:
                return
            self.ask("text", "text:" + key, "text_question", "live_steer", [question], key)
        self.asked.add(key)

    def flush(self, *, force=False):
        now = time.monotonic()
        if self.dirty and (force or now >= self.next_flush):
            self.worker.save(self.job, self.trace)
            self.dirty = False
            self.next_flush = now + .6

    def item_event(self, method, item):
        kind, key = item["type"], item["id"]
        if kind == "contextCompaction" and method != "item/updated":
            codex_context.compaction(self.trace, "started" if method == "item/started" else "completed",
                                     routing.now_ms(), key)
            self.dirty = True
            self.flush(force=True)
            return
        if kind not in ("commandExecution", "fileChange", "agentMessage"):
            return
        done = method == "item/completed"
        item = self.items[key] = {**self.items.get(key, {}), **item}
        stamp = routing.now_ms()
        if kind == "commandExecution":
            legacy = dict(item, type="command_execution", aggregated_output=item.get("aggregatedOutput"),
                          exit_code=item.get("exitCode"))
            self.worker.project_codex_command(self.trace, dict(type=method.replace("/", "."), item=legacy), stamp)
        elif kind == "fileChange":
            committed = done and item.get("status") == "completed"
            changes = []
            if committed:
                for change in item.get("changes", []):
                    kind = change["kind"]
                    event = dict(path=change["path"], kind=kind["type"], diff=change["diff"])
                    if kind["type"] == "update" and kind.get("move_path"):
                        event.update(kind="rename", move_path=kind["move_path"])
                    changes.append(event)
            self.update_event(key, stamp, kind="file_change", changes=changes,
                              phase=("returned" if committed else "error") if done else "waiting")
        else:
            text = item.get("text", "")
            if item.get("phase") == "commentary":
                self.update_event(key, stamp, kind="commentary", text=text)
            else:
                self.last_final_item = item
                self.trace["final_message"] = text
                if done:
                    self.detect(item)
        self.trace["last_event_ms"] = stamp
        self.dirty = True
        self.flush(force=method != "item/updated")

    def update_event(self, key, stamp, **fields):
        events = self.trace["events"]
        if key not in self.event_index:
            self.event_index[key] = len(events)
            events.append(dict(ts="", started_ms=stamp, **fields))
        else:
            self.worker.edit_event(events, self.event_index[key]).update(fields)

    def poll_reply(self):
        if not self.active_questions or self.end:
            return
        reply = routing.claim_pending_reply(self.job["id"], self.job["attempt_id"])
        if not reply:
            return
        qid, rid = reply["question_id"], reply["reply_id"]
        self.active_questions.discard(qid)
        if reply["reply_route"] == "live_steer":
            n = self.call("turn/steer", dict(threadId=self.thread, expectedTurnId=self.turn,
                          input=text_input(reply["summary_text"])))
            self.steers[n] = reply
        elif qid in self.pending:
            rpc, kind, form = self.pending.pop(qid)
            values = answer_values(form, reply["answers"])
            result = ({"decision": approval_decision(values)} if kind == "approval" else
                      {"answers": {key: {"answers": value} for key, value in values.items()}})
            self.send(dict(id=rpc, result=result))
            routing.mark_reply_delivered(rid)

    def poll_steer(self):
        if self.end or self.stop_deadline:
            return
        steer = routing.claim_pending_steer(self.job["id"], self.job["attempt_id"])
        if not steer:
            return
        n = self.call("turn/steer", dict(threadId=self.thread, expectedTurnId=self.turn,
                      input=text_input(steer["message"])))
        self.live_steers[n] = steer

    def handle(self, msg):
        if "method" not in msg:
            steer = self.live_steers.pop(msg.get("id"), None)
            if steer:
                if msg.get("result", {}).get("turnId") == self.turn:
                    routing.mark_steer_delivered(steer["steer_id"])
                    preview = steer["message"].strip().replace("\n", " ")[:180]
                    self.trace["events"].append(dict(kind="commentary", ts="",
                        text=localize("插队指令已送达：{0}", preview)))
                    self.trace["last_event_ms"] = routing.now_ms()
                    self.dirty = True
                    self.flush(force=True)
                elif "error" in msg:
                    reason = str(msg["error"])
                    ended = re.search(r"no (?:active|running) turn|turn.*(?:ended|completed|finished|not active|not running|not in progress)", reason, re.I)
                    if not self.stop_deadline and self.end not in ("aborted", "failed") and steer["fallback"] == "continue" and ended:
                        try:
                            routing.mark_steer_fallback_continue(steer["steer_id"])
                        except (ValueError, OSError) as exc:
                            routing.mark_steer_failed(steer["steer_id"], str(exc))
                    else:
                        routing.mark_steer_failed(steer["steer_id"], reason)
                return
            reply = self.steers.pop(msg.get("id"), None)
            if reply:
                if msg.get("result", {}).get("turnId") == self.turn:
                    routing.mark_reply_delivered(reply["reply_id"])
                elif "error" in msg:
                    reason = str(msg["error"])
                    ended = re.search(r"no (?:active|running) turn|turn.*(?:ended|completed|finished|not active|not running|not in progress)", reason, re.I)
                    if not self.stop_deadline and self.end not in ("aborted", "failed") and ended:
                        try:
                            routing.mark_reply_fallback_continue(reply["reply_id"])
                        except (ValueError, OSError) as exc:
                            routing.resolve_native_question(self.job["id"], self.job["attempt_id"], reply["question_id"], str(exc))
                    else:
                        routing.resolve_native_question(self.job["id"], self.job["attempt_id"], reply["question_id"], reason)
            return
        method, p = msg["method"], msg.get("params", {})
        if method == "serverRequest/resolved" and p.get("threadId") == self.thread:
            for qid, (rid, _, _) in list(self.pending.items()):
                if rid == p.get("requestId"):
                    routing.resolve_native_question(self.job["id"], self.job["attempt_id"], qid, localize("Codex 已关闭原生请求"))
                    del self.pending[qid]
                    self.active_questions.discard(qid)
            return
        tid = p.get("turnId") or (p.get("turn") or {}).get("id")
        if p.get("threadId") != self.thread or tid != self.turn:
            if "id" in msg:
                self.send(dict(id=msg["id"], error={"code": -32602, "message": "Outside owned turn"}))
            return
        if "id" in msg:
            self.request(method, p, msg["id"])
        elif method in ("item/started", "item/updated", "item/completed"):
            self.item_event(method, p["item"])
        elif method == "item/commandExecution/outputDelta":
            item = self.items.get(p["itemId"])
            if item:
                output = (item.get("aggregatedOutput") or "") + p["delta"]
                self.item_event("item/updated", dict(item, aggregatedOutput=output[:4000]))
        elif method == "item/agentMessage/delta":
            item = self.items.get(p["itemId"])
            if item:
                self.item_event("item/updated", dict(item, text=item.get("text", "") + p["delta"]))
        elif method == "thread/compacted":
            codex_context.compaction(self.trace, "legacy", routing.now_ms())
            self.dirty = True
            self.flush(force=True)
        elif method == "thread/tokenUsage/updated":
            snapshot = p.get("tokenUsage") or {}
            usage = snapshot.get("last") or {}
            total = usage.get("totalTokens")
            if type(total) is not int or total < 0:
                return
            codex_context.record_usage(self.trace, total, snapshot.get("modelContextWindow"), routing.now_ms())
            self.trace["tokens"] = dict(scope="request", input=usage.get("inputTokens"), cached=usage.get("cachedInputTokens"),
                output=usage.get("outputTokens"), reasoning=usage.get("reasoningOutputTokens"), total=total)
            self.dirty = True
            self.flush()
        elif method == "turn/completed":
            turn = p["turn"]
            self.end = {"completed": "completed", "interrupted": "aborted"}.get(turn["status"], "failed")
            if self.end == "completed":
                for item in reversed(turn.get("items", [])):
                    if item.get("type") == "agentMessage" and item.get("phase") != "commentary":
                        self.trace["final_message"] = item.get("text", "")
                        self.detect(item)
                        break
                else:
                    if self.last_final_item:
                        self.detect(self.last_final_item)
            elif turn.get("error"):
                self.trace["events"].append(dict(kind="commentary", ts="", text=turn["error"]["message"]))
            self.finish_deadline = time.monotonic() + 3
            routing.close_open_questions_for_attempt(self.job["id"], self.job["attempt_id"], keep_text_for_continue=True)

    def execute(self):
        job = self.job
        init = dict(clientInfo=dict(name="dispatch_monitor", version="1"),
                    capabilities=dict(experimentalApi=not bool(job["resume"])))
        try:
            self.startup("initialize", init)
        except ValueError:
            if not init["capabilities"]["experimentalApi"]:
                raise
            init["capabilities"]["experimentalApi"] = False
            self.startup("initialize", init)
        self.send(dict(method="initialized"))
        model = self.worker.launch_model(job)
        check_advanced_effort(job, model, self.startup)
        thread = open_thread(job, model, self.startup, init["capabilities"]["experimentalApi"])
        if job["resume"] and thread["id"] != job["resume"]:
            raise ValueError(localize("Codex 返回的会话与续跑请求不符"))
        self.thread = thread["id"]
        self.persist(native_rollout_path=thread.get("path"))
        self.persist(sending_prompt=True)
        result = self.startup("turn/start", dict(threadId=self.thread, input=text_input(job["prompt"]), effort=job["effort"]))
        self.turn = result["turn"]["id"]
        self.trace["_ack_forwarded"] = True
        self.trace["can_queue_compaction"] = True
        self.persist(native_turn_id=self.turn)
        if not job["resume"]:
            codex_sidebar.group_unassigned(thread, self.startup, self.path.with_name("antigravity-monitor-section.lock"))
        while not self.end or self.steers or self.live_steers:
            now = time.monotonic()
            self.flush()
            if now >= self.next_poll:
                self.next_poll = now + (.12 if (self.active_questions or self.live_steers) else .25)
                if not self.stop_deadline and self.cancelled():
                    self.stop_deadline = now + 2
                    self.call("turn/interrupt", dict(threadId=self.thread, turnId=self.turn))
                    for rpc, kind, _ in self.pending.values():
                        self.reject(rpc, kind)
                if not self.stop_deadline:
                    self.poll_reply()
                    self.poll_steer()
            if self.stop_deadline and now >= self.stop_deadline:
                return "aborted"
            if self.finish_deadline and now >= self.finish_deadline:
                break  # An unacknowledged steer stays uncertain.
            try:
                wake = min(self.next_poll, self.next_flush) if self.dirty else self.next_poll
                msg = self.early.popleft() if self.early else self.read(max(0, wake - time.monotonic()))
            except EOFError:
                if self.end:
                    break
                raise
            if msg:
                self.handle(msg)
        return "aborted" if self.stop_deadline else self.end


def shutdown(child, grace):
    try:
        child.stdin.close()
    except BrokenPipeError:
        pass
    if os.name == "nt":
        try:
            child.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            pass
        dsh_control.kill_windows_tree(child)
        child.wait()
    else:
        # Keep the leader waitable until cleanup so its process group id cannot be
        # reused, even if a tool outlives the server and still holds the output pipe.
        with dsh_control.exit_probe(child.pid) as exited:
            deadline = time.monotonic() + grace
            while not exited() and time.monotonic() < deadline:
                time.sleep(.03)
            dsh_control.kill_posix_group(child)


def run(cli, job, trace, diagnostics, worker):
    path = dispatch_log.log_path()
    entry = dict(dispatch_id=job["id"], attempt_id=job["attempt_id"], session_id=job["resume"],
                 run_host=socket.gethostname(), run_token=uuid.uuid4().hex, launcher_pid=os.getpid(),
                 direction="ag_to_codex", status="running", effort=job["effort"], model=worker.launch_model(job),
                 target_root=job["cwd"], mode=job["mode"], sandbox=routing.dispatch_sandbox(job["mode"]),
                 codex_speed=job["codex_speed"], transport_kind="codex_app_server",
                 started_at=dispatch_log.stamp(), prompt_preview=job["prompt"][:4000])
    lease = dispatch_log.lease_path(path, entry)
    lease.parent.mkdir(parents=True, exist_ok=True)
    cancel = lease.with_suffix(".cancel")
    trace["transport_kind"] = entry["transport_kind"]
    status = "failed"
    try:
        with dispatch_log.locked(lease):
            dispatch_log.publish(path, entry, first=True)
            try:
                worker.save(job, trace)
                if cancel.exists() or routing.attempt_cancelled(job["id"], job["attempt_id"]):
                    raise worker.Cancelled()
                command = [*codex_command(cli), "app-server", "--listen", "stdio://"]
                if os.name == "nt":
                    # Only the native process tree belongs to the kill-on-close Job.
                    # A continuation launched by this worker must outlive its parent.
                    command = dsh_control.command(command, cancel)
                with subprocess.Popen(command,
                        cwd=job["cwd"], env=routing.codex_environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=diagnostics, encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
                    entry["supervisor_pid" if os.name == "nt" else "cli_pid"] = child.pid
                    turn = Turn(child, job, trace, entry, path, cancel, worker)
                    try:
                        with routing.worker_database():
                            status = turn.execute()
                    finally:
                        if turn.stop_deadline or cancel.exists():
                            status = "aborted"
                        grace = max(0, turn.stop_deadline - time.monotonic()) if turn.stop_deadline else 3
                        shutdown(child, grace)
                        entry["process_exit_code"] = child.returncode
            except (EOFError, BrokenPipeError, worker.Cancelled):
                if cancel.exists() or routing.attempt_cancelled(job["id"], job["attempt_id"]):
                    status = "aborted"
                else:
                    raise
            finally:
                entry.update(status=status, ended_at=dispatch_log.stamp(),
                             exit_code={"completed": 0, "aborted": 130, "failed": 1}[status])
                dispatch_log.publish(path, entry)
                routing.close_open_questions_for_attempt(job["id"], job["attempt_id"], keep_text_for_continue=True)
    finally:
        dispatch_log.cleanup_marker(cancel)
        dispatch_log.cleanup_marker(lease)
    return status
