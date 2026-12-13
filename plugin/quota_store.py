"""Store Codex quota snapshots independently of the dispatch ledger.

The quota database has its own schema version. Reads use a read-only URI and
never take a writer lock once the account table is ready; the one-time
initialization and every write use a short ``BEGIN IMMEDIATE`` transaction with
WAL enabled and a bounded busy timeout.
"""

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Lock

import codex_paths
import monitor_context
import routing
import run_models


QUOTA_SCHEMA_VERSION = 1
ACCOUNT_TABLE = "codex_quota_snapshots"
LEGACY_TABLE = "codex_quota_snapshot"
LEGACY_ACCOUNT = ""
_TIMEOUT_SEC = 12

_CREATE_ACCOUNT_TABLE = f"""CREATE TABLE IF NOT EXISTS {ACCOUNT_TABLE} (
    account_key TEXT PRIMARY KEY,
    quota TEXT NOT NULL,
    source_path TEXT,
    source_signature TEXT,
    updated_ms INTEGER NOT NULL)"""

_SELECT_ACCOUNT = (f"SELECT quota, source_path, source_signature, updated_ms "
                   f"FROM {ACCOUNT_TABLE} WHERE account_key=?")

_identity_lock = Lock()
_identity_cache = {}


def database(home=None):
    if home is None:
        scope = monitor_context.bound_scope()
        home = scope.codex_home if scope is not None else codex_paths.codex_home()
    return Path(home) / "antigravity-monitor-quota.sqlite"


def account_identity(home=None):
    """Return a stable, non-secret account identifier derived from ``auth.json``.

    Codex records a stable account id next to its credentials. Hash it so the
    quota database and diagnostics never contain the raw account identifier,
    and never fall back to an API key or access token.
    """
    home = Path(home) if home is not None else codex_paths.codex_home()
    path = home / "auth.json"
    try:
        info = path.stat()
    except OSError:
        return None
    stamp = (info.st_mtime_ns, info.st_size)
    key = str(path)
    with _identity_lock:
        cached = _identity_cache.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    identity = _read_identity(path)
    with _identity_lock:
        _identity_cache[key] = (stamp, identity)
    return identity


def _read_identity(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    tokens = data.get("tokens")
    account_id = tokens.get("account_id") if isinstance(tokens, dict) else None
    if not isinstance(account_id, str) or not account_id.strip():
        account_id = data.get("account_id")
    if not isinstance(account_id, str) or not account_id.strip():
        return None
    digest = hashlib.sha256(account_id.strip().encode("utf-8")).hexdigest()
    return "acct:" + digest[:32]


def _readonly(path):
    uri = path.absolute().as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        # UNC paths need the extra slash so SQLite treats the host as authority.
        uri = "file:////" + uri.removeprefix("file://")
    return closing(sqlite3.connect(f"{uri}?mode=ro", uri=True, timeout=_TIMEOUT_SEC))


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _key(account_key):
    return LEGACY_ACCOUNT if account_key is None else str(account_key)


def _decode(row):
    if row is None:
        return None
    quota, path, signature = row[0], row[1], row[2]
    return (json.loads(quota), Path(path) if path else None,
            tuple(json.loads(signature)) if signature else None)


def _rank(row):
    try:
        quota = json.loads(row[0])
    except (TypeError, ValueError):
        quota = None
    limit = quota.get("limit_id") if isinstance(quota, dict) else None
    updated = row[3] if len(row) > 3 and isinstance(row[3], int) else 0
    return (limit == "codex", updated)


def _source_confirmed(row):
    """A legacy row may be attributed only while its recorded source still verifies.

    A legacy row has no account column. It is safe to adopt only if its rollout
    signature is unchanged and the local auth file has not been rewritten since
    that observation (a rewrite is the observable sign of an account switch or
    login). Otherwise the current account re-samples the remaining rollout.
    """
    path, signature = row[1], row[2]
    if not path or signature is None:
        return False
    try:
        current = run_models.signature(Path(path))
        recorded = tuple(json.loads(signature))
    except (OSError, TypeError, ValueError):
        return False
    if current is None or recorded != current:
        return False
    updated = row[3] if len(row) > 3 and isinstance(row[3], int) else 0
    try:
        scope = monitor_context.bound_scope()
        home = scope.codex_home if scope is not None else codex_paths.codex_home()
        auth_ms = (home / "auth.json").stat().st_mtime_ns // 1_000_000
    except OSError:
        return True
    return auth_ms <= updated + 1000


def _legacy_local_row(db):
    if not _has_table(db, LEGACY_TABLE):
        return None
    try:
        return db.execute(f"SELECT quota, source_path, source_signature, updated_ms "
                          f"FROM {LEGACY_TABLE} ORDER BY updated_ms DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None


def _legacy_ledger_row():
    path = routing.database()
    if not path.is_file():
        return None
    try:
        with _readonly(path) as db:
            if not _has_table(db, LEGACY_TABLE):
                return None
            return db.execute(f"SELECT quota, source_path, source_signature, updated_ms "
                              f"FROM {LEGACY_TABLE} ORDER BY updated_ms DESC LIMIT 1").fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None


def _import_candidate(db, account_key):
    """Pick the newest verifiable legacy snapshot for a confirmed account."""
    rows = [row for row in (_legacy_local_row(db), _legacy_ledger_row())
            if row is not None and (account_key == LEGACY_ACCOUNT or _source_confirmed(row))]
    return max(rows, key=_rank, default=None)


def _insert(db, account_key, row):
    db.execute(f"""INSERT INTO {ACCOUNT_TABLE}
        (account_key,quota,source_path,source_signature,updated_ms) VALUES (?,?,?,?,?)""",
               (account_key, row[0], row[1], row[2], row[3]))


def _upsert(db, account_key, quota, path, signature):
    db.execute(f"""INSERT INTO {ACCOUNT_TABLE}
        (account_key,quota,source_path,source_signature,updated_ms) VALUES (?,?,?,?,?)
        ON CONFLICT(account_key) DO UPDATE SET quota=excluded.quota, source_path=excluded.source_path,
            source_signature=excluded.source_signature, updated_ms=excluded.updated_ms
        WHERE (json_extract(excluded.quota, '$.limit_id') IS 'codex', excluded.updated_ms)
            >= (json_extract({ACCOUNT_TABLE}.quota, '$.limit_id') IS 'codex',
                {ACCOUNT_TABLE}.updated_ms)""",
               (account_key, json.dumps(quota), str(path) if path is not None else None,
                json.dumps(signature) if signature is not None else None, quota["updated_ms"]))


def _open_writer(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=_TIMEOUT_SEC)
    db.row_factory = sqlite3.Row
    db.execute(f"PRAGMA busy_timeout={int(_TIMEOUT_SEC * 1000)}")
    return db


def _prepare_schema(db):
    """Call inside BEGIN IMMEDIATE. Raises for a schema from a newer Monitor."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > QUOTA_SCHEMA_VERSION:
        raise sqlite3.DatabaseError("quota schema too new")
    db.execute(_CREATE_ACCOUNT_TABLE)
    if version < QUOTA_SCHEMA_VERSION:
        db.execute(f"PRAGMA user_version={QUOTA_SCHEMA_VERSION}")
    return version


def _enable_wal(db):
    deadline = time.monotonic() + _TIMEOUT_SEC
    while True:
        try:
            if str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
                return
            db.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                # Network filesystems can refuse WAL. Keep the default journal,
                # but the connection still has the bounded busy timeout above.
                return
            time.sleep(.025)


def _read_ready(path, account_key):
    if not path.is_file():
        return None
    try:
        with _readonly(path) as db:
            if not _has_table(db, ACCOUNT_TABLE):
                return None
            return db.execute(_SELECT_ACCOUNT, (account_key,)).fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None


def _initialize(path, account_key):
    """One-time initialization path used only when the fast read misses."""
    with closing(_open_writer(path)) as db, db:
        _enable_wal(db)
        db.execute("BEGIN IMMEDIATE")
        _prepare_schema(db)
        if db.execute(f"SELECT 1 FROM {ACCOUNT_TABLE} WHERE account_key=?",
                      (account_key,)).fetchone() is None:
            row = _import_candidate(db, account_key)
            if row is not None:
                _insert(db, account_key, row)
        return db.execute(_SELECT_ACCOUNT, (account_key,)).fetchone()


def read_codex_quota_snapshot(account_key=None):
    key = _key(account_key)
    path = database()
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        row = _read_ready(path, key)
        if row is None and key == LEGACY_ACCOUNT:
            # Verification mode stays strictly read-only: it may read the old
            # ledger fallback, but never creates or initializes the quota DB.
            row = _legacy_ledger_row()
        return _decode(row)
    row = _read_ready(path, key)
    if row is not None:
        return _decode(row)
    try:
        return _decode(_initialize(path, key))
    except (OSError, sqlite3.Error, ValueError):
        return None


def save_codex_quota_snapshot(quota, path, signature, *, account_key=None):
    key = _key(account_key)
    target = database()
    with closing(_open_writer(target)) as db, db:
        _enable_wal(db)
        db.execute("BEGIN IMMEDIATE")
        _prepare_schema(db)
        # Writes are current observations. Legacy import stays on the one-time
        # read path so a switched account never inherits an old account's row.
        _upsert(db, key, quota, path, signature)
        return json.loads(db.execute(_SELECT_ACCOUNT, (key,)).fetchone()[0])
