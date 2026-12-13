"""Resolve the Monitor's Codex home before handing work to another directory."""
import os
from pathlib import Path


def _data_home(variable, default, env=None, *, cwd=None, resolve=True):
    env = os.environ if env is None else env
    profile = env.get("USERPROFILE" if os.name == "nt" else "HOME")
    if not profile and os.name == "nt" and env.get("HOMEPATH"):
        profile = os.path.join(env.get("HOMEDRIVE", ""), env["HOMEPATH"])
    home = Path(env.get(variable) or default)
    if home.parts and home.parts[0] == "~":
        home = Path(profile or Path.home()).joinpath(*home.parts[1:])
    else:
        home = home.expanduser()
    if cwd is not None:
        home = cwd / home
    return home.resolve() if resolve else Path(os.path.abspath(home))


def codex_home(env=None, *, cwd=None, resolve=True):
    return _data_home("CODEX_HOME", "~/.codex", env, cwd=cwd, resolve=resolve)


def dsh_home(env=None, *, cwd=None, resolve=True):
    return _data_home("DSH_HOME", "~/.dsh", env, cwd=cwd, resolve=resolve)


def monitor_connection(config):
    """Find the installer-owned registration, including the original unversioned entry."""
    for name, entry in config.get("mcpServers", {}).items():
        args = entry.get("args") if isinstance(entry, dict) else None
        if isinstance(args, list) and "${PLUGIN_ROOT}/server.py" in args and "--monitor-connection=" + name in args:
            return name
    return "monitor"


def monitor_env(entry, target):
    return {**os.environ, **{k: str(v).replace('${PLUGIN_ROOT}', str(target))
                             for k, v in entry.get('env', {}).items()}}


def codex_environment():
    # The dispatch clients use their own auth stores. Only Monitor settings from the
    # host's namespace are part of the dispatch environment.
    settings = {"ANTIGRAVITY_SCRATCH_DIR", *("ANTIGRAVITY_MONITOR_" + suffix for suffix in (
        "CODEX_PATH", "DSH_PATH", "CLAUDE_PATH", "AGY_PATH", "CODEX_MODEL", "CODEX_MODEL_POLICY", "CODEX_TRANSPORT",
        "DSH_EFFORT", "DSH_STORED_AUTH", "PYTHON", "VERIFY_READ_ONLY", "WRITE_SANDBOX",
        "CONTEXT_PACK", "CONTEXT_PACK_CHARS"))}
    env = {key: os.environ[key] for key in os.environ if "ANTIGRAVITY" not in key.upper() or key.upper() in settings}
    env["CODEX_HOME"] = str(codex_home())
    if env.get("DSH_HOME"):
        env["DSH_HOME"] = str(dsh_home())
    return env
