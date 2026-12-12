"""Read picker-visible models from the local Codex app-server over stdio."""
from monitor_language import localize
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import lru_cache
from threading import Lock

import agy_cli
import dispatch_workspace
import dsh_control
import executables
import routing
from run_models import signature

TIMEOUT = 8
MAX_MODELS = 256
MAX_EFFORTS = 16
MAX_BYTES = 64 * 1024
MAX_CONCURRENT = 4
ADVANCED_EFFORTS = ("max", "ultra", "persistent")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_MODEL_ALIASES = (
    ("ANTHROPIC_MODEL", "default"),
    ("ANTHROPIC_DEFAULT_OPUS_MODEL", "opus"),
    ("ANTHROPIC_DEFAULT_SONNET_MODEL", "sonnet"),
    ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "haiku"),
)


def supported_efforts(item):
    supported = item.get("supportedReasoningEfforts")
    if not isinstance(supported, list):
        return []
    return [e["reasoningEffort"] for e in supported[:MAX_EFFORTS]
            if isinstance(e, dict) and isinstance(e.get("reasoningEffort"), str)
            and 0 < len(e["reasoningEffort"]) <= 64]


def check_effort(model, effort, levels):
    # Some CLIs silently cap a requested effort. Unlisted custom models have
    # no authoritative constraints here, so their provider remains in charge.
    if levels and effort not in levels:
        raise ValueError(localize("模型 {0} 不支持 {1}，请在面板选择以下档位之一：{2}", model, effort, ", ".join(levels)))


def project_directory(conversation, cwd=""):
    if conversation:
        routing.identity(conversation)
    if cwd:
        project = Path(cwd)
        if not project.is_absolute() or not project.is_dir():
            raise ValueError(localize("找不到面板所选的项目目录"))
        return project.resolve()
    if not conversation:
        return None
    with routing.connection() as db:
        if db is not None:
            rows = db.execute("""SELECT cwd,json_extract(trace,'$.workdir') FROM jobs WHERE conversation=?
                AND (status='pending' OR started IS NOT NULL)
                AND (cwd!='' OR json_extract(trace,'$.workdir') IS NOT NULL)
                ORDER BY (status='pending') DESC, CASE WHEN status='pending' THEN created END ASC,
                         created DESC,rowid DESC LIMIT 16""", (conversation,))
            for row in rows:
                for directory in (row[1], row[0]):
                    if directory and Path(directory).is_dir():
                        return Path(directory)
    return None


def effective_setting(config, key):
    profile = (config.get("profiles") or {}).get(config.get("profile")) or {}
    return profile.get(key) or config.get(key)


def service_tier(config):
    tier = effective_setting(config, "service_tier")
    return "fast" if tier in ("fast", "priority") else tier or "default"


async def _cleanup(process):
    try:
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 0.5)
    except (asyncio.TimeoutError, OSError):
        pass
    finally:
        try:
            if os.name == "nt":
                if process.returncode is None:
                    await asyncio.to_thread(dsh_control.taskkill_tree, process.pid, 5)
                    if process.returncode is None:
                        process.kill()
            else:
                # The group can still own the stdout pipe after its leader exits.
                os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            # asyncio exposes no public close method for a subprocess StreamReader.
            stdin = process.stdin.transport if process.stdin else None
            if stdin is not None and getattr(stdin, "_loop", True) is not None:
                stdin.abort()
            stdout = process._transport.get_pipe_transport(1) if getattr(process, "_transport", None) else None
            if stdout is not None and not stdout.is_closing():
                stdout.close()
        try:
            await asyncio.wait_for(process.wait(), 1)
        except asyncio.TimeoutError:
            pass


async def _finish(task):
    """Keep ownership through repeated caller cancellation, then propagate it."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


@asynccontextmanager
async def native_requests(command, launch_dir, env=None):
    command = [*command, "app-server"]
    if os.name == "nt":
        # Use the interpreter itself so the asyncio PID owns the Job, even in a venv.
        command = [sys._base_executable, "-I", str(Path(__file__).with_name("windows_job.py")), *command]
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(*command, cwd=launch_dir,
        env=env if env is not None else routing.codex_environment(), start_new_session=os.name != "nt",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL,
        limit=2_000_000, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    try:
        process = await _finish(spawn)
    except asyncio.CancelledError:
        if not spawn.cancelled():
            await _finish(asyncio.create_task(_cleanup(spawn.result())))
        raise
    async def send(message):
        process.stdin.write(json.dumps(message).encode() + b"\n")
        await process.stdin.drain()

    async def request(number, method, params):
        message = dict(id=number, method=method)
        if params is not None:
            message["params"] = params
        await send(message)
        while line := await process.stdout.readline():
            try:
                reply = json.loads(line.decode('utf-8', 'replace'))
            except ValueError:
                continue
            if not isinstance(reply, dict):
                continue
            if reply.get("id") == number:
                if "error" in reply or not isinstance(reply.get("result"), dict):
                    raise ValueError(localize("Codex 拒绝了 {0} 请求", method))
                return reply["result"]
        raise ValueError(localize("Codex 在 {0} 返回前关闭了连接", method))

    try:
        await request(1, "initialize", {"clientInfo": {"name": "antigravity-monitor",
                                                      "title": "Codex Monitor", "version": "1"}})
        await send({"method": "initialized"})
        yield request
    finally:
        await _finish(asyncio.create_task(_cleanup(process)))


def dsh_models(conversation, cwd=""):
    import dispatch_worker
    directory = project_directory(conversation, cwd) or Path.cwd()
    env = routing.codex_environment()
    args = dispatch_worker.dsh_command(directory, env) + ["headless"]
    if env.get("ANTIGRAVITY_MONITOR_DSH_STORED_AUTH") == "1":
        args += ["--patch", str(routing.ROOT / "dsh-stored-auth.yml")]
    args += ["--patch", str(routing.ROOT / "dsh-catalog.yml")]
    if os.name == "nt":
        args = [sys._base_executable, "-I", str(routing.ROOT / "windows_job.py"), *args]
    result = subprocess.run(args, cwd=directory, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode or len(result.stdout) > MAX_BYTES:
        raise ValueError(localize("模型目录暂不可用"))
    return json.loads(result.stdout)


def agy_models(conversation, cwd=""):
    """Return the bounded agy catalog envelope.

    ``conversation`` is accepted for interface parity; the CLI identity and
    cache belong to the local service, not to a browser-supplied project.
    """
    return agy_cli.models(conversation)


def claude_settings_path():
    return Path.home() / ".claude" / "settings.json"


def _claude_saved(conversation):
    """Read the panel's saved Claude choice without changing the settings file."""
    if not conversation:
        return None, None, None
    try:
        routing.identity(conversation)
        with routing.connection() as db:
            if db is not None and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='claude_settings'").fetchone():
                row = db.execute("SELECT model,effort,fallback FROM claude_settings WHERE conversation=?",
                                 (conversation,)).fetchone()
                if row:
                    return tuple(row)
    except (OSError, ValueError, sqlite3.Error):
        pass
    return None, None, None


def claude_models(conversation, cwd=""):
    """Return the deduplicated Claude CLI aliases and the panel's saved choice.

    A missing or malformed ~/.claude/settings.json is a normal first-run state:
    report it in ``reason`` instead of failing the picker.
    """
    settings = None
    reason = ""
    try:
        settings = json.loads(claude_settings_path().read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            settings, reason = None, localize("Claude Code 设置格式无效")
    except FileNotFoundError:
        reason = localize("未找到 ~/.claude/settings.json，请先运行 Claude Code 完成配置。")
    except (OSError, ValueError, UnicodeError) as exc:
        reason = localize("无法读取 ~/.claude/settings.json：{0}", exc)
    if reason:
        # A missing settings file is a first-run state: keep the picker empty and
        # explain why instead of inventing aliases or failing the request.
        _, _, saved_fallback = _claude_saved(conversation)
        return {"models": [], "configured": None, "fallback": saved_fallback or None, "reason": reason}
    env = settings.get("env") if settings else None
    env = env if isinstance(env, dict) else {}

    models = []
    seen = set()
    for key, role in CLAUDE_MODEL_ALIASES:
        value = env.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        model = value.strip()
        if model in seen:
            continue
        seen.add(model)
        models.append({"id": model, "label": f"{model} · {role}", "configured": False,
                       "efforts": list(CLAUDE_EFFORTS)})

    saved_model, saved_effort, saved_fallback = _claude_saved(conversation)
    configured = saved_model or (env.get("ANTHROPIC_MODEL")
                                 if isinstance(env.get("ANTHROPIC_MODEL"), str) else None)
    configured = configured.strip() if isinstance(configured, str) and configured.strip() else None
    if configured and configured not in seen:
        models.append({"id": configured, "label": f"{configured} · panel", "configured": False,
                       "efforts": list(CLAUDE_EFFORTS)})
        seen.add(configured)
    for row in models:
        row["configured"] = row["id"] == configured
    fallback = saved_fallback
    if not isinstance(fallback, str) or not fallback.strip():
        candidate = env.get("ANTHROPIC_FALLBACK_MODEL")
        if not isinstance(candidate, str) or not candidate.strip():
            candidate = settings.get("fallbackModel") if settings else None
        fallback = candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return {"models": models, "configured": configured, "fallback": fallback}


async def project_tier(request, cwd):
    result = await request(2, "config/read", {"cwd": str(cwd), "includeLayers": False})
    config = result.get("config")
    if not isinstance(config, dict):
        raise ValueError(localize("Codex 配置响应无效"))
    return service_tier(config)


async def query(command, cwd, env=None, *, read_speed=False):
    launch_dir = cwd
    if read_speed and not Path(cwd).is_dir():
        # The next task directory may not yet exist when the toolbar reads its config.
        launch_dir = next((parent for parent in Path(cwd).parents if parent.is_dir()), cwd)
    async with native_requests(command, launch_dir, env) as request:
        if read_speed:
            return await project_tier(request, cwd) == "fast"
        configured_model = (env or os.environ).get("ANTIGRAVITY_MONITOR_CODEX_MODEL", "").strip()
        cursor = None
        models = {}
        size = len('{"models": []}')

        def catalog():
            # A configured ID can be absent from this CLI's visible list. Report
            # it separately so the picker never invents availability or efforts.
            payload = {"models": list(models.values())}
            try:
                missing = routing.normalize_model(configured_model)
            except ValueError:
                missing = None
            if missing and missing not in models:
                extra = {"unlistedConfiguredModel": missing}
                if size + len(json.dumps(extra)) <= MAX_BYTES:
                    payload.update(extra)
            return payload

        for page in range(32):
            result = await request(page + 2, "model/list", dict(cursor=cursor, limit=100, includeHidden=False))
            if not isinstance(result.get("data"), list):
                raise ValueError(localize("模型目录格式无效"))
            if page == 0 and result["data"] and not configured_model:
                try:
                    settings = await request(1000, "config/read", {"cwd": str(cwd), "includeLayers": False})
                    config = settings.get("config")
                    if isinstance(config, dict):
                        configured_model = effective_setting(config, "model")
                except (ValueError, OSError):
                    pass  # Some CLI versions expose only the catalog default.
            for item in result["data"]:
                if not isinstance(item, dict) or item.get("hidden"):
                    continue
                try:
                    model = routing.normalize_model(item.get("model"))
                except ValueError:
                    continue
                if model and model not in models:
                    display = item.get("displayName")
                    efforts = supported_efforts(item)
                    row = dict(model=model, displayName=display[:160] if isinstance(display, str) else model,
                               efforts=efforts)
                    if model == configured_model or not configured_model and item.get("isDefault") is True:
                        row["configured"] = True
                    row_size = len(json.dumps(row)) + (2 if models else 0)
                    if size + row_size > MAX_BYTES:
                        return catalog()
                    size += row_size
                    models[model] = row
                    if len(models) >= MAX_MODELS:
                        return catalog()
            cursor = result.get("nextCursor")
            if not cursor:
                return catalog()
        raise ValueError(localize("模型目录页数超出限制"))


_cache = {}


def _configuration(conversation, cwd="", *, catalog=True, pending=None, cli=None):
    cwd = project_directory(conversation, cwd)
    if catalog:
        cwd = cwd or Path.cwd()
    else:
        cwd = dispatch_workspace.existing_speed_directory(conversation, cwd, pending)
    # Reuse the availability check only within this poll. A later poll or a
    # separate picker request must see external CLI replacements.
    cli = cli or executables.executable("codex")
    if not cli:
        raise ValueError(localize("未找到 Codex CLI"))
    command = executables.codex_command(cli)
    env = routing.codex_environment()
    home = Path(env["CODEX_HOME"])
    paths = [Path(cli), *map(Path, command), home / "config.toml",
             *(parent / ".codex" / "config.toml" for parent in (cwd, *cwd.parents))]
    if catalog:
        paths.extend((home / "auth.json", home / "models_cache.json"))
    stamps = tuple(signature(p) for p in dict.fromkeys(paths))
    digest = hashlib.sha256(repr(sorted(env.items())).encode("utf-8", "surrogatepass")).digest()
    return (cli, tuple(command), cwd, home, stamps, digest), command, cwd, env


# Dashboard polling is synchronous. Only cold/changed projects start a bounded
# background read, so a slow CLI never blocks dispatch or the 800 ms poll.
_speed_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="codex-speed")
_speed_lock = Lock()
_speed_cache = {}
_speed_pending = set()


def _refresh_speed(key, command, project, env):
    try:
        value = asyncio.run(asyncio.wait_for(query(command, project, env, read_speed=True), TIMEOUT))
    except Exception:
        value = None  # Unsupported, unavailable or malformed CLI configuration.
    with _speed_lock:
        _speed_pending.discard(key)
        if len(_speed_cache) >= 32 and key not in _speed_cache:
            _speed_cache.pop(next(iter(_speed_cache)))
        _speed_cache[key] = (time.monotonic() + (300 if value is not None else 15), value)


def configured_fast(conversation, cwd="", pending=None, *, cli=None):
    if os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1":
        return None
    try:
        key, command, project, env = _configuration(conversation, cwd, catalog=False, pending=pending, cli=cli)
    except (OSError, ValueError):
        return None
    with _speed_lock:
        expires, value = _speed_cache.get(key, (0, None))
        if expires <= time.monotonic() and key not in _speed_pending and len(_speed_pending) < 2:
            _speed_pending.add(key)
            _speed_pool.submit(_refresh_speed, key, command, project, env)
        return value


@lru_cache(maxsize=1)
def _resources(loop):
    # The MCP server runs a single asyncio loop. Never reuse tasks across loop lifetimes.
    return asyncio.Semaphore(MAX_CONCURRENT), asyncio.Semaphore(MAX_CONCURRENT), {}


async def available_models(conversation, cwd=""):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TIMEOUT
    probes, slots, flights = _resources(loop)

    async def lookup():
        await probes.acquire()
        probe = asyncio.create_task(asyncio.to_thread(_configuration, conversation, cwd))
        def probe_done(task):
            # Cancelling a caller cannot stop a stat/SQLite operation already in a thread.
            probes.release()
            if not task.cancelled():
                task.exception()
        probe.add_done_callback(probe_done)
        key, command, project, env = await asyncio.shield(probe)
        cached = _cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        async def fetch():
            async with slots:
                models = await query(command, project, env)
                if len(_cache) >= 32:
                    _cache.pop(next(iter(_cache)))
                _cache[key] = (time.monotonic() + 30, models)
                return models

        def finished(task):
            if flights.get(key) is task:
                del flights[key]
            if not task.cancelled():
                task.exception()  # A timed-out or disconnected panel may have left.

        task = flights.get(key)
        if task is None or task.done():
            task = loop.create_task(asyncio.wait_for(fetch(), max(0, deadline - loop.time())))
            flights[key] = task
            task.add_done_callback(finished)
        return await asyncio.shield(task)

    return await asyncio.wait_for(lookup(), max(0, deadline - loop.time()))
