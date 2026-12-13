"""Store Codex quota snapshots independently of the dispatch ledger."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import codex_paths
import routing


def database():
    return codex_paths.codex_home() / "antigravity-monitor-quota.sqlite"


def _readonly(path):
    uri = path.absolute().as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        uri = "file:////" + uri.removeprefix("file://")
    return closing(sqlite3.connect(f"{uri}?mode=ro", uri=True))


def _snapshot(db):
    return db.execute("SELECT quota, source_path, source_signature, updated_ms "
                      "FROM codex_quota_snapshot WHERE id=1").fetchone()


def _has_snapshot_table(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='codex_quota_snapshot'").fetchone()


def _legacy_snapshot():
    path = routing.database()
    if path.is_file():
        with _readonly(path) as db:
            if _has_snapshot_table(db):
                return db.execute("SELECT quota, source_path, source_signature, updated_ms "
                                  "FROM codex_quota_snapshot ORDER BY updated_ms DESC LIMIT 1").fetchone()


@contextmanager
def _connection():
    path = database()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        # Serialize migration and writes so another opener cannot replace a live snapshot with legacy data.
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS codex_quota_snapshot (
            id INTEGER PRIMARY KEY CHECK(id=1), quota TEXT NOT NULL,
            source_path TEXT, source_signature TEXT, updated_ms INTEGER NOT NULL)""")
        if _snapshot(db) is None and (legacy := _legacy_snapshot()) is not None:
            db.execute("INSERT INTO codex_quota_snapshot VALUES (1, ?, ?, ?, ?)", legacy)
        yield db


def read_codex_quota_snapshot():
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        path = database()
        row = None
        if path.is_file():
            with _readonly(path) as db:
                if _has_snapshot_table(db):
                    row = _snapshot(db)
        if row is None:
            row = _legacy_snapshot()
    else:
        with _connection() as db:
            row = _snapshot(db)
    if row is not None:
        quota, path, signature, _ = row
        return json.loads(quota), Path(path) if path else None, tuple(json.loads(signature)) if signature else None


def save_codex_quota_snapshot(quota, path, signature):
    with _connection() as db:
        db.execute("""INSERT INTO codex_quota_snapshot (id, quota, source_path, source_signature, updated_ms)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET quota=excluded.quota, source_path=excluded.source_path,
                source_signature=excluded.source_signature, updated_ms=excluded.updated_ms
            WHERE (json_extract(excluded.quota, '$.limit_id') IS 'codex', excluded.updated_ms)
                >= (json_extract(codex_quota_snapshot.quota, '$.limit_id') IS 'codex', codex_quota_snapshot.updated_ms)""",
            (json.dumps(quota), str(path) if path is not None else None,
             json.dumps(signature) if signature is not None else None, quota["updated_ms"]))
        return json.loads(_snapshot(db)[0])
