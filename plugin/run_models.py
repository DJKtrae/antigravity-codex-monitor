"""Read per-dispatch model facts from the host transcript and DSH's native session log."""
import json
import os
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from codex_paths import dsh_home as _configured_dsh_home


def dsh_home():
    """DSH root for the bound/frozen scope, else process configuration."""
    try:
        import monitor_context
    except ImportError:
        return _configured_dsh_home()
    scope = monitor_context.bound_scope()
    return scope.dsh_home if scope is not None else _configured_dsh_home()

try:
    from compression import zstd
except ImportError:
    try:
        from backports import zstd
    except ImportError:
        try:
            import zstandard as zstd
        except ImportError:
            zstd = None


EFFORT = re.compile(r"(?:-(?:tiered-)?|\s+\()(none|off|minimal|low|medium|high|xhigh|max|ultra|persistent|auto)\)?$", re.I)

# Built-in model catalog shipped by @deepseek-ai/dsh-llm-deepseek.
DSH_MODEL_NAMES = {"deepseek-flash": "DeepSeek-V4.1-Flash", "deepseek-v4-pro": "DeepSeek-V4-Pro"}


def split_model(model, effort=None):
    if not isinstance(model, str) or not model:
        return "", ""
    match = EFFORT.search(model)
    level = effort if isinstance(effort, str) else ""
    if match:
        level = level or match.group(1).lower()
        model = model[:match.start()]
    return model, level


def signature(path):
    try:
        st = path.stat()
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def _dispatch_id(call):
    if not isinstance(call, dict):
        return None
    args = call.get("args")
    if not isinstance(args, dict):
        return None
    name = call.get("name", "")
    if name == "call_mcp_tool":
        if str(args.get("ToolName", "")).strip('"') != "open_codex_monitor":
            return None
        if "codex-monitor" not in str(args.get("ServerName", "")).replace("_", "-"):
            return None
        args = args.get("Arguments")
    elif name != "open_codex_monitor" and not str(name).endswith("_open_codex_monitor"):
        return None
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    return args.get("dispatch_id") if isinstance(args, dict) and args.get("prompt") else None


@lru_cache(maxsize=24)
def _transcript(path, stamp):
    found = {}
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if "open_codex_monitor" not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or not isinstance(rec.get("model"), str):
                    continue
                for call in rec.get("tool_calls") or ():
                    did = _dispatch_id(call)
                    if isinstance(did, str):
                        try:
                            ts = datetime.fromisoformat(rec["created_at"].replace("Z", "+00:00")).timestamp() * 1000
                        except (ValueError, KeyError, AttributeError, OSError, OverflowError):
                            ts = 0
                        found.setdefault(did, []).append((ts, split_model(rec["model"], rec.get("reasoning_effort"))))
    except (OSError, UnicodeError):
        pass
    return found


def transcript_paths(cid):
    if not re.fullmatch(r"[\w.-]+", cid) or cid in (".", ".."):
        return ()
    return tuple(root / cid / ".system_generated/logs" / filename for root in brain_roots()
                 for filename in ("transcript_full.jsonl", "transcript.jsonl"))


def brain_roots():
    base = Path.home() / ".gemini"
    return base / "antigravity/brain", base / "antigravity-cli/brain"


def dispatcher(job):
    for path in transcript_paths(job["conversation"]):
        stamp = signature(path)
        if stamp:
            matches = _transcript(path, stamp).get(job["id"])
            if matches:
                return min(matches, key=lambda item: abs(item[0] - job["created"]))[1]
    return "", ""


@lru_cache(maxsize=64)
def _dsh_turns(path, stamp):
    """Associate request headers with native turns, including an inherited header on resume."""
    turns = []
    model = effort = display = ""
    try:
        opener = zstd.open if path.suffix == ".zstd" else open
        with opener(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                kind = rec.get("type")
                data = rec.get("data")
                if kind == "turn/start" and isinstance(rec.get("time"), (int, float)):
                    turns.append([rec["time"], "", "", "", None])
                elif kind == "request/header" and isinstance(data, dict):
                    header = data.get("header")
                    config = header.get("config") if isinstance(header, dict) else None
                    if not isinstance(config, dict):
                        continue
                    model, effort = config.get("model", ""), config.get("reasoningEffort", "")
                    display = config.get("modelDisplayName") or (
                        DSH_MODEL_NAMES.get(model, "") if config.get("provider") in ("deepseek-official", "deepseek-account") else "")
                    if turns:
                        turns[-1][1:4] = [model, effort, display]
                elif kind == "request/context" and turns and isinstance(data, dict):
                    active = data.get("model") or model
                    turns[-1][1:4] = [active, effort, display if active == model else ""]
                elif kind == "assistant/message" and turns and isinstance(data, dict):
                    usage = data.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    cached = usage.get("cacheReadTokens")
                    counts = [usage.get("inputTokens"), usage.get("outputTokens"), usage.get("cacheWriteTokens", 0)]
                    if not all(type(n) is int and n >= 0 for n in counts):
                        continue
                    uncached, output, written = counts
                    cache_known = type(cached) is int and cached >= 0
                    # DSH stores uncached input separately from cache reads and writes.
                    input_total = uncached + (cached if cache_known else 0) + written
                    total = usage.get("totalTokens", input_total + output)
                    if type(total) is not int or total < 0:
                        continue
                    if not cache_known and total >= input_total + output:
                        input_total = total - output
                    if turns[-1][4] is None:
                        turns[-1][4] = {"scope": "turn", "input": 0, "cached": 0, "output": 0, "total": 0}
                    accumulated = turns[-1][4]
                    if not cache_known:
                        accumulated.pop("cached", None)
                    elif "cached" in accumulated:
                        accumulated["cached"] += cached
                    for key, value in (("input", input_total), ("output", output), ("total", total)):
                        accumulated[key] += value
    except (OSError, EOFError, UnicodeError, KeyError, TypeError, AttributeError, ValueError, getattr(zstd, "ZstdError", OSError)):
        pass  # An active session may still be writing its last frame.
    return turns


def dsh_paths(sid):
    if not isinstance(sid, str) or not re.fullmatch(r"session-[\w-]+", sid):
        return ()
    root = dsh_home() / "sessions"
    return sorted(root.glob(f"*/{sid}/session.v*.jsonl*"), reverse=True)


def dsh(job, trace):
    for path in dsh_paths(trace.get("session_id")):
        if path.suffix not in (".jsonl", ".zstd") or (path.suffix == ".zstd" and zstd is None):
            continue
        turns = _dsh_turns(path, signature(path))
        for ts, model, effort, display, usage in turns:
            if ts >= job["started"] and (job["status"] == "running" or ts <= job["updated"]):
                return (*tuple(v if isinstance(v, str) else "" for v in (model, effort, display)), usage)
    return "", "", "", None


def labels(job, trace):
    model, effort = trace.get("dispatcher_model", ""), trace.get("dispatcher_effort", "")
    if not model or not effort:
        logged_model, logged_effort = dispatcher(job)
        model, effort = logged_model or model, logged_effort or effort
    result = {"dispatcher_model": model, "dispatcher_effort": effort}
    if job["executor"] == "claude":
        result["model"] = trace.get("model") or trace.get("claude_model", "")
        if trace.get("claude_effort"):
            result["effort"] = trace["claude_effort"]
    if job["executor"] == "agy":
        # Only a model the CLI explicitly reports is an observed run model.
        reported = trace.get("reported_model")
        if isinstance(reported, str) and reported:
            result["model"] = reported
            display = trace.get("reported_model_display")
            if isinstance(display, str) and display:
                result["model_display"] = display
        # The panel's generic medium effort has no meaning for agy; its
        # intensity is already part of the chosen model ID.
    if job["executor"] == "dsh":
        model, effort = trace.get("model", ""), trace.get("effort", "")
        display = trace.get("model_display", "")
        logged_model, logged_effort, logged_display, usage = dsh(job, trace)
        model, effort = logged_model or model, logged_effort or effort
        display = logged_display or display
        if usage is not None:
            result["tokens"] = usage
        result.update(model=model, model_display=display, effort=effort)
    return {key: value for key, value in result.items() if value}
