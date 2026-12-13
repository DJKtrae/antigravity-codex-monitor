"""User-level reservations shared by every Monitor ledger.

Each ledger keeps its own ``resource_leases`` table for same-ledger arbitration.
That table cannot see a worker started from another profile or host, so this
module keeps a second, user-level database: ``runtime-leases.sqlite`` in the
Monitor runtime directory.  A reservation group is a short set of rows with the
same ``reservation_id`` covering one attempt's workspace and native session (or
a native-delete / compact operation).

Every write here is a small autocommit transaction.  It is deliberately never
held open across a dispatch-ledger write transaction: callers reserve first,
commit their ledger, and only then mark the reservation ``committed``.
"""
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

if __package__:
    from .monitor_language import localize
    from . import monitor_runtime
else:
    from monitor_language import localize
    import monitor_runtime


DATABASE_NAME = "runtime-leases.sqlite"
SCHEMA_VERSION = 1
ACTIVE_PHASES = ("reserved", "committed")
RUNNING_PHASES = ACTIVE_PHASES


class ReservationConflict(ValueError):
    code = "resource_conflict"

    def __init__(self, conflicts):
        self.conflicts = conflicts
        details = "；".join(
            localize("{0} {1} 由派单 {2} 占用",
                     localize("原生会话") if row.get("kind") == "session" else localize("工作目录"),
                     row.get("path") or row.get("resource_key"), row.get("dispatch_id"))
            for row in conflicts)
        super().__init__(localize("资源冲突：{0}。请等待旧单结束，或先在面板中止旧单后重试。", details))


def database_path():
    return monitor_runtime.runtime_dir() / DATABASE_NAME


def now_ms():
    return time.time_ns() // 1_000_000


def new_reservation_id():
    return uuid.uuid4().hex


class _Connection:
    __slots__ = ("path", "db")

    def __init__(self, path, db):
        self.path = path
        self.db = db


@contextmanager
def connection(write=False):
    try:
        path = database_path()
    except ValueError:
        # An unusable runtime directory must not take the task ledger down with it.
        yield None
        return
    if not write and not path.is_file():
        yield None
        return
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=12)
    else:
        try:
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=12)
        except sqlite3.OperationalError:
            yield None
            return
    db.row_factory = sqlite3.Row
    try:
        if write:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            _ensure_schema(db)
        else:
            db.execute("BEGIN")
        yield _Connection(path, db)
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def _ensure_schema(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise ValueError(localize("Monitor 共享运行租约版本高于当前程序支持的版本，请升级 Monitor"))
    db.execute("""CREATE TABLE IF NOT EXISTS reservations (
        reservation_id TEXT NOT NULL,
        resource_kind TEXT NOT NULL,
        resource_key TEXT NOT NULL,
        mode TEXT NOT NULL,
        owner_ledger_id TEXT NOT NULL,
        owner_ledger_path TEXT NOT NULL,
        dispatch_id TEXT NOT NULL,
        attempt_id TEXT,
        phase TEXT NOT NULL,
        acquired_ms INTEGER NOT NULL,
        worker_identity TEXT,
        worker_pid INTEGER,
        executor TEXT,
        conversation_id TEXT,
        resource_path TEXT,
        PRIMARY KEY(reservation_id, resource_kind, resource_key))""")
    db.execute("""CREATE INDEX IF NOT EXISTS active_reservations
        ON reservations(resource_kind, resource_key, phase)""")
    db.execute("""CREATE INDEX IF NOT EXISTS reservation_dispatch
        ON reservations(dispatch_id, attempt_id)""")
    db.execute("""CREATE INDEX IF NOT EXISTS reservation_ledger
        ON reservations(owner_ledger_id, dispatch_id, attempt_id)""")
    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def identity(ledger_id, dispatch_id, attempt_id):
    return (str(ledger_id), str(dispatch_id), str(attempt_id or ""))


def _is_same_owner(row, owner):
    return (str(row["owner_ledger_id"]), str(row["dispatch_id"]),
            str(row["attempt_id"] or "")) == owner


def _workspace_conflict(candidate, row, workspace):
    if candidate.get("resource_kind") != "workspace" or row["resource_kind"] != "workspace":
        return False
    first = candidate.get("resource_path") or candidate.get("resource_key", "").partition(":")[2]
    second = row["resource_path"] or row["resource_key"].partition(":")[2]
    if not first or not second or not workspace.paths_overlap(first, second):
        return False
    modes = (candidate.get("mode"), row["mode"])
    # Codex chat workers may share one plain folder; a Git checkout, a legacy
    # exclusive lease or any non-Codex writer keeps the original protection.
    exclusive = "exclusive" in modes or (
        "in-place-write" in modes
        and (candidate.get("executor") != "codex" or row["executor"] != "codex"))
    return exclusive


def _native_family(kind):
    return kind in ("session", "native-delete", "compact")


def _native_conflict(candidate, row):
    if not _native_family(candidate.get("resource_kind")) or not _native_family(row["resource_kind"]):
        return False
    if candidate.get("resource_key") != row["resource_key"]:
        return False
    # A shared/read-only session lease still means a worker is attached to that
    # native ID.  Deletion and compaction are exclusive with every attach.
    return True


def _row_conflict(candidate, row, workspace):
    return (_workspace_conflict(candidate, row, workspace)
            or _native_conflict(candidate, row))


def _conflict_record(candidate, row):
    return {
        "kind": "workspace" if candidate.get("resource_kind") == "workspace" else "session",
        "access_mode": row["mode"],
        "mode": row["mode"],
        "change": candidate.get("resource_kind"),
        "resource_key": row["resource_key"],
        "path": candidate.get("resource_path") or row["resource_path"] or row["resource_key"],
        "dispatch_id": row["dispatch_id"],
        "attempt_id": row["attempt_id"],
        "executor": row["executor"] or candidate.get("executor"),
        "conversation_id": row["conversation_id"] or "",
        "owner_ledger_id": row["owner_ledger_id"],
        "reservation_id": row["reservation_id"],
    }


def conflicts(resources, *, ledger_id, dispatch_id, attempt_id, ignore_reservation_ids=()):
    """Return conflicting active reservations without writing anything."""
    rows = active_reservations()
    owner = identity(ledger_id, dispatch_id, attempt_id)
    ignore = set(ignore_reservation_ids)
    import dispatch_workspace as workspace
    found = []
    seen = set()
    for candidate in resources:
        for row in rows:
            if _is_same_owner(row, owner) or row["reservation_id"] in ignore:
                continue
            if not _row_conflict(candidate, row, workspace):
                continue
            key = (row["reservation_id"], row["resource_kind"], row["resource_key"])
            if key not in seen:
                seen.add(key)
                found.append(_conflict_record(candidate, row))
    return found


def reserve(resources, *, reservation_id=None, dispatch_id, attempt_id, ledger_id, ledger_path,
            phase="reserved", worker_identity=None, worker_pid=None, ignore_reservation_ids=()):
    """Insert or refresh one reservation group.

    Returns the reservation id.  Raises :class:`ReservationConflict` before
    writing anything when another live ledger owns an overlapping resource.
    """
    reservation_id = reservation_id or new_reservation_id()
    owner = identity(ledger_id, dispatch_id, attempt_id)
    ignore = set(ignore_reservation_ids)
    import dispatch_workspace as workspace
    with connection(True) as wrapped:
        if wrapped is None:
            raise ValueError(localize("Monitor 共享运行目录不可写，无法申请资源"))
        db = wrapped.db
        rows = db.execute("""SELECT * FROM reservations
            WHERE phase IN (?,?)""", ACTIVE_PHASES).fetchall()
        found = []
        seen = set()
        for candidate in resources:
            for row in rows:
                if _is_same_owner(row, owner) or row["reservation_id"] in ignore:
                    continue
                if not _row_conflict(candidate, row, workspace):
                    continue
                key = (row["reservation_id"], row["resource_kind"], row["resource_key"])
                if key not in seen:
                    seen.add(key)
                    found.append(_conflict_record(candidate, row))
        if found:
            raise ReservationConflict(found)
        stamp = now_ms()
        for item in resources:
            db.execute("""INSERT OR REPLACE INTO reservations
                (reservation_id,resource_kind,resource_key,mode,owner_ledger_id,owner_ledger_path,
                 dispatch_id,attempt_id,phase,acquired_ms,worker_identity,worker_pid,executor,
                 conversation_id,resource_path)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (reservation_id, item["resource_kind"], item["resource_key"], item.get("mode", "exclusive"),
                 str(ledger_id), str(ledger_path), str(dispatch_id), attempt_id, phase, stamp,
                 worker_identity, worker_pid, item.get("executor"), item.get("conversation_id", ""),
                 str(item["resource_path"]) if item.get("resource_path") is not None else None))
    return reservation_id


def mark_committed(reservation_id, *, attempt_id=None, worker_identity=None, worker_pid=None):
    with connection(True) as wrapped:
        if wrapped is None:
            return
        db = wrapped.db
        db.execute("""UPDATE reservations SET phase='committed',
            attempt_id=coalesce(attempt_id,?),
            worker_identity=coalesce(?,worker_identity), worker_pid=coalesce(?,worker_pid)
            WHERE reservation_id=? AND phase IN ('reserved','committed')""",
            (attempt_id, worker_identity, worker_pid, reservation_id))


def mark_attempt(reservation_id, attempt_id, *, worker_identity=None, worker_pid=None):
    with connection(True) as wrapped:
        if wrapped is None:
            return
        wrapped.db.execute("""UPDATE reservations SET attempt_id=?, worker_identity=coalesce(?,worker_identity),
            worker_pid=coalesce(?,worker_pid) WHERE reservation_id=?""",
            (attempt_id, worker_identity, worker_pid, reservation_id))


def release(reservation_id, *, attempt_id=None):
    """Delete one group.  A stale release for an older attempt is a no-op."""
    if not reservation_id:
        return 0
    with connection(True) as wrapped:
        if wrapped is None:
            return 0
        db = wrapped.db
        if attempt_id is None:
            return db.execute("DELETE FROM reservations WHERE reservation_id=?",
                              (reservation_id,)).rowcount
        return db.execute("""DELETE FROM reservations WHERE reservation_id=?
            AND attempt_id IS ?""", (reservation_id, attempt_id)).rowcount


def release_dispatch(dispatch_id, attempt_id=None):
    with connection(True) as wrapped:
        if wrapped is None:
            return 0
        db = wrapped.db
        if attempt_id is None:
            return db.execute("DELETE FROM reservations WHERE dispatch_id=?", (dispatch_id,)).rowcount
        return db.execute("DELETE FROM reservations WHERE dispatch_id=? AND attempt_id IS ?",
                          (dispatch_id, attempt_id)).rowcount


def release_dispatch_kinds(dispatch_id, kinds, *, attempt_id=None):
    kinds = tuple(kinds)
    if not kinds:
        return 0
    marks = ",".join("?" for _ in kinds)
    with connection(True) as wrapped:
        if wrapped is None:
            return 0
        db = wrapped.db
        args = [dispatch_id, *kinds]
        sql = f"DELETE FROM reservations WHERE dispatch_id=? AND resource_kind IN ({marks})"
        if attempt_id is not None:
            sql += " AND attempt_id IS ?"
            args.append(attempt_id)
        return db.execute(sql, args).rowcount


def release_kinds(reservation_id, kinds, *, attempt_id=None):
    kinds = tuple(kinds)
    if not reservation_id or not kinds:
        return 0
    marks = ",".join("?" for _ in kinds)
    with connection(True) as wrapped:
        if wrapped is None:
            return 0
        db = wrapped.db
        args = [reservation_id, *kinds]
        sql = f"DELETE FROM reservations WHERE reservation_id=? AND resource_kind IN ({marks})"
        if attempt_id is not None:
            sql += " AND attempt_id IS ?"
            args.append(attempt_id)
        return db.execute(sql, args).rowcount


def _rows(sql, args=()):
    with connection() as wrapped:
        if wrapped is None:
            return []
        return [dict(row) for row in wrapped.db.execute(sql, args)]


def active_reservations(kind=None):
    sql = "SELECT * FROM reservations WHERE phase IN (?,?)"
    args = list(ACTIVE_PHASES)
    if kind:
        sql += " AND resource_kind=?"
        args.append(kind)
    return _rows(sql, args)


def reserved_rows(kind=None):
    sql = "SELECT * FROM reservations WHERE phase='reserved'"
    args = []
    if kind:
        sql += " AND resource_kind=?"
        args.append(kind)
    return _rows(sql, args)


def reservation(reservation_id):
    return _rows("SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,))


def groups():
    """All active reservations grouped by reservation id."""
    grouped = {}
    for row in active_reservations():
        grouped.setdefault(row["reservation_id"], []).append(row)
    return grouped


def active_workspaces():
    return active_reservations("workspace")


def conflict_record(row):
    return _conflict_record({"resource_kind": row["resource_kind"],
                             "resource_key": row["resource_key"],
                             "resource_path": row.get("resource_path"),
                             "mode": row["mode"],
                             "executor": row.get("executor")}, row)
