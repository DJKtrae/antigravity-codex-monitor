"""Durable per-conversation choices and dispatches shared by MCP and the worker."""
from monitor_language import localize
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager
from contextvars import ContextVar
from executables import cached_codex_version, cached_version, executable as discover_executable, ready_executable as executable
from codex_paths import codex_home as _configured_codex_home, codex_environment


def codex_home():
    """Native Codex root for the bound/frozen scope, else process config."""
    scope = monitor_context.bound_scope()
    return scope.codex_home if scope is not None else _configured_codex_home()
from dispatch_log import lease_path, process_identity, worker_alive
from interaction_io import answer_items
import codex_context
import legacy_dispatch
import monitor_context
import resource_arbitration as arbitration
import run_models

ROOT = pathlib.Path(__file__).resolve().parent
EXECUTORS = ("codex", "dsh", "claude", "agy")
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
CODEX_SPEEDS = ("inherit", "fast", "standard")
SCHEMA_VERSION = 23
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_UNSET = object()


class SchemaTooNew(ValueError):
    """The ledger was written by a newer Monitor than this process understands."""
    code = "schema_too_new"

    def __init__(self, version=None):
        self.version = version
        super().__init__(localize("Monitor 数据版本（{0}）高于当前程序支持的 {1}，请升级 Monitor 后再试。",
                                  version if version is not None else "?", SCHEMA_VERSION))


def now_ms():
    return time.time_ns() // 1_000_000


_ledger_override = ContextVar("monitor_worker_ledger", default=None)


def database():
    return _ledger_override.get() or monitor_context.current_scope().ledger_path


def shared_database():
    return monitor_context.current_scope().codex_home / monitor_context.LEDGER_NAME


@contextmanager
def use_ledger(path):
    token = _ledger_override.set(pathlib.Path(path) if path else None)
    try:
        yield
    finally:
        _ledger_override.reset(token)


def availability():
    return _availability_with_cli()[0]


def _availability_with_cli():
    result = {}
    cli = None
    for key in EXECUTORS:
        path = executable(key)
        result[key] = {"available": bool(path)}
        if not path:
            result[key]["reason"] = localize("{0} 未通过启动检测，请检查安装或自定义路径", key)
        elif key == "codex":
            cli = path
            if version := cached_codex_version(path):
                result[key]["version"] = version
        elif key == "agy":
            if (probe := cached_version("agy", path)) and probe.get("version"):
                result[key]["version"] = probe["version"]
    return result, cli


def dispatch_sandbox(mode):
    if mode == "read-only":
        return "read-only"
    sandbox = os.environ.get("ANTIGRAVITY_MONITOR_WRITE_SANDBOX", "full-access")
    if sandbox not in ("workspace-write", "full-access"):
        raise ValueError("ANTIGRAVITY_MONITOR_WRITE_SANDBOX must be workspace-write or full-access")
    return sandbox


# Executors whose launch path can enforce Monitor's workspace-write policy.
# This is descriptive: it must match the launch branches, not replace them.
SANDBOX_WORKSPACE_WRITE = {"codex": True, "dsh": True, "claude": False, "agy": False}


def sandbox_support(executor):
    """Return the executor's support bits and a localized rejection reason."""
    supported = SANDBOX_WORKSPACE_WRITE.get(executor, False)
    result = {"executor": executor, "workspace_write": supported, "full_access": True}
    if not supported:
        result["reason"] = (
            localize("Antigravity 不支持 Monitor 的工作区写入沙盒。请选择只读任务或切换执行器。")
            if executor == "agy" else
            localize("Claude Code 不支持 Monitor 的工作区写入沙盒。请选择只读任务或切换执行器。"))
    return result


def sandbox_rejection(executor, policy):
    """The structured rejection start_job raises before any launch is attempted."""
    if policy != "workspace-write" or SANDBOX_WORKSPACE_WRITE.get(executor, False):
        return None
    support = sandbox_support(executor)
    return {"code": "sandbox_unsupported", "policy": policy, **support}


def dispatch_sandbox_state():
    """Describe the effective write policy for the panel without changing it."""
    try:
        policy = dispatch_sandbox("write")
    except ValueError:
        policy = None
    state = {
        "default": "full-access",
        "write": policy,
        "read_only": "read-only",
        "executors": {key: sandbox_support(key) for key in EXECUTORS},
    }
    if policy is None:
        state["error"] = "invalid_configuration"
    return state


_worker_db = ContextVar("monitor_worker_db", default=None)
_pending_reservations = ContextVar("monitor_pending_reservations", default=None)


def defer_reservation(reservation_id, attempt_id):
    """Promote this reservation to ``committed`` after the ledger commits."""
    pending = _pending_reservations.get()
    if pending is not None:
        pending.append((reservation_id, attempt_id))


def _release_pending(pending):
    released = set()
    for reservation_id, attempt_id in pending:
        key = (reservation_id, attempt_id)
        if key in released:
            continue
        released.add(key)
        try:
            arbitration.release(reservation_id, attempt_id=attempt_id)
        except (OSError, sqlite3.Error, ValueError):
            pass


@contextmanager
def worker_database():
    # The submitting process already migrated the job DB. Keep a connection
    # across hot operations, never a transaction across pipe waits or callbacks.
    path = database()
    with closing(sqlite3.connect(path, timeout=12)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise SchemaTooNew(version)
        ready = (version == SCHEMA_VERSION and
                 db.execute("PRAGMA journal_mode").fetchone()[0] == "wal")
        token = _worker_db.set((path, db) if ready else None)
        try:
            yield
        finally:
            _worker_db.reset(token)


def worker_change_stamp():
    """Observe external commits without keeping a read transaction across pipe waits."""
    shared = _worker_db.get()
    if shared is not None and not shared[1].in_transaction:
        return shared[1].execute("PRAGMA data_version").fetchone()[0]
    path = database()
    return run_models.signature(path), run_models.signature(path.with_name(path.name + "-wal"))


@contextmanager
def connection(write=False):
    path = database()
    shared = _worker_db.get()
    reuse = shared is not None and shared[0] == path and not shared[1].in_transaction
    if not reuse and not write and not path.is_file():
        yield None
        return
    if reuse:
        db = shared[1]
    else:
        if write:
            path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=12)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
    try:
        if write:
            if not reuse:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    # Refuse before switching journal mode or opening a write transaction.
                    raise SchemaTooNew(version)
            try:
                if not reuse and db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    # Concurrent first opens can both see DELETE. SQLite may report
                    # BUSY immediately when upgrading a read lock for this pragma.
                    deadline = time.monotonic() + 12
                    while True:
                        try:
                            db.execute("PRAGMA journal_mode=WAL").fetchone()
                            break
                        except sqlite3.OperationalError as exc:
                            if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                                raise
                            time.sleep(.025)
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise
                raise ValueError(localize("Monitor 正在更新或写入任务记录，请稍后用原派单编号重试。")) from exc
            if not reuse:
                _ensure_schema(db)
        else:
            db.execute("BEGIN")
            if not reuse and not db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
                yield None
                return
        pending_token = _pending_reservations.set([])
        try:
            yield db
            ports = ()
            if write and db.total_changes:
                import event_followup
                ports = event_followup.pending_ports(db)
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            if write:
                _release_pending(_pending_reservations.get() or ())
            raise
        else:
            if write:
                # Two database write transactions are never nested: the shared
                # rows were reserved with short autocommit writes above, and are
                # promoted only after this ledger transaction has committed.
                for reservation_id, attempt_id in _pending_reservations.get() or ():
                    try:
                        arbitration.mark_committed(reservation_id, attempt_id=attempt_id)
                    except (OSError, sqlite3.Error, ValueError):
                        pass
            if ports:
                event_followup.signal(ports)
        finally:
            _pending_reservations.reset(pending_token)
    finally:
        if reuse:
            if db.in_transaction:
                db.rollback()
        else:
            db.close()


def _ensure_schema(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        # Re-check after BEGIN IMMEDIATE in case another process upgraded first.
        raise SchemaTooNew(version)
    # 2.8.3: an explicit executor switch must survive the gap between MCP calls.
    # A historical route, or an old panel preview, is not a launch request;
    # confirmed=0 records a switch that failed and therefore paused new work.
    # Deliberately unversioned: the table is additive, older builds ignore it,
    # and this profile's host, daemon and MCP child cannot restart together.
    db.execute("""CREATE TABLE IF NOT EXISTS executor_requests (
        conversation TEXT PRIMARY KEY, executor TEXT NOT NULL, confirmed INTEGER NOT NULL)""")
    if version == SCHEMA_VERSION:
        return
    db.execute("CREATE TABLE IF NOT EXISTS routes (conversation TEXT PRIMARY KEY, executor TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, conversation TEXT NOT NULL, prompt TEXT NOT NULL, cwd TEXT NOT NULL,
        mode TEXT NOT NULL, effort TEXT NOT NULL, resume TEXT NOT NULL, executor TEXT, status TEXT NOT NULL,
        created INTEGER NOT NULL, started INTEGER, updated INTEGER NOT NULL, trace TEXT NOT NULL DEFAULT '{}')""")
    if db.execute("PRAGMA user_version").fetchone()[0] < 1:
        db.execute("ALTER TABLE jobs ADD COLUMN codex_speed TEXT NOT NULL DEFAULT 'inherit'")
        db.execute("ALTER TABLE jobs ADD COLUMN requested_speed TEXT")
        db.execute("CREATE TABLE next_codex_speed (conversation TEXT PRIMARY KEY, speed TEXT NOT NULL)")
        db.execute("PRAGMA user_version=1")
    if db.execute("PRAGMA user_version").fetchone()[0] < 2:
        db.execute("""CREATE TABLE IF NOT EXISTS job_events (
            job_id TEXT NOT NULL, seq INTEGER NOT NULL, event TEXT NOT NULL, PRIMARY KEY(job_id,seq))""")
        db.execute("PRAGMA user_version=2")
    if db.execute("PRAGMA user_version").fetchone()[0] < 3:
        for column in ("requested_codex_model", "launch_codex_model", "codex_model_source"):
            db.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")
        db.execute("CREATE TABLE model_policy (id INTEGER PRIMARY KEY CHECK(id=1), policy TEXT NOT NULL)")
        db.execute("CREATE TABLE next_codex_model (conversation TEXT PRIMARY KEY, model TEXT NOT NULL)")
        db.execute("PRAGMA user_version=3")
    if db.execute("PRAGMA user_version").fetchone()[0] < 4:
        # One-shot choices were never machine-wide defaults.
        db.execute("ALTER TABLE model_policy ADD COLUMN model TEXT")
        db.execute("DROP TABLE next_codex_model")
        db.execute("PRAGMA user_version=4")
    if db.execute("PRAGMA user_version").fetchone()[0] < 5:
        # Other Monitor versions can write this database without calling freeze_model.
        for name, operation in (("insert", "INSERT"), ("update", "UPDATE OF requested_codex_model, launch_codex_model, executor, status")):
            db.execute(f"""CREATE TRIGGER jobs_model_{name} BEFORE {operation} ON jobs
                WHEN NEW.requested_codex_model <> '' AND
                  (NEW.executor = 'dsh' OR (NEW.status = 'running' AND NEW.launch_codex_model IS NULL))
                BEGIN SELECT RAISE(ABORT, 'invalid explicit Codex model dispatch'); END""")
        db.execute("PRAGMA user_version=5")
    if db.execute("PRAGMA user_version").fetchone()[0] < 6:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        for name, kind in (("attempt_id", "TEXT"), ("ended_ms", "INTEGER"),
                           ("cancel_requested", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
        db.execute("UPDATE jobs SET ended_ms=updated WHERE status IN ('completed','aborted','failed') AND ended_ms IS NULL")
        db.execute("PRAGMA user_version=6")
    if db.execute("PRAGMA user_version").fetchone()[0] < 7:
        db.execute("""CREATE TABLE IF NOT EXISTS resource_leases (
            resource_key TEXT NOT NULL, dispatch_id TEXT NOT NULL, attempt_id TEXT,
            conversation TEXT NOT NULL, kind TEXT NOT NULL, access_mode TEXT NOT NULL,
            resource_path TEXT NOT NULL, acquired INTEGER NOT NULL,
            PRIMARY KEY(resource_key,dispatch_id))""")
        db.execute("CREATE INDEX IF NOT EXISTS lease_owner ON resource_leases(dispatch_id,attempt_id)")
        db.execute("CREATE INDEX IF NOT EXISTS running_jobs ON jobs(id) WHERE status='running'")
        db.execute("PRAGMA user_version=7")
    if db.execute("PRAGMA user_version").fetchone()[0] < 8:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        for name, kind in (("parent_dispatch_id", "TEXT"), ("origin", "TEXT NOT NULL DEFAULT 'agent'"),
                           ("panel_notified", "INTEGER NOT NULL DEFAULT 1")):
            if name not in columns:
                db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
        db.execute("""CREATE INDEX IF NOT EXISTS panel_notifications ON jobs(conversation)
                      WHERE origin='panel' AND panel_notified=0""")
        db.execute("CREATE INDEX IF NOT EXISTS jobs_native ON jobs(executor,json_extract(trace,'$.session_id'))")
        db.execute("CREATE INDEX IF NOT EXISTS jobs_resume ON jobs(executor,resume)")
        db.execute("PRAGMA user_version=8")
    if db.execute("PRAGMA user_version").fetchone()[0] < 9:
        migrate_questions(db)
    if db.execute("PRAGMA user_version").fetchone()[0] < 10:
        db.execute("""CREATE TABLE IF NOT EXISTS dispatch_inputs (id TEXT PRIMARY KEY REFERENCES jobs(id)
            ON DELETE CASCADE, speed TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS queued_answers (reply_id TEXT PRIMARY KEY REFERENCES
            question_replies(reply_id) ON DELETE CASCADE, wait_for TEXT NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS queued_waiter ON queued_answers(wait_for)")
        db.execute("CREATE INDEX IF NOT EXISTS open_questions ON questions(conversation_id,dispatch_id) WHERE state=\'open\'")
        db.execute("CREATE INDEX IF NOT EXISTS forwarded_answers ON question_replies(child_dispatch_id) WHERE state=\'continued\'")
        db.execute("""CREATE TABLE IF NOT EXISTS deleting_sessions (executor TEXT, native TEXT,
            revision TEXT NOT NULL, PRIMARY KEY(executor,native))""")
        db.execute("PRAGMA user_version=10")
    if db.execute("PRAGMA user_version").fetchone()[0] < 11:
        if "effort" not in {row["name"] for row in db.execute("PRAGMA table_info(dispatch_inputs)")}:
            db.execute("ALTER TABLE dispatch_inputs ADD COLUMN effort TEXT")
        db.execute("CREATE TABLE IF NOT EXISTS next_codex_effort (conversation TEXT PRIMARY KEY, effort TEXT NOT NULL)")
        db.execute("PRAGMA user_version=11")
    if db.execute("PRAGMA user_version").fetchone()[0] < 12:
        db.execute("""CREATE TABLE IF NOT EXISTS conversation_settings (
            conversation TEXT PRIMARY KEY, policy TEXT NOT NULL DEFAULT 'inherit_only',
            model TEXT, effort TEXT, speed TEXT NOT NULL DEFAULT 'inherit')""")
        # Snapshot the former shared default for existing chats only. New chats start clean.
        db.execute("""INSERT OR IGNORE INTO conversation_settings(conversation,policy,model,effort,speed)
            SELECT c.conversation,coalesce(p.policy,'inherit_only'),p.model,e.effort,coalesce(s.speed,'inherit')
            FROM (SELECT conversation FROM jobs UNION SELECT conversation FROM routes
                  UNION SELECT conversation FROM next_codex_effort UNION SELECT conversation FROM next_codex_speed) c
            LEFT JOIN model_policy p ON p.id=1 LEFT JOIN next_codex_effort e USING(conversation)
            LEFT JOIN next_codex_speed s USING(conversation)
            WHERE p.id IS NOT NULL OR e.effort IS NOT NULL OR s.speed IS NOT NULL""")
        db.execute("PRAGMA user_version=12")
    if db.execute("PRAGMA user_version").fetchone()[0] < 13:
        db.execute("""CREATE TABLE IF NOT EXISTS dsh_settings (conversation TEXT PRIMARY KEY,
            policy TEXT NOT NULL DEFAULT 'inherit_only', model TEXT, effort TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS dsh_launch_settings (id TEXT PRIMARY KEY REFERENCES jobs(id)
            ON DELETE CASCADE, model TEXT, effort TEXT)""")
        db.execute("PRAGMA user_version=13")
    if db.execute("PRAGMA user_version").fetchone()[0] < 14:
        db.execute("""CREATE TABLE IF NOT EXISTS new_chat_model_settings (
            executor TEXT PRIMARY KEY, policy TEXT NOT NULL DEFAULT 'inherit_only', model TEXT, effort TEXT)""")
        # Preserve the previous implicit defaults for chats already known to the ledger.
        for table in ("conversation_settings", "dsh_settings"):
            db.execute(f"""INSERT OR IGNORE INTO {table}(conversation)
                SELECT conversation FROM jobs UNION SELECT conversation FROM routes
                UNION SELECT conversation FROM conversation_settings UNION SELECT conversation FROM dsh_settings""")
        db.execute("PRAGMA user_version=14")
    if db.execute("PRAGMA user_version").fetchone()[0] < 15:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        for name, kind in (("requested_dsh_model", "TEXT"), ("requested_dsh_allow_subagents", "INTEGER"), ("cancel_reason", "TEXT")):
            if name not in columns:
                db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
        for table in ("dsh_settings", "new_chat_model_settings", "dsh_launch_settings"):
            if "allow_subagents" not in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f"ALTER TABLE {table} ADD COLUMN allow_subagents INTEGER NOT NULL DEFAULT 1")
        db.execute("""CREATE TABLE IF NOT EXISTS dispatch_steers (
            steer_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            dispatch_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            attempt_id TEXT NOT NULL,
            message TEXT NOT NULL,
            delivery_mode TEXT NOT NULL DEFAULT 'steer' CHECK(delivery_mode IN ('steer','followup')),
            fallback TEXT NOT NULL DEFAULT 'continue' CHECK(fallback IN ('continue','fail')),
            origin TEXT NOT NULL DEFAULT 'agent' CHECK(origin IN ('agent','panel')),
            state TEXT NOT NULL CHECK(state IN ('accepted','claimed','delivered','continued','failed')),
            child_dispatch_id TEXT,
            error_message TEXT,
            created_ms INTEGER NOT NULL,
            updated_ms INTEGER NOT NULL,
            delivered_ms INTEGER)""")
        db.execute("""CREATE INDEX IF NOT EXISTS pending_steers
            ON dispatch_steers(dispatch_id,attempt_id,created_ms) WHERE state='accepted'""")
        db.execute("PRAGMA user_version=15")
    if db.execute("PRAGMA user_version").fetchone()[0] < 16:
        if "context_action" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
            db.execute("ALTER TABLE jobs ADD COLUMN context_action TEXT")
        db.execute("PRAGMA user_version=16")
    if db.execute("PRAGMA user_version").fetchone()[0] < 17:
        db.execute("""CREATE TABLE IF NOT EXISTS codex_quota_snapshot (
            id INTEGER PRIMARY KEY CHECK(id=1), quota TEXT NOT NULL,
            source_path TEXT, source_signature TEXT, updated_ms INTEGER NOT NULL)""")
        db.execute("PRAGMA user_version=17")
    if db.execute("PRAGMA user_version").fetchone()[0] < 18:
        # Project visibility is Monitor-owned governance state. It survives rescans
        # so an empty probe project stays hidden until the user restores it.
        db.execute("""CREATE TABLE IF NOT EXISTS hidden_projects (
            project_key TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', root TEXT NOT NULL DEFAULT '',
            hidden_ms INTEGER NOT NULL, source TEXT NOT NULL DEFAULT 'user')""")
        # A manual restore is an explicit override: probe cleanup must not hide it again.
        db.execute("""CREATE TABLE IF NOT EXISTS restored_projects (
            project_key TEXT PRIMARY KEY, restored_ms INTEGER NOT NULL)""")
        # A monitor_only deletion removes the ledger rows but keeps the native
        # session. The marker prevents a later rescan from rebuilding the link.
        db.execute("""CREATE TABLE IF NOT EXISTS deleted_monitor_associations (
            dispatch_id TEXT PRIMARY KEY, native TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT '',
            deleted_ms INTEGER NOT NULL)""")
        # Short-lived, single-use confirmation tokens for monitor_only deletes.
        db.execute("""CREATE TABLE IF NOT EXISTS deletion_tokens (
            token TEXT PRIMARY KEY, scope TEXT NOT NULL, dispatch_id TEXT NOT NULL, session_id TEXT NOT NULL,
            revision TEXT NOT NULL, issued_ms INTEGER NOT NULL, expires_ms INTEGER NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS deletion_token_expiry ON deletion_tokens(expires_ms)")
        db.execute("PRAGMA user_version=18")
    if db.execute("PRAGMA user_version").fetchone()[0] < 19:
        db.execute("""CREATE TABLE IF NOT EXISTS claude_settings (
            conversation TEXT PRIMARY KEY, model TEXT, effort TEXT, fallback TEXT,
            updated_ms INTEGER NOT NULL DEFAULT 0)""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        for name in ("requested_claude_model", "requested_claude_effort", "requested_claude_fallback"):
            if name not in columns:
                db.execute(f"ALTER TABLE jobs ADD COLUMN {name} TEXT")
        db.execute("PRAGMA user_version=19")
    if db.execute("PRAGMA user_version").fetchone()[0] < 20:
        db.execute("""CREATE TABLE IF NOT EXISTS agy_settings (
            conversation TEXT PRIMARY KEY, model TEXT, updated_ms INTEGER NOT NULL DEFAULT 0)""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        for name in ("requested_agy_model", "launch_agy_model"):
            if name not in columns:
                db.execute(f"ALTER TABLE jobs ADD COLUMN {name} TEXT")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_inputs'").fetchone() and \
                "agy_model" not in {row["name"] for row in db.execute("PRAGMA table_info(dispatch_inputs)")}:
            db.execute("ALTER TABLE dispatch_inputs ADD COLUMN agy_model TEXT")
        db.execute("PRAGMA user_version=20")
    if db.execute("PRAGMA user_version").fetchone()[0] < 21:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        if "reservation_id" not in columns:
            # The shared reservation id is additive. Older builds ignore it and
            # keep their local resource_leases table.
            db.execute("ALTER TABLE jobs ADD COLUMN reservation_id TEXT")
        db.execute("PRAGMA user_version=21")
    if db.execute("PRAGMA user_version").fetchone()[0] < 22:
        # Additive DSH-host follow-up queue. Older builds simply ignore the
        # tables and keep their timer/App-sidecar receipts.
        import dsh_followup
        dsh_followup.install_schema(db)
        db.execute("PRAGMA user_version=22")
    if db.execute("PRAGMA user_version").fetchone()[0] < 23:
        # P5b adds question notices. Existing terminal rows keep their meaning;
        # the table is rebuilt in place so the UNIQUE key can include kind.
        import dsh_followup
        dsh_followup.migrate_schema(db)
        db.execute("PRAGMA user_version=23")
    db.execute("CREATE INDEX IF NOT EXISTS job_scope ON jobs(conversation,status,created)")


def read_codex_quota_snapshot():
    with connection() as db:
        if db is not None and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='codex_quota_snapshot'").fetchone():
            row = db.execute("SELECT quota, source_path, source_signature FROM codex_quota_snapshot WHERE id=1").fetchone()
            if row:
                return (json.loads(row["quota"]), pathlib.Path(row["source_path"]) if row["source_path"] else None,
                        tuple(json.loads(row["source_signature"])) if row["source_signature"] else None)


def save_codex_quota_snapshot(quota, path, signature):
    with connection(True) as db:
        db.execute("""INSERT INTO codex_quota_snapshot (id, quota, source_path, source_signature, updated_ms)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET quota=excluded.quota, source_path=excluded.source_path,
                source_signature=excluded.source_signature, updated_ms=excluded.updated_ms
            WHERE (json_extract(excluded.quota, '$.limit_id') IS 'codex', excluded.updated_ms)
                >= (json_extract(codex_quota_snapshot.quota, '$.limit_id') IS 'codex', codex_quota_snapshot.updated_ms)""",
            (json.dumps(quota), str(path) if path is not None else None,
             json.dumps(signature) if signature is not None else None, quota["updated_ms"]))
        return json.loads(db.execute("SELECT quota FROM codex_quota_snapshot WHERE id=1").fetchone()["quota"])


def migrate_questions(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
    for name in ("native_session_id", "native_turn_id", "native_rollout_path", "transport_kind", "interaction_revision"):
        if name not in columns:
            kind = "INTEGER NOT NULL DEFAULT 0" if name == "interaction_revision" else "TEXT"
            db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
    db.execute("""CREATE TABLE IF NOT EXISTS questions (
        conversation_id TEXT NOT NULL, dispatch_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        question_id TEXT NOT NULL, attempt_id TEXT NOT NULL, executor TEXT NOT NULL, native_session_id TEXT,
        native_turn_id TEXT, native_item_id TEXT, kind TEXT NOT NULL CHECK(kind IN ('user_input','approval','text_question')),
        source TEXT NOT NULL CHECK(source IN ('codex_rpc','codex_async','codex_approval','dsh_question','text')),
        source_event_key TEXT NOT NULL, rpc_id TEXT, is_blocking INTEGER NOT NULL DEFAULT 0,
        reply_route TEXT NOT NULL CHECK(reply_route IN ('live_rpc','live_steer','dsh_bridge','continue_session')),
        payload_json TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('open','answering','delivered','continued','closed','expired')),
        revision INTEGER NOT NULL DEFAULT 1, created_ms INTEGER NOT NULL, resolved_ms INTEGER,
        PRIMARY KEY(conversation_id,dispatch_id,question_id), UNIQUE(dispatch_id,attempt_id,source_event_key))""")
    db.execute("""CREATE TABLE IF NOT EXISTS question_replies (
        reply_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, dispatch_id TEXT NOT NULL, question_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL, answers_json TEXT NOT NULL, summary_text TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'panel',
        state TEXT NOT NULL CHECK(state IN ('accepted','claimed','delivered','continued','failed','uncertain')),
        child_dispatch_id TEXT, error_message TEXT, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
        delivered_ms INTEGER, delivery_note TEXT, FOREIGN KEY(conversation_id,dispatch_id,question_id)
        REFERENCES questions(conversation_id,dispatch_id,question_id) ON DELETE CASCADE)""")
    db.execute("""CREATE INDEX IF NOT EXISTS replies_by_attempt ON question_replies
        (dispatch_id,attempt_id,updated_ms DESC)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_question_reply ON question_replies
        (conversation_id,dispatch_id,question_id) WHERE state!='failed'""")
    db.execute("""CREATE TABLE IF NOT EXISTS question_notifications (
        conversation_id TEXT NOT NULL, dispatch_id TEXT NOT NULL, question_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','notified','dismissed')), channel TEXT,
        created_ms INTEGER NOT NULL, notified_ms INTEGER, PRIMARY KEY(conversation_id,dispatch_id,question_id),
        FOREIGN KEY(conversation_id,dispatch_id,question_id) REFERENCES questions ON DELETE CASCADE)""")
    db.execute("""CREATE INDEX IF NOT EXISTS pending_question_notifications ON question_notifications(conversation_id)
        WHERE state='pending'""")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_native_session ON jobs(executor,native_session_id)")
    db.execute("CREATE INDEX IF NOT EXISTS interaction_changes ON jobs(interaction_revision) WHERE interaction_revision>0")
    db.execute("PRAGMA user_version=9")


def is_identity(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value))


def identity(value):
    if not is_identity(value):
        raise ValueError(localize("缺少有效的对话或派单 ID"))
    return value


def hidden_projects():
    """Monitor project keys the user (or the probe cleanup) has hidden."""
    with connection() as db:
        if db is None:
            return []
        try:
            rows = db.execute("""SELECT project_key,name,root,hidden_ms,source FROM hidden_projects
                                 ORDER BY hidden_ms, project_key""").fetchall()
        except sqlite3.OperationalError:
            return []
        return [{"key": row["project_key"], "name": row["name"], "root": row["root"],
                 "hidden_ms": row["hidden_ms"], "source": row["source"]} for row in rows]


def hidden_project_keys():
    return {row["key"] for row in hidden_projects()}


def restored_project_keys():
    with connection() as db:
        if db is None:
            return set()
        try:
            return {row[0] for row in db.execute("SELECT project_key FROM restored_projects")}
        except sqlite3.OperationalError:
            return set()


def hide_project(key, name="", root="", *, source="user"):
    if not isinstance(key, str) or not key.strip() or len(key) > 1024:
        raise ValueError(localize("缺少有效的项目标识"))
    if source not in ("user", "auto"):
        raise ValueError(localize("无效的项目隐藏来源"))
    with connection(True) as db:
        if db is None:
            raise ValueError(localize("无法读取 Monitor 任务记录"))
        db.execute("""INSERT INTO hidden_projects(project_key,name,root,hidden_ms,source)
                      VALUES(?,?,?,?,?) ON CONFLICT(project_key) DO UPDATE SET
                      name=excluded.name, root=excluded.root, hidden_ms=excluded.hidden_ms,
                      source=excluded.source""",
                   (key.strip(), str(name or "")[:512], str(root or "")[:2048], now_ms(), source))
        if source == "user":
            # An explicit hide supersedes an earlier restore override.
            db.execute("DELETE FROM restored_projects WHERE project_key=?", (key.strip(),))
    return hidden_projects()


def restore_project(key):
    if not isinstance(key, str) or not key.strip():
        raise ValueError(localize("缺少有效的项目标识"))
    with connection(True) as db:
        if db is not None:
            db.execute("DELETE FROM hidden_projects WHERE project_key=?", (key.strip(),))
            db.execute("INSERT OR REPLACE INTO restored_projects(project_key,restored_ms) VALUES(?,?)",
                       (key.strip(), now_ms()))
    return hidden_projects()


def deleted_monitor_dispatch_ids():
    with connection() as db:
        if db is None:
            return set()
        try:
            return {row[0] for row in db.execute("SELECT dispatch_id FROM deleted_monitor_associations")}
        except sqlite3.OperationalError:
            return set()


def mark_monitor_association_deleted(db, dispatch_ids, native="", scope=""):
    stamp = now_ms()
    db.executemany("""INSERT OR REPLACE INTO deleted_monitor_associations
        (dispatch_id,native,scope,deleted_ms) VALUES(?,?,?,?)""",
        [(dispatch_id, native, scope, stamp) for dispatch_id in dispatch_ids])


def migrate_existing_database():
    """Apply pending migrations before the first panel read, leaving verification read-only."""
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        return
    path = database()
    if path.is_file():
        with closing(sqlite3.connect(path, timeout=12)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise SchemaTooNew(version)
            has_jobs = db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone() is not None
        needs_migration = (version < SCHEMA_VERSION if has_jobs
                           else monitor_context.resolve()["data_mode"] != "shared")
    else:
        needs_migration = monitor_context.resolve()["data_mode"] != "shared"
    if needs_migration:
        with connection(write=True):
            pass


MODEL_POLICIES = ("inherit_only", "allow_override")
POLICY_ENV = "ANTIGRAVITY_MONITOR_CODEX_MODEL_POLICY"


class ModelPolicyError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class ResourceConflictError(ValueError):
    code = "resource_conflict"

    def __init__(self, conflicts):
        self.conflicts = conflicts
        details = "；".join(localize("{0} {1} 由派单 {2} 占用", localize('原生会话') if c['kind'] == 'session' else localize('工作目录'), c['path'], c['dispatch_id']) for c in conflicts)
        super().__init__(localize("资源冲突：{0}。请等待旧单结束，或先在面板中止旧单后重试。", details))


def native_home(executor):
    """The physical store that owns a native session ID for this scope."""
    scope = monitor_context.bound_scope()
    if executor == "codex":
        return scope.codex_home if scope is not None else _configured_codex_home()
    if executor == "dsh":
        if scope is not None:
            return scope.dsh_home
        from codex_paths import dsh_home
        return dsh_home()
    if executor == "claude":
        configured = os.environ.get("CLAUDE_CONFIG_DIR")
        return pathlib.Path(configured).expanduser() if configured else pathlib.Path.home() / ".claude"
    if executor == "agy":
        from codex_paths import _data_home
        return _data_home("ANTIGRAVITY_HOME", "~/.gemini")
    return pathlib.Path.home()


def session_resource_key(executor, session):
    """A native key that includes the actual storage home, so equal IDs in
    different homes stay independent while the same home always arbitrates."""
    home = os.path.normcase(str(pathlib.Path(native_home(executor)).resolve()))
    return f"session:{executor}:{home}:{session}"


def _ledger_identity():
    scope = monitor_context.scope_for_ledger(database())
    return scope.ledger_id, scope.ledger_path


def _job_reservation_id(job):
    if isinstance(job, dict):
        return job.get("reservation_id") or ""
    try:
        return job["reservation_id"] or ""
    except (KeyError, IndexError):
        return ""


def _remember_reservation(db, job, reservation_id):
    if _job_reservation_id(job) == reservation_id:
        return
    db.execute("UPDATE jobs SET reservation_id=? WHERE id=? AND coalesce(reservation_id,'')=''",
               (reservation_id, job["id"]))
    if isinstance(job, dict):
        job["reservation_id"] = reservation_id


def _shared_workspace_rows():
    rows = []
    for row in arbitration.active_workspaces():
        rows.append({
            "resource_key": row["resource_key"],
            "dispatch_id": row["dispatch_id"],
            "attempt_id": row.get("attempt_id"),
            "conversation_id": row.get("conversation_id") or "",
            "executor": row.get("executor"),
            "kind": "workspace",
            "access_mode": row["mode"],
            "path": row.get("resource_path") or row["resource_key"].partition(":")[2],
            "acquisition": row.get("acquired_ms", 0),
            "reservation_id": row["reservation_id"],
            "owner_ledger_id": row.get("owner_ledger_id"),
        })
    return rows


def shared_workspace_paths():
    """Workspace paths visible to every ledger, for read-only planning."""
    return [row["path"] for row in _shared_workspace_rows()]


def release_resources(db, dispatch_id, attempt_id):
    db.execute("DELETE FROM resource_leases WHERE dispatch_id=? AND attempt_id IS ?", (dispatch_id, attempt_id))
    # Compaction survives the terminal job row: a queued compaction starts after
    # this release. Only workspace/session attaches end with the attempt.
    arbitration.release_dispatch_kinds(dispatch_id, ("workspace", "session"), attempt_id=attempt_id)


def clean_leases(db):
    db.execute("""DELETE FROM resource_leases WHERE NOT EXISTS (
        SELECT 1 FROM jobs WHERE id=resource_leases.dispatch_id AND status='running'
        AND attempt_id IS resource_leases.attempt_id)""")


def insert_lease(db, job, key, kind, access, path):
    db.execute("""INSERT OR IGNORE INTO resource_leases
        (resource_key,dispatch_id,attempt_id,conversation,kind,access_mode,resource_path,acquired)
        VALUES (?,?,?,?,?,?,?,?)""", (key, job["id"], job["attempt_id"], job["conversation"],
                                      kind, access, str(path), now_ms()))


def active_leases(db, kind, job_id, handing_off=""):
    return db.execute("""SELECT l.resource_key,l.dispatch_id,l.conversation AS conversation_id,
        j.executor,l.kind,l.access_mode,l.resource_path AS path FROM resource_leases l
        JOIN jobs j ON j.id=l.dispatch_id WHERE l.kind=? AND l.dispatch_id NOT IN (?,?)
        ORDER BY l.acquired,l.dispatch_id""", (kind, job_id, handing_off))


def _reserve_native(db, job, kinds, session, *, phase="reserved"):
    reservation_id = _job_reservation_id(job)
    ledger_id, ledger_path = _ledger_identity()
    resources = [{
        "resource_kind": kind,
        "resource_key": session_resource_key(job["executor"], session),
        "mode": "exclusive",
        "executor": job["executor"],
        "conversation_id": job["conversation"],
        "resource_path": session,
    } for kind in kinds]
    try:
        reservation_id = arbitration.reserve(
            resources, reservation_id=reservation_id or None, dispatch_id=job["id"],
            attempt_id=job["attempt_id"], ledger_id=ledger_id, ledger_path=ledger_path,
            phase=phase, worker_pid=os.getpid())
    except arbitration.ReservationConflict as exc:
        raise ResourceConflictError(exc.conflicts)
    _remember_reservation(db, job, reservation_id)
    defer_reservation(reservation_id, job["attempt_id"])
    return reservation_id


def claim_session(db, job, session, handing_off="", *, shared=True):
    if db.execute("SELECT 1 FROM deleting_sessions WHERE executor=? AND native=?", (job["executor"], session)).fetchone():
        raise ValueError(localize("正在删除这段原生会话，请等待删除完成"))
    if job["executor"] == "codex":
        codex_context.require_idle(db, session, now_ms())
    key = f"session:{job['executor']}:{session}"
    conflicts = [dict(row) for row in active_leases(db, "session", job["id"], handing_off) if row["resource_key"] == key]
    if conflicts:
        raise ResourceConflictError(conflicts)
    if shared:
        _reserve_native(db, job, ("session",), session)
    insert_lease(db, job, key, "session", "exclusive", session)


def workspace_access(job):
    return "shared" if job["mode"] == "read-only" else "exclusive"


def recover_legacy_leases(db, job_id):
    """Older workers keep running during upgrade and do not publish leases themselves."""
    import dispatch_workspace as workspace
    for old in db.execute("""SELECT * FROM jobs WHERE status='running' AND id!=?
            AND NOT EXISTS (SELECT 1 FROM resource_leases WHERE dispatch_id=jobs.id AND kind='workspace')""",
            (job_id,)).fetchall():
        trace = json.loads(old["trace"])
        workdir = trace.get("workdir")
        if trace.get("workspace_plan"):
            path = workspace.WorkspacePlan.from_record(trace["workspace_plan"]).resource_path
        elif workdir:
            path = workspace.physical_path(workdir)
            parent = workspace.scratch_root() / "worktrees"
            if path != parent and path.is_relative_to(parent):
                path = parent / path.relative_to(parent).parts[0]
        else:
            path = workspace.plan_working_directory(old).resource_path
        insert_lease(db, old, "workspace:" + workspace.canonical_key(path), "workspace", workspace_access(old), path)
    # A v6 worker can publish its native ID after v7 has recovered its workspace.
    for field in ("resume", "native_session_id", "json_extract(trace,'$.session_id')"):
        db.execute(f"""INSERT OR IGNORE INTO resource_leases
            SELECT 'session:' || executor || ':' || {field}, id, attempt_id, conversation,
                   'session','exclusive',{field},? FROM jobs
            WHERE status='running' AND id!=? AND {field}!='' AND executor IS NOT NULL""", (now_ms(), job_id))


def _handoff_reservation_ids(db, job, handing_off):
    """Trust a handoff only when the parent row still owns its recorded attempt.

    A dispatch ID alone never excludes a reservation: the parent attempt and the
    shared row's owner/attempt must both match the registered ledger row.
    """
    if not handing_off:
        return ()
    row = db.execute("""SELECT attempt_id,reservation_id,status FROM jobs
        WHERE id=? AND conversation=?""", (handing_off, job["conversation"])).fetchone()
    if (not row or row["status"] != "running" or not row["attempt_id"]
            or not row["reservation_id"]):
        return ()
    ledger_id, _ = _ledger_identity()
    rows = arbitration.reservation(row["reservation_id"])
    if rows and all((entry.get("attempt_id") or "") == row["attempt_id"]
                    and entry.get("owner_ledger_id") == ledger_id for entry in rows):
        return (row["reservation_id"],)
    return ()


def claim_job_resources(db, job, plan=None, *, handing_off="", parallel_write=False):
    """Called under the job ledger's BEGIN IMMEDIATE, before any workspace mutation.

    The workspace/session rows are mirrored into the user-level reservation
    database so another ledger (a second profile or host) sees the same conflict.
    """
    import dispatch_workspace as workspace
    clean_leases(db)
    recover_legacy_leases(db, job["id"])
    ledger_id, ledger_path = _ledger_identity()
    handoff_ids = _handoff_reservation_ids(db, job, handing_off)
    if job["resume"]:
        # Reserve the native key together with the workspace below.
        claim_session(db, job, job["resume"], handing_off, shared=False)
    local = [dict(row) for row in active_leases(db, "workspace", job["id"], handing_off)]
    shared = [row for row in _shared_workspace_rows()
              if row["reservation_id"] not in handoff_ids
              and not (row.get("owner_ledger_id") == ledger_id and row["dispatch_id"] == job["id"]
                       and (row.get("attempt_id") or "") == (job["attempt_id"] or ""))]
    leases = local + shared
    access = workspace_access(job)
    busy = [row["path"] for row in leases if access == "exclusive" or row["access_mode"] == "exclusive"]
    if plan is None:
        plan = workspace.plan_working_directory(job, busy_worktrees=busy, parallel_write=parallel_write)
    path = plan.resource_path
    if job["executor"] == "codex" and job["mode"] == "write" and plan.plain_folder:
        access = "in-place-write"
    conflicts = []
    for row in leases:
        modes = (access, row["access_mode"])
        # Independent Codex sessions may share a plain directory, including its subdirectories.
        # A Git checkout, a legacy exclusive lease or a DSH writer keeps its original protection.
        exclusive = "exclusive" in modes or ("in-place-write" in modes
                    and (job["executor"] != "codex" or row["executor"] != "codex"))
        if exclusive and workspace.paths_overlap(path, row["path"]):
            conflicts.append(dict(row))
    if conflicts:
        raise ResourceConflictError(conflicts)
    key = "workspace:" + workspace.canonical_key(path)
    db.execute("""DELETE FROM resource_leases WHERE dispatch_id=? AND attempt_id IS ?
        AND kind='workspace' AND resource_key!=?""", (job["id"], job["attempt_id"], key))
    insert_lease(db, job, key, "workspace", access, path)
    reservation_id = _job_reservation_id(job)
    resources = [{
        "resource_kind": "workspace",
        "resource_key": key,
        "mode": access,
        "executor": job["executor"],
        "conversation_id": job["conversation"],
        "resource_path": str(path),
    }]
    if job["resume"]:
        resources.append({
            "resource_kind": "session",
            "resource_key": session_resource_key(job["executor"], job["resume"]),
            "mode": "exclusive",
            "executor": job["executor"],
            "conversation_id": job["conversation"],
            "resource_path": job["resume"],
        })
    try:
        reservation_id = arbitration.reserve(
            resources, reservation_id=reservation_id or None, dispatch_id=job["id"],
            attempt_id=job["attempt_id"], ledger_id=ledger_id, ledger_path=ledger_path,
            worker_pid=os.getpid(), ignore_reservation_ids=handoff_ids)
    except arbitration.ReservationConflict as exc:
        raise ResourceConflictError(exc.conflicts)
    _remember_reservation(db, job, reservation_id)
    defer_reservation(reservation_id, job["attempt_id"])
    return plan


@contextmanager
def launch_transaction(job_id):
    conflict = None
    with connection(True) as db:
        db.execute("SAVEPOINT launch")
        try:
            yield db
        except ResourceConflictError as exc:
            # Restore one-shot choices and any previous failed attempt. A rejected
            # selection must also withdraw a pending row created by an earlier call.
            db.execute("ROLLBACK TO launch")
            db.execute("DELETE FROM jobs WHERE id=? AND status='pending'", (job_id,))
            clean_leases(db)
            conflict = exc
        db.execute("RELEASE launch")
    if conflict:
        raise conflict


def normalize_model(value):
    if value is None or isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, str):
        value = value.strip(" ")
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", value):
        raise ValueError(localize("模型 ID 须为 1–128 个字符，以英文字母或数字开头，仅支持字母、数字和 ._:/-"))
    return value


def normalize_agy_model(value):
    """agy uses an empty string for an explicit CLI-default override."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(localize("无效的 Antigravity 模型"))
    if not value.strip(" "):
        return ""
    return normalize_model(value)


def normalize_bool_flag(value):
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(localize("无效的子代理开关设置"))
    return int(value)


def snapshot_model_settings(db, conversation):
    # A chat keeps both executor presets from its first dispatch or settings edit.
    db.execute("""INSERT OR IGNORE INTO conversation_settings(conversation,policy,model,effort)
        SELECT ?,coalesce(p.policy,'inherit_only'),p.model,p.effort FROM (SELECT 1)
        LEFT JOIN new_chat_model_settings p ON p.executor='codex'""", (conversation,))
    db.execute("""INSERT OR IGNORE INTO dsh_settings(conversation,policy,model,effort,allow_subagents)
        SELECT ?,coalesce(p.policy,'inherit_only'),p.model,p.effort,coalesce(p.allow_subagents,1) FROM (SELECT 1)
        LEFT JOIN new_chat_model_settings p ON p.executor='dsh'""", (conversation,))


def dsh_conversation_settings(db, conversation):
    if db is None:
        return "inherit_only", None, None, 1
    version = db.execute("PRAGMA user_version").fetchone()[0]
    cols = "policy,model,effort,allow_subagents" if version >= 15 else "policy,model,effort,1"
    row = db.execute(f"SELECT {cols} FROM dsh_settings WHERE conversation=?", (conversation,)).fetchone()
    return tuple(row) if row else ("inherit_only", None, None, 1)


def agy_conversation_model(db, conversation):
    if db is None:
        return None
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] < 20 or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='agy_settings'").fetchone():
            return None
        row = db.execute("SELECT model FROM agy_settings WHERE conversation=?", (conversation,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row and row[0] else None


def require_dsh_override(policy):
    if policy != "allow_override":
        raise ModelPolicyError("model_override_locked",
            localize("DSH 模型当前跟随配置。请在面板的 DSH 模型设置中开启「自定义」。"))


def conversation_settings(db, conversation):
    row = db.execute("SELECT policy,model,effort,speed FROM conversation_settings WHERE conversation=?",
                     (conversation,)).fetchone() if db is not None else None
    policy, model, effort, speed = row or ("inherit_only", None, None, "inherit")
    if POLICY_ENV in os.environ:
        policy = "allow_override" if os.environ[POLICY_ENV] == "allow_override" else "inherit_only"
    return policy, model, effort, speed


def require_override(policy):
    if policy != "allow_override":
        guide = (localize("请将 {0} 设为 allow_override 后重载 Monitor。", POLICY_ENV) if POLICY_ENV in os.environ
                 else localize("请在面板的 Codex 模型设置中开启「自定义」。"))
        raise ModelPolicyError("model_override_locked", localize("Codex 模型当前跟随配置。") + guide)


def freeze_model(db, job, executor, retry, policy, panel_model):
    requested = job["requested_codex_model"]
    if requested or (retry and job["codex_model_source"] == "panel"):
        require_override(policy)
    if executor != "codex":
        if requested:
            raise ModelPolicyError("model_requires_codex", localize("本单指定了 Codex 模型，请切换到 Codex 或移除模型参数。"))
        return
    if retry and job["codex_model_source"]:
        return
    env_model = os.environ.get("ANTIGRAVITY_MONITOR_CODEX_MODEL", "").strip()
    if requested:
        source, model = "request", requested
    elif policy == "allow_override" and panel_model:
        source, model = "panel", panel_model
    elif env_model:
        source, model = "env", env_model
    else:
        source, model = "cli", None
    db.execute("UPDATE jobs SET codex_model_source=?,launch_codex_model=? WHERE id=?", (source, model, job["id"]))


def check_resume(db, conversation, session, executor):
    if not session:
        return
    # Keep workspace lookup local to avoid the routing/workspace module import cycle.
    import dispatch_workspace
    launches = dispatch_workspace.load_codex_dispatches(database().with_name("codex-worker-dispatches.json"))
    old_ids = {entry.get("dispatch_id") for entry in launches if entry.get("session_id") == session}
    owners = set()
    for row in db.execute("SELECT id,executor,resume,trace,native_session_id FROM jobs WHERE conversation=? AND started IS NOT NULL",
                          (conversation,)):
        trace = json.loads(row["trace"])
        if (session in (row["native_session_id"], trace.get("session_id"), trace.get("resume_session_id"), row["resume"]) or
                (row["executor"] == "codex" and row["id"] in old_ids)):
            owners.add(row["executor"])
    if any(item.session == session or item.dispatch in old_ids for item in legacy_dispatch.conversation_launches(conversation)):
        owners.add("codex")
    if executor not in owners:
        expected = "、".join(sorted(owners))
        raise ValueError(localize("续接原会话需要 {0}，请切回原执行器或新开任务", expected) if expected
                         else localize("当前对话找不到该原生会话，请核对会话编号或新开任务"))


def start_job(db, job_id, executor, *, retry=False, handing_off="", effort_override=None):
    import updates
    if updates.monitor.local_state()["reload_required"]:
        raise ValueError(localize("Monitor 已更新，请重新加载 Monitor MCP 后用原派单编号重试。"))
    job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    # Freeze the effective policy with this attempt so a later environment
    # change cannot silently expand a retry's permissions.
    write_policy = dispatch_sandbox(job["mode"])
    executor_support = sandbox_support(executor)
    rejection = sandbox_rejection(executor, write_policy)
    if rejection:
        error = ValueError(rejection["reason"])
        error.code = rejection["code"]
        error.sandbox = rejection
        raise error
    policy, panel_model, effort, speed = conversation_settings(db, job["conversation"])
    freeze_model(db, job, executor, retry, policy, panel_model)
    requested_agy = job["requested_agy_model"] if "requested_agy_model" in job.keys() else None
    if requested_agy is not None and executor != "agy":
        raise ModelPolicyError("model_requires_agy",
            localize("本单指定了 Antigravity 模型，请切换到 Antigravity 或移除模型参数。"))
    if executor == "agy" and not retry:
        if requested_agy:
            if job["resume"]:
                raise ValueError(localize("更换模型请新开任务"))
            launch_agy = requested_agy
        elif requested_agy == "":
            launch_agy = None
        else:
            # A native continuation keeps the CLI session's model; the chat
            # preset applies only to fresh tasks.
            launch_agy = None if job["resume"] else agy_conversation_model(db, job["conversation"])
        db.execute("UPDATE jobs SET launch_agy_model=? WHERE id=?", (launch_agy, job_id))
    requested_dsh = job["requested_dsh_model"] if "requested_dsh_model" in job.keys() else None
    dsh_policy, dsh_panel_model, dsh_panel_effort, dsh_panel_allow = dsh_conversation_settings(db, job["conversation"])
    if requested_dsh:
        if executor != "dsh":
            raise ModelPolicyError("model_requires_dsh", localize("本单指定了 DSH 模型，请切换到 DSH 或移除 DSH 模型参数。"))
        require_dsh_override(dsh_policy)
    if not job["parent_dispatch_id"]:
        check_resume(db, job["conversation"], job["resume"], executor)
    if executor == "dsh" and not retry:
        launch_model = requested_dsh or (dsh_panel_model if dsh_policy == "allow_override" else None)
        launch_effort = effort_override or (None if requested_dsh else dsh_panel_effort)
        requested_allow = job["requested_dsh_allow_subagents"] if "requested_dsh_allow_subagents" in job.keys() else None
        launch_allow = dsh_panel_allow if requested_allow is None else requested_allow
        db.execute("""INSERT INTO dsh_launch_settings(id,model,effort,allow_subagents)
            VALUES (?,?,?,?)""", (job_id, launch_model, launch_effort, launch_allow))
    if executor == "codex" and not retry:
        db.execute("UPDATE jobs SET codex_speed=? WHERE id=?", (job["requested_speed"] or speed, job_id))
        # A one-off model owns its submitted effort. Never apply the chat's
        # preset (e.g. persistent) to a different model or overwrite the preset.
        launch_effort = effort_override or (effort if not job["requested_codex_model"] else None)
        if launch_effort and launch_effort != job["effort"]:
            # Keep the submitted effort for idempotent retries. The worker and history use the actual choice.
            db.execute("""INSERT INTO dispatch_inputs(id,effort) VALUES (?,?)
                          ON CONFLICT(id) DO UPDATE SET effort=coalesce(dispatch_inputs.effort,excluded.effort)""",
                       (job_id, job["effort"]))
            db.execute("UPDATE jobs SET effort=? WHERE id=?", (launch_effort, job_id))
    if retry:
        # A restarted attempt owns a new reservation group; nothing from the
        # failed attempt may keep blocking another ledger.
        arbitration.release_dispatch(job_id)
        if job["executor"] == "codex" and job["native_session_id"]:
            codex_context.require_idle(db, job["native_session_id"], now_ms())
        db.execute("DELETE FROM job_events WHERE job_id=?", (job_id,))
        db.execute("UPDATE jobs SET native_session_id=NULL,native_rollout_path=NULL,native_turn_id=NULL,transport_kind=NULL,context_action=NULL WHERE id=?", (job_id,))
    stamp = now_ms()
    attempt = uuid.uuid4().hex
    db.execute("""UPDATE jobs SET executor=?,status='running',started=?,updated=?,attempt_id=?,
                  ended_ms=NULL,cancel_requested=0 WHERE id=?""", (executor, stamp, stamp, attempt, job_id))
    previous_plan = json.loads(job["trace"]).get("workspace_plan") if retry else None
    if previous_plan:
        from dispatch_workspace import WorkspacePlan
        previous_plan = WorkspacePlan.from_record(previous_plan)
    plan = claim_job_resources(db, dict(job, executor=executor, attempt_id=attempt), previous_plan,
                               handing_off=handing_off, parallel_write=True)
    # The worker obtains its row after this write transaction commits.
    env = codex_environment()
    tools = os.environ.get("ANTIGRAVITY_MONITOR_CLAUDE_ALLOWED_TOOLS")
    if tools is not None and executor == "claude":
        env["ANTIGRAVITY_MONITOR_CLAUDE_ALLOWED_TOOLS"] = tools
    # Freeze the resolved ownership at launch. The worker must not re-derive
    # the ledger from a possibly different environment on another thread.
    scope = monitor_context.scope_for_ledger(database())
    worker = subprocess.Popen([sys.executable, str(ROOT / "dispatch_worker.py"), job_id, attempt,
                               str(scope.ledger_path), monitor_context.encode_scope(scope)],
                     env=env,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=os.name != "nt",
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    trace = {"launch_pid": worker.pid, "launch_identity": process_identity(worker.pid),
             "workspace_plan": plan.record(),
             "write_policy": write_policy, "executor_support": executor_support}
    if handing_off:
        trace["wait_for_parent"] = handing_off
    db.execute("UPDATE jobs SET trace=? WHERE id=?", (json.dumps(trace), job_id))


def lineage_columns(version):
    return "parent_dispatch_id,origin" if version >= 8 else "NULL AS parent_dispatch_id,'agent' AS origin"


def _dispatch_receipt(db, conversation, job_id, *, replayed):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    attempt = "attempt_id" if version >= 6 else "NULL AS attempt_id"
    registered = "native_session_id," if version >= 9 else ""
    row = db.execute(f"""SELECT id AS dispatch_id, executor, status, {attempt}, {lineage_columns(version)},
                     nullif(coalesce({registered}json_extract(trace,'$.session_id'),''),'') AS native_session_id
                     FROM jobs WHERE conversation=? AND id=?""",
                     (conversation, job_id)).fetchone()
    native = row["native_session_id"]
    return {**dict(row), "resume_session_id": native, "can_resume": bool(native), "replayed": replayed}


def _prepared_receipt(db, conversation, job_id, owner):
    if owner != conversation:
        raise ValueError(localize("找不到该对话的待派任务"))
    return _dispatch_receipt(db, conversation, job_id, replayed=True)


def native_session_head(db, executor, session):
    # Include the input ID while a child is starting, on failed pre-session children,
    # and when DSH moves to a new ID. A live owner takes precedence.
    registered = " OR native_session_id=:sid" if db.execute("PRAGMA user_version").fetchone()[0] >= 9 else ""
    return db.execute(f"""SELECT id,status,conversation FROM jobs WHERE executor=:executor AND started IS NOT NULL
        AND (resume=:sid OR json_extract(trace,'$.session_id')=:sid{registered})
        ORDER BY (status='running') DESC, started DESC, rowid DESC LIMIT 1""",
        {"executor": executor, "sid": session}).fetchone()


def continuation_session(executor, trace, native_session_id=None, resume=None):
    sid = native_session_id or trace.get("session_id") or resume
    if executor not in EXECUTORS or not is_identity(sid) or executor == "dsh" and trace.get("handoff_from") == sid:
        return ""
    return sid


def _resolve_lineage_workdir(db, row, trace=None):
    visited = set()
    current = row
    current_trace = trace if trace is not None else json.loads(row["trace"])
    while current and len(visited) < 64:
        did = current["id"]
        if did in visited:
            break
        visited.add(did)
        workdir = current_trace.get("workdir")
        if workdir and pathlib.Path(workdir).is_absolute() and pathlib.Path(workdir).is_dir():
            return workdir
        parent_id = current["parent_dispatch_id"] if "parent_dispatch_id" in current.keys() else None
        if not parent_id:
            break
        current = db.execute("SELECT * FROM jobs WHERE id=? AND conversation=?", (parent_id, current["conversation"])).fetchone()
        current_trace = json.loads(current["trace"]) if current else {}
    return None


def _is_lineage_ancestor(db, conversation, ancestor_id, descendant_id):
    return bool(db.execute("""WITH RECURSIVE chain(id,parent) AS (
        SELECT id,parent_dispatch_id FROM jobs WHERE id=? AND conversation=?
        UNION SELECT j.id,j.parent_dispatch_id FROM jobs j JOIN chain c ON c.parent=j.id WHERE j.conversation=?)
        SELECT 1 FROM chain WHERE id=?""", (descendant_id, conversation, conversation, ancestor_id)).fetchone())


class ParentRevisionError(ValueError):
    code = "stale_revision"


def continue_dispatch(conversation, parent_dispatch_id, dispatch_id, reply, *, expected_parent_revision="",
                      origin="agent", effort=None, codex_speed=None, codex_model=None,
                      dsh_model=None, dsh_allow_subagents=None, agy_model=None):
    reap_interrupted()
    with connection(True) as db:
        return _continue_dispatch_in_tx(db, conversation, parent_dispatch_id, dispatch_id, reply,
            expected_parent_revision=expected_parent_revision, origin=origin, effort=effort,
            codex_speed=codex_speed, codex_model=codex_model,
            dsh_model=dsh_model, dsh_allow_subagents=dsh_allow_subagents, agy_model=agy_model)


def _continue_dispatch_in_tx(db, conversation, parent_dispatch_id, dispatch_id, reply, *, expected_parent_revision="",
                             origin="agent", effort=None, codex_speed=None, codex_model=None,
                             dsh_model=None, dsh_allow_subagents=None, agy_model=None, from_question=False):
    import dispatch_status
    identity(conversation)
    identity(parent_dispatch_id)
    identity(dispatch_id)
    if not isinstance(reply, str) or not reply.strip() or len(reply) > 1_000_000:
        raise ValueError(localize("请提供非空回复，最多 1,000,000 个字符"))
    if origin not in ("agent", "panel"):
        raise ValueError(localize("无效的续跑来源"))
    if effort is not None and effort not in EFFORTS:
        raise ValueError(localize("无效的推理档位"))
    if codex_speed is not None and codex_speed not in CODEX_SPEEDS:
        raise ValueError(localize("无效的 Codex 速度"))
    codex_model = normalize_model(codex_model)
    dsh_model = normalize_model(dsh_model)
    if agy_model is not None:
        raise ValueError(localize("更换模型请新开任务"))
    dsh_allow_flag = normalize_bool_flag(dsh_allow_subagents)
    if codex_model and dsh_model:
        raise ValueError(localize("单次派单不能同时指定 Codex 和 DSH 模型"))
    parent = db.execute("SELECT * FROM jobs WHERE id=? AND conversation=?",
                        (parent_dispatch_id, conversation)).fetchone()
    if not parent:
        raise ValueError(localize("当前对话找不到该父派单"))
    if (effort is None and parent["executor"] == "codex" and parent["effort"] in ("max", "ultra", "persistent")
            and (codex_model != parent["requested_codex_model"] or
                 (not codex_model and parent["codex_model_source"] == "panel"))):
        # A fresh target starts at the normal task default. start_job will apply
        # the saved chat choice again for an ordinary, non-overridden reply.
        effort = "medium"
    effort = effort or parent["effort"]
    spec_rest = (conversation, reply, origin, effort, codex_speed, codex_model, dsh_model, dsh_allow_flag)
    old = db.execute("""SELECT conversation,prompt,origin,
                        coalesce((SELECT effort FROM dispatch_inputs WHERE id=jobs.id),effort),requested_speed,
                        requested_codex_model,requested_dsh_model,requested_dsh_allow_subagents,parent_dispatch_id FROM jobs WHERE id=?""",
                     (dispatch_id,)).fetchone()
    if old:
        recorded_parent = old["parent_dispatch_id"]
        same_parent = recorded_parent == parent_dispatch_id or (
            bool(recorded_parent) and _is_lineage_ancestor(db, conversation, parent_dispatch_id, recorded_parent)
        )
        if not same_parent or tuple(old[:len(spec_rest)]) != spec_rest:
            raise ValueError(localize("该派单 ID 已用于其他请求，请使用新的 dispatch_id"))
        return _dispatch_receipt(db, conversation, dispatch_id, replayed=True)
    waiting = from_question and parent["status"] == "running"
    if (not waiting and parent["status"] not in ("completed", "aborted", "failed")) or parent["started"] is None:
        raise ValueError(localize("父派单须已启动并结束，请等待完成或先中止"))
    executor = parent["executor"]
    trace = json.loads(parent["trace"])
    session = continuation_session(executor, trace, parent["native_session_id"], parent["resume"])
    if not session:
        raise ValueError(localize("父派单缺少有效的执行器或原生会话 ID"))
    cwd = _resolve_lineage_workdir(db, parent, trace)
    if not cwd:
        raise ValueError(localize("找不到父派单的工作目录"))
    if expected_parent_revision and expected_parent_revision != dispatch_status.summary(conversation, parent_dispatch_id, db=db)["revision"]:
        raise ParentRevisionError(localize("会话已更新，请刷新后重试"))
    head = native_session_head(db, executor, session)
    actual_parent_id = parent_dispatch_id
    if head and head["id"] != parent_dispatch_id and head["status"] != "running":
        head_row = db.execute("SELECT * FROM jobs WHERE id=? AND conversation=?", (head["id"], conversation)).fetchone()
        head_trace = json.loads(head_row["trace"]) if head_row else {}
        can_auto_advance = (
            not expected_parent_revision
            and head_row is not None
            and not (executor == "dsh" and head_trace.get("handoff_from") == session)
            and _is_lineage_ancestor(db, conversation, parent_dispatch_id, head["id"])
        )
        if not can_auto_advance:
            raise ValueError(localize("原生会话已有更新的轮次，请刷新后从最新一轮续跑"))
        actual_parent_id = head["id"]
        parent = head_row
        trace = head_trace
        session = continuation_session(executor, trace, parent["native_session_id"], parent["resume"]) or session
        cwd = _resolve_lineage_workdir(db, parent, trace) or cwd
    # start_job claims the session and workspace before spawning. A running head
    # produces the same structured lease conflict as any other dispatch.
    stamp = now_ms()
    db.execute("""INSERT INTO jobs (conversation,parent_dispatch_id,prompt,origin,effort,requested_speed,
        requested_codex_model,requested_dsh_model,requested_dsh_allow_subagents,id,cwd,mode,resume,status,created,updated,panel_notified)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?)""",
        (conversation, actual_parent_id, reply, origin, effort, codex_speed, codex_model, dsh_model, dsh_allow_flag,
         dispatch_id, cwd, parent["mode"], session, stamp, stamp, int(origin == "agent")))
    # A continuation inherits the verified target of its parent's conversation.
    import dsh_followup
    dsh_followup.bind_in_transaction(db, conversation, dispatch_id)
    # The insert trigger inherits the parent's event watch. A new child also needs a live receiver.
    import event_followup
    if event_followup.watched(db, dispatch_id) and not event_followup.available(db, conversation):
        db.execute("DELETE FROM event_watches WHERE dispatch=?", (dispatch_id,))
    # Reserve the exact resources and launch once. If the finishing parent still owns the
    # connection, the child waits for its terminal commit before opening the native session.
    start_job(db, dispatch_id, executor, handing_off=parent_dispatch_id if waiting else "")
    return _dispatch_receipt(db, conversation, dispatch_id, replayed=False)


def _touch_interaction(db, dispatch):
    db.execute("UPDATE jobs SET interaction_revision=interaction_revision+1 WHERE id=?", (dispatch,))


def _question_job(db, conversation, dispatch, attempt):
    row = db.execute("SELECT * FROM jobs WHERE conversation=? AND id=?", (conversation, dispatch)).fetchone()
    if not row or (row["attempt_id"] or "") != attempt:
        raise ValueError(localize("找不到属于当前对话和执行轮次的派单"))
    return row


def _question_items(row):
    payload = json.loads(row["payload_json"])
    return payload["questions"] if isinstance(payload, dict) else payload


def _public_question(row):
    return {**dict(row), "questions": _question_items(row)}


def record_question(conversation, dispatch_id, question_id=None, *, attempt_id, kind, source, source_event_key,
                    reply_route, questions=None, payload=None, executor=None, native_session_id=None,
                    native_turn_id=None, native_item_id=None, rpc_id=None, is_blocking=False):
    with connection(True) as db:
        return _record_question(db, conversation, dispatch_id, question_id, attempt_id=attempt_id, kind=kind,
            source=source, source_event_key=source_event_key, reply_route=reply_route,
            payload=payload if payload is not None else questions, executor=executor, native_session_id=native_session_id,
            native_turn_id=native_turn_id, native_item_id=native_item_id, rpc_id=rpc_id, is_blocking=is_blocking)


def _record_question(db, conversation, dispatch_id, question_id, *, attempt_id, kind, source, source_event_key,
                     reply_route, payload, executor=None, native_session_id=None, native_turn_id=None,
                     native_item_id=None, rpc_id=None, is_blocking=False):
    job = _question_job(db, identity(conversation), identity(dispatch_id), attempt_id)
    registered = job["native_session_id"] or json.loads(job["trace"]).get("session_id")
    if native_session_id and registered and native_session_id != registered:
        raise ValueError(localize("提问原生会话与派单不符"))
    if job["status"] not in ("running", "completed", "aborted", "failed") or job["executor"] not in EXECUTORS:
        raise ValueError(localize("派单尚未启动"))
    if not isinstance(source_event_key, str) or not source_event_key:
        raise ValueError(localize("缺少原生提问事件 ID"))
    if executor is not None and executor != job["executor"]:
        raise ValueError(localize("提问执行器与派单不符"))
    old = db.execute("SELECT * FROM questions WHERE dispatch_id=? AND attempt_id=? AND source_event_key=?",
                     (dispatch_id, attempt_id, source_event_key)).fetchone()
    if old:
        return _public_question(old)
    items = payload.get("questions") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items or not all(isinstance(q, dict) for q in items):
        raise ValueError(localize("请提供完整的问题数组"))
    qid = identity(question_id) if question_id is not None else uuid.uuid4().hex
    stamp = now_ms()
    key = (conversation, dispatch_id, qid)
    db.execute("""INSERT INTO questions (conversation_id,dispatch_id,question_id,attempt_id,executor,
        native_session_id,native_turn_id,native_item_id,kind,source,source_event_key,rpc_id,is_blocking,
        reply_route,payload_json,state,created_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?)""",
        (*key, attempt_id, job["executor"], native_session_id or registered,
         native_turn_id or job["native_turn_id"], native_item_id, kind, source, source_event_key, rpc_id,
         int(is_blocking), reply_route, json.dumps(payload, ensure_ascii=False, allow_nan=False), stamp))
    db.execute("""INSERT INTO question_notifications (conversation_id,dispatch_id,question_id,state,created_ms)
                  VALUES (?,?,?,'pending',?)""", (*key, stamp))
    _touch_interaction(db, dispatch_id)
    if job["status"] in ("completed", "aborted", "failed"):
        _close_open_questions(db, job, True)
    # P5b: a still-open question in the current attempt of a bound DSH dispatch
    # is a durable notification fact, committed with the question itself.
    import dsh_followup
    dsh_followup.enqueue_question_in_transaction(db, dispatch_id, qid)
    return _public_question(db.execute("SELECT * FROM questions WHERE dispatch_id=? AND question_id=?",
                                       (dispatch_id, qid)).fetchone())


_REPLY_AND_QUESTION = """SELECT r.*, q.payload_json FROM question_replies r
    JOIN questions q USING(conversation_id,dispatch_id,question_id)"""


def _reply_receipt(row):
    # Claimed only means the worker owns delivery. Uncertain writes must never be replayed automatically.
    state = row["state"]
    fields = ("reply_id", "conversation_id", "dispatch_id", "question_id", "attempt_id", "state", "origin",
              "child_dispatch_id", "error_message", "delivery_note", "created_ms", "updated_ms", "delivered_ms")
    return {**{k: row[k] for k in fields}, "delivery_state": {"claimed": "accepted", "uncertain": "failed"}.get(state, state),
            "answer_items": answer_items(_question_items(row), json.loads(row["answers_json"]))}


def interaction_snapshot(db, dispatch_id, attempt_id, version):
    pending = []
    replies = {}
    if version >= 9:
        for row in db.execute(_REPLY_AND_QUESTION + """
                WHERE r.dispatch_id=? AND r.attempt_id=? ORDER BY r.updated_ms DESC,r.rowid DESC""",
                (dispatch_id, attempt_id or "")):
            if row["question_id"] not in replies:
                replies[row["question_id"]] = _reply_receipt(row)
        rows = db.execute("""SELECT q.*, n.state AS notification_state FROM questions q
            JOIN question_notifications n USING(conversation_id,dispatch_id,question_id)
            WHERE q.dispatch_id=? AND q.attempt_id=? AND q.state='open'
            ORDER BY q.is_blocking DESC,(q.kind='approval') DESC,q.created_ms,q.rowid""",
            (dispatch_id, attempt_id or ""))
        for row in rows:
            q = _public_question(row)
            fields = ("question_id", "attempt_id", "kind", "source", "questions", "reply_route", "revision", "notification_state")
            pending.append({**{k: q[k] for k in fields}, "latest_reply": replies.get(q["question_id"])})
    return {"pending_questions": pending, "awaiting_user": bool(pending),
            "latest_question_reply": next(iter(replies.values()), None), "question_replies": list(reversed(replies.values()))}


def _get_reply(db, rid):
    row = db.execute(_REPLY_AND_QUESTION + " WHERE r.reply_id=?", (identity(rid),)).fetchone()
    if row is None:
        raise ValueError(localize("找不到该答题回执"))
    return row


def _continue_reply(db, reply):
    import dsh_followup
    child = "reply-" + uuid.uuid5(uuid.NAMESPACE_URL, "antigravity-monitor/reply/" + reply["reply_id"]).hex
    parent = reply["dispatch_id"]
    job = _question_job(db, reply["conversation_id"], parent, reply["attempt_id"])
    sid = continuation_session(job["executor"], json.loads(job["trace"]), job["native_session_id"])
    head = native_session_head(db, job["executor"], sid) if sid else None
    if head and head["id"] != parent:
        # Only a descendant in this conversation may carry an older form forward.
        descendant = db.execute("""WITH RECURSIVE chain(id,parent) AS (
            SELECT id,parent_dispatch_id FROM jobs WHERE id=? AND conversation=?
            UNION SELECT j.id,j.parent_dispatch_id FROM jobs j JOIN chain c ON c.parent=j.id WHERE j.conversation=?)
            SELECT 1 FROM chain WHERE id=?""", (head["id"], job["conversation"], job["conversation"], parent)).fetchone()
        if not descendant:
            raise ValueError(localize("原生会话已由其他任务接续，无法转交这条回答"))
        if head["status"] == "running":
            db.execute("INSERT OR REPLACE INTO queued_answers VALUES (?,?)", (reply["reply_id"], head["id"]))
            db.execute("UPDATE questions SET state='answering',revision=revision+1 WHERE dispatch_id=? AND question_id=?",
                       (parent, reply["question_id"]))
            dsh_followup.suppress_question_in_transaction(db, parent, reply["question_id"],
                                                          reason="answer_in_flight")
            _touch_interaction(db, parent)
            return
        parent = head["id"]
    _continue_dispatch_in_tx(db, reply["conversation_id"], parent, child, reply["summary_text"],
                             origin=reply["origin"], from_question=True)
    stamp = now_ms()
    db.execute("UPDATE question_replies SET state='continued',child_dispatch_id=?,updated_ms=? WHERE reply_id=?",
               (child, stamp, reply["reply_id"]))
    db.execute("""UPDATE questions SET state='continued',resolved_ms=?,revision=revision+1
                  WHERE dispatch_id=? AND question_id=?""", (stamp, reply["dispatch_id"], reply["question_id"]))
    dsh_followup.suppress_question_in_transaction(db, reply["dispatch_id"], reply["question_id"],
                                                  reason="answer_in_flight")
    _touch_interaction(db, reply["dispatch_id"])


def submit_question_reply(conversation, dispatch_id, question_id, reply_id, answers, *, attempt_id="",
                          expected_question_revision=None, origin="panel"):
    key = (identity(conversation), identity(dispatch_id), identity(question_id))
    identity(reply_id)
    if origin not in ("agent", "panel") or not isinstance(answers, (dict, list)) or not answers:
        raise ValueError(localize("请提供答题来源和非空答案"))
    encoded = json.dumps(answers, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    reap_interrupted()
    with connection(True) as db:
        question = db.execute("SELECT * FROM questions WHERE conversation_id=? AND dispatch_id=? AND question_id=?", key).fetchone()
        if not question or (attempt_id and question["attempt_id"] != attempt_id):
            raise ValueError(localize("当前对话或执行轮次找不到该问题"))
        old = db.execute(_REPLY_AND_QUESTION + " WHERE r.reply_id=?", (reply_id,)).fetchone()
        if old:
            if tuple(old[k] for k in ("conversation_id", "dispatch_id", "question_id")) != key or old["answers_json"] != encoded:
                raise ValueError(localize("reply_id 已用于不同的问题或答案"))
            return _reply_receipt(old)
        job = _question_job(db, conversation, dispatch_id, question["attempt_id"])
        if expected_question_revision is not None and expected_question_revision != question["revision"]:
            raise ParentRevisionError(localize("问题版本已更新，请刷新后重试"))
        if question["state"] != "open":
            raise ValueError(localize("该问题已关闭或已提交"))
        live = job["status"] == "running" and question["reply_route"] != "continue_session"
        if not live and question["kind"] == "approval":
            raise ValueError(localize("原生审批请求已失效"))
        if job["status"] not in ("running", "completed", "aborted", "failed"):
            raise ValueError(localize("派单尚未启动"))
        stamp = now_ms()
        items = _public_question(question)["questions"]
        if question["kind"] in ("user_input", "approval") and (all(item.get("id") for item in items) or question["source"] in ("codex_rpc", "dsh_question", "codex_approval")):
            from interaction_io import answer_values, approval_decision
            values = answer_values(items, answers)
            if question["kind"] == "approval":
                approval_decision(values)
            elif question["source"] == "dsh_question":
                for item in items:
                    labels = {o["label"] for o in item.get("options") or []}
                    choices = values[item["id"]]
                    if ((not item.get("multiSelect") and len(choices) > 1)
                            or sum(v not in labels for v in choices) > 1):
                        raise ValueError(localize("答案超出了本题可选数量"))
        summary = "\n".join(str(item.get("question") or item.get("header") or "") for item in items)
        summary = f"{summary}\n用户回复：{encoded}"
        db.execute("""INSERT INTO question_replies (conversation_id,dispatch_id,question_id,reply_id,attempt_id,
            answers_json,summary_text,origin,state,created_ms,updated_ms) VALUES (?,?,?,?,?,?,?,?,'accepted',?,?)""",
            (*key, reply_id, question["attempt_id"], encoded, summary, origin, stamp, stamp))
        if live:
            db.execute("UPDATE questions SET state='answering',revision=revision+1 WHERE dispatch_id=? AND question_id=?",
                       (dispatch_id, question_id))
            _touch_interaction(db, dispatch_id)
        else:
            _continue_reply(db, _get_reply(db, reply_id))
        db.execute("""UPDATE question_notifications SET state='dismissed'
                      WHERE conversation_id=? AND dispatch_id=? AND question_id=? AND state='pending'""", key)
        # An answer, including one that is still being delivered, suppresses a
        # notice that has not reached the chat yet.
        import dsh_followup
        dsh_followup.suppress_question_in_transaction(db, dispatch_id, question_id,
                                                      reason="answered")
        return _reply_receipt(_get_reply(db, reply_id))


def claim_pending_reply(dispatch_id, attempt_id, question_id=None):
    query = """SELECT r.* FROM question_replies r JOIN jobs j ON j.id=r.dispatch_id
            WHERE r.dispatch_id=? AND r.attempt_id=? AND r.attempt_id=coalesce(j.attempt_id,'') AND j.status='running'
            AND r.state='accepted' AND NOT EXISTS (SELECT 1 FROM queued_answers a WHERE a.reply_id=r.reply_id)
            AND (? IS NULL OR question_id=?) ORDER BY r.created_ms,r.rowid LIMIT 1"""
    args = (dispatch_id, attempt_id, question_id, question_id)
    with connection() as db:
        if db is None:
            return None
        # Older installations may not have queued_answers until the write-side migration.
        if db.execute("PRAGMA user_version").fetchone()[0] >= 10 and db.execute(query, args).fetchone() is None:
            return None
    # Recheck under the write lock: concurrent consumers must never claim twice.
    with connection(True) as db:
        row = db.execute(query, args).fetchone()
        if row is None:
            return None
        db.execute("UPDATE question_replies SET state='claimed',updated_ms=? WHERE reply_id=?", (now_ms(), row["reply_id"]))
        _touch_interaction(db, dispatch_id)
        native = db.execute("""SELECT reply_route,rpc_id,native_session_id,native_turn_id,native_item_id
            FROM questions WHERE dispatch_id=? AND question_id=?""", (dispatch_id, row["question_id"])).fetchone()
        return {**_reply_receipt(_get_reply(db, row["reply_id"])), **dict(native),
                "answers": json.loads(row["answers_json"]), "answers_json": row["answers_json"],
                "summary_text": row["summary_text"]}


def resolve_native_question(dispatch_id, attempt_id, question_id, reason):
    """The server withdrew a callback before it consumed a monitor reply."""
    with connection(True) as db:
        key = (dispatch_id, attempt_id, question_id)
        closed = db.execute("""UPDATE questions SET state=CASE kind WHEN 'approval' THEN 'expired' ELSE 'closed' END,
            resolved_ms=?,revision=revision+1 WHERE dispatch_id=? AND attempt_id=? AND question_id=?
            AND state IN ('answering','open')""", (now_ms(), *key))
        if closed.rowcount:
            db.execute("""UPDATE question_replies SET state='failed',error_message=?,updated_ms=?
                WHERE dispatch_id=? AND attempt_id=? AND question_id=? AND state IN ('accepted','claimed')""",
                (reason, now_ms(), *key))
            db.execute("""UPDATE question_notifications SET state='dismissed' WHERE dispatch_id=? AND question_id=?
                AND state='pending'""", (dispatch_id, question_id))
            import dsh_followup
            dsh_followup.suppress_question_in_transaction(db, dispatch_id, question_id,
                                                          reason="question_withdrawn")
            _touch_interaction(db, dispatch_id)


def mark_reply_delivered(reply_id, *, delivery_note=""):
    with connection(True) as db:
        reply = _get_reply(db, reply_id)
        if reply["state"] == "delivered":
            return _reply_receipt(reply)
        if reply["state"] != "claimed":
            raise ValueError(localize("该回答未被当前工作进程认领"))
        stamp = now_ms()
        db.execute("""UPDATE question_replies SET state='delivered',delivered_ms=?,updated_ms=?,delivery_note=?
                      WHERE reply_id=?""", (stamp, stamp, delivery_note, reply_id))
        db.execute("""UPDATE questions SET state='delivered',resolved_ms=?,revision=revision+1
                      WHERE dispatch_id=? AND question_id=?""", (stamp, reply["dispatch_id"], reply["question_id"]))
        import dsh_followup
        dsh_followup.suppress_question_in_transaction(db, reply["dispatch_id"], reply["question_id"],
                                                      reason="answered")
        _touch_interaction(db, reply["dispatch_id"])
        return _reply_receipt(_get_reply(db, reply_id))


def mark_reply_fallback_continue(reply_id):
    with connection(True) as db:
        reply = _get_reply(db, reply_id)
        if reply["state"] == "continued":
            return _reply_receipt(reply)
        _question_job(db, reply["conversation_id"], reply["dispatch_id"], reply["attempt_id"])
        kind = db.execute("SELECT kind FROM questions WHERE dispatch_id=? AND question_id=?",
                          (reply["dispatch_id"], reply["question_id"])).fetchone()[0]
        if kind == "approval" or reply["state"] not in ("accepted", "claimed"):
            raise ValueError(localize("该回答无法续跑"))
        _continue_reply(db, reply)
        return _reply_receipt(_get_reply(db, reply_id))


def _close_open_questions(db, job, keep_text_for_continue):
    import dsh_followup
    trace = json.loads(job["trace"])
    sid = continuation_session(job["executor"], trace, job["native_session_id"])
    workdir = trace.get("workdir")
    can_continue = bool(sid and workdir and pathlib.Path(workdir).is_absolute() and pathlib.Path(workdir).is_dir())
    for q in db.execute("SELECT * FROM questions WHERE dispatch_id=? AND attempt_id=? AND state='open'",
                        (job["id"], job["attempt_id"] or "")).fetchall():
        key = (job["id"], q["question_id"])
        if can_continue and keep_text_for_continue and q["kind"] != "approval":
            if q["reply_route"] == "continue_session":
                continue
            # Keep the form revision valid while the user is typing. Only its transport changed.
            db.execute("UPDATE questions SET reply_route='continue_session' WHERE dispatch_id=? AND question_id=?", key)
        else:
            state = "expired" if q["kind"] == "approval" else "closed"
            db.execute("UPDATE questions SET state=?,resolved_ms=?,revision=revision+1 WHERE dispatch_id=? AND question_id=?",
                       (state, now_ms(), *key))
            db.execute("UPDATE question_notifications SET state='dismissed' WHERE dispatch_id=? AND question_id=? AND state='pending'", key)
            dsh_followup.suppress_question_in_transaction(db, *key, reason="question_closed")
        _touch_interaction(db, job["id"])


def update_forwarded_answer(db, job, *, delivered=False):
    forwarded = db.execute("SELECT * FROM question_replies WHERE child_dispatch_id=? AND state='continued'", (job["id"],)).fetchone()
    if not forwarded:
        return
    stamp = now_ms()
    parent, qid = forwarded["dispatch_id"], forwarded["question_id"]
    import dsh_followup
    if delivered:
        db.execute("""UPDATE question_replies SET state='delivered',delivered_ms=?,updated_ms=?
                      WHERE reply_id=?""", (stamp, stamp, forwarded["reply_id"]))
        db.execute("UPDATE questions SET state='delivered',revision=revision+1 WHERE dispatch_id=? AND question_id=?", (parent, qid))
        dsh_followup.suppress_question_in_transaction(db, parent, qid, reason="answered")
    else:
        attempted = bool(json.loads(job["trace"]).get("sending_prompt"))
        state = "uncertain" if attempted else "failed"
        reason = localize("续跑已结束，执行器未确认接收") if attempted else localize("续跑在转交答案前结束，可重新提交")
        db.execute("UPDATE question_replies SET state=?,error_message=?,updated_ms=? WHERE reply_id=?",
                   (state, reason, stamp, forwarded["reply_id"]))
        if not attempted:
            db.execute("UPDATE questions SET state='open',resolved_ms=NULL,revision=revision+1 WHERE dispatch_id=? AND question_id=?", (parent, qid))
            db.execute("UPDATE question_notifications SET state='pending',notified_ms=NULL WHERE dispatch_id=? AND question_id=?", (parent, qid))
            # A legitimate reopen at a higher revision is a new notification fact.
            dsh_followup.enqueue_question_in_transaction(db, parent, qid)
    _touch_interaction(db, parent)


def _steer_fallback_overrides(db, job):
    keys = set(job.keys())
    overrides = {}
    if job["executor"] == "dsh":
        if "requested_dsh_allow_subagents" in keys and job["requested_dsh_allow_subagents"] is not None:
            overrides["dsh_allow_subagents"] = bool(job["requested_dsh_allow_subagents"])
        if ("requested_dsh_model" in keys and job["requested_dsh_model"]
                and dsh_conversation_settings(db, job["conversation"])[0] == "allow_override"):
            overrides["dsh_model"] = job["requested_dsh_model"]
    elif job["executor"] == "codex":
        if ("requested_codex_model" in keys and job["requested_codex_model"]
                and conversation_settings(db, job["conversation"])[0] == "allow_override"):
            overrides["codex_model"] = job["requested_codex_model"]
        if "requested_speed" in keys and job["requested_speed"] is not None:
            overrides["codex_speed"] = job["requested_speed"]
    return overrides


def finish_question_attempt(db, dispatch_id, attempt_id):
    job = db.execute("SELECT * FROM jobs WHERE id=? AND attempt_id IS ?", (dispatch_id, attempt_id)).fetchone()
    if not job:
        return
    _close_open_questions(db, job, True)
    update_forwarded_answer(db, job, delivered=job["status"] == "completed")
    for queued in db.execute("SELECT reply_id FROM queued_answers WHERE wait_for=? ORDER BY rowid", (dispatch_id,)).fetchall():
        rid = queued[0]
        reply = _get_reply(db, rid)
        db.execute("DELETE FROM queued_answers WHERE reply_id=?", (rid,))
        db.execute("SAVEPOINT forward_answer")
        try:
            _continue_reply(db, reply)
        except (ValueError, OSError, sqlite3.Error) as exc:
            db.execute("ROLLBACK TO forward_answer")
            db.execute("UPDATE question_replies SET state='failed',error_message=?,updated_ms=? WHERE reply_id=?", (str(exc), now_ms(), rid))
            db.execute("UPDATE questions SET state='open',resolved_ms=NULL,revision=revision+1 WHERE dispatch_id=? AND question_id=?",
                       (reply["dispatch_id"], reply["question_id"]))
            db.execute("UPDATE question_notifications SET state='pending' WHERE dispatch_id=? AND question_id=?", (reply["dispatch_id"], reply["question_id"]))
            import dsh_followup
            dsh_followup.enqueue_question_in_transaction(db, reply["dispatch_id"], reply["question_id"])
            _touch_interaction(db, reply["dispatch_id"])
        db.execute("RELEASE forward_answer")
    # An accepted answer has never left the database. A claimed answer may already be on the wire.
    replies = db.execute("""SELECT r.*, q.kind FROM question_replies r JOIN questions q
        USING(conversation_id,dispatch_id,question_id) WHERE r.dispatch_id=? AND r.attempt_id=?
        AND r.state IN ('accepted','claimed') AND NOT EXISTS (SELECT 1 FROM queued_answers a WHERE a.reply_id=r.reply_id)""", (dispatch_id, attempt_id or "")).fetchall()
    for reply in replies:
        uncertain = reply["state"] == "claimed"
        reason = localize("连接已关闭，送达情况未知") if uncertain else localize("原生审批请求已失效")
        if not uncertain and job["status"] == "aborted":
            reason = localize("任务已中止，回答未送达")
        elif not uncertain and reply["kind"] != "approval":
            db.execute("SAVEPOINT fallback")
            try:
                _continue_reply(db, reply)
            except (ValueError, OSError, sqlite3.Error) as exc:
                db.execute("ROLLBACK TO fallback")
                reason = str(exc)
            else:
                db.execute("RELEASE fallback")
                continue
            db.execute("RELEASE fallback")
        db.execute("UPDATE question_replies SET state=?,error_message=?,updated_ms=? WHERE reply_id=?",
                   ("uncertain" if uncertain else "failed", reason, now_ms(), reply["reply_id"]))
        db.execute("UPDATE questions SET state=?,resolved_ms=?,revision=revision+1 WHERE dispatch_id=? AND question_id=?",
                   ("expired" if reply["kind"] == "approval" else "closed", now_ms(), dispatch_id, reply["question_id"]))
        _touch_interaction(db, dispatch_id)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_steers'").fetchone():
        steers = db.execute("""SELECT * FROM dispatch_steers
            WHERE dispatch_id=? AND attempt_id=? AND state IN ('accepted','claimed')
            ORDER BY created_ms, rowid""", (dispatch_id, attempt_id or "")).fetchall()
        for steer in steers:
            if steer["state"] == "claimed":
                db.execute("UPDATE dispatch_steers SET state='failed',error_message=?,updated_ms=? WHERE steer_id=?",
                           (localize("连接已关闭，插队送达情况未知"), now_ms(), steer["steer_id"]))
                _touch_interaction(db, dispatch_id)
                continue
            if steer["fallback"] == "continue" and job["status"] != "aborted":
                child = "steer-" + uuid.uuid5(uuid.NAMESPACE_URL, "antigravity-monitor/steer/" + steer["steer_id"]).hex
                db.execute("SAVEPOINT fallback_steer")
                try:
                    _continue_dispatch_in_tx(db, steer["conversation_id"], dispatch_id, child, steer["message"],
                                             origin=steer["origin"], from_question=True,
                                             **_steer_fallback_overrides(db, job))
                except (ValueError, OSError, sqlite3.Error) as exc:
                    db.execute("ROLLBACK TO fallback_steer")
                    db.execute("UPDATE dispatch_steers SET state='failed',error_message=?,updated_ms=? WHERE steer_id=?",
                               (str(exc), now_ms(), steer["steer_id"]))
                else:
                    db.execute("UPDATE dispatch_steers SET state='continued',child_dispatch_id=?,updated_ms=? WHERE steer_id=?",
                               (child, now_ms(), steer["steer_id"]))
                db.execute("RELEASE fallback_steer")
                _touch_interaction(db, dispatch_id)
            else:
                msg = localize("任务已中止，插队指令未送达") if job["status"] == "aborted" else localize("任务已结束，插队指令未送达")
                db.execute("UPDATE dispatch_steers SET state='failed',error_message=?,updated_ms=? WHERE steer_id=?",
                           (msg, now_ms(), steer["steer_id"]))
                _touch_interaction(db, dispatch_id)
    # Attempt end: questions that were closed, expired or taken over must not
    # wake the chat later.  Still-open continuable text questions stay queued.
    import dsh_followup
    dsh_followup.suppress_stale_for_attempt_in_transaction(db, dispatch_id, attempt_id)


def _steer_receipt(row, *, replayed=False):
    fields = ("steer_id", "conversation_id", "dispatch_id", "attempt_id", "delivery_mode", "fallback",
              "origin", "state", "child_dispatch_id", "error_message", "created_ms", "updated_ms", "delivered_ms")
    state = row["state"]
    return {**{k: row[k] for k in fields},
            "delivery_state": {"claimed": "accepted"}.get(state, state),
            "replayed": replayed}


def submit_steer(conversation, dispatch_id, steer_id, message, *, delivery_mode="steer",
                 fallback="continue", origin="agent"):
    identity(conversation)
    identity(dispatch_id)
    identity(steer_id)
    if not isinstance(message, str) or not message.strip() or len(message) > 1_000_000:
        raise ValueError(localize("请提供非空插队消息，最多 1,000,000 个字符"))
    if delivery_mode not in ("steer", "followup"):
        raise ValueError(localize("无效的插队模式"))
    if fallback not in ("continue", "fail"):
        raise ValueError(localize("无效的插队兜底策略"))
    if origin not in ("agent", "panel"):
        raise ValueError(localize("无效的续跑来源"))
    reap_interrupted(conversation)
    with connection(True) as db:
        old = db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (steer_id,)).fetchone()
        if old:
            if (old["conversation_id"], old["dispatch_id"], old["message"],
                    old["delivery_mode"], old["fallback"], old["origin"]) != (
                    conversation, dispatch_id, message, delivery_mode, fallback, origin):
                raise ValueError(localize("steer_id 已用于其他插队请求"))
            return _steer_receipt(old, replayed=True)
        job = db.execute("SELECT * FROM jobs WHERE id=? AND conversation=?", (dispatch_id, conversation)).fetchone()
        if not job:
            raise ValueError(localize("当前对话找不到这笔派单，请核对派单编号。"))
        if job["status"] == "pending":
            raise ValueError(localize("该派单尚未启动，无法插队"))
        stamp = now_ms()
        if job["status"] == "running":
            if job["executor"] == "claude" and (delivery_mode != "followup" or fallback != "continue"):
                raise ValueError(localize("Claude Code 本轮正在执行。请使用 followup 和 fallback=continue 安排下一轮。"))
            if job["executor"] == "agy" and (delivery_mode != "followup" or fallback != "continue"):
                raise ValueError(localize("Antigravity 本轮正在执行。请使用 followup 和 fallback=continue 安排下一轮。"))
            db.execute("""INSERT INTO dispatch_steers (steer_id,conversation_id,dispatch_id,attempt_id,
                message,delivery_mode,fallback,origin,state,created_ms,updated_ms)
                VALUES (?,?,?,?,?,?,?,?,'accepted',?,?)""",
                (steer_id, conversation, dispatch_id, job["attempt_id"] or "",
                 message, delivery_mode, fallback, origin, stamp, stamp))
            _touch_interaction(db, dispatch_id)
            row = db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (steer_id,)).fetchone()
            return _steer_receipt(row, replayed=False)
        if fallback != "continue":
            raise ValueError(localize("该派单已结束，无法插队"))
        child = "steer-" + uuid.uuid5(uuid.NAMESPACE_URL, "antigravity-monitor/steer/" + steer_id).hex
        _continue_dispatch_in_tx(db, conversation, dispatch_id, child, message, origin=origin,
                                 **_steer_fallback_overrides(db, job))
        db.execute("""INSERT INTO dispatch_steers (steer_id,conversation_id,dispatch_id,attempt_id,
            message,delivery_mode,fallback,origin,state,child_dispatch_id,created_ms,updated_ms)
            VALUES (?,?,?,?,?,?,?,?,'continued',?,?,?)""",
            (steer_id, conversation, dispatch_id, job["attempt_id"] or "",
             message, delivery_mode, fallback, origin, child, stamp, stamp))
        _touch_interaction(db, dispatch_id)
        row = db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (steer_id,)).fetchone()
        return _steer_receipt(row, replayed=False)


def claim_pending_steer(dispatch_id, attempt_id):
    query = """SELECT s.* FROM dispatch_steers s JOIN jobs j ON j.id=s.dispatch_id
            WHERE s.dispatch_id=? AND s.attempt_id=? AND s.attempt_id=coalesce(j.attempt_id,'')
            AND j.status='running' AND s.state='accepted'
            ORDER BY s.created_ms, s.rowid LIMIT 1"""
    args = (dispatch_id, attempt_id or "")
    with connection() as db:
        if db is None:
            return None
        if db.execute("PRAGMA user_version").fetchone()[0] < 15 or db.execute(query, args).fetchone() is None:
            return None
    with connection(True) as db:
        row = db.execute(query, args).fetchone()
        if row is None:
            return None
        db.execute("UPDATE dispatch_steers SET state='claimed',updated_ms=? WHERE steer_id=?", (now_ms(), row["steer_id"]))
        _touch_interaction(db, dispatch_id)
        return dict(db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (row["steer_id"],)).fetchone())


def mark_steer_delivered(steer_id):
    with connection(True) as db:
        row = db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (identity(steer_id),)).fetchone()
        if row is None:
            raise ValueError(localize("找不到该插队回执"))
        if row["state"] == "delivered":
            return _steer_receipt(row)
        stamp = now_ms()
        db.execute("UPDATE dispatch_steers SET state='delivered',delivered_ms=?,updated_ms=? WHERE steer_id=?",
                   (stamp, stamp, steer_id))
        _touch_interaction(db, row["dispatch_id"])
        return _steer_receipt(db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (steer_id,)).fetchone())


def mark_steer_failed(steer_id, reason):
    with connection(True) as db:
        row = db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (identity(steer_id),)).fetchone()
        if row is None:
            return None
        db.execute("""UPDATE dispatch_steers SET state='failed',error_message=?,updated_ms=?
            WHERE steer_id=? AND state IN ('accepted','claimed')""", (reason, now_ms(), steer_id))
        _touch_interaction(db, row["dispatch_id"])
        return _steer_receipt(db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (steer_id,)).fetchone())


def mark_steer_fallback_continue(steer_id):
    with connection(True) as db:
        row = db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (identity(steer_id),)).fetchone()
        if row is None:
            raise ValueError(localize("找不到该插队回执"))
        if row["state"] == "continued":
            return _steer_receipt(row)
        if row["state"] not in ("accepted", "claimed"):
            raise ValueError(localize("该插队指令无法续跑"))
        child = "steer-" + uuid.uuid5(uuid.NAMESPACE_URL, "antigravity-monitor/steer/" + steer_id).hex
        _continue_dispatch_in_tx(db, row["conversation_id"], row["dispatch_id"], child, row["message"],
                                 origin=row["origin"], from_question=True)
        stamp = now_ms()
        db.execute("UPDATE dispatch_steers SET state='continued',child_dispatch_id=?,updated_ms=? WHERE steer_id=?",
                   (child, stamp, steer_id))
        _touch_interaction(db, row["dispatch_id"])
        return _steer_receipt(db.execute("SELECT * FROM dispatch_steers WHERE steer_id=?", (steer_id,)).fetchone())


def close_open_questions_for_attempt(dispatch_id, attempt_id, *, keep_text_for_continue=True):
    with connection(True) as db:
        job = db.execute("SELECT * FROM jobs WHERE id=? AND coalesce(attempt_id,'')=?", (dispatch_id, attempt_id)).fetchone()
        if job:
            _close_open_questions(db, job, keep_text_for_continue)


def attempt_cancelled(job_id, attempt):
    with connection() as db:
        row = db.execute("""SELECT cancel_requested FROM jobs
            WHERE id=? AND attempt_id IS ? AND status='running'""", (job_id, attempt)).fetchone() if db else None
        return not row or bool(row[0])


def failed_before_launch(raw_trace):
    trace = json.loads(raw_trace)
    if trace.get("failure_stage") == "workspace":
        return True
    # Older workers recorded only Python's worktree-add exception. Restrict
    # recovery to that exact pre-launch signature; a CLI may already have written files.
    events = trace.get("events", [])
    if "workdir" in trace or len(events) != 1 or events[0].get("kind") != "commentary":
        return False
    message = events[0].get("text", "")
    return message.startswith("Command '['git', '-C', ") and "'worktree', 'add', '--detach'" in message


def prepare(conversation, job_id, prompt, cwd, mode="write", effort="medium", resume="", codex_speed=None, codex_model=None, *, followup_mode="", dsh_model=None, dsh_allow_subagents=None, agy_model=_UNSET, defer_start=False):
    import event_followup
    identity(conversation)
    identity(job_id)
    if defer_start:
        # A panel can confirm an existing job using only the preview of its
        # prompt. The ledger owns the full input and any edits to the pending job.
        with connection() as db:
            old = db.execute("SELECT conversation FROM jobs WHERE id=?", (job_id,)).fetchone() if db else None
            if old:
                return _prepared_receipt(db, conversation, job_id, old[0])
    codex_model = normalize_model(codex_model)
    dsh_model = normalize_model(dsh_model)
    agy_supplied = agy_model is not _UNSET
    agy_model = normalize_agy_model(agy_model) if agy_supplied else None
    dsh_allow_flag = normalize_bool_flag(dsh_allow_subagents)
    if codex_model and dsh_model:
        raise ValueError(localize("单次派单不能同时指定 Codex 和 DSH 模型"))
    if agy_supplied and agy_model is not None and (codex_model or dsh_model):
        raise ValueError(localize("单次派单不能同时指定多个执行器模型"))
    if codex_speed is not None and codex_speed not in CODEX_SPEEDS:
        raise ValueError(localize("无效的 Codex 速度"))
    if resume:
        identity(resume)
    if not prompt.strip() or len(prompt) > 1_000_000:
        raise ValueError(localize("请提供有效的任务内容"))
    if cwd and not pathlib.Path(cwd).is_absolute():
        raise ValueError(localize("工作目录须为绝对路径"))
    if cwd and not pathlib.Path(cwd).is_dir():
        raise ValueError(localize("找不到任务工作目录"))
    if mode not in ("write", "read-only") or effort not in EFFORTS:
        raise ValueError(localize("无效的任务模式或推理档位"))
    cwd = str(pathlib.Path(cwd).resolve()) if cwd else ""
    # Version probes can start external programs. They must not hold the job ledger's write lock.
    available = [] if defer_start else [key for key in EXECUTORS if executable(key)]
    unhealthy = set() if defer_start else {key for key in EXECUTORS if key not in available and discover_executable(key)}
    if not defer_start:
        reap_interrupted()
        event_followup.wait_for_start(conversation, job_id, followup_mode)
    with launch_transaction(job_id) as db:
        if event_followup.legacy_table(db):
            # The current server makes its own decision below, including explicit timers.
            db.execute("DELETE FROM event_upgrade_calls WHERE owner=? AND dispatch=? AND submitted=0", (conversation, job_id))
        spec = (conversation, prompt, cwd, mode, effort, resume, codex_model, dsh_model, dsh_allow_flag)
        old = db.execute("""SELECT conversation,prompt,cwd,mode,coalesce((SELECT effort FROM dispatch_inputs WHERE id=jobs.id),effort),
                            resume,requested_codex_model,requested_dsh_model,requested_dsh_allow_subagents,status,executor,trace,parent_dispatch_id,requested_speed FROM jobs WHERE id=?""",
                         (job_id,)).fetchone()
        if old:
            if defer_start:
                return _prepared_receipt(db, conversation, job_id, old["conversation"])
            input_speed = db.execute("SELECT speed,agy_model FROM dispatch_inputs WHERE id=?", (job_id,)).fetchone()
            speed_changed = (input_speed[0] != codex_speed if input_speed is not None else
                             codex_speed is not None and old["requested_speed"] != codex_speed)
            input_agy = input_speed["agy_model"] if input_speed is not None else None
            agy_changed = input_agy != (agy_model if agy_supplied else None)
            if old["parent_dispatch_id"] or tuple(old[:len(spec)]) != spec or speed_changed or agy_changed:
                raise ValueError(localize("该派单 ID 已用于其他任务；提交新一轮时请生成新的 dispatch_id"))
            if old["status"] == "failed" and failed_before_launch(old["trace"]):
                if old["executor"] not in available:
                    raise ValueError(localize("未找到 {0} 命令，请重试检测或改选执行器", old['executor']))
                start_job(db, job_id, old["executor"], retry=True)
                return _dispatch_receipt(db, conversation, job_id, replayed=False)
            if old["status"] != "pending":
                return _dispatch_receipt(db, conversation, job_id, replayed=True)
        else:
            snapshot_model_settings(db, conversation)
            stamp = now_ms()
            db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,requested_codex_model,requested_dsh_model,requested_dsh_allow_subagents,requested_agy_model,status,created,updated,requested_speed)
                          VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?)""",
                       (job_id, *spec, agy_model if agy_supplied else None, stamp, stamp, codex_speed))
            db.execute("INSERT INTO dispatch_inputs(id,speed,agy_model) VALUES (?,?,?)",
                       (job_id, codex_speed, agy_model if agy_supplied else None))
            # The originating DSH chat is fixed before the attempt can finish.
            import dsh_followup
            dsh_followup.bind_in_transaction(db, conversation, job_id)
            if event_followup.requested_mode(followup_mode) in ("auto", "event"):
                event_followup.register_in_transaction(db, conversation, job_id)
        if defer_start:
            return _dispatch_receipt(db, conversation, job_id, replayed=False)
        request = executor_request(db, conversation)
        if request:
            target, confirmed = request[0], request[1]
            if not confirmed:
                # The switch was rejected. Do not quietly send this task to the
                # previous or default executor; wait for a fresh selection.
                raise ValueError(localize("切换到 {0} 失败，已暂停新派单。请重新选择执行器。", target))
            if target not in available:
                raise ValueError(localize("对话已选 {0}，该执行器暂时不可用，请重新检测或在面板切换执行器。", target))
            start_selected(db, conversation, target, job_id)
            clear_executor_request(db, conversation)
            return _dispatch_receipt(db, conversation, job_id, replayed=False)
        route = saved_executor(db, conversation)
        if route in unhealthy:
            raise ValueError(localize("对话已选 {0}，该执行器暂时不可用，请重新检测或在面板切换执行器。", route))
        if not available:
            raise ValueError(localize("未检测到 Codex、DSH、Claude Code 或 Antigravity，请安装并配置其中一个执行器后重试派单"))
        if old and len(available) > 1:
            if codex_model:
                require_override(conversation_settings(db, conversation)[0])
            if dsh_model:
                require_dsh_override(dsh_conversation_settings(db, conversation)[0])
            return _dispatch_receipt(db, conversation, job_id, replayed=True)
        effective = effective_executor(route, available)
        if effective and effective == route:
            start_job(db, job_id, route)
        elif effective:
            start_selected(db, conversation, effective, job_id)
        else:
            if codex_model:
                require_override(conversation_settings(db, conversation)[0])
            if dsh_model:
                require_dsh_override(dsh_conversation_settings(db, conversation)[0])
            return _dispatch_receipt(db, conversation, job_id, replayed=old is not None)
        return _dispatch_receipt(db, conversation, job_id, replayed=False)


def has_dispatched(db, conversation):
    if db is not None:
        if db.execute("SELECT 1 FROM jobs WHERE conversation=? AND started IS NOT NULL LIMIT 1", (conversation,)).fetchone():
            return True
        # A confirmed deletion may have removed the last run that proved this route.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='retained_route_owners'").fetchone():
            if db.execute("SELECT 1 FROM retained_route_owners WHERE conversation=?", (conversation,)).fetchone():
                return True
    return bool(legacy_dispatch.conversation_launches(conversation))


def executor_request(db, conversation):
    """The one pending executor switch for this chat, or None."""
    if db is None:
        return None
    return db.execute("SELECT executor,confirmed FROM executor_requests WHERE conversation=?",
                      (conversation,)).fetchone()


def request_executor(db, conversation, executor, available):
    """Record an explicit switch; confirmed only while the executor can launch."""
    db.execute("INSERT OR REPLACE INTO executor_requests VALUES (?,?,?)",
               (conversation, executor, int(bool(available))))


def clear_executor_request(db, conversation):
    db.execute("DELETE FROM executor_requests WHERE conversation=?", (conversation,))


def saved_executor(db, conversation):
    route = db.execute("SELECT executor FROM routes WHERE conversation=?", (conversation,)).fetchone() if db is not None else None
    if route and has_dispatched(db, conversation):
        return route[0]
    return "codex" if legacy_dispatch.conversation_launches(conversation) else None


def start_selected(db, conversation, executor, job_id, *, effort_override=None):
    start_job(db, job_id, executor, effort_override=effort_override)
    db.execute("INSERT OR REPLACE INTO routes VALUES (?,?)", (conversation, executor))
    # A switch applies to one dispatch; the route above carries it forward.
    clear_executor_request(db, conversation)


def effective_executor(saved, available):
    if saved in available or (saved and discover_executable(saved)):
        return saved
    return available[0] if len(available) == 1 else None


def cancel_pending(conversation, job_id, *, reason=""):
    identity(conversation)
    identity(job_id)
    note = str(reason or "").strip()[:500] or None
    with connection(True) as db:
        stamp = now_ms()
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if note and version >= 15:
            changed = db.execute("""UPDATE jobs SET status='aborted',updated=?,ended_ms=?,cancel_reason=?
                WHERE conversation=? AND id=? AND status='pending'""", (stamp, stamp, note, conversation, job_id)).rowcount
        else:
            changed = db.execute("""UPDATE jobs SET status='aborted',updated=?,ended_ms=?
                WHERE conversation=? AND id=? AND status='pending'""", (stamp, stamp, conversation, job_id)).rowcount
        if not changed:
            raise ValueError(localize("当前对话已无这笔待派单，请刷新面板。"))
        return _dispatch_receipt(db, conversation, job_id, replayed=False)


def choose(conversation, executor, job_id="", *, codex_speed=None, conversation_speed=None, replay_existing=False,
           effort=None, model=None, dsh_model=None, dsh_allow_subagents=None, agy_model=_UNSET):
    identity(conversation)
    if executor not in EXECUTORS:
        raise ValueError(localize("请选择 Codex、DSH、Claude Code 或 Antigravity"))
    if codex_speed is not None and (not job_id or executor != "codex" or codex_speed not in CODEX_SPEEDS):
        raise ValueError(localize("请仅为这笔 Codex 派单选择随配置、标准或 Fast"))
    if conversation_speed is not None and (not job_id or conversation_speed not in CODEX_SPEEDS):
        raise ValueError(localize("请选择随配置、标准或 Fast"))
    available = executable(executor)
    reap_interrupted()
    with launch_transaction(job_id) as db:
        if job_id:
            job = db.execute("SELECT status,executor,requested_agy_model FROM jobs WHERE conversation=? AND id=?",
                             (conversation, identity(job_id))).fetchone()
            if not job:
                raise ValueError(localize("找不到该对话的待派任务"))
            if job["status"] != "pending":
                if agy_model is not _UNSET and normalize_agy_model(agy_model) != job["requested_agy_model"]:
                    raise ValueError(localize("该任务已经派出；重放时不能更换 Antigravity 模型，请使用新的 dispatch_id"))
                if job["executor"] != executor and not replay_existing:
                    raise ValueError(localize("该任务已经派出"))
                return _dispatch_receipt(db, conversation, job_id, replayed=True)
        elif db.execute("SELECT 1 FROM jobs WHERE conversation=? AND status='pending'", (conversation,)).fetchone():
            raise ValueError(localize("请在待派任务上选择执行器"))
        elif not has_dispatched(db, conversation):
            raise ValueError(localize("首次派单时，请在弹窗中选择执行器"))
        if job_id:
            if not available:
                raise ValueError(localize("未找到 {0} 命令，请安装后重试检测", executor))
            if codex_speed is not None:
                db.execute("UPDATE jobs SET requested_speed=? WHERE id=?", (codex_speed, job_id))
            if conversation_speed is not None:
                _write_speed(db, conversation, conversation_speed)
            agy_supplied = agy_model is not _UNSET
            agy_model = normalize_agy_model(agy_model) if agy_supplied else None
            if agy_supplied and agy_model is not None and executor != "agy":
                raise ModelPolicyError("model_requires_agy",
                    localize("本单指定了 Antigravity 模型，请切换到 Antigravity 或移除模型参数。"))
            if model is not None or dsh_model is not None or dsh_allow_subagents is not None:
                db.execute("""UPDATE jobs SET requested_codex_model=coalesce(?,requested_codex_model),
                    requested_dsh_model=coalesce(?,requested_dsh_model),
                    requested_dsh_allow_subagents=coalesce(?,requested_dsh_allow_subagents) WHERE id=?""",
                           (normalize_model(model), normalize_model(dsh_model), normalize_bool_flag(dsh_allow_subagents), job_id))
            if agy_supplied:
                db.execute("UPDATE jobs SET requested_agy_model=? WHERE id=?", (agy_model, job_id))
            start_selected(db, conversation, executor, job_id, effort_override=effort)
            return _dispatch_receipt(db, conversation, job_id, replayed=False)
        # A switch is explicit state, not a route. Commit it inside the
        # transaction even when it cannot launch, so the next dispatch pauses
        # with the reason instead of falling back to the previous executor.
        request_executor(db, conversation, executor, available)
        if available:
            db.execute("INSERT OR REPLACE INTO routes VALUES (?,?)", (conversation, executor))
    # Outside the transaction: the failed switch above must stay committed so a
    # caller that ignores this error cannot start work on the old executor.
    if not available:
        raise ValueError(localize("切换到 {0} 失败，已暂停新派单。请重新选择执行器。", executor))


def set_speed(conversation, speed, job_id=""):
    identity(conversation)
    if speed not in CODEX_SPEEDS:
        raise ValueError(localize("请选择随配置、标准或 Fast"))
    with connection(True) as db:
        if job_id:
            updated = db.execute("UPDATE jobs SET requested_speed=? WHERE conversation=? AND id=? AND status='pending'",
                                 (speed, conversation, identity(job_id)))
            if not updated.rowcount:
                raise ValueError(localize("这笔任务已经派出或不属于当前对话"))
        _write_speed(db, conversation, speed)


def _write_speed(db, conversation, speed):
    snapshot_model_settings(db, conversation)
    db.execute("UPDATE conversation_settings SET speed=? WHERE conversation=?", (speed, conversation))


def save_model_settings(conversation, *, policy=None, model=None, effort=None, dispatch_id=""):
    if dispatch_id:
        # Keep the original input for retries even after several edits in the
        # first-dispatch dialog. The selected effort belongs only to this job.
        identity(conversation)
        identity(dispatch_id)
        if policy is not None or model is not None or effort not in ("", *EFFORTS):
            raise ValueError(localize("无效的推理档位"))
        with connection(True) as db:
            pending = db.execute("""SELECT effort FROM jobs WHERE id=? AND conversation=?
                                 AND status='pending' AND requested_codex_model<>''""",
                                 (dispatch_id, conversation)).fetchone()
            if not pending:
                raise ValueError(localize("这笔任务已经派出或不属于当前对话"))
            require_override(conversation_settings(db, conversation)[0])
            db.execute("""INSERT INTO dispatch_inputs(id,effort) VALUES (?,?)
                          ON CONFLICT(id) DO UPDATE SET effort=coalesce(dispatch_inputs.effort,excluded.effort)""",
                       (dispatch_id, pending["effort"]))
            db.execute("""UPDATE jobs SET effort=coalesce(nullif(?,''), (SELECT effort FROM dispatch_inputs WHERE id=?))
                          WHERE id=?""", (effort, dispatch_id, dispatch_id))
        return
    _save_model_settings("codex", identity(conversation), policy, model, effort)


def save_dsh_model_settings(conversation, *, policy=None, model=None, effort=None, allow_subagents=None):
    _save_model_settings("dsh", identity(conversation), policy, model, effort, allow_subagents=allow_subagents)


def normalize_claude_model(value):
    # Claude accepts bracketed variants such as deepseek-flash[1m], which the
    # older Codex/DSH normalizer intentionally rejects.
    if value is None or isinstance(value, str) and not value.strip():
        return ""
    if isinstance(value, str):
        value = value.strip(" ")
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]+-]{0,127}", value):
        raise ValueError(localize("Claude 模型 ID 须为 1–128 个字符，以英文字母或数字开头，仅支持字母、数字和 ._:/-[]+"))
    return value


def normalize_claude_effort(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(localize("无效的思考强度"))
    value = value.strip(" ")
    if not value:
        return ""
    if value not in CLAUDE_EFFORTS:
        raise ValueError(localize("Claude 思考强度须为 {0} 之一", "、".join(CLAUDE_EFFORTS)))
    return value


def claude_conversation_settings(db, conversation):
    if db is None:
        return None, None, None
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 19 or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='claude_settings'").fetchone():
            return None, None, None
        row = db.execute("SELECT model,effort,fallback FROM claude_settings WHERE conversation=?",
                         (conversation,)).fetchone()
    except sqlite3.Error:
        return None, None, None
    return tuple(row) if row else (None, None, None)


def save_claude_settings(conversation, *, model=None, effort=None, fallback=None, dispatch_id=""):
    """Persist the conversation's Claude preset and optionally a pending dispatch override."""
    identity(conversation)
    model = normalize_claude_model(model) if model is not None else None
    fallback = normalize_claude_model(fallback) if fallback is not None else None
    effort = normalize_claude_effort(effort)
    if model is None and effort is None and fallback is None:
        return
    if dispatch_id:
        identity(dispatch_id)
    with connection(True) as db:
        db.execute("""INSERT OR IGNORE INTO claude_settings(conversation,model,effort,fallback,updated_ms)
                      VALUES (?,NULL,NULL,NULL,?)""", (conversation, now_ms()))
        if model is not None:
            db.execute("UPDATE claude_settings SET model=?,updated_ms=? WHERE conversation=?",
                       (model or None, now_ms(), conversation))
        if effort is not None:
            db.execute("UPDATE claude_settings SET effort=?,updated_ms=? WHERE conversation=?",
                       (effort or None, now_ms(), conversation))
        if fallback is not None:
            db.execute("UPDATE claude_settings SET fallback=?,updated_ms=? WHERE conversation=?",
                       (fallback or None, now_ms(), conversation))
        if dispatch_id:
            updates, values = [], []
            for column, value in (("requested_claude_model", model),
                                  ("requested_claude_effort", effort),
                                  ("requested_claude_fallback", fallback)):
                if value is not None:
                    updates.append(f"{column}=?")
                    values.append(value or None)
            changed = db.execute(f"""UPDATE jobs SET {",".join(updates)}
                WHERE id=? AND conversation=? AND status='pending'""",
                (*values, dispatch_id, conversation))
            if not changed.rowcount:
                raise ValueError(localize("这笔任务已经派出或不属于当前对话"))


def save_agy_model_settings(conversation, *, model=None, dispatch_id="", clear_override=False):
    """Persist the conversation preset and optionally a pending dispatch override.

    A conversation value of ``None`` or ``""`` means "use the CLI default".
    For a pending dispatch, ``clear_override=True`` removes the one-off choice
    (inherit the conversation model), while ``model=""`` keeps an explicit
    CLI-default override for that task only.
    """
    identity(conversation)
    if dispatch_id:
        identity(dispatch_id)
    if model is not None:
        model = normalize_agy_model(model)
    with connection(True) as db:
        if dispatch_id:
            if not clear_override and model is None:
                raise ValueError(localize("请输入 Antigravity 模型 ID"))
            changed = db.execute(
                "UPDATE jobs SET requested_agy_model=? WHERE id=? AND conversation=? AND status='pending'",
                (None if clear_override else model, dispatch_id, conversation))
            if not changed.rowcount:
                raise ValueError(localize("这笔任务已经派出或不属于当前对话"))
            return
        if model is None:
            raise ValueError(localize("请输入 Antigravity 模型 ID"))
        db.execute("""INSERT INTO agy_settings(conversation,model,updated_ms) VALUES (?,?,?)
                      ON CONFLICT(conversation) DO UPDATE SET model=excluded.model,updated_ms=excluded.updated_ms""",
                   (conversation, model or None, now_ms()))


def save_new_chat_models(executor, *, policy=None, model=None, effort=None, allow_subagents=None):
    if executor not in ("codex", "dsh"):
        raise ValueError(localize("请选择 Codex 或 DSH"))
    _save_model_settings(executor, None, policy, model, effort, allow_subagents=allow_subagents)


def _save_model_settings(executor, conversation, policy, model, effort, *, allow_subagents=None):
    codex = executor == "codex"
    with connection(True) as db:
        if conversation is None:
            table, key, value = "new_chat_model_settings", "executor", executor
            db.execute("INSERT OR IGNORE INTO new_chat_model_settings(executor) VALUES (?)", (executor,))
        else:
            snapshot_model_settings(db, conversation)
            table = "conversation_settings" if codex else "dsh_settings"
            key, value = "conversation", conversation
        if policy is not None:
            if policy not in MODEL_POLICIES:
                raise ValueError(localize("无效的 Codex 模型策略" if codex else "无效的 DSH 模型策略"))
            if codex and POLICY_ENV in os.environ:
                raise ValueError(localize("模型策略由环境配置管理"))
            db.execute(f"UPDATE {table} SET policy=? WHERE {key}=?", (policy, value))
        if model is not None:
            if codex:
                saved = db.execute(f"SELECT policy FROM {table} WHERE {key}=?", (value,)).fetchone()[0]
                require_override(os.environ.get(POLICY_ENV, saved))
            db.execute(f"UPDATE {table} SET model=? WHERE {key}=?", (normalize_model(model), value))
        if effort is not None:
            valid = effort in EFFORTS if codex else re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", effort)
            if effort and not valid:
                raise ValueError(localize("无效的推理档位"))
            db.execute(f"UPDATE {table} SET effort=? WHERE {key}=?", (effort or None, value))
        if allow_subagents is not None:
            if codex:
                raise ValueError(localize("仅 DSH 支持子代理开关"))
            flag = normalize_bool_flag(allow_subagents)
            db.execute(f"UPDATE {table} SET allow_subagents=? WHERE {key}=?", (flag, value))


def overview_conversation():
    """A reopened global pane first recovers a pending dispatch, then the last dispatched job."""
    with connection() as db:
        row = db.execute("""SELECT conversation FROM jobs
            ORDER BY (status='pending') DESC, CASE WHEN status='pending' THEN created END ASC,
                     started DESC, rowid DESC LIMIT 1""").fetchone() if db is not None else None
        if row:
            return row[0]
    latest = max(legacy_dispatch.history(), key=lambda item: item.started, default=None)
    return latest.conversation if latest else ""


def context_state(conversation):
    return context_with_cli(conversation)[0]


def context_with_cli(conversation):
    """Return the selected binary separately so it never enters the panel payload."""
    if conversation:
        identity(conversation)
    route = pending = None
    with connection() as db:
        route = saved_executor(db, conversation) if conversation else None
        version = db.execute("PRAGMA user_version").fetchone()[0] if db is not None else 0
        policy, default_model, next_effort, next_speed = conversation_settings(db if version >= 12 else None, conversation)
        dsh_cols = "policy,model,effort,allow_subagents" if version >= 15 else "policy,model,effort,1"
        dsh = db.execute(f"SELECT {dsh_cols} FROM dsh_settings WHERE conversation=?",
                         (conversation,)).fetchone() if version >= 13 else None
        dsh_policy, dsh_model, dsh_effort, dsh_allow_subagents = dsh or ("inherit_only", None, None, 1)
        claude_model, claude_effort, claude_fallback = claude_conversation_settings(
            db if version >= 19 else None, conversation) if conversation else (None, None, None)
        agy_model = agy_conversation_model(db if version >= 20 else None, conversation) if conversation else None
        if version >= 14:
            # No settings row yet: preview exactly what the first dispatch will snapshot.
            allow_col = ",allow_subagents" if version >= 15 else ",1"
            presets = db.execute(f"""SELECT executor,policy,model,effort{allow_col} FROM new_chat_model_settings
                WHERE (executor='codex' AND NOT EXISTS (SELECT 1 FROM conversation_settings WHERE conversation=?))
                   OR (executor='dsh' AND NOT EXISTS (SELECT 1 FROM dsh_settings WHERE conversation=?))""",
                                 (conversation, conversation))
            for executor, preset_policy, model, effort, allow_sub in presets:
                if executor == "codex":
                    if POLICY_ENV not in os.environ:
                        policy = preset_policy
                    default_model, next_effort = model, effort
                else:
                    dsh_policy, dsh_model, dsh_effort, dsh_allow_subagents = preset_policy, model, effort, allow_sub
        if conversation and db is not None:
            # A read-only open must also work before the first write migrates an older database.
            if version == 11:
                choice = db.execute("SELECT effort FROM next_codex_effort WHERE conversation=?", (conversation,)).fetchone()
                next_effort = choice[0] if choice else None
            speed_field = "NULL"
            if version >= 1:
                if version < 12:
                    queued = db.execute("SELECT speed FROM next_codex_speed WHERE conversation=?", (conversation,)).fetchone()
                    next_speed = queued[0] if queued else "inherit"
                speed_field = "requested_speed"
            model_field = "NULL"
            if version >= 3:
                model_field = "requested_codex_model"
                if version < 12 and (next_effort or next_speed != "inherit" or db.execute(
                        "SELECT 1 FROM jobs WHERE conversation=? UNION ALL SELECT 1 FROM routes WHERE conversation=? LIMIT 1",
                        (conversation, conversation)).fetchone()):
                    model_column = "model" if version >= 4 else "NULL"
                    previous = db.execute(f"SELECT policy,{model_column} FROM model_policy WHERE id=1").fetchone()
                    if previous:
                        default_model = previous[1]
                        if POLICY_ENV not in os.environ:
                            policy = previous[0]
            dsh_model_field = "requested_dsh_model" if version >= 15 else "NULL"
            dsh_sub_field = "requested_dsh_allow_subagents" if version >= 15 else "NULL"
            claude_model_field = "requested_claude_model" if version >= 19 else "NULL"
            claude_effort_field = "requested_claude_effort" if version >= 19 else "NULL"
            claude_fallback_field = "requested_claude_fallback" if version >= 19 else "NULL"
            agy_model_field = "requested_agy_model" if version >= 20 else "NULL"
            pending = db.execute(f"""SELECT {model_field} AS requested_codex_model, {dsh_model_field} AS requested_dsh_model, {dsh_sub_field} AS requested_dsh_allow_subagents, {agy_model_field} AS requested_agy_model, {claude_model_field} AS requested_claude_model, {claude_effort_field} AS requested_claude_effort, {claude_fallback_field} AS requested_claude_fallback, id AS dispatch_id, cwd, resume, substr(prompt,1,480) AS prompt, mode, effort, {speed_field} AS codex_speed, {followup_mode_column(db)} FROM jobs
                 WHERE conversation=? AND status='pending' ORDER BY created,rowid LIMIT 1""", (conversation,)).fetchone()
    executors, cli = _availability_with_cli()
    available = [key for key, info in executors.items() if info["available"]]
    scope = {"conversation_id": conversation} if conversation else {"new_chat_defaults": True}
    return {**scope, "next_codex_speed": next_speed, "next_codex_effort": next_effort,
            "dsh_model_policy": dsh_policy, "default_dsh_model": dsh_model, "next_dsh_effort": dsh_effort,
            "dsh_allow_subagents": bool(dsh_allow_subagents),
            "default_claude_model": claude_model, "next_claude_effort": claude_effort,
            "claude_fallback": claude_fallback, "default_agy_model": agy_model,
            "codex_model_policy": policy, "model_policy_managed": POLICY_ENV in os.environ,
            "default_codex_model": default_model, "route_executor": effective_executor(route, available),
            "pending_choice": dict(pending) if pending else None, "executors": executors}, cli


def _ledger_job_state(path, dispatch_id):
    """Read one job from an arbitrary registered ledger without opening it for write."""
    try:
        target = pathlib.Path(path)
        if not target.is_file():
            return None, "ledger_missing"
        with closing(sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True, timeout=12)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
                return None, "ledger_uninitialized"
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            reservation = "reservation_id" if "reservation_id" in columns else "NULL AS reservation_id"
            row = db.execute(f"""SELECT status,attempt_id,trace,{reservation} FROM jobs WHERE id=?""",
                             (dispatch_id,)).fetchone()
            return (dict(row) if row else None), ("" if row else "job_missing")
    except (OSError, sqlite3.Error):
        return None, "ledger_unreadable"


def _operation_owner_alive(row, now):
    pid = row.get("worker_pid")
    if pid:
        return worker_alive(pid, row.get("worker_identity"))
    if row["resource_kind"] == "compact":
        # A compaction child without a recorded PID falls back to its bounded TTL.
        from codex_context import ACTION_TTL_MS
        return now - int(row.get("acquired_ms") or 0) <= ACTION_TTL_MS
    # A native delete cannot prove its owner is gone: keep it for diagnostics.
    return None


RESERVED_GRACE_MS = 15_000


def recover_shared_reservations():
    """Reconcile shared reservations with their registered ledger and processes.

    Returns ``{"released": [...], "kept": [...]}``.  Anything that cannot be
    proven dead (missing ledger, missing worker identity, unreadable ledger) is
    kept and reported instead of allowing a second writer to race it.  A very
    recent ``reserved`` row also gets a grace period: its launcher may still be
    inside the ledger transaction that has not become visible to readers yet.
    """
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        return {"released": [], "kept": []}
    now = now_ms()
    released, kept = [], []
    try:
        groups = arbitration.groups()
    except (OSError, sqlite3.Error, ValueError):
        return {"released": [], "kept": []}
    for reservation_id, rows in groups.items():
        first = rows[0]
        kinds = {row["resource_kind"] for row in rows}
        reason = ""
        release = False
        if kinds & {"compact", "native-delete"}:
            owner = next((row for row in rows if row["resource_kind"] in ("compact", "native-delete")), first)
            alive = _operation_owner_alive(owner, now)
            if alive is False:
                release, reason = True, "owner_exited"
            elif alive is None:
                reason = "owner_unknown"
        else:
            job, failure = _ledger_job_state(first["owner_ledger_path"], first["dispatch_id"])
            age = now - int(first.get("acquired_ms") or 0)
            in_flight = first.get("phase") == "reserved" and age < RESERVED_GRACE_MS
            if failure and failure != "job_missing":
                # A ledger that cannot be read cannot prove the owner is gone.
                reason = failure
            elif not job:
                if in_flight:
                    reason = "reserved_in_flight"
                else:
                    release, reason = True, "job_missing"
            elif (job.get("attempt_id") or "") != (first.get("attempt_id") or ""):
                release, reason = True, "attempt_changed"
            elif (job.get("reservation_id") or "") != reservation_id:
                if in_flight and not job.get("reservation_id"):
                    reason = "reserved_in_flight"
                else:
                    release, reason = True, "reservation_not_committed"
            elif job.get("status") != "running":
                release, reason = True, "job_terminal"
            else:
                trace = {}
                try:
                    trace = json.loads(job.get("trace") or "{}")
                except ValueError:
                    trace = {}
                pid = trace.get("worker") or trace.get("launch_pid")
                identity = trace.get("worker_identity") or trace.get("launch_identity")
                if pid and worker_alive(pid, identity) is False:
                    release, reason = True, "worker_exited"
                elif not pid:
                    reason = "worker_unknown"
                else:
                    if first.get("phase") == "reserved":
                        try:
                            arbitration.mark_committed(reservation_id,
                                                       attempt_id=first.get("attempt_id"))
                        except (OSError, sqlite3.Error, ValueError):
                            pass
        if release:
            arbitration.release(reservation_id)
            released.append({"reservation_id": reservation_id, "dispatch_id": first["dispatch_id"],
                             "reason": reason})
        else:
            kept.append({"reservation_id": reservation_id, "dispatch_id": first["dispatch_id"],
                         "reason": reason or "active"})
    return {"released": released, "kept": kept}


def reap_interrupted(conversation=""):
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        return
    recover_shared_reservations()
    # A closed panel does not affect its worker. Recover terminal state after a host crash.
    with connection() as db:
        if db is None:
            return
        attempt = "attempt_id" if db.execute("PRAGMA user_version").fetchone()[0] >= 6 else "NULL"
        where = "status='running' AND updated<?"
        args = [now_ms()-15000]
        if conversation:
            where += " AND conversation=?"
            args.append(conversation)
        active = db.execute(f"SELECT id,trace,{attempt} AS attempt_id FROM jobs WHERE {where}", args).fetchall()
    for row in active:
        trace = json.loads(row["trace"])
        # The worker records its own creation identity at handoff. Older traces
        # only carry a PID, so they keep the conservative liveness check.
        if trace.get("worker"):
            pid, identity = trace["worker"], trace.get("worker_identity")
        else:
            pid, identity = trace.get("launch_pid"), trace.get("launch_identity")
        if pid and not worker_alive(pid, identity):
            for event in trace.get("events", []):
                if event.get("phase") == "waiting":
                    event["phase"] = "interrupted"
            with connection(True) as db:
                stamp = now_ms()
                updated = db.execute("""UPDATE jobs SET status='aborted',updated=?,ended_ms=?,trace=?
                    WHERE id=? AND attempt_id IS ? AND status='running' AND trace=?""",
                    (stamp, stamp, json.dumps(trace, ensure_ascii=False), row["id"], row["attempt_id"], row["trace"]))
                if updated.rowcount:
                    release_resources(db, row["id"], row["attempt_id"])
                    finish_question_attempt(db, row["id"], row["attempt_id"])
                    # A lost worker is an aborted terminal fact. P5a reports it;
                    # an explicit user cancellation is filtered out enqueue-side.
                    import dsh_followup
                    dsh_followup.enqueue_terminal_in_transaction(db, row["id"], "aborted")
                if updated.rowcount and trace.get("event_store"):
                    db.execute("""UPDATE job_events SET event=json_set(event,'$.phase','interrupted')
                                  WHERE job_id=? AND json_extract(event,'$.phase')='waiting'""", (row["id"],))


def fingerprint():
    reap_interrupted()
    try:
        st = database().stat()
        # Host transcripts and DSH request headers can arrive between worker events.
        with connection() as db:
            paths = set()
            interactions = 0
            if db is not None:
                if db.execute("PRAGMA user_version").fetchone()[0] >= 9:
                    interactions = db.execute("SELECT total(interaction_revision) FROM jobs WHERE interaction_revision>0").fetchone()[0]
                rows = db.execute("SELECT conversation,executor,trace FROM jobs WHERE status='running' OR updated>? ORDER BY updated DESC LIMIT 200",
                                  (now_ms() - 30_000,))
                for row in rows:
                    paths.update(run_models.transcript_paths(row["conversation"]))
                    if row["executor"] == "dsh":
                        paths.update(run_models.dsh_paths(json.loads(row["trace"]).get("session_id")))
        return (st.st_mtime_ns, st.st_size, run_models.signature(database().with_suffix('.sqlite-wal')), interactions, tuple(run_models.signature(path) for path in sorted(paths)))
    except FileNotFoundError:
        return (0, 0)


def job_trace(db, row):
    trace = json.loads(row["trace"])
    if trace.get("event_store"):
        events = [json.loads(r[0]) for r in db.execute(
            "SELECT event FROM job_events WHERE job_id=? ORDER BY seq", (row["id"],))]
        trace["events"] = events
        trace["files"] = [{k: change[k] for k in ("path", "kind", "move_path") if k in change} for event in events
                          if event["kind"] == "file_change" for change in event["changes"]]
    return trace


def native_launches(conversation, requested, limit, *, session_id=""):
    with connection() as db:
        if db is None:
            return []
        params = []
        where = "executor='codex' AND started IS NOT NULL"
        if conversation:
            where += " AND conversation=?"
            params.append(conversation)
        if requested:
            where += " AND id=?"
            params.append(requested)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        native_fields = "native_session_id,native_rollout_path,native_turn_id" if version >= 9 else (
            "NULL AS native_session_id,NULL AS native_rollout_path,NULL AS native_turn_id")
        if session_id:
            registered = "native_session_id=? OR " if version >= 9 else ""
            where += f" AND ({registered}json_extract(trace,'$.session_id')=? OR resume=?)"
            params.extend([session_id] * (3 if version >= 9 else 2))
        rows = db.execute(f"""SELECT id,resume,prompt,cwd,started,updated,status,trace,{native_fields} FROM jobs WHERE {where}
                              ORDER BY (status='running') DESC,
                                       CASE WHEN status='running' THEN started ELSE updated END DESC, rowid DESC LIMIT ?""", (*params, limit))
        result = []
        for row in rows:
            trace = json.loads(row["trace"])
            registered = row["native_session_id"] or trace.get("session_id")
            path = row["native_rollout_path"]
            if path and not registered and not row["resume"]:
                # A path-only registration has a second identity in the canonical rollout filename.
                import dashboard_server
                header = dashboard_server.read_session_header(dashboard_server.existing_rollout(pathlib.Path(path)))
                if header and is_identity(header["session_id"]) and pathlib.Path(path).name.removesuffix(".zst").endswith(
                        "-" + header["session_id"] + ".jsonl"):
                    registered = header["session_id"]
            sid = registered or trace.get("resume_session_id") or row["resume"]
            if sid:
                result.append(dict(from_job=True, dispatch_id=row["id"], session_id=sid, started_at=row["started"]/1000,
                                   registered_sid=registered or (sid if path else None), native_rollout_path=path,
                                   native_turn_id=row["native_turn_id"],
                                   ended_at=row["updated"]/1000 if row["status"] != "running" else None,
                                   status=row["status"], target_root=trace.get("workdir") or row["cwd"],
                                   prompt_preview=row["prompt"][:4000]))
        return result


def turn_worker_fields(row, trace):
    fields = {}
    if row["status"] == "running":
        fields["worker_running"] = True
        if "attempt_id" in row.keys() and row["attempt_id"]:
            fields["cancel_token"] = row["attempt_id"]
    if row["executor"] == "dsh":
        run = trace.get("dsh_control") or {}
        if row["status"] == "running" and lease_path(database(), run):
            fields.setdefault("cancel_token", run["run_token"])
    elif row["executor"] == "agy":
        if "launch_agy_model" in row.keys() and row["launch_agy_model"]:
            fields["launch_agy_model"] = row["launch_agy_model"]
        if "requested_agy_model" in row.keys() and row["requested_agy_model"]:
            fields["requested_agy_model"] = row["requested_agy_model"]
    elif "codex_model_source" in row.keys() and row["codex_model_source"]:
        fields.update({key: row[key] for key in ("requested_codex_model", "launch_codex_model", "codex_model_source") if row[key]})
    elif row["executor"] == "codex" and trace.get("model"):
        fields["launch_codex_model"] = trace["model"]
    return fields


def finish_turn(turn, ended_ms, format_time, *, ended_at=None):
    for event in turn.get("events", []):
        if event.get("phase") == "waiting":
            event["phase"] = "interrupted"
    if ended_ms is not None and not turn.get("ended_at"):
        turn["ended_at"] = ended_at or ended_ms
    if turn.get("ended_at") is not None and turn.get("ended_fmt") in (None, "", "-"):
        turn["ended_fmt"] = format_time(turn["ended_at"])
    if ended_ms is not None and turn.get("started_ms") is not None and turn.get("duration_s") is None:
        turn["duration_s"] = max(0, ended_ms - turn["started_ms"]) / 1000
    elif turn.get("duration_s") is not None:
        turn["duration_s"] = max(0, turn["duration_s"])


def followup_mode_column(db):
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('event_watches','dsh_followup_bindings','dsh_followup_hosts')")}
    cases = []
    if "event_watches" in tables:
        cases.append("EXISTS (SELECT 1 FROM event_watches WHERE dispatch=jobs.id)")
    if "dsh_followup_bindings" in tables and "dsh_followup_hosts" in tables:
        # A DSH-host dispatch is an event delivery only while a host consumer
        # holds a fresh presence lease. Offline hosts keep the timer receipt.
        cases.append(
            "EXISTS (SELECT 1 FROM dsh_followup_bindings b WHERE b.dispatch_id=jobs.id) "
            "AND EXISTS (SELECT 1 FROM dsh_followup_hosts h WHERE h.expires_ms>"
            f"{now_ms()})")
    if not cases:
        return "'timer' AS followup_mode"
    return f"CASE WHEN {' OR '.join(cases)} THEN 'event' ELSE 'timer' END AS followup_mode"


def merge_sessions(sessions, limit, requested, repo_identity, format_time, conversation="", *, summary_only=False,
                   resolve_continuations=True):
    import dispatch_status
    with connection() as db:
        if db is None:
            return
        ids = {did for s in sessions for did in s.get("dispatch_ids", [])}
        lookup = ids | {value for value in requested if value}
        # Withdrawn pending jobs retain their idempotency receipt but never had a run.
        where = "status!='pending' AND started IS NOT NULL" + (" AND conversation=?" if conversation else "")
        params = (conversation,) if conversation else ()
        version = db.execute("PRAGMA user_version").fetchone()[0]
        columns = "*"
        if summary_only:
            columns = ("id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,"
                       "json_remove(trace,'$.events','$.files','$.pending_files') AS trace")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version >= 1:
                columns += ",codex_speed"
            if version >= 3:
                columns += ",requested_codex_model,launch_codex_model,codex_model_source"
            if version >= 6:
                columns += ",attempt_id,ended_ms"
            if version >= 9:
                columns += ",native_session_id,native_turn_id"
            if version >= 16:
                columns += ",context_action"
            if version >= 20:
                columns += ",requested_agy_model,launch_agy_model"
            columns += "," + lineage_columns(version)
        # Opening history is read-only. Before the first post-upgrade write,
        # registered turns are already actionable but have no compaction state.
        if 9 <= version < 16:
            columns += ",NULL AS context_action"
        columns += "," + followup_mode_column(db)
        rows = {r["id"]: r for r in db.execute(f"""SELECT {columns} FROM jobs WHERE {where}
                ORDER BY (status='running') DESC, CASE WHEN status='running' THEN started ELSE updated END DESC, rowid DESC LIMIT ?""", (*params, limit))}
        dsh_match = "(native_session_id=? OR resume=? OR json_extract(trace,'$.session_id')=?)" if version >= 9 else "(resume=? OR json_extract(trace,'$.session_id')=?)"
        dsh_match_arg_count = 3 if version >= 9 else 2
        for did in lookup - rows.keys():
            matches = db.execute(
                f"SELECT {columns} FROM jobs WHERE {where} AND (id=? OR (executor='dsh' AND {dsh_match}))",
                (*params, did, *((did,) * dsh_match_arg_count)),
            ).fetchall()
            for row in matches:
                rows.setdefault(row["id"], row)
        traces = {did: (json.loads(row["trace"]) if summary_only else job_trace(db, row)) for did, row in rows.items()}
        dsh_sids = set()
        for did, row in rows.items():
            if did in ids or row["executor"] != "dsh":
                continue
            sid = continuation_session("dsh", traces[did], row["native_session_id"] if version >= 9 else None, row["resume"])
            if sid:
                dsh_sids.add((row["conversation"], sid))
        for conv, sid in sorted(dsh_sids):
            siblings = db.execute(
                f"SELECT {columns} FROM jobs WHERE status!='pending' AND started IS NOT NULL AND conversation=? AND executor='dsh' AND {dsh_match}",
                (conv, *((sid,) * dsh_match_arg_count)),
            ).fetchall()
            for row in siblings:
                sdid = row["id"]
                if sdid in rows:
                    continue
                strace = json.loads(row["trace"]) if summary_only else job_trace(db, row)
                if continuation_session("dsh", strace, row["native_session_id"] if version >= 9 else None, row["resume"]) == sid:
                    rows[sdid] = row
                    traces[sdid] = strace
        continuation = {}
        heads = {}
        for did, row in rows.items():
            native = row["native_session_id"] if version >= 9 else None
            sid = continuation_session(row["executor"], traces[did], native, row["resume"])
            fields = dict(followup_mode=row["followup_mode"], parent_dispatch_id=row["parent_dispatch_id"] if "parent_dispatch_id" in row.keys() else None,
                          origin=row["origin"] if "origin" in row.keys() else "agent", can_continue=False,
                          native_session_id=sid)
            fields.update(interaction_snapshot(db, did, row["attempt_id"] if version >= 6 else "", version))
            continuation[did] = fields
            if row["executor"] == "codex" and native and sid and row["native_turn_id"]:
                codex_context.action_fields(fields, row, traces[did], now_ms())
            workdir = _resolve_lineage_workdir(db, row, traces[did])
            if (not resolve_continuations or not sid or row["status"] not in ("completed", "aborted", "failed")
                    or not workdir):
                continue
            key = (row["executor"], sid)
            if key not in heads:
                heads[key] = native_session_head(db, *key)
            if heads[key] and heads[key]["id"] == did:
                fields["can_continue"] = fields.get("compact_action", {}).get("state") != "running"
                fields["continue_revision"] = dispatch_status.summary(row["conversation"], did, db=db)["revision"]
    for s in sessions:
        for t in s["turns"]:
            row = rows.get(t.get("dispatch_id"))
            if row:
                t.update(continuation[row["id"]])
                t.update(executor=row["executor"], conversation_id=row["conversation"])
                trace = traces[row["id"]]
                if row["executor"] == "codex" and not t.get("final_message") and trace.get("final_message"):
                    t["final_message"] = trace["final_message"]
                t.update(turn_worker_fields(row, trace))
                t.update(run_models.labels(row, trace))
                if trace.get("workspace_kind"):
                    t["workspace_kind"] = trace["workspace_kind"]
                if row["executor"] == "codex" and "codex_speed" in row.keys():
                    t.setdefault("codex_speed", row["codex_speed"])
                    if trace.get("tokens"):
                        t["tokens"] = trace["tokens"]
                    codex_context.merge_snapshot(t, trace)
                    # CLI item IDs cover the full command lifecycle. Rollouts also
                    # report the same completed commands, often with different IDs.
                    commands = [e for e in trace.get("events", []) if e["kind"] == "command"]
                    if commands:
                        others = [e for e in t["events"] if e["kind"] != "command"]
                        t["events"] = sorted(others + commands, key=lambda e: e.get("started_ms") or 0)
                        t["cmd_count"] = len(commands)
                    if trace.get("transport_kind") == "codex_app_server" and trace.get("events"):
                        changes = [e for e in trace["events"] if e["kind"] == "file_change"]
                        notes = [e for e in trace["events"] if e["kind"] == "commentary"]
                        texts = {e["text"] for e in notes}
                        others = [e for e in t["events"] if not (changes and e["kind"] == "file_change")
                                  and not (e["kind"] == "commentary" and e.get("text") in texts)]
                        t["events"] = sorted(others + changes + notes, key=lambda e: e.get("started_ms") or 0)
                        if changes:
                            t["files"] = trace.get("files", [])
                if row["status"] in ("failed", "aborted") or (
                        row["status"] == "completed" and t.get("status") in ("running", "unverified")):
                    if t.get("status") != "aborted":
                        t["status"] = row["status"]
                if t.get("status") in ("completed", "aborted", "failed", "unverified"):
                    end = None
                    if row["status"] != "running":
                        end = row["ended_ms"] if "ended_ms" in row.keys() else None
                        end = end or row["updated"]
                    finish_turn(t, end, format_time)
        if s["turns"] and s["turns"][-1].get("conversation_id"):
            s["conversation_id"] = s["turns"][-1]["conversation_id"]
            if "status" in s["turns"][-1]:
                s["status"] = s["turns"][-1]["status"]
    native_groups = {}
    for did, row in rows.items():
        if did in ids:
            continue
        trace = traces[row["id"]]
        cwd = trace.get("workdir") or row["cwd"]
        project_key, project_root, project, _ = repo_identity(cwd)
        started, updated, status = row["started"], row["updated"], row["status"]
        events = trace.get("events", [])
        turn = dict(turn_id=did, dispatch_id=did, conversation_id=row["conversation"], executor=row["executor"],
                    native_session_id=trace.get("session_id") or "", model="", effort=row["effort"] if row["executor"] == "codex" else "",
                    cwd=cwd, workspace_kind=trace.get("workspace_kind"), prompt=row["prompt"], final_message=trace.get("final_message", ""), status=status,
                    started_ms=started, started_fmt=format_time(started), ended_fmt="",
                    last_event_ms=trace.get("last_event_ms"), duration_s=None,
                    events=events, files=trace.get("files", []), cmd_count=sum(e["kind"] == "command" and e.get("is_shell", True) for e in events), tokens=trace.get("tokens"))
        if status != "running":
            end = row["ended_ms"] if "ended_ms" in row.keys() else None
            finish_turn(turn, end or updated, format_time)
        if row["executor"] == "codex" and "codex_speed" in row.keys():
            turn["codex_speed"] = row["codex_speed"]
            codex_context.merge_snapshot(turn, trace)
        turn.update(turn_worker_fields(row, trace))
        turn.update(continuation[did])
        turn.update(run_models.labels(row, trace))
        sid = continuation[did]["native_session_id"] if row["executor"] in ("dsh", "claude", "agy") else ""
        if sid:
            native_groups.setdefault((row["conversation"], row["executor"], sid), []).append((did, row, turn))
            continue
        sessions.append(dict(session_id=did, dispatch_ids=[did], direction="ag_to_" + row["executor"], conversation_id=row["conversation"], executor=row["executor"],
                             cwd=cwd, project=project, project_root=project_root, project_key=project_key,
                             model=turn["model"], effort=turn["effort"], updated_ms=started if status == "running" else updated,
                             updated_fmt=format_time(updated), status=status, turns=[turn], tokens_used=0))
    for (_, executor, sid), group in native_groups.items():
        group.sort(key=lambda item: (item[1]["started"] or 0, item[1]["created"] or 0, item[0]))
        last_did, last_row, last_turn = group[-1]
        status = "running" if any(turn["status"] == "running" for _, _, turn in group) else last_turn["status"]
        max_updated = max(row["updated"] for _, row, _ in group)
        updated_ms = last_row["started"] if status == "running" else max_updated
        cwd = last_turn["cwd"]
        project_key, project_root, project, _ = repo_identity(cwd)
        model = last_turn["model"] or next((turn["model"] for _, _, turn in reversed(group) if turn.get("model")), "")
        effort = last_turn["effort"] or next((turn["effort"] for _, _, turn in reversed(group) if turn.get("effort")), "")
        sessions.append(dict(session_id=sid, dispatch_ids=[did for did, _, _ in group], direction="ag_to_" + executor,
                             conversation_id=last_row["conversation"], executor=executor, cwd=cwd, project=project,
                             project_root=project_root, project_key=project_key, model=model, effort=effort,
                             updated_ms=updated_ms, updated_fmt=format_time(max_updated), status=status,
                             turns=[turn for _, _, turn in group], tokens_used=0))
