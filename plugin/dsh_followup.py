"""Durable DSH-host follow-up notifications for finished dispatches.

A dispatch submitted from a DSH conversation binds to that conversation when
the job row is created.  When the attempt reaches a terminal state the worker
(or the crash reaper) writes exactly one notification for
``(dispatch_id, attempt_id, status)`` in the same ledger transaction.

The DSH host process claims a small batch with a short lease, delivers one
short fixed-template message through ``ctx.agents.get(session).followup()``,
and then acknowledges or defers it.  This module only stores facts and leases;
it never talks to a host and never renders user-visible text.
"""

from contextlib import nullcontext
import hashlib
import json
import re
import sqlite3
import uuid

import monitor_context
import routing

TERMINAL = ("completed", "failed", "aborted")
KINDS = ("terminal", "question")
STATES = ("pending", "leased", "delivered", "undeliverable", "suppressed")
HOST_TTL_MS = 15_000
QUESTION_TITLE_LIMIT = 80
DEFAULT_LEASE_MS = 30_000
MAX_LEASE_MS = 120_000
BACKOFF_MS = (2_000, 4_000, 8_000, 16_000, 30_000, 60_000)


def install_schema(db):
    """Create the additive notification tables. Safe to call repeatedly."""
    db.execute("""CREATE TABLE IF NOT EXISTS dsh_followup_bindings (
        dispatch_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
        conversation_id TEXT NOT NULL,
        host_session_id TEXT NOT NULL,
        ledger_id TEXT NOT NULL DEFAULT '',
        profile_scope TEXT NOT NULL DEFAULT '',
        created_ms INTEGER NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS dsh_followup_binding_conversation
        ON dsh_followup_bindings(conversation_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS dsh_followup_hosts (
        host_instance TEXT PRIMARY KEY,
        ledger_id TEXT NOT NULL DEFAULT '',
        profile_scope TEXT NOT NULL DEFAULT '',
        active_session_id TEXT NOT NULL DEFAULT '',
        updated_ms INTEGER NOT NULL,
        expires_ms INTEGER NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS dsh_followup_host_expiry
        ON dsh_followup_hosts(expires_ms)""")
    db.execute("""CREATE TABLE IF NOT EXISTS dsh_followup_notifications (
        notification_id TEXT PRIMARY KEY,
        dispatch_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        conversation_id TEXT NOT NULL,
        host_session_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'terminal' CHECK(kind IN ('terminal','question')),
        question_id TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'question'
            CHECK(status IN ('completed','failed','aborted','question')),
        attempt_id TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 0,
        created_ms INTEGER NOT NULL,
        leased_ms INTEGER,
        lease_until_ms INTEGER,
        lease_token TEXT,
        delivered_ms INTEGER,
        delivery_attempts INTEGER NOT NULL DEFAULT 0,
        available_ms INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'pending'
            CHECK(state IN ('pending','leased','delivered','undeliverable','suppressed')),
        last_error TEXT,
        payload TEXT NOT NULL,
        UNIQUE(dispatch_id, attempt_id, kind, question_id))""")
    db.execute("""CREATE INDEX IF NOT EXISTS dsh_followup_ready
        ON dsh_followup_notifications(state, available_ms, created_ms)""")
    db.execute("""CREATE INDEX IF NOT EXISTS dsh_followup_dispatch
        ON dsh_followup_notifications(dispatch_id)""")
    db.execute("""CREATE INDEX IF NOT EXISTS dsh_followup_question
        ON dsh_followup_notifications(dispatch_id, question_id) WHERE kind='question'""")


def _columns(db, table):
    try:
        return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def migrate_schema(db):
    """Upgrade a P5a (v22) notification table without dropping queued facts.

    P5a stored ``(dispatch, attempt, status)`` keyed terminal rows.  P5b adds
    ``kind``/``question_id``/``revision`` and widens the state machine.  The
    rebuild preserves every existing row as a terminal notification.
    """
    if not _table(db, "dsh_followup_notifications"):
        install_schema(db)
        return False
    if {"kind", "question_id", "revision"} <= _columns(db, "dsh_followup_notifications"):
        return False
    db.execute("DROP INDEX IF EXISTS dsh_followup_ready")
    db.execute("DROP INDEX IF EXISTS dsh_followup_dispatch")
    db.execute("DROP INDEX IF EXISTS dsh_followup_question")
    db.execute("ALTER TABLE dsh_followup_notifications RENAME TO dsh_followup_notifications_v22")
    install_schema(db)
    db.execute("""INSERT INTO dsh_followup_notifications
        (notification_id,dispatch_id,conversation_id,host_session_id,kind,question_id,status,
         attempt_id,revision,created_ms,leased_ms,lease_until_ms,lease_token,delivered_ms,
         delivery_attempts,available_ms,state,last_error,payload)
        SELECT notification_id,dispatch_id,conversation_id,host_session_id,'terminal','',status,
         attempt_id,0,created_ms,leased_ms,lease_until_ms,lease_token,delivered_ms,
         delivery_attempts,available_ms,state,last_error,payload
        FROM dsh_followup_notifications_v22""")
    db.execute("DROP TABLE dsh_followup_notifications_v22")
    return True


def _now(now_ms=None):
    return routing.now_ms() if now_ms is None else int(now_ms)


def _table(db, name):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None


def _scope_identity():
    try:
        scope = monitor_context.current_scope()
        profile = scope.profile or ''
        ledger = monitor_context.ledger_identity(scope.ledger_path)
        return profile, ledger, scope.host
    except (OSError, ValueError, AttributeError):
        return '', '', ''


def _trusted_dsh_conversation(conversation):
    """The DSH plugin's call scope names the active chat even when a shared
    daemon was started by the other host."""
    try:
        import panel_auth
    except ImportError:  # pragma: no cover - shipped together
        return False
    scope = panel_auth.read_trusted_scope()
    if not isinstance(scope, dict):
        return False
    try:
        expires = int(scope.get("expires_at_ms", 0))
    except (TypeError, ValueError):
        expires = 0
    if expires <= routing.now_ms():
        return False
    if scope.get("conversation_id") != conversation:
        return False
    if scope.get("profile_id") != panel_auth.profile_id():
        return False
    scoped_ledger = scope.get("ledger_id")
    return not scoped_ledger or scoped_ledger == panel_auth.ledger_id()


def originating_session(conversation, db=None):
    """Return the DSH session a dispatch came from, else ``None``.

    The process host is authoritative.  A shared daemon can outlive the host
    that started it, so a fresh trusted DSH call scope (and, as a fallback, a
    live host consumer bound to the same chat and ledger) also proves origin.
    """
    if not routing.is_identity(conversation or ""):
        return None
    profile, ledger, host = _scope_identity()
    if host == "dsh":
        return conversation
    if _trusted_dsh_conversation(conversation):
        return conversation
    if _table(db, "dsh_followup_hosts"):
        row = db.execute("""SELECT 1 FROM dsh_followup_hosts
            WHERE expires_ms>? AND active_session_id=? AND ledger_id=?
              AND profile_scope=? LIMIT 1""",
            (routing.now_ms(), conversation, ledger, profile)).fetchone()
        if row:
            return conversation
    return None


def bind_in_transaction(db, conversation, dispatch_id, *, host_session_id=None, now_ms=None):
    """Persist the originating DSH chat for a newly created job.

    Returns ``True`` when the dispatch is eligible for host delivery.  The
    binding is intentionally immutable: a replayed dispatch keeps its target.
    """
    session = originating_session(conversation, db)
    if session is None:
        return False
    profile, ledger, _ = _scope_identity()
    db.execute("""INSERT OR IGNORE INTO dsh_followup_bindings
        (dispatch_id, conversation_id, host_session_id, ledger_id, profile_scope, created_ms)
        VALUES (?,?,?,?,?,?)""",
        (dispatch_id, conversation, session, ledger, profile, _now(now_ms)))
    return True


def bound(dispatch_id, *, db=None):
    with (nullcontext(db) if db is not None else routing.connection()) as conn:
        if conn is None or not _table(conn, "dsh_followup_bindings"):
            return False
        return conn.execute("SELECT 1 FROM dsh_followup_bindings WHERE dispatch_id=?",
                            (dispatch_id,)).fetchone() is not None


def host_available(*, db=None, now_ms=None, profile=None, ledger_id=None):
    """Whether a live DSH host consumer is registered for this scope."""
    with (nullcontext(db) if db is not None else routing.connection()) as conn:
        if conn is None or not _table(conn, "dsh_followup_hosts"):
            return False
        scope_profile, scope_ledger, _ = _scope_identity()
        profile = scope_profile if profile is None else profile
        ledger = scope_ledger if ledger_id is None else ledger_id
        return conn.execute("""SELECT 1 FROM dsh_followup_hosts
            WHERE expires_ms>? AND profile_scope=? AND ledger_id=? LIMIT 1""",
            (_now(now_ms), profile, ledger)).fetchone() is not None


def notification_id(dispatch_id, attempt_id, kind="terminal", question_id=""):
    raw = json.dumps([dispatch_id, attempt_id or "", kind, question_id or ""], ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def enqueue_terminal_in_transaction(db, dispatch_id, status, *, now_ms=None):
    """Write one terminal notification for a bound dispatch, idempotently.

    Explicit user cancellation is not a P5 notification source.  The crash
    reaper records ``aborted`` with ``cancel_requested=0`` and therefore does
    produce one.
    """
    if status not in TERMINAL or db is None or not _table(db, "dsh_followup_notifications"):
        return False
    row = db.execute("""SELECT id,conversation,executor,attempt_id,cancel_requested
        FROM jobs WHERE id=?""", (dispatch_id,)).fetchone()
    if row is None:
        return False
    if status == "aborted" and row["cancel_requested"]:
        return False
    binding = db.execute("""SELECT conversation_id,host_session_id
        FROM dsh_followup_bindings WHERE dispatch_id=?""", (dispatch_id,)).fetchone()
    if binding is None:
        return False
    attempt = row["attempt_id"] or ""
    payload = json.dumps({
        "kind": "terminal",
        "dispatch_id": dispatch_id,
        "conversation_id": binding["conversation_id"],
        "status": status,
        "executor": row["executor"] or "",
        "attempt_id": attempt,
    }, ensure_ascii=False, sort_keys=True)
    stamp = _now(now_ms)
    inserted = db.execute("""INSERT OR IGNORE INTO dsh_followup_notifications
        (notification_id, dispatch_id, conversation_id, host_session_id, kind, question_id,
         status, attempt_id, revision, created_ms, available_ms, payload)
        VALUES (?,?,?,?,'terminal','',?,?,0,?,?,?)""",
        (notification_id(dispatch_id, attempt, "terminal", ""), dispatch_id,
         binding["conversation_id"], binding["host_session_id"], status, attempt,
         stamp, stamp, payload))
    return inserted.rowcount > 0


def _question_title(payload_json):
    """A short, control-character-free label; never the full question body."""
    try:
        payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
    except (TypeError, ValueError):
        return ""
    items = payload.get("questions") if isinstance(payload, dict) else payload
    if isinstance(items, list):
        item = items[0] if items else None
    elif isinstance(items, dict):
        item = items
    else:
        item = None
    if not isinstance(item, dict):
        return ""
    value = next((item.get(key) for key in ("header", "title", "question")
                  if isinstance(item.get(key), str) and item.get(key).strip()), "")
    value = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(value or ""))
    value = " ".join(value.split())
    return value[:QUESTION_TITLE_LIMIT]


def _question_event_payload(row, conversation):
    revision = int(row["revision"] or 0)
    return json.dumps({
        "kind": "question",
        "dispatch_id": row["dispatch_id"],
        "conversation_id": conversation,
        "question_id": row["question_id"],
        "attempt_id": row["attempt_id"] or "",
        "executor": row["executor"] or "",
        "question_kind": row["kind"] or "",
        "source": row["source"] or "",
        "revision": revision,
        "title": _question_title(row["payload_json"]),
    }, ensure_ascii=False, sort_keys=True)


def _question_row(db, dispatch_id, question_id):
    return db.execute("""SELECT q.dispatch_id,q.question_id,q.attempt_id,q.revision,q.state,
            q.payload_json,q.kind,q.source,q.executor,j.conversation,j.executor AS job_executor,
            j.attempt_id AS job_attempt
        FROM questions q JOIN jobs j ON j.id=q.dispatch_id
        WHERE q.dispatch_id=? AND q.question_id=?""",
        (dispatch_id, question_id)).fetchone()


def enqueue_question_in_transaction(db, dispatch_id, question_id, *, now_ms=None):
    """Persist one question notification for a bound dispatch, idempotently.

    Only the current attempt's still-open question is eligible.  When routing
    reopens a question with a higher revision, the existing row is re-armed so
    the host delivers the new revision instead of the stale one.
    """
    if (db is None or not _table(db, "dsh_followup_notifications")
            or not _table(db, "questions")):
        return False
    row = _question_row(db, dispatch_id, question_id)
    if row is None or row["state"] != "open":
        return False
    attempt = row["attempt_id"] or ""
    if attempt != (row["job_attempt"] or ""):
        return False
    binding = db.execute("""SELECT conversation_id,host_session_id
        FROM dsh_followup_bindings WHERE dispatch_id=?""", (dispatch_id,)).fetchone()
    if binding is None:
        return False
    revision = int(row["revision"] or 0)
    existing = db.execute("""SELECT notification_id,revision,state
        FROM dsh_followup_notifications
        WHERE dispatch_id=? AND attempt_id=? AND kind='question' AND question_id=?""",
        (dispatch_id, attempt, question_id)).fetchone()
    stamp = _now(now_ms)
    payload = _question_event_payload(row, binding["conversation_id"])
    if existing is not None:
        if int(existing["revision"] or 0) >= revision:
            return False
        # A legitimate reopen (revision increased) supersedes the old delivery
        # attempt.  Undelivered copies are dropped; a delivered copy is only
        # re-armed for the new revision.
        db.execute("""UPDATE dsh_followup_notifications
            SET revision=?,payload=?,state='pending',available_ms=?,
                leased_ms=NULL,lease_until_ms=NULL,lease_token=NULL,delivered_ms=NULL,
                delivery_attempts=0,last_error=NULL
            WHERE notification_id=?""", (revision, payload, stamp, existing["notification_id"]))
        return True
    inserted = db.execute("""INSERT OR IGNORE INTO dsh_followup_notifications
        (notification_id,dispatch_id,conversation_id,host_session_id,kind,question_id,
         status,attempt_id,revision,created_ms,available_ms,payload)
        VALUES (?,?,?,?,'question',?,'question',?,?,?,?,?)""",
        (notification_id(dispatch_id, attempt, "question", question_id), dispatch_id,
         binding["conversation_id"], binding["host_session_id"], question_id, attempt,
         revision, stamp, stamp, payload))
    return inserted.rowcount > 0


def suppress_question_in_transaction(db, dispatch_id, question_id, *, reason="", now_ms=None):
    """Drop an undelivered question notice.  Delivered rows are never recalled."""
    if db is None or not _table(db, "dsh_followup_notifications"):
        return 0
    changed = db.execute("""UPDATE dsh_followup_notifications
        SET state='suppressed',leased_ms=NULL,lease_until_ms=NULL,lease_token=NULL,last_error=?
        WHERE dispatch_id=? AND question_id=? AND kind='question'
          AND state IN ('pending','leased')""", (str(reason or "")[:500], dispatch_id, question_id))
    return changed.rowcount


def suppress_stale_for_attempt_in_transaction(db, dispatch_id, attempt_id):
    """Attempt end: suppress notices whose question is no longer open."""
    if db is None or not _table(db, "dsh_followup_notifications"):
        return 0
    changed = db.execute("""UPDATE dsh_followup_notifications AS n
        SET state='suppressed',leased_ms=NULL,lease_until_ms=NULL,lease_token=NULL,
            last_error='question_closed'
        WHERE n.kind='question' AND n.dispatch_id=? AND n.attempt_id=?
          AND n.state IN ('pending','leased')
          AND NOT EXISTS (SELECT 1 FROM questions q WHERE q.dispatch_id=n.dispatch_id
              AND q.question_id=n.question_id AND q.attempt_id=n.attempt_id
              AND q.state='open')""", (dispatch_id, attempt_id or ""))
    return changed.rowcount


def _record_host(db, *, host_instance, profile_scope, ledger_id, active_session_id,
                 now_ms=None, ttl_ms=HOST_TTL_MS):
    stamp = _now(now_ms)
    db.execute("""INSERT INTO dsh_followup_hosts
        (host_instance, ledger_id, profile_scope, active_session_id, updated_ms, expires_ms)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(host_instance) DO UPDATE SET ledger_id=excluded.ledger_id,
          profile_scope=excluded.profile_scope, active_session_id=excluded.active_session_id,
          updated_ms=excluded.updated_ms, expires_ms=excluded.expires_ms""",
        (host_instance, ledger_id or "", profile_scope or "", active_session_id or "",
         stamp, stamp + max(0, int(ttl_ms))))
    db.execute("DELETE FROM dsh_followup_hosts WHERE expires_ms<?", (stamp - 86_400_000,))


def _public_item(row, *, now_ms):
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {
        "notification_id": row["notification_id"],
        "message_id": row["notification_id"],
        "dispatch_id": row["dispatch_id"],
        "conversation_id": row["conversation_id"],
        "host_session_id": row["host_session_id"],
        "kind": row["kind"],
        "question_id": row["question_id"],
        "revision": int(row["revision"] or 0),
        "status": row["status"],
        "attempt_id": row["attempt_id"],
        "lease_token": row["lease_token"],
        "lease_until_ms": row["lease_until_ms"],
        "created_ms": row["created_ms"],
        "payload": payload,
    }


def _refresh_question_before_send(db, row, stamp):
    """Recheck open state/attempt/revision immediately before leasing.

    Returns True when the row may be leased.  A stale question is suppressed;
    a reopened question is re-armed at its new revision.
    """
    question = _question_row(db, row["dispatch_id"], row["question_id"])
    attempt = row["attempt_id"] or ""
    if (question is None or question["state"] != "open"
            or (question["attempt_id"] or "") != attempt
            or (question["job_attempt"] or "") != attempt):
        suppress_question_in_transaction(db, row["dispatch_id"], row["question_id"],
                                         reason="question_closed")
        return False
    revision = int(question["revision"] or 0)
    current = int(row["revision"] or 0)
    if revision < current:
        suppress_question_in_transaction(db, row["dispatch_id"], row["question_id"],
                                         reason="question_revision_stale")
        return False
    if revision > current:
        binding = db.execute("""SELECT conversation_id FROM dsh_followup_bindings
            WHERE dispatch_id=?""", (row["dispatch_id"],)).fetchone()
        conversation = binding["conversation_id"] if binding is not None else row["conversation_id"]
        payload = _question_event_payload(question, conversation)
        db.execute("""UPDATE dsh_followup_notifications
            SET revision=?,payload=?,state='pending',available_ms=?,
                leased_ms=NULL,lease_until_ms=NULL,lease_token=NULL,delivered_ms=NULL,
                delivery_attempts=0,last_error=NULL
            WHERE notification_id=?""", (revision, payload, stamp, row["notification_id"]))
    return True


def _claim_in_transaction(db, *, host_instance, profile_scope, ledger_id,
                          active_session_id, limit, lease_ms, now_ms, kinds=None):
    _record_host(db, host_instance=host_instance, profile_scope=profile_scope,
                 ledger_id=ledger_id, active_session_id=active_session_id, now_ms=now_ms)
    stamp = _now(now_ms)
    lease_ms = max(1_000, min(int(lease_ms), MAX_LEASE_MS))
    # An older host sends no ``kinds`` and only understands terminal receipts;
    # question delivery requires the host to opt in explicitly.
    wanted = [kind for kind in (kinds or ("terminal",)) if kind in KINDS]
    if not wanted:
        return {"items": [], "lease_until_ms": stamp + lease_ms, "poll_after_ms": 2_000}
    limit = max(1, min(int(limit), 20))
    placeholders = ",".join("?" for _ in wanted)
    items = []
    seen = set()
    while len(items) < limit:
        rows = db.execute(f"""SELECT * FROM dsh_followup_notifications
            WHERE kind IN ({placeholders})
              AND ((state='pending' AND available_ms<=?)
                   OR (state='leased' AND lease_until_ms<=?))
            ORDER BY CASE kind WHEN 'question' THEN 0 ELSE 1 END,
                     created_ms, notification_id LIMIT ?""",
            (*wanted, stamp, stamp, max(1, (limit - len(items)) * 2))).fetchall()
        progressed = False
        for row in rows:
            if row["notification_id"] in seen:
                continue
            seen.add(row["notification_id"])
            progressed = True
            if row["kind"] == "question" and not _refresh_question_before_send(db, row, stamp):
                continue
            token = uuid.uuid4().hex
            changed = db.execute("""UPDATE dsh_followup_notifications
                SET state='leased', leased_ms=?, lease_until_ms=?, lease_token=?,
                    delivery_attempts=delivery_attempts+1
                WHERE notification_id=?
                  AND ((state='pending' AND available_ms<=?)
                       OR (state='leased' AND lease_until_ms<=?))""",
                (stamp, stamp + lease_ms, token, row["notification_id"], stamp, stamp))
            if changed.rowcount:
                current = db.execute(
                    "SELECT * FROM dsh_followup_notifications WHERE notification_id=?",
                    (row["notification_id"],)).fetchone()
                items.append(_public_item(current, now_ms=stamp))
                if len(items) >= limit:
                    break
        if not progressed:
            break
    return {"items": items, "lease_until_ms": stamp + lease_ms,
            "poll_after_ms": 2_000}


def claim(*, host_instance, profile_scope="", ledger_id="", active_session_id="",
          limit=5, lease_ms=DEFAULT_LEASE_MS, now_ms=None, db=None, kinds=None):
    if not routing.is_identity(host_instance or ""):
        raise ValueError("invalid host instance")
    if active_session_id and not routing.is_identity(active_session_id):
        raise ValueError("invalid active session")
    if kinds is not None:
        if not isinstance(kinds, (list, tuple)) or not kinds or any(k not in KINDS for k in kinds):
            raise ValueError("invalid notification kinds")
    with (nullcontext(db) if db is not None else routing.connection(True)) as conn:
        if conn is None:
            return {"items": [], "poll_after_ms": 2_000}
        return _claim_in_transaction(conn, host_instance=host_instance,
                                     profile_scope=profile_scope, ledger_id=ledger_id,
                                     active_session_id=active_session_id, limit=limit,
                                     lease_ms=lease_ms, now_ms=now_ms, kinds=kinds)


def _settle(db, items, *, delivered, reason="", undeliverable=False, now_ms=None):
    stamp = _now(now_ms)
    results = []
    for item in items:
        notification = item.get("notification_id") if isinstance(item, dict) else None
        token = item.get("lease_token") if isinstance(item, dict) else None
        if not isinstance(notification, str) or not notification:
            results.append({"notification_id": str(notification or ""), "state": "invalid"})
            continue
        row = db.execute("""SELECT state,lease_token,delivery_attempts
            FROM dsh_followup_notifications WHERE notification_id=?""",
            (notification,)).fetchone()
        if row is None:
            results.append({"notification_id": notification, "state": "unknown"})
            continue
        if row["state"] in ("delivered", "suppressed", "undeliverable"):
            # A committed settlement retried after a lost response is the same result.
            results.append({"notification_id": notification, "state": row["state"]})
            continue
        if row["state"] != "leased" or not token or row["lease_token"] != token:
            results.append({"notification_id": notification, "state": "retry"})
            continue
        if delivered:
            db.execute("""UPDATE dsh_followup_notifications
                SET state='delivered', delivered_ms=?, leased_ms=NULL,
                    lease_until_ms=NULL, lease_token=NULL, last_error=NULL
                WHERE notification_id=?""", (stamp, notification))
            results.append({"notification_id": notification, "state": "delivered"})
            continue
        reason_text = str(reason or "")[:500]
        if undeliverable:
            db.execute("""UPDATE dsh_followup_notifications
                SET state='undeliverable', leased_ms=NULL, lease_until_ms=NULL,
                    lease_token=NULL, last_error=?
                WHERE notification_id=?""", (reason_text, notification))
            results.append({"notification_id": notification, "state": "undeliverable"})
            continue
        attempts = max(1, int(row["delivery_attempts"] or 1))
        delay = BACKOFF_MS[min(attempts - 1, len(BACKOFF_MS) - 1)]
        db.execute("""UPDATE dsh_followup_notifications
            SET state='pending', available_ms=?, leased_ms=NULL, lease_until_ms=NULL,
                lease_token=NULL, last_error=?
            WHERE notification_id=?""", (stamp + delay, reason_text, notification))
        results.append({"notification_id": notification, "state": "pending",
                        "available_ms": stamp + delay})
    return {"results": results}


def acknowledge(items, *, now_ms=None, db=None):
    with (nullcontext(db) if db is not None else routing.connection(True)) as conn:
        if conn is None:
            return {"results": []}
        return _settle(conn, items, delivered=True, now_ms=now_ms)


def defer(items, *, reason="", undeliverable=False, now_ms=None, db=None):
    with (nullcontext(db) if db is not None else routing.connection(True)) as conn:
        if conn is None:
            return {"results": []}
        return _settle(conn, items, delivered=False, reason=reason,
                       undeliverable=undeliverable, now_ms=now_ms)


def pending_count(*, db=None):
    with (nullcontext(db) if db is not None else routing.connection()) as conn:
        if conn is None or not _table(conn, "dsh_followup_notifications"):
            return 0
        return conn.execute("""SELECT count(*) FROM dsh_followup_notifications
            WHERE state IN ('pending','leased')""").fetchone()[0]
