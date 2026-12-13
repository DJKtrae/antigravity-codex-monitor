"""Bounded local Antigravity (agy) catalog and quota queries.

The panel polls state frequently and dispatch must never wait on an external
process. This module keeps both queries behind one background worker, shares
in-flight refresh work between threads, and treats malformed output as a
degraded snapshot instead of an exception. Raw CLI output, stderr and the
environment never enter logs or responses.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event, RLock
import logging
import math
import os
import re
import signal
import subprocess
import time

import dsh_control
import executables
import routing

_LOG = logging.getLogger(__name__)

# `agy usage`/`agy models` cold-start in roughly 5-7 seconds on Windows. The
# query still runs on the background pool; this bound only decides when a
# single attempt is abandoned, so it must sit well above the real latency.
TIMEOUT = 25.0
MAX_BYTES = 128 * 1024
CATALOG_TTL = 600.0
CATALOG_MAX_AGE = 24 * 60 * 60.0
QUOTA_TTL = 60.0
QUOTA_RECORDED = 120.0
QUOTA_EXPIRE = 15 * 60.0
BACKOFF_MIN = 30.0
BACKOFF_MAX = 300.0
FORCE_MIN_INTERVAL = 10.0
COLD_WAIT = 5.0

VARIANT_ORDER = ("none", "low", "medium", "high", "xhigh", "max")
VARIANT_RE = re.compile(r"-(none|low|medium|high|xhigh|max)$")
DISPLAY_VARIANT_RE = re.compile(r"\s*\(\s*(?:none|low|medium|high|xhigh|max)\s*\)\s*$", re.I)
DISPLAY_SUFFIX_RE = re.compile(r"(?:\s*[-–—]\s*|\s+)(?:none|low|medium|high|xhigh|max)\s*$", re.I)
PERCENT_RE = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*%")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

FAMILY_ALIASES = {
    # The CLI reports this long ID as one model; display it under Orchestrator.
    "gemini-pro-orchestrator-neon": "gemini-pro-orchestrator",
}
FAMILY_LABELS = {
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "claude-opus-5-5": "Claude Opus 5.5",
    "gemini-pro-orchestrator": "Orchestrator",
}
MODEL_LABELS = {
    "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
}

GROUPS = ("gemini", "claude_gpt")
WINDOWS = {"five_hour": 300, "weekly": 10080}
GROUP_NAMES = {"gemini models": "gemini", "claude and gpt models": "claude_gpt"}
WINDOW_NAMES = {"five hour limit remaining": "five_hour", "weekly limit remaining": "weekly"}


def _model_error(reason):
    return {"models": [], "catalog_status": "unavailable", "reason_code": reason}


def _empty_groups():
    return {group: {window: None for window in WINDOWS} for group in GROUPS}


def _identity(cli=None):
    """Identify the CLI and local config root; a change discards old samples.

    The lazily populated version cache is deliberately excluded. Unrelated
    callers probe agy on their own schedule, so including its result made the
    identity flip mid-refresh and discarded a good sample (or left a refresh
    pending forever when the worker's recomputed identity no longer matched).
    """
    cli = cli or executables.executable("agy")
    if not cli:
        return None
    try:
        stat = os.stat(cli)
    except OSError:
        return None
    root = Path.home()
    return (str(cli), stat.st_size, stat.st_mtime_ns, str(root))


def _terminate(process):
    try:
        if os.name == "nt":
            dsh_control.taskkill_tree(process.pid, 5)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError, PermissionError):
        pass
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run(cli, subcommand):
    """Run one fixed agy subcommand with a hard time and output bound."""
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            [cli, subcommand], cwd=str(Path.home()), env=routing.codex_environment(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        _LOG.info("agy %s failed reason=%s duration=%.3f", subcommand, "command_failed",
                  time.monotonic() - started)
        return None, "command_failed"
    data = bytearray()
    state = {"overflow": False}

    def pump():
        while True:
            try:
                chunk = process.stdout.read(65536)
            except (OSError, ValueError):
                return
            if not chunk:
                return
            if len(data) + len(chunk) > MAX_BYTES:
                state["overflow"] = True
                _terminate(process)
                # Drain without retaining so the worker exits promptly.
                try:
                    while process.stdout.read(65536):
                        pass
                except (OSError, ValueError):
                    pass
                return
            data.extend(chunk)

    from threading import Thread
    reader = Thread(target=pump, name="agy-read", daemon=True)
    reader.start()
    timed_out = False
    try:
        process.wait(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate(process)
    reader.join(2)
    try:
        process.stdout.close()
    except (OSError, ValueError):
        pass
    if state["overflow"]:
        reason = "too_large"
    elif timed_out:
        reason = "timeout"
    elif process.returncode:
        reason = "command_failed"
    else:
        try:
            text = bytes(data).decode("utf-8-sig")
        except UnicodeDecodeError:
            reason = "invalid_output"
        else:
            _LOG.info("agy %s ok bytes=%d duration=%.3f", subcommand, len(data),
                      time.monotonic() - started)
            return text, None
    _LOG.info("agy %s failed reason=%s bytes=%d duration=%.3f", subcommand, reason,
              len(data), time.monotonic() - started)
    return None, reason


# --- model catalog parsing -------------------------------------------------

def _family_and_variant(model):
    if model in FAMILY_ALIASES:
        return FAMILY_ALIASES[model], None
    match = VARIANT_RE.search(model)
    if not match:
        return model, None
    return model[:match.start()], match.group(1)


def family_label(family, display=""):
    if family in FAMILY_LABELS:
        return FAMILY_LABELS[family]
    title = display or ""
    title = DISPLAY_VARIANT_RE.sub("", title)
    title = DISPLAY_SUFFIX_RE.sub("", title)
    return title.strip() or family


def _valid_display(value):
    return isinstance(value, str) and len(value) <= 160 and not CONTROL_RE.search(value)


def _ordered_rows(rows):
    families = []
    grouped = {}
    for index, row in enumerate(rows):
        family = row["family"]
        if family not in grouped:
            grouped[family] = []
            families.append(family)
        grouped[family].append((index, row))
    ordered = []
    for family in families:
        items = grouped[family]
        marked = sorted((item for item in items if item[1]["variant"] in VARIANT_ORDER),
                        key=lambda item: VARIANT_ORDER.index(item[1]["variant"]))
        unmarked = [item for item in items if item[1]["variant"] not in VARIANT_ORDER]
        ordered.extend(row for _, row in marked + unmarked)
    return ordered


def parse_models(text):
    """Parse `agy models` TSV into display rows.

    Returns ``(rows, invalid_count)``. Empty/invalid input yields no rows; the
    caller turns that into an unavailable catalog rather than inventing models.
    """
    rows = []
    seen = set()
    invalid = 0
    text = (text or "").lstrip("﻿")
    for line in text.splitlines():
        if not line.strip():
            continue
        columns = line.split("\t")
        if len(columns) != 2:
            invalid += 1
            continue
        raw_id, display = columns[0].strip(), columns[1].strip()
        if not raw_id or not display or not _valid_display(display):
            invalid += 1
            continue
        try:
            model = routing.normalize_model(raw_id)
        except ValueError:
            invalid += 1
            continue
        if not model:
            invalid += 1
            continue
        if model in seen:
            continue
        seen.add(model)
        family, variant = _family_and_variant(model)
        label = MODEL_LABELS.get(model, display)
        rows.append({
            "id": model,
            "model": model,
            "label": label,
            "family": family,
            "familyLabel": family_label(family, display),
            "variant": variant,
            "efforts": [],
        })
    return _ordered_rows(rows), invalid


# --- quota parsing ---------------------------------------------------------

def _parse_percent(value):
    match = PERCENT_RE.fullmatch(value)
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    if not math.isfinite(number) or number < 0 or number > 100:
        return None
    return number


def _parse_reset(value):
    if not value:
        return None, True
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None, False
    if stamp.tzinfo is None:
        return None, False
    return int(stamp.timestamp() * 1000), True


def parse_usage(text):
    """Parse `agy usage` TSV into the two fixed quota groups.

    Returns a dict with ``groups`` (all four known windows present, missing or
    conflicting ones null), ``partial``, and diagnostic counts. Raises
    ValueError when the sample contains no usable known window.
    """
    found = {}
    valid = unknown = invalid = 0
    partial = False
    text = (text or "").lstrip("﻿")
    for line in text.splitlines():
        if not line.strip():
            continue
        columns = line.split("\t")
        if len(columns) not in (3, 4):
            invalid += 1
            partial = True
            continue
        if not columns[0].strip() or not columns[1].strip() or not columns[2].strip():
            invalid += 1
            partial = True
            continue
        group = GROUP_NAMES.get(columns[0].strip().casefold())
        window = WINDOW_NAMES.get(columns[1].strip().casefold())
        if not group or not window:
            unknown += 1
            continue
        percent = _parse_percent(columns[2].strip())
        if percent is None:
            invalid += 1
            partial = True
            continue
        reset_text = columns[3].strip() if len(columns) == 4 else ""
        resets_at, reset_ok = _parse_reset(reset_text)
        if not reset_ok:
            partial = True
        value = (percent, resets_at)
        found.setdefault((group, window), []).append(value)
        valid += 1
    groups = _empty_groups()
    known = False
    for (group, window), values in found.items():
        known = True
        unique = set(values)
        if len(unique) > 1:
            partial = True
            groups[group][window] = None
            continue
        percent, resets_at = values[0]
        groups[group][window] = {
            "remaining_percent": percent,
            "window_minutes": WINDOWS[window],
            "resets_at_ms": resets_at,
        }
    if not known:
        raise ValueError("invalid_output")
    if any(item is None for windows in groups.values() for item in windows.values()):
        partial = True
    return {"groups": groups, "partial": partial, "valid": valid,
            "unknown": unknown, "invalid": invalid}


# --- shared refresh state --------------------------------------------------

_lock = RLock()
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agy-meta")

_identity_cache = None
_model_entry = None
_model_pending = None
_model_event = None
_model_failure = None
_model_backoff_until = 0.0
_model_backoff = BACKOFF_MIN
_model_task_identity = None

_quota_sample = None
_quota_sample_at = 0.0
_quota_sample_status = None
_quota_failure = None
_quota_pending = False
_quota_event = None
_quota_task = None
_quota_next = 0.0
_quota_backoff_until = 0.0
_quota_backoff = BACKOFF_MIN
_quota_force_last = 0.0
_quota_reset_scheduled = set()


def _discard_for_identity(identity):
    global _identity_cache, _model_entry, _model_failure, _model_backoff_until, _model_backoff
    global _quota_sample, _quota_sample_at, _quota_sample_status, _quota_failure
    global _quota_next, _quota_backoff_until, _quota_backoff, _quota_force_last
    global _quota_reset_scheduled, _model_pending, _model_event, _quota_pending, _quota_event
    global _quota_task
    if _identity_cache == identity:
        return
    _identity_cache = identity
    _model_entry = None
    _model_pending = None
    _model_event = None
    _model_failure = None
    _model_backoff_until = 0.0
    _model_backoff = BACKOFF_MIN
    _quota_pending = False
    _quota_event = None
    _quota_task = None
    _quota_sample = None
    _quota_sample_at = 0.0
    _quota_sample_status = None
    _quota_failure = None
    _quota_next = 0.0
    _quota_backoff_until = 0.0
    _quota_backoff = BACKOFF_MIN
    _quota_force_last = 0.0
    _quota_reset_scheduled = set()


def _model_snapshot(now, reason=None):
    if _model_entry is None:
        return _model_error(reason or "invalid_output")
    age = now - _model_entry["good_at"]
    if age > CATALOG_MAX_AGE:
        return _model_error(_model_failure or "invalid_output")
    status = _model_entry["status"]
    if reason or now >= _model_entry["expires"]:
        status = "stale"
        reason = reason or _model_failure
    return {"models": [dict(row) for row in _model_entry["rows"]],
            "catalog_status": status, "reason_code": reason}


def _refresh_models(identity, cli, event):
    global _model_entry, _model_pending, _model_failure, _model_backoff_until, _model_backoff
    text, reason = _run(cli, "models")
    rows = []
    partial = False
    if text is not None:
        try:
            rows, invalid = parse_models(text)
            partial = bool(invalid)
            if not rows:
                reason = "invalid_output"
                text = None
        except (ValueError, OSError):
            reason = "invalid_output"
            text = None
    now = time.monotonic()
    with _lock:
        if _identity_cache == identity:
            _model_pending = None
            if text is not None:
                _model_entry = {"rows": rows, "status": "partial" if partial else "fresh",
                                "good_at": now, "expires": now + CATALOG_TTL}
                _model_failure = None
                _model_backoff_until = 0.0
                _model_backoff = BACKOFF_MIN
            else:
                _model_failure = reason or "invalid_output"
                _model_backoff_until = now + _model_backoff
                _model_backoff = min(BACKOFF_MAX, max(BACKOFF_MIN, _model_backoff * 2))
        if event is not None:
            event.set()


def models(conversation=""):
    """Return the agy catalog envelope, refreshing in the background."""
    del conversation  # The query uses the service's local CLI identity only.
    global _model_pending, _model_event, _model_task_identity, _model_backoff_until
    cli = executables.executable("agy")
    identity = _identity(cli)
    now = time.monotonic()
    wait_event = None
    with _lock:
        _discard_for_identity(identity)
        if identity is None:
            return _model_error("cli_missing")
        if _model_entry is not None and now < _model_entry["expires"]:
            return _model_snapshot(now)
        if _model_entry is not None:
            stale_before_refresh = True
        else:
            stale_before_refresh = False
        if _model_failure and now < _model_backoff_until:
            return _model_snapshot(now, _model_failure)
        if _model_pending is None:
            _model_pending = identity
            _model_task_identity = identity
            _model_event = event = Event()
            _pool.submit(_refresh_models, identity, cli, event)
            wait_event = None if stale_before_refresh else event
        else:
            wait_event = None if stale_before_refresh else _model_event
        snapshot = _model_snapshot(now, _model_failure if stale_before_refresh else None)
    if wait_event is not None:
        wait_event.wait(COLD_WAIT)
        with _lock:
            return _model_snapshot(time.monotonic(), _model_failure)
    return snapshot


# --- quota refresh ---------------------------------------------------------

def _quota_age_seconds(now_wall):
    """Age in seconds. ``_quota_sample_at`` is an epoch-milliseconds stamp."""
    if _quota_sample is None:
        return math.inf
    return max(0.0, now_wall - _quota_sample_at) / 1000.0


def _quota_age_status(now_wall, now):
    del now  # Kept for callers that already have a monotonic clock reading.
    if _quota_sample is None:
        return "unavailable"
    age = _quota_age_seconds(now_wall)
    if age > QUOTA_EXPIRE:
        return "expired"
    if _quota_failure or age > QUOTA_RECORDED:
        return "stale"
    return _quota_sample_status or "fresh"


def quota_snapshot(*, now=None):
    """Return the current in-memory Aqua quota view without scheduling."""
    now = time.monotonic() if now is None else now
    with _lock:
        now_wall = time.time() * 1000
        refreshing = bool(_quota_pending)
        if _quota_sample is None:
            if refreshing:
                status = "loading"
            elif _quota_failure:
                status = "unavailable"
            else:
                status = "idle"
            return {
                "status": status,
                "refreshing": refreshing,
                "updated_ms": None,
                "reason_code": _quota_failure,
                "groups": _empty_groups(),
            }
        # A recorded sample always keeps its numbers, even after it expires.
        # Losing them turned a merely old snapshot into "unavailable" with no
        # reason code, which is indistinguishable from a hard CLI failure.
        status = _quota_age_status(now_wall, now)
        if _quota_failure:
            reason = _quota_failure
        elif status == "expired":
            reason = "expired"
        else:
            reason = None
        if status == "expired":
            status = "stale"
        return {
            "status": status,
            "refreshing": refreshing,
            "updated_ms": int(_quota_sample_at),
            "reason_code": reason,
            "groups": {group: dict(windows) for group, windows in _quota_sample["groups"].items()},
        }


def _quota_should_refresh(now, now_wall, force, want):
    global _quota_force_last, _quota_reset_scheduled
    if _quota_pending:
        return False
    if now < _quota_backoff_until:
        return False
    if force:
        if now - _quota_force_last < FORCE_MIN_INTERVAL:
            return False
        _quota_force_last = now
        return True
    if not want:
        return False
    if _quota_sample is not None:
        # A known reset that has passed earns one early sample, once per reset.
        for windows in _quota_sample["groups"].values():
            for window in windows.values():
                if not window:
                    continue
                reset = window.get("resets_at_ms")
                if reset is not None and reset <= now_wall and reset not in _quota_reset_scheduled:
                    _quota_reset_scheduled.add(reset)
                    return True
    return bool(now >= _quota_next)


def _refresh_quota(event, identity=None, token=None):
    """Run one usage query and commit it only while it still owns the state.

    ``identity`` is captured when the refresh is scheduled. Recomputing it here
    made the worker compare against a moving target (the version cache is
    populated by other callers), silently drop the result and leave
    ``_quota_pending`` stuck forever. ``token`` identifies the scheduled task;
    ``_discard_for_identity`` invalidates it when the CLI changes.
    """
    global _quota_sample, _quota_sample_at, _quota_sample_status, _quota_failure
    global _quota_pending, _quota_event, _quota_task, _quota_next
    global _quota_backoff_until, _quota_backoff
    cli = executables.executable("agy")
    if identity is None:
        identity = _identity(cli)
    text, reason = _run(cli, "usage") if cli else (None, "cli_missing")
    parsed = None
    if text is not None:
        try:
            parsed = parse_usage(text)
        except (ValueError, OSError):
            reason = "invalid_output"
    now = time.monotonic()
    now_wall = time.time() * 1000
    with _lock:
        live = token is not None and _quota_task is token
        # A bare call (`_refresh_quota(None)`) is still useful as a manual
        # probe, but never while a scheduled task owns the state.
        manual = token is None and event is None and _quota_task is None
        if live or manual:
            if manual and _identity_cache != identity:
                _discard_for_identity(identity)
            # Clear the scheduling state before publishing the result so a
            # poll can never observe "sample set but still pending".
            _quota_pending = False
            _quota_event = None
            _quota_task = None
            if parsed is not None:
                _quota_sample = parsed
                _quota_sample_at = now_wall
                _quota_sample_status = "partial" if parsed["partial"] else "fresh"
                _quota_failure = None
                _quota_backoff_until = 0.0
                _quota_backoff = BACKOFF_MIN
                _quota_next = now + QUOTA_TTL
            else:
                _quota_failure = reason or "invalid_output"
                _quota_backoff = min(BACKOFF_MAX, max(BACKOFF_MIN, _quota_backoff * 2))
                _quota_backoff_until = now + _quota_backoff
                _quota_next = _quota_backoff_until
        if event is not None:
            event.set()


def quota(*, force=False, want=False):
    """Return the agy quota snapshot, scheduling an allowed background refresh."""
    global _quota_pending, _quota_event, _quota_task
    cli = executables.executable("agy")
    identity = _identity(cli)
    now = time.monotonic()
    now_wall = time.time() * 1000
    with _lock:
        _discard_for_identity(identity)
        if identity is None:
            return {
                "status": "unavailable", "refreshing": False, "updated_ms": None,
                "reason_code": "cli_missing", "groups": _empty_groups(),
            }
        if _quota_should_refresh(now, now_wall, force, want):
            _quota_pending = True
            _quota_event = Event()
            _quota_task = token = object()
            _pool.submit(_refresh_quota, _quota_event, identity, token)
            _quota_next = math.inf
        return quota_snapshot(now=now)


def quota_fingerprint(snapshot):
    """Only stable fields participate; age and countdowns change every poll."""
    if not isinstance(snapshot, dict):
        return None
    groups = snapshot.get("groups") or {}
    windows = []
    for group in GROUPS:
        values = groups.get(group) or {}
        for window in WINDOWS:
            item = values.get(window)
            windows.append(None if item is None else (
                item.get("remaining_percent"), item.get("window_minutes"), item.get("resets_at_ms")))
    return [snapshot.get("status"), bool(snapshot.get("refreshing")), snapshot.get("updated_ms"),
            snapshot.get("reason_code"), windows]


def reset_caches():
    """Test hook: drop the process-local cache without running a query."""
    global _identity_cache, _model_entry, _model_failure, _model_backoff_until, _model_backoff
    global _model_pending, _model_event, _model_task_identity
    global _quota_sample, _quota_sample_at, _quota_sample_status, _quota_failure
    global _quota_pending, _quota_event, _quota_task, _quota_next
    global _quota_backoff_until, _quota_backoff
    global _quota_force_last, _quota_reset_scheduled
    with _lock:
        _identity_cache = None
        _model_entry = None
        _model_pending = None
        _model_event = None
        _model_failure = None
        _model_backoff_until = 0.0
        _model_backoff = BACKOFF_MIN
        _model_task_identity = None
        _quota_sample = None
        _quota_sample_at = 0.0
        _quota_sample_status = None
        _quota_failure = None
        _quota_pending = False
        _quota_event = None
        _quota_task = None
        _quota_next = 0.0
        _quota_backoff_until = 0.0
        _quota_backoff = BACKOFF_MIN
        _quota_force_last = 0.0
        _quota_reset_scheduled = set()
