"""Size-limited monitor snapshots shared by the MCP resource and local web preview."""
from monitor_language import localize
import hashlib
import json

MAX_PAYLOAD_BYTES = 750_000


def _dispatch_matches(session, dispatch_id):
    return bool(dispatch_id and (
        session.get("session_id") == dispatch_id or dispatch_id in session.get("dispatch_ids", [])
        or any(t.get("dispatch_id") == dispatch_id for t in session.get("turns", []))
    ))


def _session_priority(session, session_id, dispatch_id):
    if _dispatch_matches(session, dispatch_id):
        return 3
    if session_id and session.get("session_id") == session_id:
        return 2
    return int(session.get("status") == "running")


def _payload_size(payload):
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _text_revision(text):
    return hashlib.blake2s(text.encode("utf-8", errors="replace"), digest_size=8).hexdigest()


def _clip_turn_text(turn, limit):
    for key in ("prompt", "final_message"):
        value = turn.get(key, "")
        if len(value) > limit:
            marker = key + "_revision"
            if marker not in turn:
                turn[marker] = _text_revision(value)
            turn[key] = value[:limit]


def _reply_preview(receipt, budget):
    items = receipt.get("answer_items", [])
    if not items or _payload_size(items) <= budget // 8:
        return receipt
    # One very large answer must still leave space for the rest of the task.
    limit = min(1024, budget // 48)
    def preview(text):
        return text if len(text) <= limit else text[:limit] + "…"
    first = items[0]
    return {**receipt, "answer_items_truncated": True,
            "answer_items": [{"question": preview(first["question"]),
                              "values": [preview(v) for v in first["values"][:1]]}]}


def history_previews(state, focus):
    """Only opt-in panel clients can hydrate a history item when it is selected."""
    if not focus:
        return
    for session in state.get("sessions", ()):
        if session["session_id"] == focus or session.get("status") == "running":
            continue
        turns = session.get("turns", [])
        if any(t.get("worker_running") or t.get("pending_questions") for t in turns):
            continue
        for turn in turns:
            events = turn.get("events", [])
            if len(events) < 24 and not any(
                    len(e.get("output", "")) > 1024 or any(len(c.get("diff", "")) > 1024 for c in e.get("changes", ()))
                    for e in events):
                continue
            # Terminal cards use the command count and latest failed command.
            # Preserve exact counts even when older sources omit cmd_count.
            turn.setdefault("cmd_count", sum(e.get("kind") == "command" for e in events))
            failed = next((e for e in reversed(events) if e.get("kind") == "command" and
                           (e.get("phase") == "error" or e.get("exit_code") not in (None, 0))), None)
            turn["events"] = [{**failed, "output": ""}] if failed else []
            turn["omitted_events"] = turn.get("omitted_events", 0) + len(events) - len(turn["events"])
            session["history_preview"] = True


def _fit_state(state, max_bytes, session_id="", dispatch_id=""):
    if state.get("codex_quota") is None:
        # Freshness metadata belongs to the quota object and is omitted with it.
        state.pop("codex_quota", None)
    try:
        size = _payload_size(state)
    except UnicodeEncodeError:
        state = json.loads(json.dumps(state, ensure_ascii=False).encode("utf-8", errors="replace"))
        size = _payload_size(state)
    if size <= max_bytes:
        return state

    sessions = state.get("sessions", [])
    minimum = _payload_size({**state, "sessions": []})
    if minimum > max_bytes:
        raise ValueError("Dashboard payload exceeds its byte budget")
    for sess in sessions:
        for turn in sess.get("turns", []):
            for ev in turn.get("events", []):
                if ev.get("kind") == "command" and len(ev.get("output", "")) > 800:
                    ev["output"] = ev["output"][:800] + "\n... (trimmed)"
                elif ev.get("kind") == "file_change":
                    for ch in ev.get("changes", []):
                        if len(ch.get("diff", "")) > 2000:
                            ch["diff"] = ch["diff"][:2000] + "\n... (trimmed)"
    if _payload_size(state) <= max_bytes:
        return state

    # Reserve room for every card before distributing log pages among them.
    details = []
    for session in sessions:
        turns = session.get("turns", [])
        for record in [session, *turns]:
            for key in ("model", "model_display"):
                value = record.get(key)
                if isinstance(value, str) and len(value) > 160:
                    record[key] = value[:159] + "…"
        for turn in turns:
            _clip_turn_text(turn, 4000)
            for field, marker in (("events", "omitted_events"), ("files", "omitted_files")):
                records = turn.get(field)
                if records:
                    details.append((session, turn, field, marker, records))
                    turn[field], turn[marker] = [], len(records)

    if _payload_size(state) > max_bytes:
        for session in sessions:
            for turn in session.get("turns", []):
                history = turn.get("question_replies")
                if not history:
                    continue
                latest = turn.get("latest_question_reply")
                if latest:
                    turn["latest_question_reply"] = _reply_preview(latest, max_bytes)
                # The latest receipt is already present on the turn. Keep it there
                # and fit the other answers newest-first alongside paged log data.
                history_ids = {r["reply_id"] for r in history}
                for question in turn.get("pending_questions", []):
                    prior = question.get("latest_reply")
                    if prior and prior["reply_id"] in history_ids:
                        question["latest_reply"] = {k: v for k, v in prior.items() if k != "answer_items"}
                older = [_reply_preview(r, max_bytes) for r in history if not latest or r["reply_id"] != latest["reply_id"]]
                turn["question_replies"] = []
                if older:
                    turn["omitted_question_replies"] = len(older)
                    details.append((session, turn, "question_replies", "omitted_question_replies", older))

    if len(sessions) > 1 and _payload_size(state) > max_bytes:
        # Long prompts and answers are also common in parallel reviews.
        for session in sessions:
            for turn in session.get("turns", []):
                # Leave space for the revision that lets the panel recover the full text.
                _clip_turn_text(turn, 112)

    if len(sessions) > 1 and _payload_size(state) > max_bytes:
        for session in sorted(sessions, key=lambda s: _session_priority(s, session_id, dispatch_id)):
            turns = session.get("turns", [])
            if len(turns) > 1:
                session["turns"] = [t for t in turns if t is turns[-1] or (dispatch_id and t.get("dispatch_id") == dispatch_id)]
                if _payload_size(state) <= max_bytes:
                    break

    sizes = [_payload_size(s) + 2 for s in sessions]
    size = minimum + sum(sizes) - 2
    kept = set(range(len(sessions)))
    for index in sorted(kept, key=lambda i: (_session_priority(sessions[i], session_id, dispatch_id), -i)):
        if size <= max_bytes or len(kept) == 1:
            break
        kept.remove(index)
        size -= sizes[index]
    state["sessions"] = [s for i, s in enumerate(sessions) if i in kept]
    room = max_bytes - _payload_size(state)
    if room >= 0:
        retained = {id(t) for s in state["sessions"] for t in s.get("turns", [])}
        parts = [part for part in details if id(part[1]) in retained]
        parts.sort(key=lambda part: (_session_priority(part[0], session_id, dispatch_id),
                                     bool(dispatch_id and part[1].get("dispatch_id") == dispatch_id),
                                     part[1].get("started_ms") or 0,
                                     {"question_replies": 2, "events": 1}.get(part[2], 0)), reverse=True)
        # Preserve each turn's latest activity, then fill backwards from the selected log.
        for tail_only in (True, False):
            for _, turn, field, marker, records in parts:
                end = turn.get(marker, 0)
                start = end
                while start:
                    cost = _payload_size(records[start - 1]) + 2
                    if cost > room:
                        break
                    room -= cost
                    start -= 1
                    if tail_only:
                        break
                if start < end:
                    turn[field][:0] = records[start:end]
                    if start:
                        turn[marker] = start
                    else:
                        del turn[marker]
        return state

    session = state["sessions"][0]
    turns = session.get("turns", [])
    if turns:
        target_turn = next((t for t in turns if dispatch_id and t.get("dispatch_id") == dispatch_id), turns[-1])
        session["turns"] = [target_turn]
        if _payload_size(state) <= max_bytes:
            return state
        _clip_turn_text(target_turn, 0)
        for key in ("cwd", "started_at", "ended_at", "started_fmt", "ended_fmt"):
            if key in target_turn:
                target_turn[key] = ""
    for key in ("cwd", "project", "project_key", "project_root", "display_title", "updated_fmt"):
        if key in session:
            session[key] = ""
    if _payload_size(state) <= max_bytes:
        return state
    for record in [session, *session.get("turns", [])]:
        for key in ("model", "model_display", "effort", "dispatcher_model", "dispatcher_effort"):
            if record is not session and key in ("model", "model_display"):
                continue  # Keep native per-turn identity alongside its launcher selection.
            if key in record:
                record[key] = ""
    if _payload_size(state) <= max_bytes:
        return state
    if "server_time_ms" in state:
        state.pop("generated_at", None)
        if _payload_size(state) <= max_bytes:
            return state
    # At the smallest budgets preserve the focused turn, its action tokens and the poll fingerprint.
    # Optional metadata (agy quota, capability advertisement) yields first.
    for key in ("agy_quota", "capabilities", "supports_history_previews", "language",
                "opened_at_ms", "server_time_ms", "write_sandbox"):
        if key in state:
            state.pop(key)
            if _payload_size(state) <= max_bytes:
                return state
    raise ValueError("Dashboard session exceeds its byte budget")


def turn_text_page(snapshot, session_id, turn_id, dispatch_id, field, revision, start, max_bytes):
    if field not in ("prompt", "final_message"):
        raise ValueError(localize("无效的任务文本类型"))
    turn = next((t for s in snapshot["sessions"] if s["session_id"] == session_id
                 for t in s["turns"] if t["turn_id"] == turn_id and
                 (not dispatch_id or t.get("dispatch_id") == dispatch_id)), None)
    if turn is None:
        raise ValueError(localize("找不到当前范围内的这轮任务"))
    value = turn.get(field, "")
    if not revision or _text_revision(value) != revision:
        raise ValueError(localize("任务文本已更新，请刷新后重试"))
    if not 0 <= start < len(value):
        raise ValueError(localize("无效的文本起始位置"))
    # Even an escaped control character occupies at most six UTF-8 bytes in JSON.
    available = max_bytes - _payload_size({"text": "", "next": len(value)}) - 4
    count = min(64_000, available // 6)
    if count < 1:
        raise ValueError("Dashboard text page exceeds its byte budget")
    end = min(start + count, len(value))
    return {"text": value[start:end].encode("utf-8", errors="replace").decode("utf-8"),
            "next": end if end < len(value) else None}


def event_page(snapshot, session_id, turn_id, before, max_bytes):
    turn = next((t for s in snapshot["sessions"] if s["session_id"] == session_id
                 for t in s["turns"] if t["turn_id"] == turn_id), None)
    if turn is None:
        raise ValueError(localize("找不到当前范围内的这轮任务"))
    events = turn.get("events", [])
    end = min(max(0, before), len(events))
    start = max(0, end - 60)
    page = {"events": events[start:end], "start": start, "end": end}
    while len(page["events"]) > 1 and _payload_size(page) > max_bytes:
        count = max(1, len(page["events"]) // 2)
        page["events"] = page["events"][count:]
        page["start"] += count
    if _payload_size(page) > max_bytes:
        event = dict(page["events"][0])
        for key in ("output", "text", "cmd"):
            if isinstance(event.get(key), str):
                event[key] = event[key][:16000] + "…"
        if event.get("kind") == "file_change":
            event["changes"] = [dict(change, diff=change.get("diff", "")[:2000]) for change in event.get("changes", [])[:20]]
        page["events"] = [event]
        if _payload_size(page) > max_bytes:
            page["events"] = [dict(kind="commentary", ts="", text=localize("这一条记录超过面板单次传输上限，请在本机原始日志中查看。"))]
    return page
