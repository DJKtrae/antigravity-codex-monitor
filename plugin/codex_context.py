"""Per-turn Codex context snapshots shared by the live worker and rollout reader."""
import json

if __package__:
    from .monitor_language import localize
else:
    from monitor_language import localize


# A bounded reservation survives closing the panel. A crashed worker must
# never prevent a later dispatch or deletion indefinitely.
ACTION_TTL_MS = 240_000


def active_compaction(db, now, sid=None):
    query = """SELECT 1 FROM jobs WHERE executor='codex' AND context_action IS NOT NULL
        AND json_extract(context_action,'$.state')='running'
        AND json_extract(context_action,'$.updated_ms')>?"""
    params = [now - ACTION_TTL_MS]
    if sid is not None:
        query += " AND native_session_id=?"
        params.append(sid)
    return db.execute(query, params).fetchone() is not None


def require_idle(db, sid, now):
    if active_compaction(db, now, sid):
        raise ValueError(localize("正在压缩此会话，请稍后再试"))


def action_fields(fields, row, trace, now):
    action = json.loads(row["context_action"]) if row["context_action"] else {}
    state = action.get("state", "idle")
    if state == "running" and now - action["updated_ms"] >= ACTION_TTL_MS:
        state = "failed"
        action["error"] = localize("压缩超时，请刷新会话后重试")
    if state == "queued" and row["status"] != "running":
        state = "idle"
    if row["status"] == "running" and not trace.get("can_queue_compaction"):
        return
    fields["compact_action"] = dict(state=state, turn_id=row["native_turn_id"], error=action.get("error", ""))
    if action.get("context"):
        trace["codex_context"] = action["context"]


def record_usage(turn, used, window, stamp):
    # Only the last request measures context. Session totals repeatedly count
    # the same input, including cache hits, and can dwarf the window.
    context = turn.get("codex_context", {})
    if type(window) is int and window > 0:
        context["window"] = window
    if type(used) is int and used >= 0 and context.get("window"):
        context.update(used=used, updated_ms=stamp)
    if context:
        turn["codex_context"] = context


def compaction(turn, phase, stamp, item_id=None):
    context = turn.setdefault("codex_context", {})
    if phase == "started":
        context.pop("used", None)
        context.pop("replacement", None)
        context.update(compacting=True, updated_ms=stamp)
        return
    # A rollout can contain the replacement, a recomputed token count, then
    # ItemCompleted. Count them once and keep the intervening fresh measurement.
    if phase == "replaced":
        context.pop("used", None)
        context["replacement"] = True
    elif item_id and context.get("last_item") == item_id:
        return
    elif context.pop("replacement", False):
        if item_id:
            context["last_item"] = item_id
        return
    elif phase == "legacy" and context.get("last_item") and not context.get("compacting"):
        return
    elif not context.get("compacting"):
        context.pop("used", None)
    context.pop("compacting", None)
    context["compactions"] = context.get("compactions", 0) + 1
    context["updated_ms"] = stamp
    if item_id:
        context["last_item"] = item_id


def merge_snapshot(turn, trace):
    # Never sum the same compaction seen on both transports.
    live = trace.get("codex_context") or {}
    logged = turn.get("codex_context") or {}
    if live and (not logged or (live.get("updated_ms") or 0) >= (logged.get("updated_ms") or 0)):
        turn["codex_context"] = live
