"""Trusted panel write authorization for the HTTP daemon and the stdio server.

The daemon issues short-lived opaque tickets to the DSH host process. The host
relays them to its owner iframe over a nonce-checked ``postMessage`` channel;
they never belong in a URL, the status stream, the DOM, logs or storage.

This module also reads the host's trusted call scope from a user-local file so
the DSH stdio MCP server can verify a model-supplied conversation instead of
trusting it. Without that metadata the stdio server only publishes safe
(read-only) capabilities.
"""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path

import monitor_context

try:
    import monitor_runtime
except ImportError:  # pragma: no cover - the module is always shipped together.
    monitor_runtime = None


TICKET_TTL_MS = 120_000
RENEW_BEFORE_MS = 30_000
MAX_TICKETS = 512
SCOPE_TTL_MS = 120_000
CREDENTIAL_ENV = "ANTIGRAVITY_MONITOR_HOST_CREDENTIAL"
RUNTIME_DIR_ENV = "ANTIGRAVITY_MONITOR_RUNTIME_DIR"
CREDENTIAL_FILE = "panel-credential.json"
SCOPE_FILE = "panel-scope.json"
SCOPE_VERSION = 1

# Every side-effecting POST is checked against one table. ``None`` marks the
# host-to-daemon bootstrap routes, which authenticate with the runtime
# credential instead of a panel ticket.
ACTION_CAPABILITIES = {
    "language": "language",
    "delete": "delete",
    "stop": "dispatch",
    "projects": "projects",
    "confirm": "dispatch",
    "settings": "settings",
    "continue": "dispatch",
    "steer": "dispatch",
    "question_reply": "dispatch",
    "compact": "compact",
    "update": "update",
    "panel_session": None,
    "panel_revoke": None,
    "runtime_handshake": None,
}
CONVERSATION_ACTIONS = frozenset({"delete", "stop", "confirm", "continue", "steer",
                                  "question_reply", "compact"})
BOUND_ACTIONS = frozenset({"language", "dispatch", "settings", "compact", "delete",
                           "projects", "update"})
DEFAULT_ACTIONS = frozenset({"language", "defaults"})
PUBLIC_CAPABILITIES = ("dispatch", "models", "delete", "compact", "agy_models", "agy_quota")
SAFE_CAPABILITIES = {key: False for key in PUBLIC_CAPABILITIES}


class PanelAuthError(ValueError):
    """A stable 403 panel authorization failure that must not run the action."""

    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _now_ms():
    return time.time_ns() // 1_000_000


def _runtime_dir():
    override = os.environ.get(RUNTIME_DIR_ENV, "").strip()
    if override:
        return Path(override)
    if monitor_runtime is not None:
        return monitor_runtime.runtime_dir()
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "CodexMonitor"


def credential_path():
    return _runtime_dir() / CREDENTIAL_FILE


def scope_path():
    return _runtime_dir() / SCOPE_FILE


def _read_credential_file(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    value = data.get("credential")
    return value if isinstance(value, str) and value else ""


def credential():
    """Return the runtime credential shared by the daemon and its host process."""
    configured = os.environ.get(CREDENTIAL_ENV, "").strip()
    if configured:
        return configured
    path = credential_path()
    existing = _read_credential_file(path)
    if existing:
        return existing
    value = secrets.token_urlsafe(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # Another process created it between the read and the create.
            return _read_credential_file(path) or value
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump({"credential": value}, file)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return value
    except OSError:
        # An unwritable runtime directory degrades to read-only rather than
        # exposing a credential or failing the daemon.
        return ""


def credential_matches(candidate):
    expected = credential()
    return bool(expected) and isinstance(candidate, str) and hmac.compare_digest(expected, candidate)


def ledger_id():
    import routing
    try:
        path = routing.database()
    except (OSError, ValueError):
        return ""
    return hashlib.sha256(os.path.normcase(str(path)).encode("utf-8", "surrogatepass")).hexdigest()[:24]


def profile_id():
    try:
        return monitor_context.current_scope().profile or ""
    except (OSError, ValueError):
        return ""


def actions_for(conversation_id):
    # The DSH host cannot resolve the active chat yet, so its ticket carries no
    # conversation. Such a grant is ledger-wide: it still needs the host-issued
    # ticket, but it may act on any task in this ledger so reply/continue keeps
    # working. A bound grant stays restricted to its conversation.
    return set(BOUND_ACTIONS | DEFAULT_ACTIONS if not conversation_id else BOUND_ACTIONS)


def capabilities_for(actions):
    allowed = set(actions or ())
    if not allowed.intersection(BOUND_ACTIONS | DEFAULT_ACTIONS):
        return dict(SAFE_CAPABILITIES)
    write = bool(allowed.intersection({"dispatch", "settings"}))
    return {
        "dispatch": "dispatch" in allowed,
        "models": bool(allowed.intersection({"dispatch", "settings", "defaults"})),
        "delete": "delete" in allowed,
        "compact": "compact" in allowed,
        "agy_models": write,
        "agy_quota": write,
    }


def _required_capability(action, conversation_id):
    if action == "settings":
        return "settings" if conversation_id else "defaults"
    return ACTION_CAPABILITIES.get(action)


def authorize_actions(allowed_actions, bound_conversation, action, conversation_id=None):
    """Validate one action and return the effective trusted conversation.

    ``bound_conversation`` is the conversation the grant was issued for; an
    empty value is the defaults-only scope. A supplied conversation must match
    the grant rather than selecting another chat.
    """
    if action not in ACTION_CAPABILITIES:
        raise PanelAuthError("panel_forbidden", "Unknown panel action")
    required = _required_capability(action, conversation_id)
    allowed = set(allowed_actions or ())
    if required is not None and required not in allowed:
        raise PanelAuthError("panel_forbidden", "The panel grant does not allow this action")
    bound = bound_conversation or ""
    requested = conversation_id or ""
    if action == "settings":
        if requested:
            if bound and requested != bound:
                raise PanelAuthError("panel_forbidden", "The panel grant is bound to another conversation")
            return bound or requested
        # New-chat defaults are a separate grant and never a back door into a
        # conversation.
        if bound or "defaults" not in allowed:
            raise PanelAuthError("panel_forbidden", "The panel grant does not allow new-chat defaults")
        return ""
    if action in CONVERSATION_ACTIONS:
        if requested and bound and requested != bound:
            raise PanelAuthError("panel_forbidden", "The panel grant is bound to another conversation")
        return bound or requested
    return requested


class TicketStore:
    """In-process, single-instance ticket registry.

    Tickets are opaque, high-entropy values. The instance id changes when the
    daemon restarts, so a ticket from an older process never validates even if
    the same runtime credential is reused.
    """

    def __init__(self):
        self.instance_id = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._tickets = {}
        self._generations = {}

    def _prune(self, now):
        for token, record in list(self._tickets.items()):
            if record["expires_at_ms"] <= now:
                self._tickets.pop(token, None)

    def _same_binding(self, record, host_instance, ledger, profile, conversation,
                      scope_generation):
        return (record["host_instance"] == host_instance
                and record["ledger_id"] == ledger
                and record["profile_id"] == profile
                and record["conversation_id"] == conversation
                and record["scope_generation"] == scope_generation)

    def issue(self, *, host_instance, ledger_id, profile_id, conversation_id,
              scope_generation, allowed_actions=None, ttl_ms=None):
        now = _now_ms()
        ttl = TICKET_TTL_MS if ttl_ms is None else max(0, int(ttl_ms))
        generation = max(0, int(scope_generation))
        conversation = conversation_id or ""
        allowed = list(sorted(set(allowed_actions if allowed_actions is not None
                                  else actions_for(conversation))))
        with self._lock:
            self._prune(now)
            previous = self._generations.get(host_instance)
            if previous is None or generation >= previous:
                self._generations[host_instance] = generation
                for token, record in list(self._tickets.items()):
                    if (record["host_instance"] == host_instance
                            and record["scope_generation"] != generation):
                        self._tickets.pop(token, None)
            for token, record in self._tickets.items():
                if self._same_binding(record, host_instance, ledger_id, profile_id,
                                      conversation, generation):
                    if record["expires_at_ms"] - now <= RENEW_BEFORE_MS:
                        # Renew in place: a client holding the same ticket keeps
                        # using it while the daemon extends its lifetime.
                        record["expires_at_ms"] = now + ttl
                    return token, dict(record)
            if len(self._tickets) >= MAX_TICKETS:
                oldest = min(self._tickets, key=lambda item: self._tickets[item]["expires_at_ms"])
                self._tickets.pop(oldest, None)
            token = secrets.token_urlsafe(32)
            record = {
                "token": token,
                "instance_id": self.instance_id,
                "host_instance": host_instance,
                "ledger_id": ledger_id,
                "profile_id": profile_id,
                "conversation_id": conversation,
                "scope_generation": generation,
                "allowed_actions": allowed,
                "expires_at_ms": now + ttl,
            }
            self._tickets[token] = record
            return token, dict(record)

    def record(self, token):
        """Return a validated record or raise the stable panel auth error."""
        if not token or not isinstance(token, str):
            raise PanelAuthError("panel_auth_required", "A panel write grant is required")
        now = _now_ms()
        with self._lock:
            record = self._tickets.get(token)
            if record is None:
                raise PanelAuthError("panel_auth_required", "A panel write grant is required")
            if record["expires_at_ms"] <= now:
                self._tickets.pop(token, None)
                raise PanelAuthError("panel_auth_expired", "The panel write grant expired")
            if record["instance_id"] != self.instance_id:
                self._tickets.pop(token, None)
                raise PanelAuthError("panel_auth_expired", "The panel write grant is from another instance")
            if record["ledger_id"] != ledger_id():
                raise PanelAuthError("panel_forbidden", "The panel write grant belongs to another ledger")
            return dict(record)

    def authorize(self, token, action, conversation_id=None):
        record = self.record(token)
        effective = authorize_actions(record["allowed_actions"], record["conversation_id"],
                                      action, conversation_id)
        return record, effective

    def revoke(self, host_instance=None, scope_generation=None):
        with self._lock:
            for token, record in list(self._tickets.items()):
                if host_instance is not None and record["host_instance"] != host_instance:
                    continue
                if scope_generation is not None and record["scope_generation"] >= scope_generation:
                    continue
                self._tickets.pop(token, None)

    def clear(self):
        with self._lock:
            self._tickets.clear()
            self._generations.clear()


PANEL_AUTH = TicketStore()


def read_trusted_scope():
    try:
        data = json.loads(scope_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != SCOPE_VERSION:
        return None
    return data


def write_trusted_scope(data, path=None):
    """Persist the host-owned stdio scope atomically (used by tests and tooling)."""
    target = Path(path) if path is not None else scope_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temporary, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def clear_trusted_scope(path=None):
    target = Path(path) if path is not None else scope_path()
    try:
        target.unlink()
    except FileNotFoundError:
        pass


def trusted_scope_allowed(scope, action, conversation_id=None):
    now = _now_ms()
    if not isinstance(scope, dict):
        raise PanelAuthError("panel_auth_required", "A trusted host call scope is required")
    try:
        expires = int(scope.get("expires_at_ms", 0))
    except (TypeError, ValueError):
        expires = 0
    if expires <= now:
        raise PanelAuthError("panel_auth_expired", "The trusted host call scope expired")
    if scope.get("profile_id") != (profile_id()):
        raise PanelAuthError("panel_forbidden", "The trusted host call scope belongs to another profile")
    scoped_ledger = scope.get("ledger_id")
    if scoped_ledger and scoped_ledger != ledger_id():
        raise PanelAuthError("panel_forbidden", "The trusted host call scope belongs to another ledger")
    allowed = scope.get("allowed_actions") or ()
    bound = scope.get("conversation_id") or ""
    return authorize_actions(allowed, bound, action, conversation_id)


def stdio_capabilities():
    """Capabilities advertised by the DSH stdio server for the current call scope."""
    try:
        host = monitor_context.resolve()["host"]
    except (OSError, ValueError):
        return dict(SAFE_CAPABILITIES)
    if host != "dsh":
        return None  # The caller keeps the legacy Antigravity capability set.
    scope = read_trusted_scope()
    try:
        trusted_scope_allowed(scope, "settings", (scope or {}).get("conversation_id") or "")
    except PanelAuthError:
        # A defaults-only grant still advertises model settings but no dispatch.
        try:
            trusted_scope_allowed(scope, "settings", "")
        except PanelAuthError:
            return dict(SAFE_CAPABILITIES)
        return capabilities_for((scope or {}).get("allowed_actions"))
    return capabilities_for((scope or {}).get("allowed_actions"))
