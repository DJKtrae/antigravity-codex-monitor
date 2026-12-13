from monitor_language import active_language, localize, preferred_language, save_language
import agy_cli
import conversation_delete
import manual_compaction
import codex_context
import routing
import updates
import cli_updates
import dispatch_workspace
import dispatch_log
import dsh_control
import dsh_followup
import dsh_groups
import workspace_names
import legacy_dispatch
import model_catalog
import run_models
import monitor_actions
import monitor_context
import monitor_runtime
import panel_auth
import quota_store
from rollout_compat import is_user_context, legacy_item, message_text
from state_payload import _fit_state, history_previews, event_page, turn_text_page, MAX_PAYLOAD_BYTES

import argparse
import asyncio
import hashlib
from urllib.parse import parse_qs, urlsplit
import json
import logging
import os
import pathlib
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from logging.handlers import RotatingFileHandler
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import cache, lru_cache
from itertools import islice
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple


# Legacy module-level defaults. Runtime request handling resolves an explicit
# scope instead; these remain as the documented unowned entry point and are
# honoured when a caller (or an older test harness) patches them directly.
CODEX_HOME = routing.codex_home()
STATE_DB = CODEX_HOME / "state_missing.sqlite"
_LEGACY_CODEX_HOME = CODEX_HOME
_LEGACY_STATE_DB = STATE_DB
_LOG = logging.getLogger(__name__)

# Diagnostics are written by the daemon after it binds its port. Keep the
# inherited startup stderr pipe until then so launch failures stay visible.
DIAGNOSTICS_LOG_MAX_BYTES = 2 * 1024 * 1024
DIAGNOSTICS_LOG_BACKUPS = 3
_DIAGNOSTICS_LOCK = threading.Lock()
_DIAGNOSTICS_HANDLER = None
_DIAGNOSTICS_STATE = {"configured": False, "degraded": False, "reason": "", "path": None}
_REQUEST_CONTEXT = threading.local()
_POST_ACTIONS = {
    "/api/language": "language", "/api/conversation/delete": "delete",
    "/api/dispatch/stop": "stop", "/api/projects": "projects",
    "/api/dispatch/confirm": "confirm", "/api/dispatch/settings": "settings",
    "/api/dispatch/continue": "continue", "/api/dispatch/steer": "steer",
    "/api/dispatch/question/reply": "question_reply", "/api/dispatch/compact": "compact",
    "/api/update/install": "update", "/api/update/cli": "update", "/api/update/dismiss": "update",
    "/api/panel/session": "panel_session", "/api/panel/revoke": "panel_revoke",
    "/api/panel/self": "panel_self",
    "/api/runtime/handshake": "runtime_handshake",
    "/internal/dsh-followup/v1/claim": "dsh_followup_claim",
    "/internal/dsh-followup/v1/ack": "dsh_followup_ack",
    "/internal/dsh-followup/v1/fail": "dsh_followup_fail",
}
PANEL_HOST_ACTIONS = frozenset({"panel_session", "panel_revoke"})
FOLLOWUP_HOST_ACTIONS = frozenset({"dsh_followup_claim", "dsh_followup_ack", "dsh_followup_fail"})
RUNTIME_HOST_ACTIONS = frozenset({"runtime_handshake"})
SUPPORTS_WRITE = True
_GET_ACTIONS = {
    "/api/health": "health", "/api/update": "update_check", "/api/projects": "projects",
    "/api/models": "models", "/api/state": "state", "/api/history": "history",
    "/api/text": "text", "/": "page", "/dsh": "page",
}


def diagnostics_log_path():
    return monitor_runtime.runtime_dir() / "monitor.log"


def configure_diagnostics_logging(*, path=None, max_bytes=DIAGNOSTICS_LOG_MAX_BYTES,
                                  backup_count=DIAGNOSTICS_LOG_BACKUPS, force=False):
    """Install the size-limited daemon log. A missing directory is degraded, not fatal."""
    global _DIAGNOSTICS_HANDLER
    target = pathlib.Path(path) if path is not None else diagnostics_log_path()
    with _DIAGNOSTICS_LOCK:
        if _DIAGNOSTICS_STATE["configured"] and not force:
            return dict(_DIAGNOSTICS_STATE)
        if force and _DIAGNOSTICS_HANDLER is not None:
            logging.getLogger().removeHandler(_DIAGNOSTICS_HANDLER)
            _DIAGNOSTICS_HANDLER.close()
            _DIAGNOSTICS_HANDLER = None
            _DIAGNOSTICS_STATE.update(configured=False, degraded=False, reason="", path=None)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(target, maxBytes=max_bytes, backupCount=backup_count,
                                          encoding="utf-8")
        except OSError as exc:
            # Publish the category once; do not emit again per request.
            _DIAGNOSTICS_STATE.update(configured=True, degraded=True,
                                      reason=type(exc).__name__, path=str(target))
            _LOG.warning("diagnostics_log_degraded category=%s", type(exc).__name__)
            return dict(_DIAGNOSTICS_STATE)
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s"))
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        root.addHandler(handler)
        _DIAGNOSTICS_HANDLER = handler
        _DIAGNOSTICS_STATE.update(configured=True, degraded=False, reason="", path=str(target))
        return dict(_DIAGNOSTICS_STATE)


def diagnostics_log_status():
    with _DIAGNOSTICS_LOCK:
        return dict(_DIAGNOSTICS_STATE)


def _install_thread_exception_logging():
    if getattr(threading.excepthook, "_monitor_diagnostics", False):
        return

    def hook(args):
        category = args.exc_type.__name__ if args.exc_type else "Unknown"
        _LOG.error("thread_exception category=%s", category)

    hook._monitor_diagnostics = True
    threading.excepthook = hook


def _request_action(method, raw_path):
    route = urlsplit(raw_path).path
    if method == "POST":
        return _POST_ACTIONS.get(route, "unregistered")
    if method == "GET":
        return _GET_ACTIONS.get(route, "not_found")
    return "other"


def _sqlite_ro_uri(path):
    uri = path.as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        uri = "file:////" + uri.removeprefix("file://")
    return f"{uri}?mode=ro"


def scoped_codex_home():
    """Codex home for the active ownership scope.

    A module-level override is honoured as the legacy/unowned entry point;
    otherwise the immutable request scope supplies the verified shared root.
    """
    if CODEX_HOME != _LEGACY_CODEX_HOME:
        return pathlib.Path(CODEX_HOME)
    scope = monitor_context.bound_scope()
    return scope.codex_home if scope is not None else pathlib.Path(CODEX_HOME)


def scoped_sessions_dir():
    if SESSIONS_DIR != _LEGACY_SESSIONS_DIR:
        return pathlib.Path(SESSIONS_DIR)
    scope = monitor_context.bound_scope()
    return scope.codex_home / "sessions" if scope is not None else pathlib.Path(SESSIONS_DIR)


def scoped_dispatch_log():
    if DISPATCH_LOG != _LEGACY_DISPATCH_LOG:
        return pathlib.Path(DISPATCH_LOG)
    scope = monitor_context.bound_scope()
    return dispatch_log.log_path(scope) if scope is not None else pathlib.Path(DISPATCH_LOG)


def scoped_state_db():
    if STATE_DB != _LEGACY_STATE_DB:
        return pathlib.Path(STATE_DB)
    scope = monitor_context.bound_scope()
    return scope.codex_home / "state_missing.sqlite" if scope is not None else pathlib.Path(STATE_DB)


def state_database():
    default = scoped_state_db()
    if default.is_file():  # also supports an explicitly selected database
        return default
    candidates = ((run_models.signature(p), p) for p in scoped_codex_home().glob("state_*.sqlite"))
    return max(((stamp[1], p) for stamp, p in candidates if stamp), default=(0, default))[1]


SESSIONS_DIR = CODEX_HOME / "sessions"
DISPATCH_LOG = CODEX_HOME / "codex-worker-dispatches.json"
_LEGACY_SESSIONS_DIR = SESSIONS_DIR
_LEGACY_DISPATCH_LOG = DISPATCH_LOG
_HEALTH_BUILD = updates.monitor.loaded_version or hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()[:12]

_CLIENTS_LOCK = threading.Lock()
_ACTIVE_CLIENTS = 0
_SERVER_REF = None


def clean_path(p):
    if not p:
        return ""
    return str(dispatch_workspace.workspace_path(p)) if os.name == "nt" and str(p).startswith("\\\\?\\") else str(p)


def path_key(p):
    value = os.path.normpath(clean_path(p)) if p else ""
    return value.lower() if os.name == "nt" else value


def _resolve_repo_identity(cwd_str):
    cwd = clean_path(cwd_str)
    if not cwd:
        return "", "", "unknown", False

    directory = pathlib.Path(cwd)
    try:
        if directory.is_dir():
            directory = directory.resolve(strict=True)
            for root in (directory, *directory.parents[:31]):
                marker = root / ".git"
                if marker.is_dir():
                    return path_key(root), clean_path(root), root.name or "unknown", True
                if not marker.is_file():
                    continue
                with marker.open(encoding="utf-8", errors="surrogateescape") as gitfile:
                    line = gitfile.readline()
                gitdir_path = line.removeprefix("gitdir:").strip()
                if not line.startswith("gitdir:") or not gitdir_path:
                    break

                gitdir = (root / gitdir_path).resolve(strict=True)
                if not gitdir.is_dir():
                    break
                commondir = gitdir / "commondir"
                if commondir.is_file():
                    common_path = commondir.read_text(encoding="utf-8", errors="surrogateescape").strip()
                    common_gitdir = (gitdir / common_path).resolve(strict=True)
                    if path_key(common_gitdir.name) == ".git" and common_gitdir.is_dir():
                        root = common_gitdir.parent
                elif (path_key(gitdir.parent.name) == "worktrees"
                      and path_key(gitdir.parent.parent.name) == ".git"):
                    root = gitdir.parent.parent.parent
                return path_key(root), clean_path(root), root.name or "unknown", True
    except (OSError, RuntimeError, ValueError):
        pass

    return path_key(cwd), cwd, pathlib.Path(cwd).name or "unknown", False


def parse_dt(value):
    if not value:
        return None
    try:
        if isinstance(value, (int, float)):
            if value > 1e12:
                value /= 1000.0
            return datetime.fromtimestamp(value, tz=timezone.utc)
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def fmt_ts(value):
    dt = parse_dt(value)
    if not dt:
        return "-"
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def to_epoch_ms(value):
    dt = parse_dt(value)
    return int(dt.timestamp() * 1000) if dt else None


def strip_discipline_footer(text):
    marker = "[EXECUTION DISCIPLINE]"
    idx = text.find(marker)
    return text[:idx].strip() if idx != -1 else text.strip()


def existing_rollout(path):
    """Codex keeps the logical .jsonl path in SQLite after cold-file compression."""
    plain = path.with_suffix("") if path.name.endswith(".jsonl.zst") else path
    if plain.is_file() or plain.suffix != ".jsonl":
        return plain
    compressed = plain.with_suffix(".jsonl.zst")
    return compressed if compressed.is_file() else plain


def rollout_files(directory):
    for path in directory.glob("rollout-*.jsonl*"):
        if path.suffix == ".jsonl" or (path.name.endswith(".jsonl.zst") and not path.with_suffix("").is_file()):
            yield path


def open_rollout(path, *, binary=False):
    if path.name.endswith(".jsonl.zst"):
        if run_models.zstd is None:
            raise OSError("Zstandard support is unavailable")
        if binary:
            return run_models.zstd.open(path, "rb")
        return run_models.zstd.open(path, "rt", encoding="utf-8", errors="replace")
    if binary:
        return path.open("rb")
    return path.open(encoding="utf-8", errors="replace")


def parse_rate_limits(limits, ts):
    if not isinstance(limits, dict):
        return None

    def parse_window(window):
        if not isinstance(window, dict):
            return None
        used = window.get("used_percent")
        if type(used) not in (int, float) or not -float("inf") < used < float("inf"):
            return None
        minutes = window.get("window_minutes")
        resets = window.get("resets_at")
        # Keep Unix epoch zero so the panel can still classify it as expired.
        reset_ms = None
        if type(resets) in (int, float) and -8_640_000_000_000 <= resets <= 8_640_000_000_000:
            reset_ms = int(resets * 1000)
        return {
            "used_percent": used,
            "remaining_percent": float(max(0.0, min(100.0, 100 - used))),
            "window_minutes": minutes if type(minutes) is int and 0 < minutes < 2**53 else None,
            "resets_at_ms": reset_ms,
        }

    primary = parse_window(limits.get("primary"))
    secondary = parse_window(limits.get("secondary"))
    try:
        updated_ms = to_epoch_ms(ts)
    except (OSError, OverflowError, ValueError):
        return None
    if updated_ms is None or not (primary or secondary):
        return None
    limit_id, plan_type = limits.get("limit_id"), limits.get("plan_type")
    return {
        "limit_id": limit_id if isinstance(limit_id, str) and len(limit_id) <= 64 else None,
        "plan_type": (plan_type.strip()[:64] or None) if isinstance(plan_type, str) else None,
        "primary": primary,
        "secondary": secondary,
        "updated_ms": updated_ms,
    }


def newest_quota(*snapshots):
    return max((quota for quota in snapshots if quota), default=None,
               key=lambda quota: (quota["limit_id"] == "codex", quota["updated_ms"]))


_QUOTA_LOCK = threading.Lock()
_QUOTA_FILE_CACHE = OrderedDict()
_QUOTA_FILE_CACHE_MAX = 256
_QUOTA_SCAN_INTERVAL_SEC = 20.0
_QUOTA_FRESH_MS = 10 * 60 * 1000
_QUOTA_RPC_RETRY_SEC = 60
_QUOTA_SAVE_RETRY_SEC = 60
_QUOTA_RPC_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="codex-quota")
_QUOTA_RPC_WARNED = False
_QUOTA_CANDIDATE_LIMIT = 32
_QUOTA_HOT_PATH_LIMIT = 16
_QUOTA_CHECKPOINT_BYTES = 128
_QUOTA_STATE = {
    "root": None, "scanned_at": None, "scan": None,
    "quota": None, "source_path": None, "source_stamp": None,
}


class _QuotaFile(NamedTuple):
    stamp: tuple[int, int]
    quota: dict | None
    identity: tuple[int, int] | None
    offset: int | None
    checkpoint: bytes | None


_QUOTA_SCOPE_LOCK = threading.Lock()
_QUOTA_SCOPES = {}


def _quota_generation(home, identity):
    """Advance the refresh epoch whenever the account behind a home changes."""
    with _QUOTA_SCOPE_LOCK:
        state = _QUOTA_SCOPES.get(home)
        if state is None:
            state = [identity, 0]
            _QUOTA_SCOPES[home] = state
        elif state[0] != identity:
            state[0] = identity
            state[1] += 1
        return state[1]


def _quota_scope():
    # Identity resolution only stats and reads the local auth file. It never
    # starts an app-server RPC, so UI polling cannot spawn a process per poll.
    scope = monitor_context.bound_scope()
    home = scope.codex_home if scope is not None else routing.codex_home()
    identity = quota_store.account_identity(home)
    return (path_key(scoped_sessions_dir()), quota_store.database(home), identity,
            _quota_generation(str(home), identity))


def _quota_root():
    # Call with _QUOTA_LOCK held.
    root = _quota_scope()
    if _QUOTA_STATE["root"] != root:
        _QUOTA_FILE_CACHE.clear()
        _QUOTA_STATE.update(root=root, scanned_at=None, scan=None,
                            quota=None, source_path=None, source_stamp=None,
                            saved=None, save_pending=None, save_after=0,
                            rpc_quota=None, rpc_after=0, rpc_pending=False)
        try:
            # The quota store's one-time v17 import uses the original ledger,
            # including when the current dispatch ledger is isolated.
            with routing.use_ledger(routing.shared_database()):
                record = quota_store.read_codex_quota_snapshot(root[2])
            if record:
                quota, path, stamp = record
                if (not isinstance(quota, dict) or type(quota.get("updated_ms")) is not int
                        or "limit_id" not in quota):
                    raise ValueError("Invalid quota snapshot")
                _QUOTA_STATE["saved"] = quota
                if path is not None and stamp is not None:
                    _QUOTA_STATE.update(quota=quota, source_path=path, source_stamp=stamp)
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            _LOG.warning("quota_snapshot_read_failed category=%s", type(exc).__name__)
    return root


def _read_rollout_quota(path, stamp, root):
    key = path_key(path)
    with _QUOTA_LOCK:
        if root != _quota_root():
            return None
        cached = _QUOTA_FILE_CACHE.get(key)
        if cached is not None and cached.stamp == stamp:
            _QUOTA_FILE_CACHE.move_to_end(key)
            return cached.quota
    quota = identity = offset = checkpoint = None
    try:
        with open_rollout(path, binary=True) as stream:
            if path.suffix == ".jsonl":
                stat = os.fstat(stream.fileno())
                if stat.st_ino:
                    identity = (stat.st_dev, stat.st_ino)
                    offset = 0
                # Plain active rollouts are appended. Verify the previous boundary
                # before resuming, so a rewrite or replacement starts from zero.
                if (cached and identity is not None and cached.identity == identity
                        and cached.offset is not None and stamp[0] > cached.stamp[0]):
                    length = min(cached.offset, _QUOTA_CHECKPOINT_BYTES)
                    stream.seek(cached.offset - length)
                    if hashlib.blake2s(stream.read(length)).digest() == cached.checkpoint:
                        offset, quota = cached.offset, cached.quota
                    else:
                        stream.seek(0)
            for line in stream:
                complete = line.endswith(b"\n")
                if offset is not None and complete:
                    offset += len(line)
                if b'"token_count"' not in line or b'"rate_limits"' not in line:
                    continue
                try:
                    entry = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue  # The writer may still be appending the last record.
                if isinstance(entry, dict) and entry.get("type") == "event_msg":
                    payload = entry.get("payload")
                    if isinstance(payload, dict) and payload.get("type") == "token_count":
                        latest = newest_quota(parse_rate_limits(payload.get("rate_limits"), entry.get("timestamp")), quota)
                        if not complete and latest is not quota:
                            # Display valid unterminated records, but don't reuse a
                            # checkpoint with a snapshot from an unfinished line.
                            offset = None
                        quota = latest
            if offset is not None:
                length = min(offset, _QUOTA_CHECKPOINT_BYTES)
                stream.seek(offset - length)
                checkpoint = hashlib.blake2s(stream.read(length)).digest()
    except (OSError, EOFError, getattr(run_models.zstd, "ZstdError", OSError)):
        return None
    with _QUOTA_LOCK:
        if root != _quota_root() or run_models.signature(path) != stamp:
            return None
        _QUOTA_FILE_CACHE[key] = _QuotaFile(stamp, quota, identity, offset, checkpoint)
        _QUOTA_FILE_CACHE.move_to_end(key)
        while len(_QUOTA_FILE_CACHE) > _QUOTA_FILE_CACHE_MAX:
            _QUOTA_FILE_CACHE.popitem(last=False)
    return quota


def _commit_quota(quota, path, stamp):
    # Call with _QUOTA_LOCK held, after verifying the signature.
    previous = _QUOTA_STATE["quota"]
    if quota is None or newest_quota(quota, previous) is not quota:
        return
    if previous and newest_quota(previous, quota) is previous:
        # Equal event timestamps across files must not make the winner depend on poll order.
        if (stamp[1], path_key(path)) < (_QUOTA_STATE["source_stamp"][1], path_key(_QUOTA_STATE["source_path"])):
            return
    _QUOTA_STATE.update(quota=quota, source_path=path, source_stamp=stamp)
    _save_quota(quota, path, stamp)


def _save_quota(quota, path=None, stamp=None):
    # Call with _QUOTA_LOCK held. Keep the observation in memory if SQLite is unavailable.
    saved = _QUOTA_STATE["saved"]
    if quota == saved or newest_quota(quota, saved) is not quota:
        return
    _QUOTA_STATE["saved"] = quota
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") != "1":
        root = _QUOTA_STATE.get("root")
        account = root[2] if isinstance(root, tuple) and len(root) > 2 else None
        _QUOTA_STATE["save_pending"] = (quota, path, stamp, account)
        _flush_quota_snapshot()


def _flush_quota_snapshot():
    pending = _QUOTA_STATE["save_pending"]
    if pending is None or time.monotonic() < _QUOTA_STATE["save_after"]:
        return
    root = _QUOTA_STATE.get("root")
    if root is None or root != _quota_scope() or pending[3] != root[2]:
        # The account changed after this observation. Never attribute an old
        # account's sample (or an in-flight refresh) to the new account.
        _QUOTA_STATE.update(save_pending=None, save_after=0)
        return
    try:
        with routing.use_ledger(routing.shared_database()):
            _QUOTA_STATE["saved"] = quota_store.save_codex_quota_snapshot(
                pending[0], pending[1], pending[2], account_key=pending[3])
    except (OSError, sqlite3.Error, ValueError) as exc:
        _QUOTA_STATE["save_after"] = time.monotonic() + _QUOTA_SAVE_RETRY_SEC
        _LOG.warning("quota_snapshot_save_failed category=%s", type(exc).__name__)
    else:
        _QUOTA_STATE.update(save_pending=None, save_after=0)


async def _query_account_rate_limits():
    cli = model_catalog.executables.executable("codex")
    if not cli:
        raise ValueError("Codex CLI unavailable")
    command = model_catalog.executables.codex_command(cli)
    env = routing.codex_environment()
    async with model_catalog.native_requests(command, routing.ROOT, env) as request:
        return await request(2, "account/rateLimits/read", None)


async def account_rate_limits():
    """Return a normalized account snapshot from a bounded app-server request."""
    global _QUOTA_RPC_WARNED
    try:
        result = await asyncio.wait_for(_query_account_rate_limits(), model_catalog.TIMEOUT)
        by_id = result.get("rateLimitsByLimitId")
        codex = by_id.get("codex") if isinstance(by_id, dict) else None
        for limits in (codex, result.get("rateLimits")):
            if not isinstance(limits, dict):
                continue
            normalized = dict(limit_id=limits.get("limitId", "codex"), plan_type=limits.get("planType"))
            for name in ("primary", "secondary"):
                if isinstance(window := limits.get(name), dict):
                    normalized[name] = dict(used_percent=window.get("usedPercent"),
                                            window_minutes=window.get("windowDurationMins"),
                                            resets_at=window.get("resetsAt"))
            if quota := parse_rate_limits(normalized, datetime.now(timezone.utc).isoformat()):
                return quota
        raise ValueError("No usable rate limit windows")
    except Exception as exc:
        with _QUOTA_LOCK:
            if not _QUOTA_RPC_WARNED:
                _QUOTA_RPC_WARNED = True
                _LOG.warning("quota_refresh_failed category=%s", type(exc).__name__)
        return None


def _refresh_account_quota(root, scope=None):
    if scope is not None:
        # ThreadPool workers do not inherit ContextVars; bind the request
        # scope explicitly before touching the quota store.
        with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
            return _refresh_account_quota(root)
    with _QUOTA_LOCK:
        if root != _QUOTA_STATE["root"] or root != _quota_scope():
            return
        if _quota_is_fresh(_QUOTA_STATE["quota"], routing.now_ms()):
            _QUOTA_STATE["rpc_pending"] = False
            return
    quota = asyncio.run(account_rate_limits())
    with _QUOTA_LOCK:
        if root == _QUOTA_STATE["root"] and root == _quota_scope():
            _QUOTA_STATE.update(rpc_pending=False, rpc_after=time.monotonic() + _QUOTA_RPC_RETRY_SEC)
            if quota and not _quota_is_fresh(_QUOTA_STATE["quota"], routing.now_ms()):
                _QUOTA_STATE["rpc_quota"] = quota
                _save_quota(quota)


def remember_codex_quota(quota, path, stamp):
    with _QUOTA_LOCK:
        _quota_root()
        if stamp is not None and run_models.signature(path) == stamp:
            _commit_quota(quota, path, stamp)


def _consider_quota(path, root):
    stamp = run_models.signature(path)
    if stamp is None:
        with _QUOTA_LOCK:
            if root == _quota_root() and run_models.signature(path) is None:
                _QUOTA_FILE_CACHE.pop(path_key(path), None)
        return
    quota = _read_rollout_quota(path, stamp, root)
    if quota is not None:
        with _QUOTA_LOCK:
            if root == _quota_root() and run_models.signature(path) == stamp:
                _commit_quota(quota, path, stamp)


def _recent_quota_candidates(limit=_QUOTA_CANDIDATE_LIMIT):
    indexed = {}
    recent = {}

    def add_candidate(candidates, raw_path):
        path = existing_rollout(pathlib.Path(clean_path(raw_path)))
        stamp = run_models.signature(path)
        if stamp is not None:
            candidates[path_key(path)] = (stamp[1], path)

    state_db = state_database()
    if state_db.is_file():
        try:
            with closing(sqlite3.connect(_sqlite_ro_uri(state_db), uri=True, timeout=0.1)) as con:
                rows = con.execute(
                    "SELECT rollout_path FROM threads WHERE rollout_path IS NOT NULL AND rollout_path != '' "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            for (path,) in rows:
                add_candidate(indexed, path)
        except sqlite3.Error:
            pass

    def date_dirs(directory, digits):
        return sorted((p for p in directory.iterdir()
                       if len(p.name) == digits and p.name.isdigit() and p.is_dir()), reverse=True)

    if scoped_sessions_dir().is_dir():
        try:
            days = (day for year in date_dirs(scoped_sessions_dir(), 4) for month in date_dirs(year, 2)
                    for day in date_dirs(month, 2))
            for directory in (*islice(days, 3), scoped_sessions_dir()):
                for path in directory.glob("rollout-*.jsonl*"):
                    if path.suffix == ".jsonl" or path.name.endswith(".jsonl.zst"):
                        add_candidate(recent, path)
        except OSError:
            pass
    # Cap the directory scan independently so indexed rollouts from older dates are retained.
    merged = {path_key(path): (mtime, path)
              for mtime, path in sorted(recent.values(), reverse=True)[:limit]}
    merged.update(indexed)
    return [path for _, path in sorted(merged.values(), reverse=True)]


def _scan_rollout_quota(extra_paths=(), *, force_scan=False):
    with _QUOTA_LOCK:
        root = _quota_root()
        source = _QUOTA_STATE["source_path"]
        source_stamp = _QUOTA_STATE["source_stamp"]

    fallback = []
    if source is not None:
        path = existing_rollout(source)
        stamp = run_models.signature(path)
        source_key = path_key(source)
        replaced = path_key(path) != source_key
        if replaced or stamp != source_stamp:
            quota = _read_rollout_quota(path, stamp, root) if stamp is not None else None
            with _QUOTA_LOCK:
                if (root == _quota_root() and
                        (_QUOTA_STATE["source_path"], _QUOTA_STATE["source_stamp"]) == (source, source_stamp) and
                        run_models.signature(path) == stamp):
                    previous = _QUOTA_STATE["quota"]
                    if stamp is None or replaced:
                        _QUOTA_FILE_CACHE.pop(source_key, None)
                    _QUOTA_STATE.update(quota=None, source_path=None, source_stamp=None)
                    if quota:
                        _commit_quota(quota, path, stamp)
                    if newest_quota(quota, previous) is previous:
                        _QUOTA_STATE["scanned_at"] = None
                        # The file cache bounds recovery. Try its newest observations first.
                        fallback = [pathlib.Path(key) for key, cached in
                                    sorted(_QUOTA_FILE_CACHE.items(), key=lambda item: item[1].stamp[1], reverse=True)
                                    if cached.quota]

    paths = dict.fromkeys(existing_rollout(pathlib.Path(clean_path(raw)))
                          for raw in (*extra_paths, *fallback) if raw)
    for path in paths:
        _consider_quota(path, root)

    now = time.monotonic()
    scan = None
    while True:
        with _QUOTA_LOCK:
            if root != _quota_root():
                break
            active = _QUOTA_STATE["scan"]
            last = _QUOTA_STATE["scanned_at"]
            if active is None:
                if force_scan or last is None or now - last >= _QUOTA_SCAN_INTERVAL_SEC:
                    scan = threading.Event()
                    _QUOTA_STATE.update(scan=scan, scanned_at=time.monotonic())
                break
        if not force_scan:
            break
        active.wait()
    if scan is not None:
        try:
            for path in _recent_quota_candidates():
                if path not in paths:
                    _consider_quota(path, root)
        finally:
            with _QUOTA_LOCK:
                if _QUOTA_STATE["scan"] is scan:
                    _QUOTA_STATE["scan"] = None
                scan.set()
    return root


def latest_codex_quota(extra_paths=(), *, force_scan=False):
    root = _scan_rollout_quota(extra_paths, force_scan=force_scan)
    now = routing.now_ms()
    with _QUOTA_LOCK:
        if root != _quota_root():
            return None
        _flush_quota_snapshot()
        local, rpc, saved = (_QUOTA_STATE[key] for key in ("quota", "rpc_quota", "saved"))
        fresh_local = _quota_is_fresh(local, now)
        fresh_rpc = _quota_is_fresh(rpc, now)
        if (not (fresh_local or fresh_rpc or _QUOTA_STATE["rpc_pending"] or _QUOTA_STATE["scan"] is not None)
                and time.monotonic() >= _QUOTA_STATE["rpc_after"]
                and os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") != "1"):
            _QUOTA_STATE["rpc_pending"] = True
            bound = monitor_context.bound_scope()
            if bound is None:
                # Legacy unowned callers keep the original two-argument launch.
                _QUOTA_RPC_POOL.submit(_refresh_account_quota, root)
            else:
                _QUOTA_RPC_POOL.submit(_refresh_account_quota, root, bound)
        quota = newest_quota(local, rpc, saved)
        if quota:
            age_ms = max(0, now - quota["updated_ms"])
            historical = quota is not local and quota is not rpc
            return dict(quota, stale=historical or age_ms >= _QUOTA_FRESH_MS, age_ms=age_ms)


def _quota_is_fresh(quota, now):
    return quota is not None and now - quota["updated_ms"] < _QUOTA_FRESH_MS


def _quota_fingerprint(quota):
    # Age changes every poll. Only a new observation or a freshness transition affects the fingerprint.
    return {key: value for key, value in quota.items() if key != "age_ms"} if quota else None


def read_session_header(path):
    stamp = run_models.signature(path)
    if stamp is not None:
        return _session_header(path, stamp)


@lru_cache(maxsize=512)
def _session_header(path, stamp):
    try:
        with open_rollout(path) as f:
            line = f.readline()
        if not line:
            return None
        obj = json.loads(line)
        if obj.get("type") != "session_meta":
            return None
        pl = obj.get("payload") or {}
        return {
            "session_id": pl.get("id") or pl.get("session_id") or "",
            "source": pl.get("source") or "",
            "cwd": clean_path(pl.get("cwd") or ""),
            "created_at": obj.get("timestamp"),
        }
    except Exception:
        return None


@lru_cache(maxsize=128)
def find_unindexed_rollout(directory, session_id, time_window, owned=False):
    # Native rollout filenames end in the session ID. Cache lookups briefly so
    # polling a selected job without a native session only walks history once.
    if not re.fullmatch(r"[\w-]{1,128}", session_id):
        return None
    for path in directory.glob(f"*/*/*/rollout-*{session_id}.jsonl*"):
        if path.suffix == ".jsonl" or path.name.endswith(".jsonl.zst"):
            actual = existing_rollout(path)
            header = read_session_header(actual)
            if header and header["session_id"] == session_id and (header["source"] == "exec" or owned and header["source"] == "vscode"):
                return actual
    return None


def owned_rollouts(launches):
    paths = {}
    for launch in launches:
        sid = launch.get("registered_sid")
        if routing.is_identity(sid) and (sid not in paths or launch.get("native_rollout_path")):
            paths[sid] = launch.get("native_rollout_path")
    return paths


def collect_exec_threads(limit=30, include_session_ids=(), scan_sessions=True, *, focus_session_id="", owned=None):
    threads, _ = _collect_exec_threads(limit, include_session_ids, scan_sessions, focus_session_id=focus_session_id, owned=owned)
    return threads


_PROBE_HIDE_LOCK = threading.Lock()
_PROBE_HIDE_AT = 0.0
_PROBE_HIDE_INTERVAL_SEC = 60.0


def _add_project_count(counts, cwd, field):
    key, root, name, _ = _resolve_repo_identity(cwd)
    if not key:
        return
    item = counts.setdefault(key, {"key": key, "name": name or "", "root": root or "",
                                   "tasks": 0, "native_sessions": 0})
    item[field] += 1
    if name and name != "unknown":
        item["name"] = name


def project_index(*, scan_sessions=False):
    """Count tasks and native sessions per project from the complete index.

    The counts deliberately do not use the current page, so a project cannot be
    hidden just because its sessions fell outside the visible slice. The
    automatic probe cleanup only reads the state index; scanning session files
    would turn a quiet scoped poll into a global scan.
    """
    counts = {}
    with routing.connection() as db:
        if db is not None:
            try:
                for row in db.execute("SELECT cwd FROM jobs"):
                    _add_project_count(counts, row["cwd"], "tasks")
            except sqlite3.OperationalError:
                pass
    state_db = state_database()
    if state_db.is_file():
        try:
            with closing(sqlite3.connect(_sqlite_ro_uri(state_db), uri=True)) as con:
                for (cwd,) in con.execute("SELECT cwd FROM threads WHERE source='exec'"):
                    _add_project_count(counts, cwd, "native_sessions")
        except sqlite3.Error:
            pass
    elif scan_sessions:
        try:
            threads = collect_exec_threads(limit=-1, scan_sessions=True)
        except (OSError, sqlite3.Error):
            threads = []
        for thread in threads:
            _add_project_count(counts, thread.get("cwd"), "native_sessions")
    return counts


def _workspace_project_candidates():
    """Paths known to the DSH workspace registry even when they have no sessions."""
    try:
        registry = workspace_names.read_json(dsh_groups.home() / "storages/workspace.json")
        groups = registry.get("tables", {}).get("workspaces", {})
    except (OSError, ValueError):
        return []
    candidates = []
    for group in groups.values() if isinstance(groups, dict) else ():
        if not isinstance(group, dict) or not isinstance(group.get("path"), str):
            continue
        title = group.get("title") if isinstance(group.get("title"), str) else ""
        candidates.append((group["path"], title))
    return candidates


def auto_hide_empty_probe_projects(index=None):
    """Persistently hide codex-probe-* projects that contain nothing at all."""
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        return False
    if index is None and not state_database().is_file():
        # Without the native index, "no native sessions" cannot be confirmed.
        return False
    index = dict(project_index(scan_sessions=False) if index is None else index)
    # The registry knows about empty workspaces that never produced a session.
    for path, title in _workspace_project_candidates():
        key, root, name, _ = _resolve_repo_identity(path)
        if not key or path_key(path) != key:
            # Never hide a shared parent repository because of a nested probe workspace.
            continue
        item = index.setdefault(key, {"key": key, "name": name or "", "root": root or "",
                                      "tasks": 0, "native_sessions": 0})
        if title and title not in item.setdefault("candidate_names", []):
            item["candidate_names"].append(title)
    hidden = routing.hidden_project_keys()
    restored = routing.restored_project_keys()
    changed = False
    for key, item in sorted(index.items()):
        if key in hidden or key in restored or item.get("tasks") or item.get("native_sessions"):
            continue
        names = [item.get("name"), pathlib.Path(key).name, *item.get("candidate_names", [])]
        if not any(isinstance(name, str) and name.casefold().startswith("codex-probe-") for name in names):
            continue
        routing.hide_project(key, str(item.get("name") or pathlib.Path(key).name),
                             item.get("root") or "", source="auto")
        hidden.add(key)
        changed = True
    return changed


def maybe_auto_hide_empty_probe_projects():
    global _PROBE_HIDE_AT
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        return
    now = time.monotonic()
    with _PROBE_HIDE_LOCK:
        if now - _PROBE_HIDE_AT < _PROBE_HIDE_INTERVAL_SEC:
            return
        _PROBE_HIDE_AT = now
    try:
        auto_hide_empty_probe_projects()
    except (OSError, sqlite3.Error, ValueError):
        pass


def _hidden_project_keys():
    try:
        return routing.hidden_project_keys()
    except (OSError, sqlite3.Error, ValueError):
        return set()


def _visible_under_hide(session, hidden_ms, include_session_id=""):
    """Hiding a project only covers what already existed when it was hidden.

    A running session, the session the panel is focused on, and any turn that
    started after the hide stay visible. That keeps an active task reachable and
    lets new work bring the project back without a manual restore.
    """
    hide_ms = hidden_ms.get(session.get("project_key") or "")
    if hide_ms is None or session.get("session_id") == include_session_id:
        return True
    if session.get("status") == "running":
        return True
    latest = int(session.get("updated_ms") or 0)
    for turn in session.get("turns") or ():
        latest = max(latest, int(turn.get("started_ms") or 0))
    return latest > hide_ms


def project_snapshot():
    index = project_index(scan_sessions=True)
    hidden = routing.hidden_projects()
    for item in hidden:
        index.setdefault(item["key"], {"key": item["key"], "name": item.get("name") or "",
                                       "root": item.get("root") or "", "tasks": 0, "native_sessions": 0})
    return {"projects": sorted(index.values(), key=lambda item: (item.get("name") or "", item["key"])),
            "hidden": hidden}


def project_action(data):
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        raise ValueError(localize("当前面板处于只读验证模式"))
    action = data.get("action")
    key = data.get("key")
    if not isinstance(key, str) or not key.strip() or len(key) > 1024:
        raise ValueError(localize("缺少有效的项目标识"))
    if action == "hide":
        routing.hide_project(key.strip(), data.get("name", ""), data.get("root", ""), source="user")
    elif action == "restore":
        routing.restore_project(key.strip())
    elif action == "delete":
        # Project deletion used to cascade into native Codex/DSH history from a
        # paginated panel snapshot. Keep the reject stable for old pages: hiding
        # preserves the management intent without touching native data.
        return {"error": localize("项目删除已停用，请改用隐藏项目；原生会话请在各自宿主中管理。"),
                "code": "project_delete_disabled",
                "hint": localize("请使用「隐藏项目」隐藏整组，或逐个删除 Monitor 记录。")}
    else:
        raise ValueError(localize("无效的项目操作"))
    return project_snapshot()


def _collect_exec_threads(limit, include_session_ids, scan_sessions=True, *, db_lookahead=0, focus_session_id="", owned=None,
                          retry=True):
    if owned is None:
        launches = routing.native_launches("", "", limit)
        for sid in include_session_ids:
            launches.extend(routing.native_launches("", "", 1, session_id=sid))
        owned = owned_rollouts(launches)
    include_session_ids = set(include_session_ids)
    by_sid = {}
    latest_omitted_ms = float("-inf")

    state_db = state_database()
    if state_db.is_file():
        try:
            with closing(sqlite3.connect(_sqlite_ro_uri(state_db), uri=True)) as con:
                con.execute("BEGIN")  # Keep the index snapshot across the global and per-thread queries.
                query = """
                    SELECT id, rollout_path, cwd, created_at, updated_at, model, reasoning_effort, tokens_used, source
                    FROM threads
                """
                db_limit = limit + db_lookahead if limit >= 0 else -1
                rows = [] if not scan_sessions and not limit and not db_lookahead else con.execute(query + " WHERE source = 'exec' ORDER BY updated_at DESC LIMIT ?", (db_limit + 1 if db_limit >= 0 else -1,)).fetchall()
                if db_limit >= 0 and len(rows) > db_limit:
                    omitted_ms = to_epoch_ms(rows.pop()[4])
                    # SQLite's updated_at is stored in whole seconds.
                    latest_omitted_ms = omitted_ms + 999 if omitted_ms is not None else float("inf")
                if include_session_ids:
                    ids = tuple(include_session_ids)
                    for start in range(0, len(ids), 500):
                        batch = ids[start:start + 500]
                        placeholders = ",".join("?" for _ in batch)
                        rows += con.execute(query + f" WHERE source = 'exec' AND id IN ({placeholders})", batch).fetchall()
                # The global query stays exec-only. Query a desktop thread only by its owned ID.
                ids = tuple(owned)
                for start in range(0, len(ids), 500):
                    batch = ids[start:start+500]
                    placeholders = ",".join("?" for _ in batch)
                    rows += con.execute(query + f" WHERE source = 'vscode' AND id IN ({placeholders})", batch).fetchall()
            for r in rows:
                rp = str(existing_rollout(pathlib.Path(clean_path(r[1])))) if r[1] else ""
                hdr = None
                if rp:
                    hdr = read_session_header(pathlib.Path(rp))
                    if hdr and (hdr["session_id"] != r[0] or
                                not (hdr["source"] == "exec" or r[0] in owned and hdr["source"] == "vscode")):
                        continue
                    if (r[0] in owned or r[8] == "vscode") and not hdr:
                        continue
                stamp = run_models.signature(pathlib.Path(rp)) if rp else None
                mtime = stamp[1] / 1e9 if stamp else (r[4] or 0)
                by_sid[r[0]] = {
                    "session_id": r[0],
                    "rollout_path": rp,
                    "source": hdr["source"] if hdr else r[8],
                    "cwd": clean_path(r[2]),
                    "created_at": r[3],
                    "updated_at": mtime,
                    "model": r[5] or "",
                    "effort": r[6] or "",
                    "tokens_used": r[7] or 0,
                }
        except sqlite3.OperationalError as exc:
            # The last Codex writer may close its WAL as a panel poll opens it on Windows.
            if retry and str(exc) in ("disk I/O error", "database is locked"):
                time.sleep(.04)
                return _collect_exec_threads(limit, include_session_ids, scan_sessions, db_lookahead=db_lookahead,
                                             focus_session_id=focus_session_id, owned=owned, retry=False)
            if "no such table" not in str(exc) and "no such column" not in str(exc):
                raise

    # Scan recent sessions alongside the database; scan all dates when it is absent.
    now = datetime.now()
    if not scan_sessions:
        day_dirs = []
    elif state_db.is_file() and limit >= 0:
        day_dirs = [scoped_sessions_dir() / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}" for day in (now - timedelta(days=delta) for delta in range(3))]
    else:
        day_dirs = [p for p in scoped_sessions_dir().glob("*/*/*") if p.is_dir()]
    def discovered_files():
        for sid, registered_path in owned.items():
            path = existing_rollout(pathlib.Path(registered_path)) if registered_path else None
            if (path is None or not path.is_file()) and sid not in by_sid:
                path = find_unindexed_rollout(scoped_sessions_dir(), sid, int(time.monotonic() // 30), owned=True)
            if path:
                hdr = read_session_header(path)
                if hdr and hdr["session_id"] == sid:
                    yield path
        if not scan_sessions:
            for sid in sorted(include_session_ids - by_sid.keys() - owned.keys()):
                match = find_unindexed_rollout(scoped_sessions_dir(), sid, int(time.monotonic() // 30))
                if match:
                    yield match
        for directory in day_dirs:
            yield from rollout_files(directory)
        if focus_session_id and focus_session_id not in by_sid and state_db.is_file() and limit >= 0:
            match = find_unindexed_rollout(scoped_sessions_dir(), focus_session_id, int(time.monotonic() // 30))
            if match is not None:
                yield existing_rollout(match)

    for fp in discovered_files():
        try:
            st = fp.stat()
        except OSError:
            continue
        hdr = read_session_header(fp)
        if not hdr or not (hdr["source"] == "exec" or hdr["source"] == "vscode" and hdr["session_id"] in owned):
            continue
        sid = hdr["session_id"]
        if not sid:
            continue
        if sid in by_sid:
            by_sid[sid]["updated_at"] = max(by_sid[sid]["updated_at"], st.st_mtime)
            if not by_sid[sid]["rollout_path"]:
                by_sid[sid]["rollout_path"] = str(fp)
        else:
            by_sid[sid] = {
                "session_id": sid,
                "rollout_path": str(fp),
                "source": hdr["source"],
                "cwd": hdr["cwd"],
                "created_at": hdr["created_at"],
                "updated_at": st.st_mtime,
                "model": "",
                "effort": "",
                "tokens_used": 0,
            }

    ordered = sorted(by_sid.values(), key=lambda x: float(x.get("updated_at") or 0), reverse=True)
    if limit < 0:
        return ordered, latest_omitted_ms
    overflow = ordered[limit:]
    first_omitted = next((th for th in overflow if th["session_id"] not in include_session_ids), None)
    if first_omitted is not None:
        omitted_ms = to_epoch_ms(first_omitted["updated_at"])
        latest_omitted_ms = max(latest_omitted_ms, omitted_ms if omitted_ms is not None else float("inf"))
    return ordered[:limit] + [th for th in overflow if th["session_id"] in include_session_ids], latest_omitted_ms


def recover_launchers():
    conversation_delete.recover_launcher_cleanup(scoped_dispatch_log())
    rows = dispatch_log.running(scoped_dispatch_log())
    if not rows:
        return
    historical = {}
    old = [row for row in rows if not row.get("run_token") and row.get("dispatch_id")]
    if old:
        with routing.connection() as db:
            if db is not None:
                for row in old:
                    job = db.execute("SELECT status FROM jobs WHERE id=? AND executor='codex'",
                                     (row["dispatch_id"],)).fetchone()
                    if job and job["status"] in ("aborted", "completed", "failed"):
                        historical[dispatch_log.record_key(row)] = job["status"]
    dispatch_log.recover(scoped_dispatch_log(), historical=historical)


def load_dispatches():
    return dispatch_workspace.load_codex_dispatches(scoped_dispatch_log())


def _dispatch_log_stat():
    try:
        st = scoped_dispatch_log().stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def format_cmd(item):
    parsed = item.get("parsed_cmd")
    if isinstance(parsed, list) and parsed:
        parts = [p.get("cmd", "") for p in parsed if isinstance(p, dict) and p.get("cmd")]
        if parts:
            return " && ".join(parts)
    cmd = item.get("command")
    if isinstance(cmd, list):
        if len(cmd) >= 3 and cmd[1] in ("-Command", "-c"):
            return str(cmd[2])
        return " ".join(str(x) for x in cmd)
    return str(cmd or "")


def rollout_lines(stream, summary_only):
    for raw in stream:
        line = raw.decode("utf-8", errors="replace")
        if not summary_only or any(marker in line for marker in (
                '"turn_context"', '"task_started"', '"task_complete"', '"turn_aborted"',
                '"thread_settings_applied"', '"UserMessage"', '"AgentMessage"', '"session_meta"',
                '"user_message"', '"agent_message"', '"message"', '"token_count"',
                '"compacted"', '"context_compacted"', '"ContextCompaction"', '"contextCompaction"')):
            yield line


class _ParseCheckpoint(NamedTuple):
    offset: int
    head: bytes
    tail: bytes
    state: bytes


class _CachedRollout(NamedTuple):
    stamp: tuple
    data: bytes
    checkpoint: _ParseCheckpoint | None
    preview: bytes | None

    def size(self):
        point = self.checkpoint
        return len(self.data) + len(self.preview or b"") + (len(point.state) + len(point.head) + len(point.tail) if point else 0)


def _boundary(stream, offset):
    # Keep bounded samples of both ends; a truncated/replaced file must start over.
    length = min(512, offset)
    stream.seek(0)
    head = stream.read(length)
    stream.seek(offset - length)
    return head, stream.read(length)


# Cache compact immutable JSON. Panel assembly annotates/mutates turns, so each
# caller needs its own copy. Bound both the bytes and the number of small keys.
_rollout_cache = OrderedDict()
_rollout_cache_size = 0
_rollout_cache_lock = threading.Lock()


class RolloutTurns(list):
    """Turn records with session-level quota, even if the file has zero turns."""
    def __init__(self, turns=(), quota=None):
        super().__init__(turns)
        self.quota = quota
        self.quota_source = None
        self.preview = False


# Share identical reads across panels without holding the cache lock during I/O.
_parse_locks = [threading.Lock() for _ in range(32)]


def parse_rollout(path_str, *, summary_only=False, preview=False):
    path = existing_rollout(pathlib.Path(path_str))
    key = (path, summary_only, active_language())
    with _parse_locks[hash(key) % len(_parse_locks)]:
        return _read_cached_rollout(path, key, summary_only, preview)


def _read_cached_rollout(path, key, summary_only, preview):
    global _rollout_cache_size
    try:
        st = path.stat()
    except OSError:
        return RolloutTurns()
    stamp = (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)
    with _rollout_cache_lock:
        cached = _rollout_cache.get(key)
        if cached and cached.stamp == stamp:
            _rollout_cache.move_to_end(key)
    if cached and cached.stamp == stamp:
        light = cached.preview if preview else None
        turns = RolloutTurns(*json.loads(light or cached.data))
        turns.preview = bool(light)
    else:
        point = cached.checkpoint if (cached and st.st_ino and stamp[2:] == cached.stamp[2:]
                                      and stamp[0] > cached.stamp[0]) else None
        try:
            with open_rollout(path, binary=True) as stream:
                reusable = path.suffix == ".jsonl" and bool(st.st_ino)
                if point and _boundary(stream, point.offset) == (point.head, point.tail):
                    stream.seek(point.offset)
                else:
                    point = None
                    if reusable:
                        stream.seek(0)
                turns = _parse_rollout(path, stream, summary_only=summary_only, checkpoint=point, reusable=reusable)
        except (OSError, EOFError, getattr(run_models.zstd, "ZstdError", OSError)):
            return RolloutTurns()
        if (turns or turns.quota) and run_models.signature(path) == stamp[:2]:
            encoded = json.dumps([turns, turns.quota], ensure_ascii=True, separators=(",", ":")).encode("ascii")
            if len(encoded) <= 2 * 1024 * 1024:
                light = None
                if not summary_only and len(encoded) >= 16_384 and all(t["status"] != "running" for t in turns):
                    # Preserve event identities, counts, times and command phases for
                    # merging launcher/worker records; omit large unopened log bodies.
                    records, quota = json.loads(encoded)
                    for record in records:
                        for event in record["events"]:
                            if "output" in event:
                                event["output"] = ""
                            for change in event.get("changes", ()):
                                change["diff"] = ""
                    projected = json.dumps([records, quota], separators=(",", ":")).encode("ascii")
                    if len(projected) < len(encoded) * .8:
                        light = projected
                entry = _CachedRollout(stamp, encoded, turns.checkpoint, light)
                with _rollout_cache_lock:
                    previous = _rollout_cache.pop(key, None)
                    _rollout_cache_size += entry.size() - (previous.size() if previous else 0)
                    _rollout_cache[key] = entry
                    while len(_rollout_cache) > 128 or _rollout_cache_size > 12 * 1024 * 1024:
                        _rollout_cache_size -= _rollout_cache.popitem(last=False)[1].size()
        del turns.checkpoint
    turns.quota_source = (path, stamp[:2])
    return turns


def _parse_rollout(path_str, stream, *, summary_only=False, checkpoint=None, reusable=False):
    turns = RolloutTurns()
    current = None
    thread_model = context_model = last_effort = last_cwd = ""
    next_tier = None
    paginated = anonymous_turn = False
    shell_calls = {}
    raw_messages = {}
    if checkpoint:
        (records, turns.quota, thread_model, context_model, last_effort, last_cwd, next_tier,
         paginated, anonymous_turn, shell_calls, raw_messages) = json.loads(checkpoint.state)
        turns.extend(records)
        current = turns[-1] if turns else None

    def ensure_turn(turn_id, ts, *, new=False):
        nonlocal current, next_tier, context_model, anonymous_turn
        if (turn_id and anonymous_turn and current["status"] == "running"
                and not (current["prompt"] or current["final_message"] or current["events"])):
            # The raw user input can precede the first record bearing the real ID.
            messages = raw_messages.pop(current["turn_id"], None)
            if messages:
                raw_messages[turn_id] = messages
            current["turn_id"] = turn_id
            anonymous_turn = False
        if current is None or new or (turn_id and current.get("turn_id") != turn_id):
            if current and current["status"] == "running":
                # Old rollouts can omit task_complete. A later user turn proves
                # the previous turn ended, but does not record its outcome.
                current["status"] = "unverified"
            anonymous_turn = not turn_id
            current = {
                "turn_id": turn_id or f"turn-{len(turns) + 1}",
                "started_at": ts,
                "ended_at": None,
                "status": "running",
                "model": thread_model,
                "effort": last_effort,
                "cwd": last_cwd,
                "prompt": "",
                "final_message": "",
                "events": [],
                "files": [],
                "cmd_count": 0,
                "tokens": None,
            }
            if next_tier:
                current["service_tier"] = next_tier
                next_tier = None
            context_model = ""
            turns.append(current)
        return current

    for raw in rollout_lines(stream, summary_only):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if not isinstance(obj, dict) or not isinstance(obj.get("payload"), dict):
            continue
        t = obj.get("type")
        ts = obj.get("timestamp")
        pl = obj["payload"]

        if t == "compacted":
            if current:
                codex_context.compaction(current, "replaced", to_epoch_ms(ts))
            continue

        if t == "session_meta":
            paginated = pl.get("history_mode") == "paginated"
            continue

        # Early Codex releases had no turn_id, and often did not persist
        # task_started/task_complete. Context and agent messages can repeat inside
        # one turn. A subsequent genuine user input starts the next one.
        if not paginated and t == "event_msg" and pl.get("type") == "user_message":
            text = pl.get("message")
            if (pl.get("kind") in ("environment_context", "user_instructions")
                    or not isinstance(text, str) or is_user_context(text)):
                continue
            if anonymous_turn and not pl.get("turn_id") and current["prompt"]:
                ensure_turn(None, ts, new=True)

        # Legacy files store raw tool calls and their outputs separately. The newer
        # paginated format includes those records too, alongside authoritative items.
        raw_shell = t == "response_item" and pl.get("type") in ("function_call", "local_shell_call", "function_call_output")
        if not paginated and t in ("response_item", "event_msg"):
            if t == "response_item" and pl.get("type") == "message":
                role = pl.get("role")
                if role in ("user", "assistant") and pl.get("phase") != "commentary":
                    text = message_text(pl)
                    if role == "user" and text and not is_user_context(text):
                        previous = raw_messages.get(current["turn_id"], {}) if current else {}
                        boundary = anonymous_turn and (
                            current["status"] != "running" or current["final_message"] or previous.get("assistant"))
                        ensure_turn(None, ts, new=bool(boundary))
                    elif role == "user":
                        continue
                    if text and current:
                        messages = raw_messages.setdefault(current["turn_id"], {})
                        if role == "assistant" or role not in messages:
                            messages[role] = text
                continue
            event = legacy_item(t, pl, shell_calls, summary_only)
            if event is not None:
                t, pl = "event_msg", event

        if t == "turn_context":
            last_effort = pl.get("effort") or last_effort
            last_cwd = clean_path(pl.get("cwd") or last_cwd)
            tid = pl.get("turn_id")
            tr = ensure_turn(tid, ts, new=anonymous_turn and not tid and current["status"] != "running")
            if isinstance(pl.get("model"), str) and pl["model"]:
                context_model = tr["model"] = pl["model"]
            if isinstance(pl.get("service_tier"), str):
                tr["service_tier"] = pl["service_tier"]
            tr["effort"] = last_effort
            tr["cwd"] = last_cwd

        elif t == "event_msg":
            sub = pl.get("type")
            if sub == "task_started":
                tid = (pl.get("turn_attribution") or {}).get("turn_id") or pl.get("turn_id")
                tr = ensure_turn(tid, ts, new=anonymous_turn and not tid and
                                 (current["status"] != "running" or bool(current["prompt"] and current["final_message"])))
                tr["started_at"] = ts
                codex_context.record_usage(tr, None, pl.get("model_context_window"), to_epoch_ms(ts))
            elif sub == "context_compacted" and current:
                codex_context.compaction(current, "legacy", to_epoch_ms(ts))
            elif sub == "thread_settings_applied":
                ts_obj = pl.get("thread_settings") or {}
                model = ts_obj.get("model")
                if isinstance(model, str) and model:
                    thread_model = model
                last_effort = ts_obj.get("reasoning_effort") or last_effort
                tier = ts_obj.get("service_tier")
                if isinstance(tier, str):
                    if current and current["status"] == "running":
                        current["service_tier"] = tier
                    else:
                        next_tier = tier
                if current and current["status"] == "running":
                    if not context_model:
                        current["model"] = thread_model
                    current["effort"] = last_effort
            elif sub in ("item_started", "item_completed"):
                item = pl.get("item") or {}
                if item.get("type") in ("ContextCompaction", "contextCompaction"):
                    if current and (not pl.get("turn_id") or pl.get("turn_id") == current["turn_id"]):
                        codex_context.compaction(current, "started" if sub == "item_started" else "completed",
                                                 to_epoch_ms(ts), item.get("id"))
                    continue
                if sub == "item_started" and (item.get("type") != "CommandExecution" or not item.get("id")):
                    continue
                tr = ensure_turn(pl.get("turn_id"), ts)
                itype = item.get("type")
                if itype == "UserMessage":
                    full = message_text(item)
                    if full and not tr["prompt"]:
                        tr["prompt"] = strip_discipline_footer(full)
                elif itype == "AgentMessage":
                    msg = message_text(item)
                    if msg:
                        if item.get("phase") == "commentary":
                            if summary_only:
                                continue
                            tr["events"].append({
                                "kind": "commentary",
                                "started_ms": to_epoch_ms(ts),
                                "ts": fmt_ts(ts),
                                "text": msg,
                            })
                        else:
                            tr["final_message"] = msg
                elif itype == "CommandExecution":
                    cmd_str = format_cmd(item)
                    dur_obj = item.get("duration") or {}
                    dur_s = None
                    if isinstance(dur_obj, dict) and "secs" in dur_obj:
                        dur_s = round(dur_obj.get("secs", 0) + dur_obj.get("nanos", 0) / 1e9, 2)
                    out = str(item.get("aggregated_output") or "")
                    if len(out) > 4000:
                        out = out[:4000] + "\n... (truncated)"
                    call_id = item.get("id")
                    command = next((e for e in reversed(tr["events"]) if call_id and e.get("call_id") == call_id), None)
                    if raw_shell and command and command.get("phase") != "waiting":
                        continue  # An exec_command_end already supplied the exit status and output.
                    if command is None:
                        command = dict(kind="command", call_id=call_id, is_shell=True, ts=fmt_ts(ts),
                                       started_ms=pl.get("started_at_ms") or to_epoch_ms(ts), cmd=cmd_str)
                        tr["events"].append(command)
                        tr["cmd_count"] += 1
                    code = item.get("exit_code")
                    status = str(item.get("status", "")).lower()
                    phase = ("waiting" if sub == "item_started" else
                             "interrupted" if status in ("cancelled", "interrupted", "aborted") else
                             "error" if status in ("failed", "declined") or code not in (0, None) else "returned")
                    command.update(phase=phase, exit_code=code, duration_s=dur_s, output=out)
                elif itype == "FileChange":
                    if item.get("status") in ("failed", "declined") or item.get("success") is False:
                        reason = localize("文件补丁被拒绝") if item.get("status") == "declined" else localize("文件补丁执行失败")
                        detail = str(item.get("stderr") or "").strip()[:4000]
                        tr["events"].append(dict(kind="commentary", started_ms=to_epoch_ms(ts), ts=fmt_ts(ts),
                                                 text=reason + ("\n" + detail if detail else "")))
                        continue
                    changes = item.get("changes") or {}
                    file_items = []
                    for fpath, meta in changes.items():
                        cpath = clean_path(fpath)
                        kind = meta.get("type", "edit") if isinstance(meta, dict) else "edit"
                        diff = ""
                        move_path = clean_path(meta["move_path"]) if isinstance(meta, dict) and meta.get("move_path") else ""
                        if move_path:
                            kind = "rename"
                        if isinstance(meta, dict):
                            if meta.get("unified_diff"):
                                diff = str(meta["unified_diff"])
                            elif meta.get("content"):
                                raw_lines = str(meta["content"]).splitlines()
                                marker = "-" if kind == "delete" else "+"
                                diff = "\n".join(marker + ln for ln in raw_lines[:180])
                                if len(raw_lines) > 180:
                                    diff += f"\n... (+{len(raw_lines) - 180} more lines)"
                        if len(diff) > 10000:
                            diff = diff[:10000] + "\n... (truncated)"
                        file = {"path": cpath, "kind": kind}
                        if move_path:
                            file["move_path"] = move_path
                        file_items.append(dict(file, diff=diff))
                        existing = next((x for x in tr["files"] if path_key(x["path"]) == path_key(cpath)
                                         and path_key(x.get("move_path", "")) == path_key(move_path)), None)
                        if existing is None:
                            tr["files"].append(file)
                        elif kind == "delete":
                            existing["kind"] = "delete"
                        elif existing["kind"] != "add":
                            existing["kind"] = kind
                    if file_items:
                        tr["events"].append({
                            "kind": "file_change",
                            "started_ms": to_epoch_ms(ts),
                            "ts": fmt_ts(ts),
                            "changes": file_items,
                        })
            elif sub == "token_count":
                turns.quota = newest_quota(parse_rate_limits(pl.get("rate_limits"), ts), turns.quota)
                info = pl.get("info") or {}
                usage = info.get("last_token_usage") or info.get("total_token_usage") or {}
                if current and usage:
                    inp = usage.get("input_tokens", 0) or 0
                    cached = usage.get("cached_input_tokens", 0) or 0
                    out = usage.get("output_tokens", 0) or 0
                    reas = usage.get("reasoning_output_tokens", 0) or 0
                    tot = usage.get("total_tokens")
                    if tot is None and type(usage.get("input_tokens")) is int and type(out) is int:
                        tot = inp + out
                    if info.get("last_token_usage"):
                        codex_context.record_usage(current, tot, info.get("model_context_window"), to_epoch_ms(ts))
                    current["tokens"] = {
                        "scope": "request" if info.get("last_token_usage") else "session",
                        "input": inp,
                        "cached": cached,
                        "output": out,
                        "reasoning": reas,
                        "total": tot if tot is not None else inp + out,
                    }
            elif sub in ("task_complete", "turn_aborted"):
                tid = (pl.get("turn_attribution") or {}).get("turn_id") or pl.get("turn_id")
                tr = ensure_turn(tid, ts)
                tr["ended_at"] = ts
                if sub == "turn_aborted" or pl.get("status") == "aborted":
                    tr["status"] = "aborted"
                elif tr["status"] != "aborted":
                    if pl.get("error") or pl.get("status") in ("error", "failed"):
                        tr["status"] = "failed"
                    elif tr["status"] == "running":
                        tr["status"] = "completed"
                if pl.get("last_agent_message"):
                    tr["final_message"] = pl["last_agent_message"]

    # Capture the parser before applying display fallbacks (such as incomplete
    # command status). A later append can still complete that command or turn.
    turns.checkpoint = None
    if reusable:
        offset = stream.tell()
        head, tail = _boundary(stream, offset)
        if tail.endswith(b"\n"):
            raw_state = json.dumps([turns, turns.quota, thread_model, context_model, last_effort,
                                    last_cwd, next_tier, paginated, anonymous_turn, shell_calls, raw_messages],
                                   separators=(",", ":")).encode("ascii")
            if len(raw_state) <= 2 * 1024 * 1024:
                turns.checkpoint = _ParseCheckpoint(offset, head, tail, raw_state)
        else:
            # Display a valid last record without a newline as before. Resume
            # from the previous complete boundary if the writer adds more bytes.
            turns.checkpoint = checkpoint

    for tr in turns:
        messages = raw_messages.get(tr["turn_id"], {})
        if not tr["prompt"] and messages.get("user"):
            tr["prompt"] = strip_discipline_footer(messages["user"])
        if not tr["final_message"] and messages.get("assistant"):
            tr["final_message"] = messages["assistant"]
        if tr["status"] != "running":
            for event in tr["events"]:
                if event.get("phase") == "waiting":
                    event["phase"] = "interrupted"
        s_dt = parse_dt(tr["started_at"])
        e_dt = parse_dt(tr["ended_at"])
        tr["duration_s"] = round((e_dt - s_dt).total_seconds(), 1) if (s_dt and e_dt) else None
        tr["started_ms"] = to_epoch_ms(tr["started_at"])
        tr["started_fmt"] = fmt_ts(tr["started_at"])
        tr["ended_fmt"] = fmt_ts(tr["ended_at"])
    return turns


def dispatch_windows(dispatches, sessions):
    """Include older and out-of-page dispatches when several runs share one native session."""
    windows = {}
    for dispatch in dispatches:
        did, sid = dispatch.get("dispatch_id"), dispatch.get("session_id")
        if sid not in sessions:
            continue
        session_windows = windows.setdefault(sid, {})
        started = to_epoch_ms(dispatch.get("started_at"))
        ended = to_epoch_ms(dispatch.get("ended_at"))
        if did and started and (ended is not None or dispatch.get("status") == "running"):
            session_windows[did] = (started, ended, strip_discipline_footer(dispatch.get("prompt_preview") or ""))
    active_job_sessions = set()
    last_job_end = {}
    if sessions:
        with routing.connection() as db:
            if db is not None:
                registered = "nullif(native_session_id,'')," if db.execute("PRAGMA user_version").fetchone()[0] >= 9 else ""
                rows = db.execute(f"""SELECT id,started,CASE WHEN status!='running' THEN updated END,substr(prompt,1,4000),
                    coalesce({registered}nullif(json_extract(trace,'$.session_id'),''),nullif(json_extract(trace,'$.resume_session_id'),''),resume) AS sid
                    FROM jobs WHERE executor='codex' AND started IS NOT NULL AND sid IN (SELECT value FROM json_each(?))""",
                    (json.dumps(list(sessions)),))
                for did, started, ended, prompt, sid in rows:
                    windows.setdefault(sid, {})[did] = (started, ended, strip_discipline_footer(prompt))
                    if ended is None:
                        active_job_sessions.add(sid)
                    else:
                        last_job_end[sid] = max(last_job_end.get(sid, 0), ended)
    return windows, active_job_sessions, last_job_end


def matches_preview(prompt, preview):
    return prompt == preview or len(preview) == 4000 and prompt.startswith(preview)


def match_launcher_turn(turns, dispatch, started_ms, claimed, windows, *, completed, scoped):
    """A successful exit belongs to one turn, even when the native session was resumed."""
    sid = dispatch.get("session_id")
    did = dispatch.get("dispatch_id")
    if dispatch.get("native_turn_id"):
        return next((t for t in turns if t["turn_id"] == dispatch["native_turn_id"]), None)
    own_window = windows.get(did)
    if not started_ms and not completed and not windows:
        return turns[-1] if turns else None
    preview = strip_discipline_footer(dispatch.get("prompt_preview") or "")
    end_ms = to_epoch_ms(dispatch.get("ended_at")) if completed else None
    if completed and not (started_ms or preview):
        return None
    candidates = []
    for turn in turns:
        native_start = turn["started_ms"]
        if native_start is None or (sid, turn["turn_id"]) in claimed:
            continue
        if own_window and (native_start < own_window[0] or (own_window[1] is not None and native_start > own_window[1])):
            continue
        if started_ms and (native_start < started_ms - 5000 or (to_epoch_ms(turn["ended_at"]) or started_ms) < started_ms):
            continue
        if end_ms is not None:
            if native_start > end_ms:
                continue
        elif started_ms and native_start - started_ms >= 120_000:
            continue
        candidates.append(turn)
    if preview:
        exact = [t for t in candidates if matches_preview(t["prompt"], preview)]
        if exact or scoped:
            candidates = exact
        elif completed or dispatch.get("from_job"):
            candidates = [t for t in candidates if started_ms and not t["prompt"]]
    if completed or dispatch.get("from_job"):
        turn = candidates[0] if len(candidates) == 1 else None
    else:
        turn = min(candidates, key=lambda t: (abs(t["started_ms"] - started_ms), t["started_ms"] < started_ms), default=None)
    if turn:
        stamp, prompt = turn["started_ms"], turn["prompt"]
        for other, (start, end, other_prompt) in windows.items():
            if other != did and start <= stamp and (end is None or stamp <= end):
                if not prompt or not other_prompt or matches_preview(prompt, other_prompt):
                    return None
    return turn


def dispatch_session_ids(dispatches, session_id, dispatch_id):
    ids = {session_id} if session_id else set()
    if dispatch_id:
        ids.add(dispatch_id)
        ids.update(d["session_id"] for d in dispatches if d.get("dispatch_id") == dispatch_id and d.get("session_id"))
    return ids


_state_reads = {}
_state_reads_lock = threading.Lock()

HISTORY_SCOPES = ("all", "current")


def history_scope_request(opts):
    """Validate the optional /api/state history scope and its conversation ID.

    A missing parameter keeps the historical all-history behaviour. ``current``
    must name a valid conversation so a panel never silently searches globally.
    """
    get = lambda key: opts.get(key, [""])[0]
    scope = get("history_scope")
    selected = opts.get("conversation_id", [None])[0]
    if scope in ("", None):
        return "all", selected
    if scope not in HISTORY_SCOPES:
        raise ValueError(localize("历史范围无效，请刷新面板后重试"))
    if scope == "current":
        if not selected:
            raise ValueError(localize("缺少当前对话，无法筛选历史"))
        try:
            selected = routing.identity(selected)
        except ValueError:
            raise ValueError(localize("当前对话无效，请刷新面板后重试")) from None
    return scope, selected


def build_state(limit=25, include_session_id="", include_dispatch_id="", *, conversation="", query="", selection=None,
                preview_history=False, include_hidden=False, scope=None):
    if scope is not None:
        with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
            return build_state(limit, include_session_id, include_dispatch_id, conversation=conversation,
                               query=query, selection=selection, preview_history=preview_history,
                               include_hidden=include_hidden)
    if selection is not None:
        return _build_state(limit, include_session_id, include_dispatch_id, conversation, query, selection, preview_history)
    key = (routing.database(), scoped_codex_home(),
           active_language(), limit, include_session_id, include_dispatch_id,
           conversation, query, preview_history, include_hidden)
    with _state_reads_lock:
        owner = key not in _state_reads
        if owner:
            _state_reads[key] = None
        else:
            future = _state_reads[key]
            if future is None:
                future = _state_reads[key] = Future()
    if not owner:
        return json.loads(future.result())
    try:
        state = _build_state(limit, include_session_id, include_dispatch_id, conversation, query,
                             preview_history=preview_history, include_hidden=include_hidden)
    except BaseException as exc:
        with _state_reads_lock:
            waiting = _state_reads.pop(key)
        if waiting is not None:
            waiting.set_exception(exc)
        raise
    with _state_reads_lock:
        waiting = _state_reads.pop(key)
    if waiting is not None:
        # Downstream callers decorate or trim their own snapshot.
        try:
            waiting.set_result(json.dumps(state, separators=(",", ":")))
        except Exception as exc:
            waiting.set_exception(exc)
            raise
    return state


def _build_state(limit, include_session_id, include_dispatch_id, conversation, query, selection=None,
                 preview_history=False, include_hidden=False):
    routing.reap_interrupted(conversation)
    recover_launchers()
    maybe_auto_hide_empty_probe_projects()
    query = query.strip().casefold()[:240]
    dispatch_stat = _dispatch_log_stat()
    dispatches = list(selection[2]) if selection is not None else load_dispatches()
    # The launcher JSON is a rolling buffer. Keep the durable native ID for older jobs.
    job_limit = -1 if query else max(limit, 1)
    recent = [] if selection is not None else routing.native_launches(conversation, "", job_limit)
    if include_dispatch_id and selection is None:
        recent += routing.native_launches(conversation, include_dispatch_id, 1)
    if include_session_id and selection is None:
        recent += routing.native_launches(conversation, "", 1, session_id=include_session_id)
    known = {d["dispatch_id"]: d for d in dispatches if d.get("dispatch_id")}
    for record in recent:
        if record["dispatch_id"] not in known:
            known[record["dispatch_id"]] = record
            dispatches.append(record)
        else:
            entry = known[record["dispatch_id"]]
            if record.get("registered_sid") or not entry.get("session_id"):
                entry["session_id"] = record["session_id"]
            if record.get("registered_sid"):
                entry["registered_sid"] = record["registered_sid"]
            if record.get("native_turn_id"):
                entry["native_turn_id"] = record["native_turn_id"]
    target_sids = dispatch_session_ids(dispatches, include_session_id, include_dispatch_id)
    legacy = legacy_dispatch.conversation_launches(conversation) if conversation else None
    if conversation:
        with routing.connection() as db:
            own_ids = {row[0] for row in db.execute("SELECT id FROM jobs WHERE conversation=?", (conversation,))} if db else set()
        own_ids.update(item.dispatch for item in legacy)
        target_sids.update(item.session for item in legacy if item.session)
        target_sids.update(d["session_id"] for d in dispatches if d.get("dispatch_id") in own_ids and d.get("session_id"))
    else:
        own_ids = set()
    if selection is not None:
        threads, latest_omitted_ms = selection[0], selection[3]
    else:
        native_limit = -1 if query else limit
        scoped = bool(conversation) and not any(not item.session for item in legacy)
        if scoped:
            native_limit = 0
        threads, latest_omitted_ms = _collect_exec_threads(native_limit, target_sids, scan_sessions=not scoped, db_lookahead=0 if scoped else 1,
                                                          focus_session_id=include_session_id, owned=owned_rollouts(recent))

    sessions = []
    by_sid = {}
    repo_identity = cache(_resolve_repo_identity)
    # Validate the current source before incorporating snapshots parsed for history.
    _scan_rollout_quota()

    desktop_sessions = set()
    desktop_jobs = {(d["session_id"], d["dispatch_id"]) for d in dispatches if d.get("registered_sid")}

    def add_rollout_sessions(rollout_threads):
        for th in rollout_threads:
            if th.get("source") == "vscode":
                desktop_sessions.add(th["session_id"])
            if query:
                turns = parse_rollout(th["rollout_path"], summary_only=True)
            elif preview_history and include_session_id and not include_dispatch_id and th["session_id"] != include_session_id:
                turns = parse_rollout(th["rollout_path"], preview=True)
            else:
                turns = parse_rollout(th["rollout_path"])
            if turns.quota and turns.quota_source:
                remember_codex_quota(turns.quota, *turns.quota_source)
            if not turns:
                continue
            for tr in turns:
                tr["dispatcher_model"] = ""

            model = turns[-1]["model"] if turns else th["model"] or "unknown"
            effort = th["effort"] or next((t["effort"] for t in reversed(turns) if t["effort"]), "")
            project_key, project_root, project, _ = repo_identity(th["cwd"])
            item = {
                "session_id": th["session_id"],
                "dispatch_ids": [],
                "direction": "ag_to_codex",
                "cwd": th["cwd"],
                "project": project,
                "project_key": project_key,
                "project_root": project_root,
                "model": model,
                "effort": effort,
                "updated_fmt": fmt_ts(th["updated_at"]),
                "updated_ms": to_epoch_ms(th["updated_at"]),
                "tokens_used": th["tokens_used"],
                "status": turns[-1]["status"],
                "turns": turns,
            }
            if turns.preview:
                item["history_preview"] = True
            sessions.append(item)
            by_sid[th["session_id"]] = item

    add_rollout_sessions(threads)
    if selection is None and _dispatch_log_stat() != dispatch_stat:
        previous_sids = {d.get("session_id") for d in dispatches}
        fresh = {d["dispatch_id"]: d for d in load_dispatches() if d.get("dispatch_id")}
        dispatches = list((known | fresh).values())
        published_sids = {d["session_id"] for d in dispatches if d.get("session_id")} - previous_sids
        target_sids = dispatch_session_ids(dispatches, include_session_id, include_dispatch_id)
        missing_sids = (target_sids | published_sids) - by_sid.keys()
        if missing_sids:
            if conversation:
                missing_sids.intersection_update(d["session_id"] for d in dispatches
                                                 if d.get("dispatch_id") in own_ids and d.get("session_id"))
            added_threads = collect_exec_threads(limit=0, include_session_ids=missing_sids, scan_sessions=not conversation,
                                                 owned=owned_rollouts(recent) if conversation else None)
            add_rollout_sessions(added_threads)
            threads.extend(added_threads)

    matched_turns = set()
    completed_launchers = []
    pending = []
    restored_projects = set()
    historical_results = {}

    def attach(session, turn, dispatch, status):
        dispatch_id = dispatch.get("dispatch_id") or ""
        turn["direction"] = "ag_to_codex"
        turn["dispatch_id"] = dispatch_id
        if dispatch.get("model"):
            turn["launch_codex_model"] = dispatch["model"]
        if dispatch.get("codex_speed") in routing.CODEX_SPEEDS:
            turn["codex_speed"] = dispatch["codex_speed"]
        turn["dispatcher_model"], turn["dispatcher_effort"] = run_models.split_model(
            dispatch.get("dispatcher_model"), dispatch.get("dispatcher_effort"))
        if dispatch_id and dispatch_id not in session["dispatch_ids"]:
            session["dispatch_ids"].append(dispatch_id)
        if status == "running" and dispatch.get("run_token") and dispatch_log.active(scoped_dispatch_log(), dispatch) is True:
            turn["cancel_token"] = dispatch["run_token"]
            turn["worker_running"] = True
        elif (status == "running" and not dispatch.get("run_token") and dispatch.get("session_id")
              and dispatch["session_id"] == session.get("session_id") and turn["status"] in ("completed", "failed", "aborted")):
            historical_results[dispatch_log.record_key(dispatch)] = turn["status"]
        if status in ("aborted", "failed"):
            if turn["status"] != "aborted":
                turn["status"] = status
            ended = dispatch.get("ended_at") or turn.get("ended_at")
            end_ms = to_epoch_ms(ended) or turn.get("last_event_ms") or turn.get("started_ms")
            routing.finish_turn(turn, end_ms, fmt_ts, ended_at=ended)

    dispatches.sort(key=lambda d: to_epoch_ms(d.get("started_at")) or 0, reverse=True)
    windows, active_sessions, last_job_end = dispatch_windows(dispatches, by_sid)
    for d in dispatches:
        status = d.get("status")
        try:
            if status != "aborted" and int(d.get("exit_code") or 0) != 0:
                status = "failed"
        except (TypeError, ValueError):
            pass
        sid = d.get("session_id") or ""
        d_ms = to_epoch_ms(d.get("started_at")) or 0
        session = by_sid.get(sid)
        if session:
            cwd = session["cwd"]
            root = clean_path(d.get("target_root"))
            if root and sid not in restored_projects and (not cwd or not pathlib.Path(cwd).exists()):
                key, project_root, project, is_git_repo = repo_identity(root)
                under_worktrees = pathlib.Path(path_key(cwd)).is_relative_to(path_key(scoped_codex_home() / "worktrees"))
                same_name = path_key(pathlib.Path(cwd).name) == path_key(pathlib.Path(root).name)
                if is_git_repo or not cwd or (key != session["project_key"] and (under_worktrees or same_name)):
                    session.update(project_key=key, project_root=project_root, project=project)
                    restored_projects.add(sid)
            rollout_turns = session["turns"]
            completed = status == "completed" and not d.get("from_job")
            turn = match_launcher_turn(rollout_turns, d, d_ms, matched_turns, windows.get(sid, {}),
                                       completed=completed, scoped=bool(conversation))
            if turn is not None and (sid, turn["turn_id"]) not in matched_turns:
                matched_turns.add((sid, turn["turn_id"]))
                attach(session, turn, d, status)
                if completed and turn["status"] in ("running", "unverified"):
                    completed_launchers.append((session, turn, d.get("ended_at")))
                session["status"] = rollout_turns[-1]["status"]
                continue
        if status in ("running", "failed", "aborted") and not d.get("from_job"):
            pending.append((d, status, sid, d_ms))

    # Before thread.started, require a unique new rollout with the dispatch's prompt and project.
    known_sids = {d.get("session_id") for d in dispatches if d.get("session_id")}
    pending_matches = {}
    match_counts = {}
    for index, (d, status, sid, d_ms) in enumerate(pending):
        root = clean_path(d.get("target_root"))
        preview = strip_discipline_footer(d.get("prompt_preview") or "")
        if sid or status != "running" or not (d_ms and root and preview):
            continue
        target_key = repo_identity(root)[0]
        candidates = []
        for session in sessions:
            turn = session["turns"][0]
            if (session["session_id"] not in known_sids and session["project_key"] == target_key
                    and 0 <= (turn["started_ms"] or 0) - d_ms < 120_000
                    and (turn["prompt"] == preview or (len(preview) == 4000 and turn["prompt"].startswith(preview)))):
                candidates.append(session)
                candidate_sid = session["session_id"]
                match_counts[candidate_sid] = match_counts.get(candidate_sid, 0) + 1
        if len(candidates) == 1 and latest_omitted_ms < d_ms:
            pending_matches[index] = candidates[0]

    for index, (d, status, sid, d_ms) in enumerate(pending):
        match = pending_matches.get(index)
        if match and match_counts[match["session_id"]] == 1:
            attach(match, match["turns"][0], d, status)
            continue
        session = by_sid.get(sid)
        cwd = clean_path(d.get("target_root", ""))
        dispatcher_model, dispatcher_effort = run_models.split_model(d.get("dispatcher_model"), d.get("dispatcher_effort"))
        turn = {
            "turn_id": "pending-" + d["dispatch_id"] if session and d.get("dispatch_id") else "pending",
            "dispatch_id": d.get("dispatch_id") or "",
            "started_ms": d_ms,
            "started_fmt": fmt_ts(d.get("started_at")),
            "ended_fmt": "-",
            "duration_s": None,
            "status": status,
            "model": "",
            "launch_codex_model": d.get("model") or None,
            "dispatcher_model": dispatcher_model,
            "dispatcher_effort": dispatcher_effort,
            "effort": d.get("effort") or "",
            "codex_speed": d.get("codex_speed"),
            "cwd": cwd,
            "prompt": strip_discipline_footer(d.get("prompt_preview") or ""),
            "final_message": "",
            "events": [{"kind": "commentary", "ts": fmt_ts(d.get("started_at")), "text": localize("任务已派发，等待 Codex 启动并写入事件流...")}] if status == "running" else [],
            "files": [],
            "cmd_count": 0,
            "tokens": None,
        }
        if status == "running" and d.get("run_token") and dispatch_log.lease_path(scoped_dispatch_log(), d):
            turn["cancel_token"] = d["run_token"]
        if d.get("ended_at") and status != "running":
            turn["ended_fmt"] = fmt_ts(d["ended_at"])
        if session:
            turns = session["turns"]
            turns.append(turn)
            turns.sort(key=lambda t: t.get("started_ms") or 0)
            attach(session, turn, d, status)
            if turns[-1] is turn and not (session["status"] == "aborted" and status == "running"):
                session.update(status=status, updated_fmt=turn["started_fmt"], updated_ms=d_ms)
            continue
        project_key, project_root, project, _ = repo_identity(cwd)
        session = {
            "session_id": sid or d.get("dispatch_id") or "pending",
            "dispatch_ids": [d["dispatch_id"]] if d.get("dispatch_id") else [],
            "direction": "ag_to_codex",
            "cwd": cwd,
            "project": project,
            "project_key": project_key,
            "project_root": project_root,
            "model": turn["model"],
            "effort": turn["effort"],
            "updated_fmt": turn["started_fmt"],
            "updated_ms": d_ms,
            "tokens_used": 0,
            "status": status,
            "turns": [turn],
        }
        sessions.insert(0, session)
        if sid:
            by_sid[sid] = session

    if historical_results:
        dispatch_log.recover(scoped_dispatch_log(), historical=historical_results)
    if conversation:
        legacy_dispatch.attach(sessions, legacy)
    requested = ([*selection[1], include_dispatch_id] if selection is not None else (include_session_id, include_dispatch_id))
    routing.merge_sessions(sessions, 0 if selection is not None else job_limit, requested, repo_identity, fmt_ts,
                           conversation, summary_only=bool(query), resolve_continuations=not query)
    # Native terminal events and durable job results take precedence over launcher exits.
    for session, turn, ended_at in completed_launchers:
        if turn["status"] not in ("running", "unverified"):
            continue
        turn["status"] = "completed"
        end_ms = to_epoch_ms(ended_at)
        routing.finish_turn(turn, end_ms, fmt_ts, ended_at=ended_at)
        if turn is session["turns"][-1]:
            session["status"] = "completed"
    if not conversation:
        legacy_dispatch.attach(sessions)
    old_running = {r.get("dispatch_id") for r in dispatches if r.get("status") == "running"
                   and not r.get("from_job") and not r.get("run_token")}
    if old_running:
        with routing.connection() as db:
            if db is not None:
                old_running.difference_update(row[0] for row in db.execute("SELECT id FROM jobs WHERE status='running'"))
    quiet_cutoff = routing.now_ms() - 15 * 60_000
    ended_launchers = {}
    for d in dispatches:
        sid = d.get("session_id")
        if d.get("status") == "running":
            if d.get("run_token") and dispatch_log.active(scoped_dispatch_log(), d) is True:
                active_sessions.add(sid)
        else:
            ended_launchers.setdefault(sid, []).append(d)
    visible_sessions = []
    for session in sessions:
        turns = session["turns"]
        sid = session["session_id"]
        for turn in turns:
            turn.setdefault("awaiting_user", False)
            turn.setdefault("pending_questions", [])
            turn.setdefault("latest_question_reply", None)
            turn.setdefault("can_continue", False)
            turn.setdefault("parent_dispatch_id", None)
            turn.setdefault("origin", "agent")
            latest = max(turn.get("last_event_ms") or 0, turn.get("started_ms") or 0, session.get("updated_ms") or 0)
            did = turn.get("dispatch_id")
            stale = did in old_running and latest < quiet_cutoff
            if (turn.get("status") == "running" and "started_at" in turn and did not in old_running
                    and not turn.get("worker_running")
                    and sid not in active_sessions):
                # A fresh independent local turn can start after a prior dispatch exits.
                # An ambiguous ended dispatch is evidence to stop the clock, never to claim the turn.
                start = turn.get("started_ms") or 0
                stale = (last_job_end.get(sid, -1) >= start or latest < quiet_cutoff or any(
                    (to_epoch_ms(d.get("ended_at")) or float("inf")) >= start
                    and (not d.get("prompt_preview") or not turn.get("prompt")
                         or matches_preview(turn["prompt"], strip_discipline_footer(d["prompt_preview"])))
                    for d in ended_launchers.get(sid, ())))
            if turn.get("status") == "running" and stale:
                turn["status"] = "unverified"
                routing.finish_turn(turn, None, fmt_ts)
                if turn is turns[-1]:
                    session["status"] = "unverified"
            turn["direction"] = ("ag_to_" + (turn.get("executor") or "codex")
                                 if turn.get("dispatch_id") or turn.get("conversation_id") else turn.get("direction", "local_codex"))
        if conversation or sid in desktop_sessions:
            owned = [t for t in turns if t.get("conversation_id") and (not conversation or t["conversation_id"] == conversation)
                     and (sid not in desktop_sessions or t.get("native_session_id") == sid or (sid, t.get("dispatch_id")) in desktop_jobs)]
            if not owned:
                continue
            last = owned[-1]
            if len(owned) != len(turns):
                cwd = last.get("cwd") or ""
                key, root, project, _ = repo_identity(cwd)
                stamp = to_epoch_ms(last.get("ended_at")) or last.get("last_event_ms") or last.get("started_ms")
                session.update(cwd=cwd, project_key=key, project_root=root, project=project,
                               tokens_used=0, model=last.get("model", ""), effort=last.get("effort", ""),
                               updated_ms=stamp, updated_fmt=fmt_ts(stamp))
                # Native cumulative usage may also include the removed turns.
                for t in owned:
                    if (t.get("tokens") or {}).get("scope") == "session":
                        t["tokens"] = None
            session.update(turns=owned, conversation_id=last["conversation_id"], status=last["status"],
                           dispatch_ids=[t["dispatch_id"] for t in owned if t.get("dispatch_id")])
        session["direction"] = session["turns"][-1]["direction"]
        session["model"] = next((t.get("model", "") for t in reversed(session["turns"]) if t.get("model")), "")
        visible_sessions.append(session)
    sessions = visible_sessions
    if query:
        workspace_names.apply_titles(sessions, sync=False)
        def matches(s):
            fields = [s.get(k) for k in ("session_id", "project", "display_title", "cwd", "model")]
            fields.extend(t.get(k) for t in s["turns"] for k in ("prompt", "final_message", "dispatch_id", "model", "launch_codex_model", "launch_agy_model"))
            return any(query in str(v).casefold() for v in fields if v)
        sessions = [s for s in sessions if matches(s)]
    hidden = routing.hidden_projects()
    if hidden:
        # Titles can rewrite DSH scratch project keys; resolve them before filtering
        # so a restored/hidden project maps to the same key on every rescan.
        workspace_names.apply_titles(sessions, sync=False)
        if not include_hidden:
            hidden_ms = {row["key"]: int(row.get("hidden_ms") or 0) for row in hidden}
            sessions = [s for s in sessions if _visible_under_hide(s, hidden_ms, include_session_id)]
    sessions.sort(key=lambda s: (s.get("status") == "running", int(s.get("updated_ms") or 0)), reverse=True)
    visible = sessions[:limit]
    for session in sessions[limit:]:
        if ((include_session_id and session["session_id"] == include_session_id) or
                (include_dispatch_id and (session["session_id"] == include_dispatch_id or
                                          include_dispatch_id in session["dispatch_ids"]))):
            visible.append(session)

    if query and visible:
        # Only hydrate command output and diffs for the hits that will be shown.
        sids = {s["session_id"] for s in visible}
        dids = {did for s in visible for did in s["dispatch_ids"]}
        relevant = [d for d in dispatches if d.get("session_id") in sids or d.get("dispatch_id") in dids]
        # The full search can find old, unindexed files outside the normal scan window.
        hits = [thread for thread in threads if thread["session_id"] in sids]
        hydrated = build_state(limit, include_session_id, include_dispatch_id, conversation=conversation,
                               selection=(hits, dids, relevant, latest_omitted_ms), preview_history=preview_history)
        return hydrated
    quota = latest_codex_quota()
    workspace_names.apply_titles(visible, sync=os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") != "1")
    state = {
        "history_version": 3,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "server_time_ms": int(time.time() * 1000),
        "codex_quota": quota,
        "sessions": visible,
        "pending_questions": pending_question_notices(visible, conversation),
    }
    if hidden:
        # Omit the empty array so tight payload budgets are unaffected.
        state["hidden_projects"] = hidden
    return state


def pending_question_notices(sessions, conversation=""):
    notices = []
    for session in sessions:
        for turn in session["turns"]:
            for q in turn.get("pending_questions", []):
                first = q["questions"][0]
                notices.append(dict(conversation_id=turn["conversation_id"], dispatch_id=turn["dispatch_id"],
                    session_id=session["session_id"], executor=turn["executor"], task_title=turn.get("prompt", "")[:120],
                    question_id=q["question_id"], source=q.get("source"), header=first.get("header", ""), question=first.get("question", ""),
                    notification_state=q["notification_state"]))
    visible = {(n["dispatch_id"], n["question_id"]) for n in notices}
    with routing.connection() as db:
        if db is None or db.execute("PRAGMA user_version").fetchone()[0] < 9:
            return notices
        scope = " AND q.conversation_id=?" if conversation else ""
        for row in db.execute("""SELECT q.conversation_id,q.dispatch_id,q.question_id,q.executor,q.source,
                coalesce(j.native_session_id,q.native_session_id,q.dispatch_id) AS session_id,
                substr(j.prompt,1,120) AS task_title,n.state AS notification_state,
                coalesce(json_extract(q.payload_json,'$.questions[0]'),json_extract(q.payload_json,'$[0]')) AS item
                FROM questions q JOIN jobs j ON j.id=q.dispatch_id JOIN question_notifications n
                USING(conversation_id,dispatch_id,question_id) WHERE q.state='open'
                AND q.attempt_id=coalesce(j.attempt_id,'')""" + scope + " ORDER BY q.created_ms,q.rowid",
                (conversation,) if conversation else ()):
            if (row["dispatch_id"], row["question_id"]) not in visible:
                notice = dict(row)
                item = json.loads(notice.pop("item"))
                notices.append(dict(notice, header=item.get("header", ""), question=item.get("question") or item.get("title", "")))
    return notices


def add_conversation_tasks(state, conversation, limit, session_id="", dispatch_id="", *, preview_history=False):
    """Keep the history page in its original order and include the current conversation's cards."""
    rows = state["sessions"]
    history = {row["session_id"] for row in rows}
    state["history_session_ids"] = [row["session_id"] for row in rows[:limit]]
    scoped = build_state(50, session_id, dispatch_id, conversation=conversation, preview_history=preview_history)
    rows.extend(row for row in scoped["sessions"] if row["session_id"] not in history)
    state["codex_quota"] = scoped["codex_quota"]
    state["pending_questions"] = list({(n["dispatch_id"], n["question_id"]): n for n in
        [*state.get("pending_questions", []), *scoped["pending_questions"]]}.values())


@lru_cache(maxsize=4)
def _launcher_snapshot(path, stamp):
    # Fingerprinting only reads these records. State assembly uses its own copy.
    return dispatch_workspace.load_codex_dispatches(path) if stamp else []


def agy_quota_state(*, force=False, want=False):
    """Read or schedule the process-local agy quota snapshot."""
    return agy_cli.quota(force=force, want=want)


def conversation_fingerprint(conversation, session_id="", dispatch_id="", *, force_scan=False, agy_quota=None):
    # Keep global discovery for old records without a known native session.
    routing.reap_interrupted(conversation)
    legacy = legacy_dispatch.conversation_launches(conversation)
    if any(not item.session for item in legacy):
        return compute_fingerprint(session_id, dispatch_id, agy_quota=agy_quota)
    with routing.connection() as db:
        version = db.execute("PRAGMA user_version").fetchone()[0] if db is not None else 0
        if db is not None and version < 9:
            return compute_fingerprint(session_id, dispatch_id, agy_quota=agy_quota)
        compact = "json_extract(context_action,'$.state')" if version >= 16 else "NULL"
        rows = db.execute(f"""SELECT id,executor,status,updated,attempt_id,cancel_requested,interaction_revision,
            native_rollout_path,coalesce(native_session_id,json_extract(trace,'$.session_id'),resume),native_turn_id,
            {routing.followup_mode_column(db)},{compact} FROM jobs WHERE conversation=? ORDER BY id""", (conversation,)).fetchall() if db else []
    ids = {r[0] for r in rows} | {item.dispatch for item in legacy}
    sessions = {r[8] for r in rows if r[1] == "codex" and r[8]} | {item.session for item in legacy}
    ledger = _launcher_snapshot(scoped_dispatch_log(), _dispatch_log_stat())
    sessions.update(r["session_id"] for r in ledger if r.get("dispatch_id") in ids and r.get("session_id"))
    launches = [r for r in ledger if r.get("dispatch_id") in ids or r.get("session_id") in sessions]
    summaries = workspace_names.summary_db()
    paths = {summaries, summaries.with_name(summaries.name + "-wal"),
             workspace_names.dsh_groups.home() / "storages/workspace.json",
             *run_models.transcript_paths(conversation)}
    registered = set()
    native_paths = {}
    for row in rows:
        if row[1] == "codex" and row[7]:
            path = existing_rollout(pathlib.Path(row[7]))
            paths.add(path)
            native_paths[row[0]] = path
            if path.is_file():
                registered.add(row[8])
        elif row[1] == "dsh" and (row[2] == "running" or row[3] > routing.now_ms() - 30_000):
            paths.update(run_models.dsh_paths(row[8]))
    missing = sessions - registered
    threads = []
    if missing:
        owned = {r[8]: None for r in rows if r[1] == "codex" and r[8] in missing}
        threads = collect_exec_threads(0, missing, scan_sessions=False, owned=owned)
        paths.update(pathlib.Path(th["rollout_path"]) for th in threads if th["rollout_path"])
    ordered = sorted((row for row in rows if row[0] in native_paths),
                     key=lambda row: (row[2] == "running", row[3] or 0), reverse=True)
    quota_paths = dict.fromkeys([
        *(native_paths[row[0]] for row in ordered),
        *(pathlib.Path(th["rollout_path"]) for th in threads if th["rollout_path"]),
    ])
    result = (int(time.time() // 60), [tuple(row) for row in rows], launches,
              [(str(path), run_models.signature(path)) for path in sorted(paths)],
              _quota_fingerprint(latest_codex_quota(islice(quota_paths, _QUOTA_HOT_PATH_LIMIT), force_scan=force_scan)))
    if agy_quota is not None:
        result += (agy_cli.quota_fingerprint(agy_quota),)
    return result


def compute_fingerprint(include_session_id="", include_dispatch_id="", *, force_scan=False, agy_quota=None,
                        scope=None):
    if scope is not None:
        with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
            return compute_fingerprint(include_session_id, include_dispatch_id,
                                       force_scan=force_scan, agy_quota=agy_quota)
    # Quiet native sessions can cross the inactivity threshold without another file write.
    owner = monitor_context.bound_scope()
    parts = [str(routing.fingerprint()), str(int(time.time() // 60))]
    if owner is not None:
        parts[:0] = [owner.ledger_id, owner.profile]
    quota_paths = {}
    recover_launchers()
    with routing.connection() as db:
        if db is not None and db.execute("PRAGMA user_version").fetchone()[0] >= 9:
            for (registered,) in db.execute("""SELECT native_rollout_path FROM jobs
                    WHERE executor='codex' AND native_rollout_path IS NOT NULL GROUP BY native_rollout_path
                    ORDER BY MAX(status='running') DESC, MAX(updated) DESC, native_rollout_path"""):
                path = existing_rollout(pathlib.Path(registered))
                if len(quota_paths) < _QUOTA_HOT_PATH_LIMIT:
                    quota_paths[path] = None
                parts.append(str(run_models.signature(path)))
    summaries = workspace_names.summary_db()
    for path in (summaries, summaries.with_name(summaries.name + "-wal"), workspace_names.dsh_groups.home() / "storages/workspace.json"):
        parts.append(str(run_models.signature(path)))
    dispatch_stat = _dispatch_log_stat()
    if dispatch_stat is not None:
        mtime_ns, size = dispatch_stat
        parts.append(f"d:{mtime_ns}:{size}")
    state_db = state_database()
    if state_db.is_file():
        for path in (state_db, state_db.with_name(state_db.name + "-wal")):
            try:
                st = path.stat()
                parts.append(f"{path.name}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                pass
        if include_session_id or include_dispatch_id:
            dispatches = load_dispatches()
            target_sids = dispatch_session_ids(dispatches, include_session_id, include_dispatch_id)
            for thread in collect_exec_threads(limit=0, include_session_ids=target_sids, scan_sessions=False,
                                               focus_session_id=include_session_id):
                if not thread["rollout_path"]:
                    continue
                path = pathlib.Path(thread["rollout_path"])
                if len(quota_paths) < _QUOTA_HOT_PATH_LIMIT:
                    quota_paths[path] = None
                try:
                    st = path.stat()
                    parts.append(f"{path.name}:{st.st_mtime_ns}:{st.st_size}")
                except OSError:
                    pass
    now = datetime.now()
    if state_db.is_file():
        day_dirs = [scoped_sessions_dir() / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}" for day in (now - timedelta(days=delta) for delta in range(3))]
    else:
        day_dirs = [p for p in scoped_sessions_dir().glob("*/*/*") if p.is_dir()]
    for day_dir in day_dirs:
        if not day_dir.is_dir():
            continue
        for fp in sorted(rollout_files(day_dir)):
            try:
                st = fp.stat()
                parts.append(f"{fp.name}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                pass
    parts.append(json.dumps(_quota_fingerprint(latest_codex_quota(quota_paths, force_scan=force_scan)), sort_keys=True))
    if agy_quota is not None:
        parts.append(json.dumps(agy_cli.quota_fingerprint(agy_quota), sort_keys=True))
    return "|".join(parts)



def stop_dispatch(dispatch_id, run_token="", scope="", *, reason=""):
    if not isinstance(dispatch_id, str) or not dispatch_id or not isinstance(run_token, str):
        raise ValueError(localize("请刷新面板后再中止当前任务"))
    note = str(reason or "").strip()[:500] or None
    with routing.connection() as db:
        job = None
        version = 0
        if db is not None:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            column = "attempt_id" if version >= 6 else "NULL"
            job = db.execute(f"""SELECT conversation,executor,status,{column} AS attempt_id,
                json_extract(trace,'$.dsh_control.run_token') AS control FROM jobs WHERE id=?""", (dispatch_id,)).fetchone()
    if job and scope and job["conversation"] != scope:
        raise ValueError(localize("当前范围内找不到这笔正在运行的任务"))
    if job and job["status"] == "pending":
        if not scope and not run_token:
            raise ValueError(localize("请刷新面板后再中止当前任务"))
        routing.cancel_pending(job["conversation"], dispatch_id, reason=note or "")
        return {"requested": True, "status": "aborted"}
    if not run_token:
        if not job or not scope:
            raise ValueError(localize("请刷新面板后再中止当前任务"))
        if job["status"] != "running":
            raise ValueError(localize("这笔任务已结束或已重新启动"))
        run_token = job["attempt_id"] or job["control"] or ""
        if not run_token:
            raise ValueError(localize("这笔任务当前没有可确认的本机启动器"))
    attempt = job["attempt_id"] if job else None
    if attempt == run_token:
        with routing.connection(True) as db:
            reason_sql = ",cancel_reason=coalesce(?,cancel_reason)" if version >= 15 else ""
            params = (note, dispatch_id, job["conversation"], run_token) if version >= 15 else (dispatch_id, job["conversation"], run_token)
            changed = db.execute(f"""UPDATE jobs SET cancel_requested=1{reason_sql}
                WHERE id=? AND conversation=? AND attempt_id=? AND status='running'""",
                params).rowcount
            if not changed:
                raise ValueError(localize("这笔任务已结束或已重新启动"))
            control = db.execute("SELECT json_extract(trace,'$.dsh_control.run_token') FROM jobs WHERE id=?",
                                 (dispatch_id,)).fetchone()[0]
        if job["executor"] == "codex":
            dispatch_log.request_stop(dispatch_id, path=scoped_dispatch_log(), attempt_id=run_token)
        elif control:
            try:
                dsh_control.request_stop(control)
            except (FileNotFoundError, ValueError):
                pass  # Worker released its lease after our durable stop request.
        return {"requested": True}
    # Older workers and standalone launchers have only the supervisor's token.
    if not job and scope:
        snapshot = build_state(1, include_dispatch_id=dispatch_id, conversation=scope)
        if not any(t.get("dispatch_id") == dispatch_id and t.get("cancel_token") == run_token
                   for session in snapshot["sessions"] for t in session["turns"]):
            raise ValueError(localize("当前范围内找不到这笔正在运行的任务"))
    if job and job["executor"] == "dsh":
        if job["status"] != "running" or job["control"] != run_token:
            raise ValueError(localize("这笔任务已结束或已重新启动"))
        if note and version >= 15:
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET cancel_reason=coalesce(?,cancel_reason) WHERE id=?", (note, dispatch_id))
        dsh_control.request_stop(run_token)
    else:
        dispatch_log.request_stop(dispatch_id, run_token, scoped_dispatch_log(), attempt_id=attempt)
    return {"requested": True}


def panel_ticket(headers):
    """Validated ticket for a read, or ``None`` for the read-only scope."""
    try:
        return panel_auth.PANEL_AUTH.record(headers.get("X-Monitor-Token", ""))
    except panel_auth.PanelAuthError:
        return None


def panel_capabilities(ticket):
    return monitor_actions.state_capabilities(ticket)


def panel_scope_signature(ticket):
    """Non-secret state signature: ticket generation and capability changes.

    The raw ticket never enters a fingerprint. Including the daemon instance
    prevents a cached snapshot from surviving a restart.
    """
    owner = monitor_context.current_scope()
    if ticket is None:
        return [panel_auth.PANEL_AUTH.instance_id, owner.ledger_id, owner.profile, "readonly"]
    return [panel_auth.PANEL_AUTH.instance_id, owner.ledger_id, owner.profile, ticket["scope_generation"],
            ticket["conversation_id"], sorted(ticket["allowed_actions"])]


class DashboardHandler(BaseHTTPRequestHandler):
    def handle_one_request(self):
        _REQUEST_CONTEXT.request_id = uuid.uuid4().hex[:12]
        _REQUEST_CONTEXT.action = "unknown"
        return super().handle_one_request()

    def log_message(self, format, *args):
        # Never persist the default request line: it includes the raw path and query.
        return

    def log_request(self, code="-", size="-"):
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = "-"
        _REQUEST_CONTEXT.action = _request_action(self.command, self.path)
        _LOG.info("http_request action=%s status=%s", _REQUEST_CONTEXT.action, status)

    def log_error(self, format, *args):
        status = args[0] if args and isinstance(args[0], int) else 0
        level = logging.WARNING if status >= 500 else logging.INFO
        _LOG.log(level, "http_error action=%s status=%s",
                 getattr(_REQUEST_CONTEXT, "action", "unknown"), status or "-")

    def parse_request(self):
        if not super().parse_request():
            return False
        port = self.server.server_address[1]
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.update_json({"error": "Invalid Monitor Host header", "code": "forbidden"}, 403)
            self.drain_rejected_request()
            return False
        return True

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def update_json(self, result, status=None):
        body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(status or (400 if "error" in result else 200))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def finish_rejected_upload(self, size):
        # Windows may reset the socket if its receive buffer still contains the rejected body.
        try:
            self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 0.5
            while size > 0 and (remaining := deadline - time.monotonic()) > 0:
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(size, 65536))
                if not chunk:
                    break
                size -= len(chunk)
        except OSError:
            pass

    def drain_rejected_request(self):
        try:
            self.finish_rejected_upload(int(self.headers.get("Content-Length", "0")))
        except ValueError:
            pass

    def do_POST(self):
        # Resolve ownership once, before authorization, and bind both the
        # immutable scope and its ledger for every action in this request.
        scope = monitor_context.resolve()
        self.scope = scope
        with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
            self._do_POST(scope)

    def _do_POST(self, owner_scope):
        action = _POST_ACTIONS.get(urlsplit(self.path).path)
        _REQUEST_CONTEXT.action = action or "unregistered"
        request_id = getattr(_REQUEST_CONTEXT, "request_id", "") or uuid.uuid4().hex[:12]
        reply_action = action in ("continue", "question_reply", "steer")
        dispatch_action = action in ("confirm", "settings")
        if not action:
            self.send_error(404)
            return
        if action == "runtime_handshake":
            self.handle_runtime_handshake(owner_scope)
            return
        if action in PANEL_HOST_ACTIONS:
            self.handle_panel_host(action, request_id)
            return
        if action in FOLLOWUP_HOST_ACTIONS:
            self.handle_dsh_followup(action, request_id)
            return
        if (self.headers.get("Origin") != "http://" + self.headers["Host"]
                or self.headers.get("X-Monitor-Action") != action
                or self.headers.get_content_type() != "application/json"):
            if reply_action or dispatch_action:
                self.update_json({"error": localize("请求来源、动作或内容类型无效"), "code": "forbidden", "conflicts": []}, 403)
            else:
                self.send_error(403)
            self.drain_rejected_request()
            return
        if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
            # One gate covers every registered write action: language, dispatch,
            # governance and updates. Read routes remain available.
            self.update_json({"error": localize("当前面板处于只读验证模式"), "code": "read_only"}, 403)
            self.drain_rejected_request()
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if reply_action and size > 262144:
                self.update_json({"error": localize("回复请求超过 256 KiB"), "code": "request_too_large", "conflicts": []}, 413)
                self.finish_rejected_upload(size)
                return
            if dispatch_action and size > (12 * 1024 * 1024 if action == "confirm" else 16 * 1024):
                self.update_json({"error": localize("请求大小无效"), "code": "request_too_large"}, 413)
                self.finish_rejected_upload(size)
                return
            if size <= 0 or (not reply_action and not dispatch_action and size > 1024):
                raise ValueError(localize("请求大小无效"))
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError(localize("无效的请求"))
            if action == "panel_self":
                self.handle_panel_self(data)
                return
            # One policy table gates every side-effecting POST. Missing, expired,
            # cross-ledger or out-of-scope grants never reach the business code.
            try:
                ticket, scope = panel_auth.PANEL_AUTH.authorize(
                    self.headers.get("X-Monitor-Token", ""), action, data.get("conversation_id"))
            except panel_auth.PanelAuthError as exc:
                self.update_json({"error": str(exc), "code": exc.code, "conflicts": []}, 403)
                return
            capabilities = panel_capabilities(ticket)
            if action == "language":
                result = save_language(data.get("language"))
            elif action == "confirm":
                result = {"receipt": monitor_actions.confirm_request({**data, "conversation_id": scope},
                                                                     scope=owner_scope)}
            elif action == "settings":
                context = monitor_actions.settings_request({**data, "conversation_id": scope}, scope=owner_scope)
                state = build_state(25, scope=owner_scope)
                conversation = context.get("conversation_id", "")
                if conversation:
                    add_conversation_tasks(state, conversation, 25)
                state.update(context, capabilities=capabilities, language=preferred_language(),
                             agy_quota=agy_quota_state(), changed=True, supports_write=SUPPORTS_WRITE)
                result = {"ok": True, "state": _fit_state(state, MAX_PAYLOAD_BYTES)}
            elif action == "compact":
                result = manual_compaction.request(scope, data.get("dispatch_id"),
                    data.get("session_id"), data.get("turn_id"), data.get("action"))
            elif action == "question_reply":
                receipt = monitor_actions.invoke("question_reply", scope, data.get("dispatch_id"),
                    data.get("question_id"), data.get("reply_id"), data.get("answers"), attempt_id=data.get("attempt_id", ""),
                    expected_question_revision=data.get("expected_question_revision"), origin="panel",
                    scope=owner_scope)
                result = {"reply_receipt": receipt, "requested": True}
            elif action == "continue":
                parent = routing.identity(data.get("parent_dispatch_id"))
                with routing.connection() as db:
                    owner = db.execute("SELECT conversation FROM jobs WHERE id=?", (parent,)).fetchone() if db else None
                if not owner or scope != owner[0]:
                    raise ValueError(localize("当前对话找不到该父派单"))
                agy_extra = {"agy_model": data.get("agy_model")} if "agy_model" in data else {}
                receipt = monitor_actions.invoke("continue", owner[0], parent, data.get("dispatch_id"), data.get("reply"), scope=owner_scope,
                    expected_parent_revision=data.get("expected_parent_revision", ""), origin="panel",
                    effort=data.get("effort"), codex_speed=data.get("codex_speed"), codex_model=data.get("codex_model"),
                    dsh_model=data.get("dsh_model"), dsh_allow_subagents=data.get("dsh_allow_subagents"), **agy_extra)
                result = {"dispatch_receipt": receipt, "requested": True}
            elif action == "steer":
                target = routing.identity(data.get("dispatch_id"))
                with routing.connection() as db:
                    owner = db.execute("SELECT conversation FROM jobs WHERE id=?", (target,)).fetchone() if db else None
                if not owner or scope != owner[0]:
                    raise ValueError(localize("当前对话找不到这笔派单，请核对派单编号。"))
                receipt = monitor_actions.invoke("steer", owner[0], target, data.get("steer_id") or uuid.uuid4().hex,
                    data.get("message"), delivery_mode=data.get("delivery_mode", "steer"),
                    fallback=data.get("fallback", "continue"), origin="panel", scope=owner_scope)
                result = {"steer_receipt": receipt, "requested": True}
            elif action == "stop":
                result = stop_dispatch(data.get("dispatch_id"), data.get("run_token"), scope)
            elif action == "delete":
                # The panel endpoint only exposes Monitor-record deletion. Native
                # executor deletion stays on the explicit Antigravity MCP tool.
                if data.get("mode", "monitor_only") != "monitor_only":
                    result = {"error": localize("此入口仅支持删除 Monitor 记录"), "code": "forbidden"}
                else:
                    result = conversation_delete.monitor_only_result(
                        session_id=data.get("session_id"), dispatch_id=data.get("dispatch_id"),
                        conversation_id=scope, confirmation=data.get("confirmation", ""),
                        mode="monitor_only", all_history=bool(data.get("all_history")))
            elif action == "projects":
                result = project_action(data)
            elif self.path == "/api/update/cli":
                result = updates.update_result(cli_updates.manage, data.get("action"), data.get("version", ""))
            elif self.path.endswith("/install"):
                result = updates.update_result(updates.monitor.install, data.get("version"))
            else:
                result = updates.update_result(updates.monitor.acknowledge, data.get("from_version"), data.get("to_version"))
        except (OSError, ValueError, sqlite3.Error) as exc:
            # Only the audited category and correlation ID belong in the log; the
            # user-facing message stays in the response.
            _LOG.warning("request_failed action=%s category=%s request_id=%s",
                         action, type(exc).__name__, request_id)
            result = {"error": str(exc)}
            if getattr(exc, "code", None):
                result["code"] = exc.code
            if reply_action or dispatch_action:
                result.setdefault("code", action + "_failed")
                result.update(conflicts=getattr(exc, "conflicts", []))
        status = {"forbidden": 403, "project_delete_disabled": 409, "schema_too_new": 409}.get(result.get("code"))
        self.update_json(result, status)

    def handle_panel_self(self, data):
        """Issue a panel grant to the Monitor page itself.

        The DSH host cannot resolve the active chat, so its ticket is
        conversation-less; this bootstrap lets the served page obtain the same
        ledger-wide grant without a host round trip. It is same-origin only
        (checked before parsing) and requires the page's private header, so a
        directly opened tab or a remote page cannot claim it.
        """
        if self.headers.get("X-Monitor-Frame") != "1":
            self.update_json({"error": localize("无效的面板请求"), "code": "forbidden"}, 403)
            return
        conversation = data.get("conversation_id", "")
        if conversation and not routing.is_identity(conversation):
            self.update_json({"error": localize("无效的对话"), "code": "invalid_request"}, 400)
            return
        issued, record = panel_auth.PANEL_AUTH.issue(
            host_instance="panel-self", ledger_id=panel_auth.ledger_id(),
            profile_id=panel_auth.profile_id(), conversation_id=conversation,
            scope_generation=0, allowed_actions=panel_auth.actions_for(conversation))
        self.update_json({
            "ticket": issued,
            "expires_at_ms": record["expires_at_ms"],
            "conversation_id": record["conversation_id"],
            "scope_generation": record["scope_generation"],
            "ledger_id": record["ledger_id"],
            "profile_id": record["profile_id"],
            "capabilities": panel_auth.capabilities_for(record["allowed_actions"]),
        })

    def handle_panel_host(self, action, request_id):
        """Authenticated host-to-daemon bootstrap for panel tickets.

        This route is not reachable from a browser page: it requires the
        per-user runtime credential. The ticket appears only in this response
        body, never in the URL, status stream, DOM or logs.
        """
        if (self.headers.get("X-Monitor-Action") != action
                or self.headers.get_content_type() != "application/json"):
            self.update_json({"error": localize("无效的宿主请求"), "code": "forbidden"}, 403)
            self.drain_rejected_request()
            return
        authorization = self.headers.get("Authorization", "")
        token = (authorization[7:].strip() if authorization.startswith("Bearer ")
                 else self.headers.get("X-Monitor-Host-Credential", ""))
        if not panel_auth.credential_matches(token):
            self.update_json({"error": localize("宿主凭据无效"), "code": "panel_auth_required"}, 403)
            self.drain_rejected_request()
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = -1
        limit = 16384 if action == "panel_session" else 4096
        if size <= 0 or size > limit:
            self.update_json({"error": localize("请求大小无效"), "code": "request_too_large"}, 413)
            self.finish_rejected_upload(max(0, size))
            return
        try:
            data = json.loads(self.rfile.read(size))
        except (OSError, ValueError):
            self.update_json({"error": localize("无效的请求"), "code": "invalid_request"}, 400)
            return
        if not isinstance(data, dict):
            self.update_json({"error": localize("无效的请求"), "code": "invalid_request"}, 400)
            return
        host_instance = data.get("host_instance")
        if not routing.is_identity(host_instance or ""):
            self.update_json({"error": localize("无效的宿主实例"), "code": "invalid_request"}, 400)
            return
        if action == "panel_revoke":
            try:
                generation = int(data.get("scope_generation", 0))
            except (TypeError, ValueError):
                self.update_json({"error": localize("无效的请求"), "code": "invalid_request"}, 400)
                return
            panel_auth.PANEL_AUTH.revoke(host_instance, max(0, generation) or None)
            self.update_json({"revoked": True})
            return
        profile = data.get("profile_id", "")
        if not isinstance(profile, str) or profile != panel_auth.profile_id():
            self.update_json({"error": localize("当前实例不支持该 profile"), "code": "unsupported_scope"}, 409)
            return
        requested_ledger = data.get("ledger_id", "")
        if requested_ledger and requested_ledger != panel_auth.ledger_id():
            self.update_json({"error": localize("当前实例不支持该账本"), "code": "unsupported_scope"}, 409)
            return
        conversation = data.get("conversation_id", "")
        if conversation and not routing.is_identity(conversation):
            self.update_json({"error": localize("无效的对话"), "code": "invalid_request"}, 400)
            return
        try:
            generation = int(data.get("scope_generation", 0))
        except (TypeError, ValueError):
            self.update_json({"error": localize("无效的请求"), "code": "invalid_request"}, 400)
            return
        if generation < 0:
            self.update_json({"error": localize("无效的请求"), "code": "invalid_request"}, 400)
            return
        issued, record = panel_auth.PANEL_AUTH.issue(
            host_instance=host_instance, ledger_id=panel_auth.ledger_id(),
            profile_id=profile, conversation_id=conversation or "",
            scope_generation=generation, allowed_actions=panel_auth.actions_for(conversation or ""))
        self.update_json({
            "ticket": issued,
            "expires_at_ms": record["expires_at_ms"],
            "conversation_id": record["conversation_id"],
            "scope_generation": record["scope_generation"],
            "ledger_id": record["ledger_id"],
            "profile_id": record["profile_id"],
            "capabilities": panel_auth.capabilities_for(record["allowed_actions"]),
        })

    def handle_dsh_followup(self, action, request_id):
        """Host-only pull protocol for durable DSH terminal notifications.

        The route is never reachable from a browser page: it requires the
        per-user runtime credential, is served only on the loopback listener
        and carries no panel ticket. A short lease makes claim retryable while
        an ACK is idempotent.
        """
        if (self.headers.get("X-Monitor-Action") != action
                or self.headers.get_content_type() != "application/json"):
            self.update_json({"error": localize("无效的宿主请求"), "code": "forbidden"}, 403)
            self.drain_rejected_request()
            return
        authorization = self.headers.get("Authorization", "")
        token = (authorization[7:].strip() if authorization.startswith("Bearer ")
                 else self.headers.get("X-Monitor-Host-Credential", ""))
        if not panel_auth.credential_matches(token):
            self.update_json({"error": localize("宿主凭据无效"), "code": "panel_auth_required"}, 403)
            self.drain_rejected_request()
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = -1
        if size <= 0 or size > 16384:
            self.update_json({"error": localize("请求大小无效"), "code": "request_too_large"}, 413)
            self.finish_rejected_upload(max(0, size))
            return
        try:
            data = json.loads(self.rfile.read(size))
        except (OSError, ValueError):
            self.update_json({"error": localize("无效的请求"), "code": "invalid_request"}, 400)
            return
        if not isinstance(data, dict):
            self.update_json({"error": localize("无效的请求"), "code": "invalid_request"}, 400)
            return
        host_instance = data.get("host_instance")
        if not routing.is_identity(host_instance or ""):
            self.update_json({"error": localize("无效的宿主实例"), "code": "invalid_request"}, 400)
            return
        profile = data.get("profile_id", "")
        if profile != panel_auth.profile_id():
            self.update_json({"error": localize("当前实例不支持该 profile"), "code": "unsupported_scope"}, 409)
            return
        requested_ledger = data.get("ledger_id", "")
        if requested_ledger and requested_ledger != panel_auth.ledger_id():
            self.update_json({"error": localize("当前实例不支持该账本"), "code": "unsupported_scope"}, 409)
            return
        try:
            if action == "dsh_followup_claim":
                limit = data.get("limit", 5)
                lease = data.get("lease_ms", dsh_followup.DEFAULT_LEASE_MS)
                if type(limit) is not int or not 1 <= limit <= 20:
                    raise ValueError("invalid limit")
                if type(lease) is not int or not 1_000 <= lease <= dsh_followup.MAX_LEASE_MS:
                    raise ValueError("invalid lease")
                active = data.get("active_session_id", "")
                if active and not routing.is_identity(active):
                    raise ValueError("invalid active session")
                kinds = data.get("kinds")
                if kinds is not None:
                    if (not isinstance(kinds, list) or not kinds
                            or any(kind not in dsh_followup.KINDS for kind in kinds)):
                        raise ValueError("invalid kinds")
                    kinds = list(dict.fromkeys(kinds))
                result = dsh_followup.claim(
                    host_instance=host_instance, profile_scope=profile,
                    ledger_id=requested_ledger or panel_auth.ledger_id(),
                    active_session_id=active,
                    limit=limit, lease_ms=lease, kinds=kinds)
            else:
                raw_items = data.get("items")
                if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 20:
                    raise ValueError("invalid items")
                items = []
                for item in raw_items:
                    if not isinstance(item, dict):
                        raise ValueError("invalid item")
                    notification = item.get("notification_id")
                    lease_token = item.get("lease_token")
                    if (not isinstance(notification, str) or not notification
                            or len(notification) > 128
                            or not isinstance(lease_token, str) or not lease_token
                            or len(lease_token) > 128):
                        raise ValueError("invalid item")
                    items.append({"notification_id": notification, "lease_token": lease_token})
                if action == "dsh_followup_ack":
                    result = dsh_followup.acknowledge(items)
                else:
                    reason = data.get("reason", "")
                    if not isinstance(reason, str):
                        raise ValueError("invalid reason")
                    undeliverable = (bool(data.get("undeliverable"))
                                     or reason in ("agent_missing", "session_archived"))
                    result = dsh_followup.defer(items, reason=reason[:500],
                                                undeliverable=undeliverable)
        except (OSError, ValueError, sqlite3.Error) as exc:
            _LOG.warning("request_failed action=%s category=%s request_id=%s",
                         action, type(exc).__name__, request_id)
            self.update_json({"error": str(exc), "code": "invalid_request"}, 400)
            return
        self.update_json(result)

    def _health_payload(self, scope):
        health = {
            "ready": True, "service": monitor_runtime.SERVICE, "service_id": monitor_runtime.service_id(),
            "protocol": monitor_runtime.PROTOCOL, "build": _HEALTH_BUILD,
            "schema_version": routing.SCHEMA_VERSION,
            "data_root": str(scope.codex_home),
            "port": self.server.server_address[1], "pid": os.getpid(),
            "instance_id": panel_auth.PANEL_AUTH.instance_id,
            "ledger_id": panel_auth.ledger_id(),
            "profile": panel_auth.profile_id(),
            "supports_write": SUPPORTS_WRITE,
            "supported_kinds": list(dsh_followup.KINDS),
        }
        log_status = diagnostics_log_status()
        if log_status["degraded"]:
            # Absence of this field means the diagnostic log is healthy.
            health["diagnostics"] = {"logging": "degraded",
                                     "category": log_status["reason"] or "unknown"}
        return health

    def handle_runtime_handshake(self, scope):
        """Authenticated identity handshake used by the launch coordinator.

        The credential belongs to the current user only. The public health
        document carries no secret; this response adds the PID creation
        identity so a recycled PID cannot impersonate the daemon.
        """
        if (self.headers.get("X-Monitor-Action") != "runtime_handshake"
                or self.headers.get_content_type() != "application/json"):
            self.update_json({"error": "invalid handshake request", "code": "forbidden"}, 403)
            self.drain_rejected_request()
            return
        authorization = self.headers.get("Authorization", "")
        token = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
        if not panel_auth.credential_matches(token):
            self.update_json({"error": localize("宿主凭据无效"), "code": "panel_auth_required"}, 403)
            self.drain_rejected_request()
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = -1
        if size < 0 or size > 4096:
            self.update_json({"error": "invalid request", "code": "invalid_request"}, 400)
            self.drain_rejected_request()
            return
        if size:
            try:
                self.rfile.read(size)
            except OSError:
                pass
        payload = self._health_payload(scope)
        payload["pid_identity"] = dispatch_log.process_identity(os.getpid())
        payload["status"] = "ok"
        self.update_json(payload)

    def do_GET(self):
        scope = monitor_context.resolve()
        self.scope = scope
        with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
            self._do_GET(scope)

    def _do_GET(self, scope):
        _REQUEST_CONTEXT.action = _request_action("GET", self.path)
        url = urlsplit(self.path)
        if url.path == "/api/health":
            self.update_json(self._health_payload(scope))
            return
        if url.path == "/api/update":
            query = parse_qs(url.query)
            self.update_json(updates.update_result(cli_updates.check, query.get('manual') == ['1'],
                                                   query.get('target', ['both'])[0]))
            return
        if url.path == "/api/projects":
            try:
                self.update_json(project_snapshot())
            except (OSError, sqlite3.Error, ValueError) as exc:
                self.update_json({"error": str(exc)})
            return
        if url.path == "/api/models":
            query = parse_qs(url.query)
            executor = query.get("executor", [""])[0]
            conversation = query.get("conversation_id", [""])[0]
            cwd = query.get("cwd", [""])[0]
            try:
                catalog = asyncio.run(monitor_actions.models(executor, conversation, cwd, scope=scope))
                if executor == "claude":
                    self.update_json(catalog)
                    return
                configured = monitor_actions.configured_model(executor, conversation, scope=scope)
                if "unlistedConfiguredModel" in catalog:
                    configured["unlistedConfiguredModel"] = catalog["unlistedConfiguredModel"]
                if executor == "agy":
                    self.update_json({"models": catalog["models"], "configured": configured,
                                      "catalog_status": catalog.get("catalog_status", "unavailable"),
                                      "reason_code": catalog.get("reason_code")})
                    return
                self.update_json({"models": catalog["models"], "configured": configured})
            except (ValueError, OSError, sqlite3.Error, asyncio.TimeoutError, subprocess.TimeoutExpired) as exc:
                self.update_json({"error": str(exc) or localize("模型目录暂不可用")})
            return
        if url.path in ("/api/state", "/api/history", "/api/text"):
            opts = parse_qs(url.query, keep_blank_values=True)
            get = lambda key: opts.get(key, [""])[0]
            query = get("query")[:240]
            sid, did = get("session_id")[:128], get("dispatch_id")[:128]
            try:
                history_scope, selected = history_scope_request(opts)
            except ValueError as exc:
                self.update_json({"error": str(exc), "code": "history_scope_invalid"})
                return
            if url.path == "/api/text":
                try:
                    scoped = build_state(1, sid, did, conversation=selected or "", scope=scope) if history_scope == "current" else build_state(1, sid, did, scope=scope)
                    data = turn_text_page(scoped, sid, get("turn_id"), did, get("field"),
                                          get("revision"), int(get("start")), MAX_PAYLOAD_BYTES)
                except ValueError:
                    self.send_error(400)
                    return
            elif url.path == "/api/history":
                try:
                    before = int(get("before"))
                    scoped = build_state(1, sid, did, conversation=selected or "", scope=scope) if history_scope == "current" else build_state(1, sid, did, scope=scope)
                    data = event_page(scoped, sid, get("turn_id"), before, MAX_PAYLOAD_BYTES)
                except ValueError:
                    self.send_error(400)
                    return
            else:
                # An explicit empty ID selects standalone Codex history.
                language = preferred_language()
                preview = get("preview") == "1"
                force_scan = get("quota") == "force"
                agy_quota_mode = get("agy_quota")
                agy_snapshot = agy_quota_state(force=agy_quota_mode == "force",
                                               want=agy_quota_mode == "want")
                files = compute_fingerprint(sid, did, force_scan=force_scan, agy_quota=agy_snapshot, scope=scope)
                ticket = panel_ticket(getattr(self, "headers", {}))
                if ticket is not None and not selected and ticket["conversation_id"]:
                    # The trusted ticket replaces the unbound panel's chat scope.
                    selected = ticket["conversation_id"]

                def state_capabilities(conversation):
                    if (ticket is not None and ticket["conversation_id"] and conversation
                            and conversation != ticket["conversation_id"]):
                        # The panel can read history in another chat but may not
                        # present write controls for it.
                        return dict(panel_auth.SAFE_CAPABILITIES)
                    return panel_capabilities(ticket)

                fp = hashlib.sha256(json.dumps(
                    [language, query, sid, did, selected, preview, history_scope, files,
                     panel_scope_signature(ticket)]).encode()).hexdigest()
                if not force_scan and fp == get("last_fingerprint"):
                    sandbox = routing.dispatch_sandbox_state()
                    data = {"language": language, "changed": False, "fingerprint": fp, "server_time_ms": routing.now_ms(),
                            "history_scope": history_scope, "supports_history_scope": True,
                            "conversation_id": selected or "",
                            "capabilities": state_capabilities(selected or ""),
                            "supports_write": SUPPORTS_WRITE,
                            "supported_kinds": list(dsh_followup.KINDS),
                            "auth": {"required": True, "supported": SUPPORTS_WRITE},
                            "sandbox": sandbox, "write_sandbox": sandbox["write"]}
                else:
                    if history_scope == "current":
                        # The conversation filter runs before the query and the
                        # result window, so current scope never shows other chats.
                        data = build_state(25, sid, did, conversation=selected, query=query, preview_history=preview,
                                           scope=scope)
                        add_conversation_tasks(data, selected, 25, sid, did, preview_history=preview)
                    else:
                        data = build_state(25, sid, did, query=query, preview_history=preview, scope=scope)
                        if selected is None:
                            initial = build_state(25, scope=scope) if query.strip() else data
                            selected = next((row["conversation_id"] for row in initial["sessions"] if row.get("conversation_id")), "")
                        if selected:
                            try:
                                routing.identity(selected)
                            except ValueError:
                                self.send_error(400)
                                return
                            add_conversation_tasks(data, selected, 25, sid, did, preview_history=preview)
                    data.update(language=language, changed=True, fingerprint=fp, history_query=query,
                                conversation_id=selected or "", history_scope=history_scope,
                                supports_history_scope=True, capabilities=state_capabilities(selected or ""),
                                supports_write=SUPPORTS_WRITE, supported_kinds=list(dsh_followup.KINDS),
                                auth={"required": True, "supported": SUPPORTS_WRITE},
                                agy_quota=agy_snapshot)
                    if scope.host == "dsh":
                        data.update(monitor_actions.panel_context(selected or "", scope=scope))
                    sandbox = routing.dispatch_sandbox_state()
                    data.update(sandbox=sandbox, write_sandbox=sandbox["write"])
                    data["supports_history_previews"] = True
                    if preview and not did:
                        history_previews(data, sid)
                    data = _fit_state(data, MAX_PAYLOAD_BYTES, sid, did)
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif url.path in ("/", "/dsh"):
            body = (pathlib.Path(__file__).parent / "ui" / "app.html").read_bytes()
            content_type = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

class DashboardHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # Handler threads carry request bodies and prompts; log only the category.
        category = sys.exc_info()[0]
        _LOG.error("http_handler_error action=%s category=%s request_id=%s",
                   getattr(_REQUEST_CONTEXT, "action", "unknown"),
                   category.__name__ if category else "Unknown",
                   getattr(_REQUEST_CONTEXT, "request_id", "-"))


def workspace_in_use_targets():
    """Checkouts referenced by tasks that are still running."""
    targets = set()
    with routing.connection() as db:
        if db is None:
            return targets
        for row in db.execute("SELECT trace FROM jobs WHERE status='running'"):
            try:
                trace = json.loads(row["trace"] or "{}")
            except ValueError:
                continue
            target = dispatch_workspace.plan_target(trace)
            if target:
                targets.add(target)
    return targets


def sweep_worktrees(dry_run=False):
    try:
        return dispatch_workspace.sweep_checkouts(in_use=workspace_in_use_targets(), dry_run=dry_run)
    except OSError as exc:
        _LOG.warning("worktree_sweep_failed category=%s", type(exc).__name__)
        return {"removed": [], "skipped": [], "reclaimed_bytes": 0, "dry_run": bool(dry_run)}


def start_worktree_sweeper(interval=24 * 3600):
    """Sweep stale checkouts once at startup, then daily. Opt out with 0."""
    if os.environ.get("ANTIGRAVITY_MONITOR_WORKTREE_SWEEP", "1") == "0":
        return None

    def loop():
        while True:
            summary = sweep_worktrees()
            if summary.get("removed"):
                _LOG.info("worktree_sweep removed=%s reclaimed_bytes=%s",
                          len(summary["removed"]), summary.get("reclaimed_bytes", 0))
            time.sleep(max(3600, interval))

    thread = threading.Thread(target=loop, name="worktree-sweeper", daemon=True)
    thread.start()
    return thread


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    scope = monitor_context.resolve()
    port = monitor_runtime.load_runtime()["port"] if args.port is None else args.port
    # One daemon per user. The launcher's runtime.lock serializes start-up;
    # this separate lifetime lock makes a direct second launch harmless too.
    with monitor_runtime.lifecycle_lock() as owner:
        if not owner:
            _LOG.error("startup result=already_running pid=%s", os.getpid())
            raise SystemExit(0)
        with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
            with DashboardHTTPServer(("127.0.0.1", port), DashboardHandler) as server:
                # The port is bound, so long-lived diagnostics can move to the rotator.
                configure_diagnostics_logging()
                # Create the runtime credential before the host can probe a healthy
                # daemon; the host reads it to authenticate its ticket claim.
                panel_auth.credential()
                start_worktree_sweeper()
                _install_thread_exception_logging()
                try:
                    if scope.policy["data_mode"] != "shared":
                        routing.migrate_existing_database()
                    monitor_runtime.service_id()
                except BaseException as exc:
                    _LOG.error("startup result=failed category=%s", type(exc).__name__)
                    raise
                _LOG.info("startup result=serving port=%s pid=%s build=%s protocol=%s profile=%s ledger=%s",
                          port, os.getpid(), _HEALTH_BUILD, monitor_runtime.PROTOCOL,
                          scope.profile, scope.ledger_id)
                if os.environ.get(monitor_runtime.STARTUP_STDERR_ENV) == "1":
                    # Release the inherited startup log after the file handler is active.
                    with open(os.devnull, "wb") as sink:
                        os.dup2(sink.fileno(), 2)
                server.serve_forever()
