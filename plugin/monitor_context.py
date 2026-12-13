"""Resolve the immutable data-ownership scope for one Monitor caller.

A scope names the host, the registered profile, the dispatch ledger, the
native Codex and DSH homes, the workspace scratch root and the effective
policy.  It is resolved from the process start-up configuration (or from an
explicitly registered profile), never from a browser-supplied path.

The registry in the per-user runtime directory records the canonical homes
for a profile.  Registration validates the profile name and the roots so a
malicious name or a symlink cannot move the ledger or a native home outside
the registered directory.
"""

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from contextvars import ContextVar
from pathlib import PureWindowsPath
from types import MappingProxyType

if __package__:
    from . import codex_paths
else:
    import codex_paths


LEDGER_NAME = "antigravity-monitor.sqlite"
REGISTRY_FILE = "profiles.json"
RUNTIME_DIR_ENV = "ANTIGRAVITY_MONITOR_RUNTIME_DIR"
_HOSTS = ("antigravity", "dsh")
_DATA_MODES = ("shared", "host", "profile")

_scope_override = ContextVar("monitor_scope", default=None)


def _runtime_dir():
    override = os.environ.get(RUNTIME_DIR_ENV, "").strip()
    if override:
        return codex_paths.Path(override)
    local = os.environ.get("LOCALAPPDATA")
    return (codex_paths.Path(local) if local else codex_paths.Path.home() / "AppData" / "Local") / "CodexMonitor"


def registry_path():
    return _runtime_dir() / REGISTRY_FILE


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = codex_paths.Path(file.name)
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _valid_profile_name(profile):
    if not isinstance(profile, str) or not profile:
        return False
    if profile in (".", "..") or any(c in profile for c in "/\\:\0"):
        return False
    if os.name == "nt":
        if profile.endswith((" ", ".")) or any(c in profile for c in '<>"|?*'):
            return False
        is_reserved = getattr(os.path, "isreserved", None)
        if is_reserved is not None and is_reserved(profile):
            return False
        if not is_reserved and PureWindowsPath(profile).is_reserved():
            return False
    return True


def _absolute_root(value, field):
    """Validate a registered root without following an escaping symlink."""
    path = codex_paths.Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{field} must be an absolute path")
    absolute = codex_paths.Path(os.path.abspath(path))
    resolved = path.resolve()
    if os.path.normcase(str(absolute)) != os.path.normcase(str(resolved)):
        # A symlink or junction would silently map the native root elsewhere.
        raise ValueError(f"{field} must not resolve through a symbolic link")
    if resolved == codex_paths.Path(resolved.anchor):
        raise ValueError(f"{field} must not be a filesystem root")
    return resolved


def ledger_identity(path):
    return hashlib.sha256(os.path.normcase(str(path)).encode("utf-8", "surrogatepass")).hexdigest()[:24]


class Scope(Mapping):
    """An immutable name-to-value view of one resolved data scope."""

    __slots__ = ("host", "profile", "ledger_path", "ledger_id", "codex_home", "dsh_home",
                 "worktree_root", "policy", "registered", "_data")

    _FIELDS = ("host", "profile", "ledger_id", "ledger_path", "codex_home", "dsh_home",
               "worktree_root", "policy", "registered")

    def __init__(self, *, host, profile, ledger_path, codex_home, dsh_home, worktree_root,
                 policy, registered):
        ledger_path = codex_paths.Path(ledger_path)
        data = {
            "host": host,
            "profile": profile,
            "data_mode": policy.get("data_mode", "shared"),
            "ledger_path": ledger_path,
            "ledger_id": ledger_identity(ledger_path),
            "codex_home": codex_paths.Path(codex_home),
            "dsh_home": codex_paths.Path(dsh_home),
            "worktree_root": codex_paths.Path(worktree_root),
            "policy": MappingProxyType(dict(policy)),
            "registered": bool(registered),
        }
        for name in self._FIELDS:
            object.__setattr__(self, name, data[name])
        object.__setattr__(self, "_data", MappingProxyType(data))

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    def __repr__(self):
        return f"Scope(host={self.host!r}, profile={self.profile!r}, ledger_path={str(self.ledger_path)!r})"

    def as_record(self):
        """A JSON-safe snapshot frozen into a worker launch."""
        return {
            "host": self.host,
            "profile": self.profile,
            "ledger_path": str(self.ledger_path),
            "ledger_id": self.ledger_id,
            "codex_home": str(self.codex_home),
            "dsh_home": str(self.dsh_home),
            "worktree_root": str(self.worktree_root),
            "policy": dict(self.policy),
            "registered": self.registered,
        }

    def replace_ledger(self, path):
        return Scope(host=self.host, profile=self.profile, ledger_path=path,
                     codex_home=self.codex_home, dsh_home=self.dsh_home,
                     worktree_root=self.worktree_root, policy=dict(self.policy),
                     registered=self.registered)

    @classmethod
    def from_record(cls, record):
        if not isinstance(record, Mapping) or not record.get("ledger_path"):
            raise ValueError("Invalid Monitor scope record")
        return cls(
            host="dsh" if record.get("host") == "dsh" else "antigravity",
            profile=str(record.get("profile") or ""),
            ledger_path=record["ledger_path"],
            codex_home=record["codex_home"],
            dsh_home=record["dsh_home"],
            worktree_root=record["worktree_root"],
            policy=record.get("policy") or {},
            registered=bool(record.get("registered")),
        )


def bound_scope():
    """The explicitly bound scope, or ``None`` for legacy/unowned callers."""
    return _scope_override.get()


def current_scope():
    override = _scope_override.get()
    return override if override is not None else resolve()


def use_scope(scope):
    """Bind an explicit scope for the current context (request or worker)."""
    token = _scope_override.set(scope)
    return _ScopeBinding(token)


class _ScopeBinding:
    __slots__ = ("token",)

    def __init__(self, token):
        self.token = token

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        _scope_override.reset(self.token)
        return False


def _default_policy(data_mode):
    return {
        "data_mode": data_mode,
        "write_sandbox": os.environ.get("ANTIGRAVITY_MONITOR_WRITE_SANDBOX", "full-access"),
        "read_only": os.environ.get("ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY") == "1",
    }


def install_has_shared_data(codex_home):
    """True when this installation already has shared state worth preserving.

    A new DSH install may default to profile ledgers.  An installation with a
    shared ledger or an older shared launcher log keeps its current mode so an
    upgrade never strands existing tasks in a new database.  A registry of
    profile installs does not itself imply shared data.
    """
    home = codex_paths.Path(codex_home)
    return ((home / LEDGER_NAME).is_file()
            or (home / "codex-worker-dispatches.json").is_file())


def default_data_mode(host, codex_home):
    """Select a mode for an unconfigured process, never overriding an env choice."""
    configured = os.environ.get("ANTIGRAVITY_MONITOR_DATA_MODE")
    if configured:
        return configured.strip().lower()
    if host == "dsh" and not install_has_shared_data(codex_home):
        # Only a fresh DSH install with no shared history defaults to profiles.
        return "profile"
    return "shared"


def _worktree_root(entry=None):
    configured = (entry or {}).get("worktree_root")
    if configured:
        return _absolute_root(configured, "worktree_root")
    root = os.environ.get("ANTIGRAVITY_SCRATCH_DIR") or codex_paths.Path.home() / ".gemini/antigravity/scratch"
    return codex_paths.Path(root).expanduser().resolve()


def _ledger_path(codex_home, host, data_mode, profile):
    directory = codex_home
    if data_mode != "shared":
        directory = directory / "monitor" / "ledgers" / host
    if data_mode == "profile":
        directory /= profile or "default"
    path = directory / LEDGER_NAME
    home = codex_home.resolve()
    target = path.resolve()
    if not (target == home or target.is_relative_to(home)):
        raise ValueError("profile ledger resolves outside the registered Codex home")
    return path


_registry_cache = {}


def _registry():
    path = registry_path()
    try:
        info = path.stat()
        signature = (info.st_mtime_ns, info.st_size)
    except OSError:
        return {}
    cached = _registry_cache.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1]
    registry = _read_json(path)
    if not isinstance(registry, dict):
        registry = {}
    _registry_cache[path] = (signature, registry)
    return registry


def _entry_for(profile):
    if not profile:
        return None
    registry = _registry()
    profiles = registry.get("profiles") if isinstance(registry, dict) else None
    entry = profiles.get(profile) if isinstance(profiles, dict) else None
    return entry if isinstance(entry, dict) else None


def resolve():
    """Resolve the active scope from frozen context or process configuration."""
    override = _scope_override.get()
    if override is not None:
        return override

    profile = os.environ.get("DSH_PROFILE", "")
    host = os.environ.get("ANTIGRAVITY_MONITOR_HOST", "").strip().lower()
    if not host:
        host = "dsh" if profile else "antigravity"
    if host not in _HOSTS:
        host = "antigravity"

    entry = _entry_for(profile) if profile else None
    if entry is not None:
        host = "dsh" if entry.get("host") == "dsh" else host
        data_mode = (entry.get("data_mode") or "profile").strip().lower()
        if data_mode not in _DATA_MODES:
            raise ValueError("registered profile data mode must be shared, host or profile")
        codex_home = _absolute_root(entry.get("codex_home") or codex_paths.codex_home(), "codex_home")
        dsh_home = _absolute_root(entry.get("dsh_home") or codex_paths.dsh_home(), "dsh_home")
        worktree_root = _worktree_root(entry)
        policy = {**_default_policy(data_mode), **(entry.get("policy") or {})}
        registered = True
    else:
        codex_home = codex_paths.codex_home()
        data_mode = default_data_mode(host, codex_home)
        if data_mode not in _DATA_MODES:
            raise ValueError("ANTIGRAVITY_MONITOR_DATA_MODE must be shared, host or profile")
        dsh_home = codex_paths.dsh_home()
        worktree_root = _worktree_root()
        policy = _default_policy(data_mode)
        registered = False

    if profile and not _valid_profile_name(profile):
        raise ValueError("DSH_PROFILE must be a valid directory name")
    path = _ledger_path(codex_home, host, data_mode, profile)
    policy["native_history_root"] = str(codex_home.resolve())
    return Scope(host=host, profile=profile, ledger_path=path, codex_home=codex_home,
                 dsh_home=dsh_home, worktree_root=worktree_root, policy=policy,
                 registered=registered)


def resolve_profile(profile, *, host="dsh", data_mode=None):
    """Resolve a registered profile independently of the current environment."""
    entry = _entry_for(profile)
    if entry is None:
        raise ValueError(f"profile is not registered: {profile}")
    if not _valid_profile_name(profile):
        raise ValueError("DSH_PROFILE must be a valid directory name")
    mode = (data_mode or entry.get("data_mode") or "profile").strip().lower()
    if mode not in _DATA_MODES:
        raise ValueError("registered profile data mode must be shared, host or profile")
    codex_home = _absolute_root(entry.get("codex_home") or codex_paths.codex_home(), "codex_home")
    dsh_home = _absolute_root(entry.get("dsh_home") or codex_paths.dsh_home(), "dsh_home")
    policy = {**_default_policy(mode), **(entry.get("policy") or {})}
    policy["native_history_root"] = str(codex_home.resolve())
    return Scope(host="dsh" if host == "dsh" else "antigravity", profile=profile,
                 ledger_path=_ledger_path(codex_home, host, mode, profile),
                 codex_home=codex_home, dsh_home=dsh_home,
                 worktree_root=_worktree_root(entry), policy=policy, registered=True)


def scope_for_ledger(path):
    """Reconstruct the current configuration with an explicitly frozen ledger."""
    scope = resolve() if _scope_override.get() is None else _scope_override.get()
    path = codex_paths.Path(path)
    if path.resolve() == scope.ledger_path.resolve():
        return scope
    return scope.replace_ledger(path)


def register_profile(profile, *, codex_home=None, dsh_home=None, worktree_root=None,
                     data_mode="profile", host="dsh", policy=None):
    """Record a profile's canonical homes in the user registry.

    Raises ``ValueError`` for an invalid profile name, a non-absolute or
    symlinked root, or a mapping whose ledger would escape the Codex home.
    """
    if not _valid_profile_name(profile):
        raise ValueError("DSH_PROFILE must be a valid directory name")
    if data_mode not in _DATA_MODES:
        raise ValueError("registered profile data mode must be shared, host or profile")
    codex_root = _absolute_root(codex_home or codex_paths.codex_home(), "codex_home")
    dsh_root = _absolute_root(dsh_home or codex_paths.dsh_home(), "dsh_home")
    worktree = _absolute_root(worktree_root, "worktree_root") if worktree_root else _worktree_root()
    _ledger_path(codex_root, "dsh" if host == "dsh" else "antigravity", data_mode, profile)
    registry = _read_json(registry_path())
    if not isinstance(registry, dict):
        registry = {}
    profiles = registry.get("profiles")
    if not isinstance(profiles, dict):
        profiles = {}
    profiles[profile] = {
        "host": "dsh" if host == "dsh" else "antigravity",
        "data_mode": data_mode,
        "codex_home": str(codex_root),
        "dsh_home": str(dsh_root),
        "worktree_root": str(worktree),
        "policy": dict(policy or {}),
    }
    registry["version"] = 1
    registry["profiles"] = profiles
    _write_json(registry_path(), registry)
    return profiles[profile]


def register_from_environment():
    """Register the launch environment's DSH profile, if one is present."""
    profile = os.environ.get("DSH_PROFILE", "").strip()
    if not profile:
        return None
    host = os.environ.get("ANTIGRAVITY_MONITOR_HOST", "").strip().lower() or "dsh"
    mode = default_data_mode(host, codex_paths.codex_home())
    if mode not in _DATA_MODES:
        raise ValueError("ANTIGRAVITY_MONITOR_DATA_MODE must be shared, host or profile")
    if host != "dsh" and mode == "shared":
        # An Antigravity caller that merely inherits DSH_PROFILE from its shell
        # must not become a DSH profile registration.
        return None
    return register_profile(profile, data_mode=mode, host=host)


def encode_scope(scope):
    return json.dumps(scope.as_record(), ensure_ascii=False)


def decode_scope(value):
    if value is None:
        return None
    if isinstance(value, Scope):
        return value
    if isinstance(value, Mapping):
        return Scope.from_record(value)
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    return Scope.from_record(json.loads(value))


def ledger_path(context):
    """Backward-compatible ledger lookup for Scope and legacy dict callers."""
    if isinstance(context, Scope):
        return context.ledger_path
    directory = context["codex_home"]
    mode = context["data_mode"]
    if mode != "shared":
        directory = directory / "monitor" / "ledgers" / context["host"]
    if mode == "profile":
        profile = context["profile"] or "default"
        if not _valid_profile_name(profile):
            raise ValueError("DSH_PROFILE must be a valid directory name")
        directory /= profile
    return directory / LEDGER_NAME
