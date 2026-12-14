from monitor_language import localize, preferred_language, save_language
import asyncio
import hashlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from typing import Annotated, Literal

from pydantic import Field

import dispatch_status
import dsh_followup
import event_followup
from followup_hook import receipt_filename
import model_catalog
import monitor_actions
import monitor_context
import monitor_runtime
import panel_auth
from monitor_actions import panel_context as _panel_context
import conversation_delete
import manual_compaction
import routing
import updates
import cli_updates
from state_payload import _fit_state, _payload_size, event_page, turn_text_page, MAX_PAYLOAD_BYTES
import dashboard_server as dashboard_server_loader
from mcp.types import CallToolResult, TextContent

try:
    from mcp.server import MCPServer as _MCPServer
except ImportError:
    try:
        from mcp.server.mcpserver import MCPServer as _MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP as _MCPServer

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent
APP_HTML_PATH = PLUGIN_ROOT / "ui" / "app.html"
APP_URI = "ui://antigravity-codex-monitor/app.html"
def _start_host_http_server(port=None) -> dict:
    """Converge this HTTP-capable host on the single per-user daemon.

    The stdio MCP server stays independent; only an entry point that actually
    needs the browser panel calls this launcher. The same ``ensure_running``
    mutex, identity handshake and user-level port are shared with DSH.
    """
    try:
        monitor_context.register_from_environment()
    except (OSError, ValueError):
        pass
    result = monitor_runtime.ensure_running(
        sys.executable, str(PLUGIN_ROOT / "dashboard_server.py"), port)
    if not (result.get("started") or result.get("reused")):
        # stderr is safe for the MCP stdio protocol and keeps diagnostics visible.
        print(f"Monitor HTTP unavailable: {result.get('status')}: {result.get('error')}", file=sys.stderr)
    return result

PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "antigravity-codex-monitor"},
            {"type": "global", "title": "antigravity-codex-monitor"},
        ]
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}

mcp = _MCPServer(
    "antigravity-codex-monitor",
    instructions=(
        "Monitor dispatches local Codex, DSH and Claude Code tasks from Antigravity and reports their progress. "
        "Use the current Antigravity conversation_id for scoped calls. Open the panel or submit a task "
        "with open_codex_monitor, then use continue_monitor_dispatch for a finished turn, "
        "steer_monitor_dispatch for a running turn, reply_to_monitor_question for a pending question, "
        "or cancel_monitor_dispatch to stop the task. Use get_dispatch_status for a manual progress check. "
        "Tools marked _meta.ui.visibility=[\"app\"] are internal panel-UI actions and are not meant for LLM calls."
    ),
)


def _fingerprint(limit, session_id, dispatch_id, context=None, conversation="", *, force_scan=False, agy_quota=None):
    args = (session_id, dispatch_id) if session_id or dispatch_id else ()
    options = {"force_scan": True, "agy_quota": agy_quota} if force_scan else {"agy_quota": agy_quota}
    files = (dashboard_server_loader.conversation_fingerprint(conversation, *args, **options) if conversation
             else dashboard_server_loader.compute_fingerprint(*args, **options))
    return hashlib.sha256(json.dumps([limit, session_id, dispatch_id, files, context]).encode("ascii")).hexdigest()


def _state_limit(limit, conversation):
    return (50 if conversation else 15) if limit is None else limit


def _stdio_capabilities():
    """DSH stdio publishes only what its trusted host call scope allows."""
    capabilities = monitor_actions.stdio_capabilities()
    return monitor_actions.CAPABILITIES if capabilities is None else capabilities


def _trusted(action, conversation_id=""):
    """Bind a stdio write to the host-issued call scope (no-op outside DSH)."""
    return monitor_actions.trusted_conversation(action, conversation_id)


def _compact_state(limit: int | None = None, max_bytes: int | None = None, *, session_id="", dispatch_id="",
                   fingerprint="", opened_at_ms=None, context=None, conversation="", query="", empty=False,
                   deck_conversation="", preview_history=False, agy_quota=None, capabilities=None) -> dict:
    if agy_quota is None:
        agy_quota = dashboard_server_loader.agy_quota_state()
    limit = _state_limit(limit, conversation)
    args = {"include_session_id": session_id, "include_dispatch_id": dispatch_id} if session_id or dispatch_id else {}
    if preview_history:
        args["preview_history"] = True
    if conversation:
        args["conversation"] = conversation
    if query:
        args["query"] = query
    if empty and not fingerprint:
        fingerprint = _fingerprint(limit, session_id, dispatch_id, context, conversation, agy_quota=agy_quota)
    state = ({"history_version": 3, "sessions": [], "pending_questions": [],
              "server_time_ms": routing.now_ms(),
              "codex_quota": dashboard_server_loader.latest_codex_quota(),
              "agy_quota": agy_quota} if empty
             else dashboard_server_loader.build_state(limit=max(0, min(limit, 200)), **args))
    if not empty and agy_quota is not None:
        state["agy_quota"] = agy_quota
    if deck_conversation:
        dashboard_server_loader.add_conversation_tasks(state, deck_conversation, max(0, min(limit, 200)), session_id, dispatch_id, preview_history=preview_history)
    state["supports_history_previews"] = True
    if preview_history and not dispatch_id:
        dashboard_server_loader.history_previews(state, session_id)
    state.update(context or {})
    state["capabilities"] = _stdio_capabilities() if capabilities is None else capabilities
    state["write_sandbox"] = routing.dispatch_sandbox("write")
    # Capability details are optional metadata. A caller enforcing a tiny
    # payload budget still needs the focused turn to survive the fit.
    if (MAX_PAYLOAD_BYTES if max_bytes is None else max_bytes) >= 2048:
        state["sandbox"] = routing.dispatch_sandbox_state()
    state.update(fingerprint=fingerprint or _fingerprint(limit, session_id, dispatch_id, context, conversation,
                                                         agy_quota=agy_quota), changed=True)
    if opened_at_ms is not None:
        state["opened_at_ms"] = opened_at_ms
        if session_id:
            state["focus_session_id"] = session_id
        if dispatch_id:
            state["focus_dispatch_id"] = dispatch_id
    return _fit_state(state, MAX_PAYLOAD_BYTES if max_bytes is None else max_bytes, session_id, dispatch_id)


def _auth_error(exc):
    return CallToolResult(
        content=[TextContent(type="text", text=str(exc))],
        structuredContent={"error": str(exc), "code": getattr(exc, "code", "panel_forbidden")},
        isError=True,
    )


def _state_error(exc):
    message = f"Could not load Codex state ({type(exc).__name__})."
    if isinstance(exc, _DispatchRejected) or (isinstance(exc, ValueError) and "byte budget" in str(exc)):
        message = str(exc)
    payload = {"error": message}
    if getattr(exc, "code", None):
        payload["code"] = exc.code
    return CallToolResult(content=[TextContent(type="text", text=message)],
                          structuredContent=payload, isError=True)


class _DispatchRejected(ValueError):
    """A dispatch the caller named cannot start; the message is the reason to show."""


def _dispatch(conversation_id, dispatch_id, prompt, cwd, mode, effort, resume_session_id, codex_speed,
              codex_model, followup_mode, executor, dsh_model, dsh_allow_subagents, extra):
    """Prepare one dispatch and start it on the executor the caller named.

    Monitor leaves the first task of a chat pending until the panel names an
    executor. A caller that already knows the target — the DSH agent relaying
    "this time dispatch to DSH" — must not round-trip through the panel, so the
    prepared job is confirmed here. An unavailable executor raises instead of
    silently falling back to another one, and the choice sticks for later tasks
    because start_selected records it as the chat's route.
    """
    # defer_start keeps prepare from launching on the chat's saved route: the
    # named executor must win over whatever the panel used last.
    receipt = monitor_actions.invoke("prepare", conversation_id, dispatch_id, prompt, cwd, mode,
                                     effort, resume_session_id, codex_speed, codex_model,
                                     followup_mode=followup_mode, dsh_model=dsh_model,
                                     dsh_allow_subagents=dsh_allow_subagents,
                                     defer_start=bool(executor), **extra)
    if not executor or receipt.get("status") != "pending":
        return receipt
    try:
        return monitor_actions.invoke("executor", conversation_id, executor, dispatch_id, effort=effort)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise _DispatchRejected(str(exc)) from exc


@mcp.tool(
    name="open_codex_monitor",
    title="antigravity-codex-monitor",
    description=(
        "Open or restore this conversation's Monitor, submit a new Codex, DSH, Claude Code or Antigravity dispatch, or switch its follow-up "
        "mode. "
        "Submit prompt with a fresh dispatch_id for each new run. Reuse that ID only to recover the original "
        "receipt, which identifies the actual executor and status. Pass executor to start the task on that executor "
        "without a panel round trip — that is how a caller relays \"this time dispatch to DSH\" before the first "
        "task, and the choice becomes this chat's route. An unavailable executor fails the dispatch with its reason "
        "instead of switching to another one. Omit executor when multiple executors are available and the user has "
        "not chosen: the first dispatch then waits for their choice in the panel. "
        "Use continue_monitor_dispatch for a reply to a finished dispatch, steer_monitor_dispatch for a running "
        "turn, and reply_to_monitor_question for a pending question. "
        "Pass the current conversation_id and include cwd when available. Choose effort for the work: low for "
        "mechanical tasks, medium for routine tasks, high for difficult work, xhigh for critical algorithms or "
        "concurrency. Use max or ultra only when supported by the Codex model. "
        "Use persistent only for explicitly requested long-running tasks on a supported Codex model. "
        "Supply an exact model ID only when authorized and overrides are enabled. Pass followup_mode with "
        "dispatch_id and no prompt to switch an existing dispatch. Follow the receipt and bundled monitor-dispatch skill: "
        "event uses the Monitor sidecar, timer uses a host one-shot schedule."
    ),
    meta=PANE_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def open_codex_monitor(
    session_id: Annotated[str, Field(description="Native executor session ID to focus when opening the panel.")] = "",
    dispatch_id: Annotated[
        str, Field(description="Fresh ID for a new run, or the original ID to recover its receipt or change follow-up mode.")
    ] = "",
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    prompt: Annotated[
        str, Field(description="Task instructions to dispatch. Leave empty to open the panel or switch follow-up mode.")
    ] = "",
    cwd: Annotated[str, Field(description="Absolute workspace path for the task. Empty uses the configured default.")] = "",
    executor: Annotated[
        str, Field(description="Executor for this dispatch: codex, dsh, claude or agy. Empty reuses this chat's saved choice, otherwise the panel confirms the first task. An unavailable executor fails the dispatch instead of switching to another one.")
    ] = "",
    mode: Annotated[str, Field(description="Task access mode: write or read-only.")] = "write",
    effort: Annotated[str, Field(description="Executor reasoning effort for this task.")] = "medium",
    resume_session_id: Annotated[str, Field(description="Native session ID to resume in the selected executor.")] = "",
    codex_speed: Annotated[
        str | None, Field(description="Per-dispatch Codex speed: fast, standard, or inherit. Null uses the saved setting.")
    ] = None,
    codex_model: Annotated[
        str | None, Field(description="Exact Codex model ID for an authorized override. Null uses the configured selection.")
    ] = None,
    followup_mode: Annotated[
        str, Field(description="Follow-up delivery: auto, timer, or event. Empty uses automatic delivery on submission.")
    ] = "",
    dsh_model: Annotated[
        str | None, Field(description="Exact DSH model ID, optionally provider/model, for an authorized override. Null uses the configured selection.")
    ] = None,
    dsh_allow_subagents: Annotated[
        bool | None, Field(description="DSH subagent permission for this dispatch. Null uses the saved setting.")
    ] = None,
    agy_model: Annotated[
        str | None, Field(description="Exact Antigravity model ID for this dispatch. An empty string explicitly uses the CLI default; null inherits the conversation setting.")
    ] = None,
) -> CallToolResult:
    if followup_mode not in ("", "auto", "timer", "event"):
        return _state_error(ValueError("followup_mode must be auto, timer or event"))
    executor = (executor or "").strip()
    if executor and executor not in routing.EXECUTORS:
        return _state_error(_DispatchRejected("executor must be one of " + ", ".join(routing.EXECUTORS)))
    try:
        if prompt:
            conversation_id = _trusted("confirm", conversation_id)
        elif followup_mode:
            conversation_id = _trusted("dispatch", conversation_id)
    except panel_auth.PanelAuthError as exc:
        return _state_error(exc)
    if prompt:
        extra = {"agy_model": agy_model} if agy_model is not None else {}
        return _route_result(lambda: _dispatch(conversation_id, dispatch_id, prompt, cwd, mode, effort,
                                               resume_session_id, codex_speed, codex_model, followup_mode,
                                               executor, dsh_model, dsh_allow_subagents, extra),
                             conversation_id, cwd=cwd, followup_mode=event_followup.requested_mode(followup_mode))
    if followup_mode:
        try:
            state = event_followup.switch(conversation_id, dispatch_id, followup_mode)
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(state))], structuredContent=state)
        except (ValueError, OSError, sqlite3.Error) as exc:
            return _state_error(exc)
    try:
        context = _panel_context(conversation_id, cwd)
        state = _compact_state(session_id=session_id, dispatch_id=dispatch_id, opened_at_ms=int(time.time() * 1000),
                               context=context or None, conversation=conversation_id, empty=not conversation_id)
    except Exception as exc:
        return _state_error(exc)
    sessions = state.get("sessions", [])
    running = sum(1 for s in sessions if s.get("status") == "running")
    latest_model = sessions[0].get("model", "-") if sessions else "-"
    summary = f"Codex Monitor ready ({len(sessions)} session(s), {running} running, latest model: {latest_model})."
    return CallToolResult(
        content=[TextContent(type="text", text=summary)],
        structuredContent=state,
    )


@mcp.tool(
    name="continue_monitor_dispatch",
    title="回复并继续 / Reply and continue",
    description=(
        "Send a normal reply to a finished dispatch in the same native session and executor. Use "
        "steer_monitor_dispatch for an active turn or reply_to_monitor_question for a pending question. "
        "Use a fresh child dispatch_id for each new reply, including additional replies to the same parent. Reuse "
        "the child ID to recover the original receipt without launching another run."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def continue_monitor_dispatch(
    parent_dispatch_id: Annotated[
        str, Field(description="Finished dispatch ID whose native session and executor should receive the reply.")
    ],
    reply: Annotated[str, Field(description="User follow-up to send to the finished dispatch's native session.")],
    dispatch_id: Annotated[
        str, Field(description="Child dispatch ID to reuse for retries of this reply. Empty generates a new ID.")
    ] = "",
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    expected_parent_revision: Annotated[
        str, Field(description="Parent revision from the panel. Empty skips the stale-revision check.")
    ] = "",
    origin: Annotated[str, Field(description="Request source: agent for an LLM call or panel for a UI action.")] = "agent",
    effort: Annotated[str | None, Field(description="Optional reasoning effort for this continuation.")] = None,
    codex_speed: Annotated[
        str | None, Field(description="Per-dispatch Codex speed: fast, standard, or inherit. Null uses the saved setting.")
    ] = None,
    codex_model: Annotated[
        str | None, Field(description="Exact Codex model ID for an authorized override. Null uses the configured selection.")
    ] = None,
    dsh_model: Annotated[
        str | None, Field(description="Exact DSH model ID, optionally provider/model, for an authorized override. Null uses the configured selection.")
    ] = None,
    dsh_allow_subagents: Annotated[
        bool | None, Field(description="DSH subagent permission for this dispatch. Null uses the saved setting.")
    ] = None,
    agy_model: Annotated[
        str | None, Field(description="Antigravity model override for a continuation. Model changes require a new task.")
    ] = None,
) -> CallToolResult:
    child = dispatch_id or uuid.uuid4().hex
    try:
        conversation_id = _trusted("continue", conversation_id)
    except panel_auth.PanelAuthError as exc:
        return _auth_error(exc)
    return _route_result(lambda: monitor_actions.invoke("continue", conversation_id, parent_dispatch_id, child, reply,
        expected_parent_revision=expected_parent_revision, origin=origin, effort=effort, codex_speed=codex_speed,
        codex_model=codex_model, dsh_model=dsh_model, dsh_allow_subagents=dsh_allow_subagents, agy_model=agy_model),
        conversation_id, focus_dispatch_id=child)


STEER_DISPATCH_TOOL = "steer_monitor_dispatch"
if len("mcp_antigravity-codex-monitor_monitor_" + STEER_DISPATCH_TOOL) > 64:
    raise ValueError("Monitor steer dispatch tool exceeds the host name limit")


@mcp.tool(
    name=STEER_DISPATCH_TOOL,
    title="插队发送回复 / Steer running task",
    description=(
        "Send a steer or queued follow-up to a running Codex or DSH turn. For a running Claude Code turn, use "
        "delivery_mode='followup' with fallback='continue' to queue the next turn. With fallback='continue', "
        "a finished turn starts a child dispatch. Use reply_to_monitor_question for structured answers. "
        "Reuse steer_id with the same request to retrieve its receipt without delivering another message."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def steer_monitor_dispatch(
    dispatch_id: Annotated[str, Field(description="Monitor dispatch ID for the selected task.")],
    message: Annotated[str, Field(description="Message to deliver to the active turn.")],
    steer_id: Annotated[str, Field(description="Replay key for this steer. Empty creates a new key.")] = "",
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    delivery_mode: Annotated[
        str, Field(description="Send into the current turn with steer, or queue a followup.")
    ] = "steer",
    fallback: Annotated[
        str, Field(description="When the turn is finished, use continue to start a child dispatch or fail to reject delivery.")
    ] = "continue",
    origin: Annotated[str, Field(description="Request source: agent for an LLM call or panel for a UI action.")] = "agent",
) -> CallToolResult:
    try:
        conversation_id = _trusted("steer", conversation_id)
        sid = steer_id or uuid.uuid4().hex
        receipt = monitor_actions.invoke("steer", conversation_id, dispatch_id, sid, message,
                                       delivery_mode=delivery_mode, fallback=fallback, origin=origin)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(receipt, ensure_ascii=False))],
                              structuredContent={"steer_receipt": receipt})
    except (ValueError, OSError, sqlite3.Error) as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))],
                              structuredContent={"error": str(exc), "code": getattr(exc, "code", "steer_failed")},
                              isError=True)


QUESTION_REPLY_TOOL = "reply_to_monitor_question"
if len("mcp_antigravity-codex-monitor_monitor_" + QUESTION_REPLY_TOOL) > 64:
    raise ValueError("Monitor question reply tool exceeds the host name limit")


@mcp.tool(
    name=QUESTION_REPLY_TOOL,
    title="提交本单回答 / Submit task answer",
    description=(
        "Forward the user's own answers to a specific open Monitor question or approval in the current "
        "conversation. Use steer_monitor_dispatch for a free-form message to a running turn. "
        "Reuse reply_id with the same question and answers to recover the existing receipt. Provide the displayed "
        "attempt and revision when available. Never answer or approve on the user's behalf."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def reply_to_monitor_question(
    dispatch_id: Annotated[str, Field(description="Monitor dispatch ID for the selected task.")],
    question_id: Annotated[str, Field(description="ID of the pending user question in this dispatch.")],
    reply_id: Annotated[str, Field(description="Stable replay key for the same question and answers.")],
    answers: Annotated[dict | list, Field(description="Answers supplied by the user, as an object or list.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    attempt_id: Annotated[
        str, Field(description="Execution attempt ID from the displayed question. Empty uses the question's attempt.")
    ] = "",
    expected_question_revision: Annotated[
        int | None, Field(description="Revision from the displayed question. Null skips the stale-revision check.")
    ] = None,
    origin: Annotated[str, Field(description="Request source: agent for an LLM call or panel for a UI action.")] = "agent",
) -> CallToolResult:
    try:
        conversation_id = _trusted("question_reply", conversation_id)
        receipt = monitor_actions.invoke("question_reply", conversation_id, dispatch_id, question_id, reply_id, answers,
            attempt_id=attempt_id, expected_question_revision=expected_question_revision, origin=origin)
        return CallToolResult(content=[TextContent(type="text", text=receipt["delivery_state"])],
                              structuredContent={"reply_receipt": receipt})
    except (ValueError, OSError, sqlite3.Error) as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))],
                              structuredContent={"error": str(exc), "code": getattr(exc, "code", "question_reply_failed")},
                              isError=True)


@mcp.tool(
    name="get_dispatch_status",
    title="读取本单进度 / Read task progress",
    description=(
        "Read the status and latest or terminal reply of one dispatch in the current conversation for a manual "
        "lookup. Terminal replies default to a 4000-character summary. Use final_message_offset and "
        "final_message_limit to read the full reply in segments. Scheduled follow-ups use native plugin receipts."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def get_dispatch_status(
    dispatch_id: Annotated[str, Field(description="Monitor dispatch ID for the selected task.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    final_message_offset: Annotated[
        int | None, Field(description="Zero-based character offset into the terminal reply. Null starts at the beginning.")
    ] = None,
    final_message_limit: Annotated[
        int | None, Field(description="Maximum characters in this terminal reply page (1 to 16000). Null uses 4000.")
    ] = None,
) -> CallToolResult:
    try:
        result = dispatch_status.summary(conversation_id, dispatch_id, final_message_offset=final_message_offset,
                                         final_message_limit=final_message_limit)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
                              structuredContent=result)
    except (ValueError, OSError, sqlite3.Error) as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], structuredContent={"error": str(exc)}, isError=True)


@mcp.tool(
    name="get_codex_state",
    title="Poll Codex State",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use get_dispatch_status instead. "
        "Poll the panel snapshot across Codex, DSH and Claude Code tasks, with optional history search and executor refresh. A "
        "matching fingerprint returns an unchanged marker."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def get_codex_state(
    last_fingerprint: Annotated[
        str, Field(description="Fingerprint from the last panel snapshot. Empty requests a full snapshot.")
    ] = "",
    limit: Annotated[
        int | None, Field(description="Maximum number of sessions to return (0 to 200). Null uses the scope default.")
    ] = None,
    session_id: Annotated[
        str, Field(description="Native session ID to include even if it falls outside the session limit.")
    ] = "",
    dispatch_id: Annotated[
        str, Field(description="Monitor dispatch ID to include even if it falls outside the session limit.")
    ] = "",
    conversation_id: Annotated[
        str, Field(description="Antigravity conversation ID for the panel context. Empty permits the unbound panel.")
    ] = "",
    all_history: Annotated[
        bool, Field(description="Read across conversations when true. False uses the current conversation.")
    ] = False,
    query: Annotated[str, Field(description="Search text to filter Monitor history, up to 240 characters.")] = "",
    refresh_executors: Annotated[
        bool, Field(description="Re-detect locally installed Codex, DSH and Claude Code executors before reading state.")
    ] = False,
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
    include_conversation_tasks: Annotated[
        bool, Field(description="Include current-conversation tasks alongside the search or all-history results.")
    ] = False,
    preview_history: Annotated[bool, Field(description="Return lightweight closed history items outside the focused session.")] = False,
    quota: Annotated[str, Field(description="Set to force to scan local Codex quota immediately.")] = "",
    agy_quota: Annotated[str, Field(description="Set to want or force an Antigravity quota refresh.")] = "",
) -> CallToolResult:
    try:
        if refresh_executors:
            import executables
            executables.refresh()
        cid = conversation_id or (routing.overview_conversation() if all_history else "")
        context = _panel_context(cid, cwd) or {}
        scope = "" if all_history else cid
        limit = _state_limit(limit, scope)
        query = query.strip()[:240]
        context["language"] = preferred_language()
        context["history_scope"] = "all" if all_history else "current"
        if query:
            context["history_query"] = query
        deck = cid if include_conversation_tasks and (all_history or query) else ""
        if preview_history:
            context["supports_history_previews"] = True
        force_scan = quota == "force"
        options = {"force_scan": True} if force_scan else {}
        agy_snapshot = dashboard_server_loader.agy_quota_state(
            force=agy_quota == "force",
            want=agy_quota == "want" or context.get("route_executor") == "agy")
        fp = _fingerprint(limit, session_id, dispatch_id, [context, deck] if deck else context, scope,
                          agy_quota=agy_snapshot, **options)
        if not force_scan and fp == last_fingerprint:
            payload = {"language": preferred_language(), "changed": False, "fingerprint": fp,
                       "server_time_ms": int(time.time() * 1000), "capabilities": _stdio_capabilities()}
            if _payload_size(payload) > MAX_PAYLOAD_BYTES:
                raise ValueError("Dashboard payload exceeds its byte budget")
            return CallToolResult(content=[TextContent(type="text", text="unchanged")], structuredContent=payload)
        state = _compact_state(limit=limit, session_id=session_id, dispatch_id=dispatch_id, fingerprint=fp, context=context,
                               conversation=scope, query=query, empty=not cid and not all_history, deck_conversation=deck,
                               preview_history=preview_history, agy_quota=agy_snapshot)
    except Exception as exc:
        return _state_error(exc)
    return CallToolResult(
        content=[TextContent(type="text", text="updated")],
        structuredContent=state,
    )


@mcp.tool(
    name="set_monitor_language",
    title="Language / 语言",
    description=(
        "Panel-UI-only tool (visibility=['app']). Save the user's selected Monitor display language (zh-CN or en) "
        "to local preferences."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def set_monitor_language(
    language: Annotated[str, Field(description="Monitor display language selected by the user: zh-CN or en.")],
) -> CallToolResult:
    try:
        _trusted("language", "")
        result = save_language(language)
    except (OSError, ValueError) as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], isError=True)
    return CallToolResult(content=[TextContent(type="text", text=language)], structuredContent=result)


async def _update_call(action, *args):
    result = await asyncio.to_thread(updates.update_result, action, *args)
    return CallToolResult(content=[TextContent(type="text", text=result.get("error") or "Monitor update status")],
                          structuredContent=result, isError=bool(result.get("error")))


@mcp.tool(
    name="check_monitor_update",
    title="检查 Monitor 和 Codex CLI 更新 / Check Monitor and Codex CLI releases",
    description=(
        "Panel-UI-only tool (visibility=['app']). Check Monitor and Codex CLI versions and read local Monitor migration "
        "notices. Returns the available release and highlights without downloading or installing a package."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def check_monitor_update(
    manual: Annotated[
        bool, Field(description="Whether the user explicitly requested a release check. A manual check can retry a cached error.")
    ] = False,
    target: Annotated[
        Literal["monitor", "cli", "both"], Field(description="Release source to query. Use both for the automatic panel check.")
    ] = "both",
) -> CallToolResult:
    return await _update_call(cli_updates.check, manual, target)


@mcp.tool(
    name="manage_codex_cli_update",
    title="管理 Codex CLI 更新 / Manage Codex CLI updates",
    description=(
        "Panel-UI-only tool (visibility=['app']). Manage the local opt-in for automatic standalone CLI updates "
        "or run the standalone updater while Monitor is idle. Never updates a bundled Desktop binary."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def manage_codex_cli_update(
    action: Annotated[str, Field(description="enable, disable, install, sync or auto. Sync can prioritize a managed standalone entry in the user PATH. Auto requires a saved opt-in.")],
    version: Annotated[str, Field(description="Latest stable CLI version shown for an install or auto request.")] = "",
) -> CallToolResult:
    try:
        _trusted("update", "")
    except panel_auth.PanelAuthError as exc:
        return _auth_error(exc)
    return await _update_call(cli_updates.manage, action, version)


@mcp.tool(
    name="install_monitor_update",
    title="安装所选 Monitor 正式版 / Install selected Monitor release",
    description=(
        "Panel-UI-only tool (visibility=['app']). Download and install the exact release selected by the user in "
        "an installed Monitor panel. Use check_monitor_update to look up releases. Installation requires idle "
        "dispatches and a current panel version."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
async def install_monitor_update(
    version: Annotated[str, Field(description="Exact Monitor release version selected for installation.")],
) -> CallToolResult:
    try:
        _trusted("update", "")
    except panel_auth.PanelAuthError as exc:
        return _auth_error(exc)
    return await _update_call(updates.monitor.install, version)


@mcp.tool(
    name="dismiss_monitor_upgrade",
    title="关闭大版本升级提醒 / Dismiss major upgrade notice",
    description=(
        "Panel-UI-only tool (visibility=['app']). Clear the installed Monitor migration notice only if both "
        "versions match. This acknowledges a completed upgrade."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
async def dismiss_monitor_upgrade(
    from_version: Annotated[str, Field(description="Source version shown in the migration notice.")],
    to_version: Annotated[str, Field(description="Installed destination version shown in the migration notice.")],
) -> CallToolResult:
    try:
        _trusted("update", "")
    except panel_auth.PanelAuthError as exc:
        return _auth_error(exc)
    return await _update_call(updates.monitor.acknowledge, from_version, to_version)


@mcp.tool(
    name="cancel_monitor_dispatch",
    title="中止本单任务 / Stop task",
    description=(
        "Stop one active or queued Codex, DSH or Claude Code dispatch, or withdraw a pending dispatch. Agents must pass its "
        "dispatch_id and current conversation_id. Panel history calls use the run_token for the selected "
        "dispatch."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
)
def cancel_monitor_dispatch(
    dispatch_id: Annotated[str, Field(description="Monitor dispatch ID for the selected task.")],
    run_token: Annotated[
        str, Field(description="Panel token for the selected execution. Agents use the scoped conversation and omit it.")
    ] = "",
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    all_history: Annotated[
        bool, Field(description="Whether this panel call targets all-history scope. Requires a run_token.")
    ] = False,
    reason: Annotated[str, Field(description="Optional reason to record for the cancellation.")] = "",
) -> CallToolResult:
    try:
        if not run_token and (all_history or not conversation_id):
            raise ValueError(localize("模型中止任务时必须提供当前 conversation_id，且不能跨对话中止"))
        conversation_id = _trusted("stop", conversation_id)
        if monitor_context.resolve()["host"] == "dsh":
            # The trusted call scope is always one conversation.
            all_history = False
        scope = "" if all_history else routing.identity(conversation_id)
        result = dashboard_server_loader.stop_dispatch(dispatch_id, run_token, scope, reason=reason)
        return CallToolResult(content=[TextContent(type="text", text=localize("已请求中止该任务"))], structuredContent=result)
    except (OSError, ValueError) as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], structuredContent={"error": str(exc)}, isError=True)


@mcp.tool(
    name="compact_codex_context",
    title="压缩 Codex 上下文 / Compact Codex context",
    description=("Panel-UI-only tool (visibility=['app']). Compact a selected Codex thread on user request, "
                 "or queue or withdraw compaction at the end of the current dispatch."),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
)
async def compact_codex_context(
    conversation_id: Annotated[str, Field(description="Antigravity conversation that owns the selected task.")],
    dispatch_id: Annotated[str, Field(description="Monitor dispatch ID of the latest task for this Codex thread.")],
    session_id: Annotated[str, Field(description="Native Codex thread ID from the selected task.")],
    turn_id: Annotated[str, Field(description="Expected native Codex turn ID to reject stale actions.")],
    action: Annotated[Literal["start", "queue", "cancel"], Field(
        description="Start on an idle thread, queue until the running task finishes, or cancel a queued request.")],
) -> CallToolResult:
    try:
        conversation_id = _trusted("compact", conversation_id)
        result = await asyncio.to_thread(manual_compaction.request, conversation_id, dispatch_id, session_id, turn_id, action)
    except (OSError, ValueError, sqlite3.Error) as exc:
        result = {"error": str(exc)}
    return CallToolResult(content=[TextContent(type="text", text=result.get("error") or localize("已处理压缩请求"))],
                          structuredContent=result, isError="error" in result)


@mcp.tool(
    name="delete_monitor_chat",
    title="永久删除此对话 / Delete conversation permanently",
    description=(
        "Panel-UI-only tool (visibility=['app']). With confirmation empty, preview the scope of deleting one "
        "Monitor conversation. With a current confirmation token, permanently delete its native executor session "
        "logs and Monitor dispatch history. Stale tokens are rejected."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
)
async def delete_monitor_chat(
    dispatch_id: Annotated[str, Field(description="Monitor dispatch ID for the selected task.")],
    session_id: Annotated[str, Field(description="Native executor session ID to focus or read.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    all_history: Annotated[
        bool, Field(description="Whether to resolve the target from all-history view. Otherwise use the current conversation.")
    ] = False,
    confirmation: Annotated[
        str, Field(description="Preview token for permanent deletion. Empty requests a deletion preview.")
    ] = "",
) -> CallToolResult:
    try:
        conversation_id = _trusted("delete", conversation_id)
        if monitor_context.resolve()["host"] == "dsh":
            all_history = False
    except panel_auth.PanelAuthError as exc:
        return _auth_error(exc)
    result = await asyncio.to_thread(conversation_delete.result, dispatch_id=dispatch_id, session_id=session_id,
                                     conversation_id=conversation_id, all_history=all_history, confirmation=confirmation)
    return CallToolResult(content=[TextContent(type="text", text=result.get("error") or localize("已处理删除请求"))],
                          structuredContent=result, isError="error" in result)


@mcp.tool(
    name="get_monitor_events",
    title="读取更早执行记录 / Read earlier events",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use get_dispatch_status instead. "
        "Read a bounded page of earlier execution events before a cursor in the selected native session and turn."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def get_monitor_events(
    session_id: Annotated[str, Field(description="Native executor session ID to focus or read.")],
    turn_id: Annotated[str, Field(description="Native turn ID within the selected executor session.")],
    before: Annotated[int, Field(description="Exclusive event index at the end of the requested history page.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    all_history: Annotated[
        bool, Field(description="Read across conversations when true. False uses the current conversation.")
    ] = False,
    dispatch_id: Annotated[str, Field(description="Monitor dispatch ID for the selected task.")] = "",
) -> CallToolResult:
    try:
        scope = "" if all_history else routing.identity(conversation_id)
        snapshot = dashboard_server_loader.build_state(1, session_id, dispatch_id, conversation=scope)
        page = event_page(snapshot, session_id, turn_id, before, MAX_PAYLOAD_BYTES)
        return CallToolResult(content=[TextContent(type="text", text="history")], structuredContent=page)
    except Exception as exc:
        return _state_error(exc)


@mcp.tool(
    name="get_monitor_text",
    title="读取完整派单或答复 / Read the full request or reply",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use get_dispatch_status instead. "
        "Read a bounded page of the selected turn's full prompt or final reply. The revision must match the "
        "current text."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def get_monitor_text(
    session_id: Annotated[str, Field(description="Native executor session ID to focus or read.")],
    turn_id: Annotated[str, Field(description="Native turn ID within the selected executor session.")],
    field: Annotated[str, Field(description="Turn text field to read: prompt or final_message.")],
    revision: Annotated[str, Field(description="Revision token from the turn whose text is being paged.")],
    start: Annotated[int, Field(description="Zero-based character offset into the selected turn text.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    all_history: Annotated[
        bool, Field(description="Read across conversations when true. False uses the current conversation.")
    ] = False,
    dispatch_id: Annotated[str, Field(description="Monitor dispatch ID for the selected task.")] = "",
) -> CallToolResult:
    try:
        scope = "" if all_history else routing.identity(conversation_id)
        snapshot = dashboard_server_loader.build_state(1, session_id, dispatch_id, conversation=scope)
        page = turn_text_page(snapshot, session_id, turn_id, dispatch_id, field, revision, start, MAX_PAYLOAD_BYTES)
        return CallToolResult(content=[TextContent(type="text", text="text page")], structuredContent=page)
    except Exception as exc:
        return _state_error(exc)


def _dispatch_message(receipt, route):
    job_id = receipt["dispatch_id"]
    executor = {"codex": "Codex", "dsh": "DSH", "claude": "Claude Code", "agy": "Antigravity"}.get(receipt["executor"])
    status = {"pending": localize("等待选择执行器"), "running": localize("执行中"), "completed": localize("已完成"),
              "failed": localize("执行失败"), "aborted": localize("已中止")}.get(receipt["status"], receipt["status"])
    actual = f"{executor} · {status}" if executor else status
    if receipt["replayed"]:
        message = localize("已找到原派单 {0}（{1}）。本次重复提交没有启动新任务。", job_id, actual)
        if route:
            message += localize(" 本对话下一单派给 {0}。", route)
        return message + localize(" 用户已要求再执行一轮时，请直接使用新的 dispatch_id 提交；仅查询或重试原请求时沿用原 ID。")
    return localize("派单 {0}：{1}。", job_id, actual)


def _route_result(action, conversation_id, focus_dispatch_id="", *, cwd="", followup_mode=""):
    try:
        conversation_id = _trusted("settings", conversation_id)
        if not conversation_id:
            raise ValueError(localize("缺少当前反重力对话的 conversation_id。请在工具参数中补上当前对话 ID 后重试；提交任务时沿用原 dispatch_id。"))
        routing.identity(conversation_id)
        receipt = action()
        context = _panel_context(conversation_id, cwd)
        if receipt:
            context["dispatch_receipt"] = receipt
            host = monitor_context.resolve()["host"]
            with routing.connection() as db:
                watched = event_followup.watched(db, receipt["dispatch_id"])
                dsh_channel = (host == "dsh" and followup_mode != "timer" and not watched
                               and dsh_followup.bound(receipt["dispatch_id"], db=db)
                               and dsh_followup.host_available(db=db))
            if (receipt["status"] in ("pending", "running") or receipt.get("parent_dispatch_id")
                    or followup_mode or watched or dsh_channel):
                if dsh_channel:
                    context.update(followup_mode="event", followup_channel="dsh_host",
                                   followup_kinds=list(dsh_followup.TERMINAL))
                else:
                    context["followup_mode"] = "event" if watched else "timer"
                    if host == "dsh":
                        context["followup_channel"] = "timer"
                # A DSH-hosted caller has no Antigravity conversation directory to
                # read a receipt from. Point it at the status tool instead.
                context["followup_host"] = host
                if context["followup_host"] != "dsh":
                    context["followup_artifact"] = receipt_filename(receipt["dispatch_id"])
                if not watched and not dsh_channel and followup_mode in ("auto", "event") and not receipt.get("replayed"):
                    context["followup_fallback"] = "Monitor event sidecar or App conversation status unavailable."
        target = receipt["dispatch_id"] if receipt else focus_dispatch_id
        state = _compact_state(context=context, dispatch_id=target, conversation=conversation_id,
                               opened_at_ms=routing.now_ms() if focus_dispatch_id else None)
    except (ValueError, OSError, sqlite3.Error) as exc:
        message = str(exc)
        error = {"error": message}
        if isinstance(exc, (routing.ModelPolicyError, routing.ResourceConflictError,
                            routing.ParentRevisionError, panel_auth.PanelAuthError)):
            error["code"] = exc.code
            message = f"{exc.code}: {message}"
        if isinstance(exc, routing.ResourceConflictError):
            error["conflicts"] = exc.conflicts
        return CallToolResult(content=[TextContent(type="text", text=message)], structuredContent=error, isError=True)
    if receipt:
        message = _dispatch_message(receipt, state["route_executor"])
        if state.get("followup_mode") == "event":
            if state.get("followup_channel") == "dsh_host":
                message += " " + localize("Monitor 会把派单结果通知到这条 DSH 对话。无需安排定时器。")
            else:
                message += " Monitor sidecar will notify this conversation. No timer or listener command is needed."
        elif "followup_artifact" in state:
            if state.get("followup_fallback"):
                message += " " + state["followup_fallback"]
            message += localize(" 定时跟进时读取本对话的回执文件 ") + state["followup_artifact"] + "。"
        elif state.get("followup_mode") == "timer" and state.get("followup_host") == "dsh":
            if state.get("followup_fallback"):
                message += " " + state["followup_fallback"]
            message += localize(" 使用 get_dispatch_status 和派单 {0} 查询进度；不要读取反重力回执文件。",
                                receipt["dispatch_id"])
    elif state["pending_choice"]:
        message = localize("等待选择执行器")
    elif state["route_executor"]:
        message = localize("后续派给 {0}", state['route_executor'])
    else:
        message = localize("设置已保存，首次派单时可选择执行器。")
    return CallToolResult(content=[TextContent(type="text", text=message)], structuredContent=state)


@mcp.tool(
    name="set_codex_model_policy",
    title="设置 Codex 模型策略 / Set Codex model policy",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use open_codex_monitor instead for authorized "
        "per-dispatch overrides. "
        "Change only the conversation's persisted Codex override policy. The atomic panel save is "
        "save_codex_model_settings. An environment-managed policy cannot be changed here."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def set_codex_model_policy(
    policy: Annotated[str, Field(description="Conversation Codex override policy: inherit_only or allow_override.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    return _route_result(lambda: monitor_actions.invoke("codex_model", conversation_id, policy=policy), conversation_id, cwd=cwd)


@mcp.tool(
    name="set_default_codex_model",
    title="设置对话默认 Codex 模型 / Set the default Codex model for this chat",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use open_codex_monitor instead for authorized "
        "per-dispatch model overrides. "
        "Set or clear only the current conversation's default Codex model when overrides are enabled. The atomic "
        "panel save is save_codex_model_settings."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def set_default_codex_model(
    model: Annotated[str, Field(description="Exact Codex model ID to save. An empty string clears the saved default.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    return _route_result(lambda: monitor_actions.invoke("codex_model", conversation_id, model=model), conversation_id, cwd=cwd)


@mcp.tool(
    name="save_codex_model_settings",
    title="确认 Codex 模型设置 / Confirm Codex model settings",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use open_codex_monitor instead for authorized "
        "per-dispatch settings. "
        "Atomically persist the current conversation's Codex policy, default model, and effort from the dialog. "
        "With dispatch_id set, change only the effort of a pending one-off Codex model. Use save_dsh_model_settings for DSH and "
        "save_new_chat_models for future conversations."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def save_codex_model_settings(
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    policy: Annotated[
        str | None, Field(description="Model override policy: inherit_only or allow_override. Null preserves the saved value.")
    ] = None,
    model: Annotated[
        str | None, Field(description="Exact model ID to save. An empty string clears the saved model. Null preserves the saved value.")
    ] = None,
    effort: Annotated[
        str | None, Field(description="Codex reasoning effort to save. Empty restores automatic selection. Null preserves the saved value.")
    ] = None,
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
    dispatch_id: Annotated[str, Field(description="Pending dispatch with a one-off Codex model. Empty saves the chat settings.")] = "",
) -> CallToolResult:
    return _route_result(lambda: monitor_actions.invoke("codex_model", conversation_id, policy=policy, model=model, effort=effort, dispatch_id=dispatch_id),
                         conversation_id, cwd=cwd)


@mcp.tool(
    name="save_dsh_model_settings",
    title="确认 DSH 模型设置 / Confirm DSH model settings",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use open_codex_monitor instead for authorized "
        "per-dispatch settings. "
        "Atomically persist the current conversation's DSH policy, model, effort, and subagent permission. Use "
        "save_codex_model_settings for Codex and save_new_chat_models for future conversations."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def save_dsh_model_settings(
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    policy: Annotated[
        str | None, Field(description="Model override policy: inherit_only or allow_override. Null preserves the saved value.")
    ] = None,
    model: Annotated[
        str | None, Field(description="Exact DSH model ID, optionally provider/model. Empty clears it. Null preserves the saved model.")
    ] = None,
    effort: Annotated[
        str | None, Field(description="DSH reasoning effort to save. Empty restores automatic selection. Null preserves the saved value.")
    ] = None,
    allow_subagents: Annotated[
        bool | None, Field(description="Whether to allow DSH subagents. Null preserves the saved permission.")
    ] = None,
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    return _route_result(lambda: monitor_actions.invoke("dsh_model", conversation_id, policy=policy, model=model,
                                                                 effort=effort, allow_subagents=allow_subagents),
                         conversation_id, cwd=cwd)


@mcp.tool(
    name="save_new_chat_models",
    title="新对话默认模型 / New chat model defaults",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use open_codex_monitor instead for authorized "
        "per-dispatch settings. "
        "From the unbound panel, persist defaults for one executor in future conversations. Existing "
        "conversations retain their settings. The bound panel uses save_codex_model_settings or "
        "save_dsh_model_settings."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def save_new_chat_models(
    executor: Annotated[str, Field(description="Executor whose defaults will apply to future conversations: codex or dsh.")],
    policy: Annotated[
        str | None, Field(description="Model override policy: inherit_only or allow_override. Null preserves the saved value.")
    ] = None,
    model: Annotated[
        str | None, Field(description="Exact model ID to save. An empty string clears the saved model. Null preserves the saved value.")
    ] = None,
    effort: Annotated[
        str | None, Field(description="Default reasoning effort for new chats. Empty restores automatic selection. Null preserves the saved value.")
    ] = None,
    allow_subagents: Annotated[
        bool | None, Field(description="Whether to allow DSH subagents. Null preserves the saved permission.")
    ] = None,
) -> CallToolResult:
    try:
        _trusted("settings", "")
        routing.save_new_chat_models(executor, policy=policy, model=model, effort=effort, allow_subagents=allow_subagents)
        state = _panel_context("")
    except panel_auth.PanelAuthError as exc:
        return _auth_error(exc)
    except (ValueError, OSError, sqlite3.Error) as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))],
                              structuredContent={"error": str(exc)}, isError=True)
    return CallToolResult(content=[], structuredContent=state)


@mcp.tool(
    name="list_dsh_models",
    title="读取 DSH 模型目录 / Read DSH model catalog",
    description=(
        "Read model IDs and supported reasoning efforts across registered providers from the local DSH headless "
        "catalog. Use list_codex_models for the Codex catalog."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
async def list_dsh_models(
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    try:
        catalog = await monitor_actions.models("dsh", conversation_id, cwd)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(catalog, ensure_ascii=False))],
                              structuredContent=catalog)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        message = localize("模型目录暂不可用")
        return CallToolResult(content=[TextContent(type="text", text=message)],
                              structuredContent={"models": [], "error": message}, isError=True)


@mcp.tool(
    name="list_codex_models",
    title="读取 Codex 模型目录 / Read Codex model catalog",
    description=(
        "Read model IDs and supported reasoning efforts for the local Codex configuration. Use list_dsh_models "
        "for the DSH provider catalog."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
async def list_codex_models(
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    try:
        catalog = await monitor_actions.models("codex", conversation_id, cwd)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(catalog, ensure_ascii=False))],
                              structuredContent=catalog)
    except (ValueError, OSError, asyncio.TimeoutError):
        message = localize("模型目录暂不可用，可跟随配置或手动输入模型 ID。")
        return CallToolResult(content=[TextContent(type="text", text=message)],
                              structuredContent={"models": [], "error": message}, isError=True)


@mcp.tool(
    name="list_agy_models",
    title="读取 Antigravity 模型目录 / Read Antigravity model catalog",
    description=(
        "Panel-UI-only tool (visibility=['app']). Read the local Antigravity CLI model catalog with "
        "family, variant, and catalog-status metadata. The same bounded cache and parser back GET /api/models."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
async def list_agy_models(
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    cwd: Annotated[str, Field(description="Ignored for CLI identity; accepted for generic query compatibility.")] = "",
) -> CallToolResult:
    try:
        catalog = await monitor_actions.models("agy", conversation_id, cwd)
        configured = monitor_actions.configured_model("agy", conversation_id)
        payload = {"models": catalog.get("models", []), "configured": configured,
                   "catalog_status": catalog.get("catalog_status", "unavailable"),
                   "reason_code": catalog.get("reason_code")}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                              structuredContent=payload)
    except (ValueError, OSError, sqlite3.Error):
        message = localize("模型目录暂不可用，可手动输入模型 ID。")
        return CallToolResult(content=[TextContent(type="text", text=message)],
                              structuredContent={"models": [], "configured": {"model": None},
                                                 "catalog_status": "unavailable", "reason_code": "query_failed",
                                                 "error": message}, isError=True)


@mcp.tool(
    name="save_agy_model_settings",
    title="确认 Antigravity 模型设置 / Confirm Antigravity model settings",
    description=(
        "Panel-UI-only tool (visibility=['app']). Save the conversation's Antigravity default model, or with "
        "dispatch_id set a one-off override for the pending dispatch. Null with dispatch_id clears the override."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def save_agy_model_settings(
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    model: Annotated[
        str | None, Field(description="Exact model ID to save. Empty uses the CLI default; null clears a pending override.")
    ] = None,
    dispatch_id: Annotated[str, Field(description="Pending dispatch to receive a one-off override. Empty saves the chat setting.")] = "",
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    try:
        conversation_id = _trusted("settings", conversation_id)
        if dispatch_id:
            routing.save_agy_model_settings(conversation_id, model=model, dispatch_id=dispatch_id,
                                            clear_override=model is None)
        else:
            if model is None:
                raise ValueError(localize("请输入 Antigravity 模型 ID"))
            routing.save_agy_model_settings(conversation_id, model=model)
        context = _panel_context(conversation_id, cwd)
        state = _compact_state(context=context, conversation=conversation_id)
    except (ValueError, OSError, sqlite3.Error) as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))],
                              structuredContent={"error": str(exc)}, isError=True)
    return CallToolResult(content=[TextContent(type="text", text=localize("Antigravity 模型设置已保存"))],
                          structuredContent=state)


@mcp.tool(
    name="set_next_codex_effort",
    title="设置对话 Codex 思考强度 / Set Codex reasoning effort",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use open_codex_monitor instead for per-dispatch "
        "effort. "
        "Change only the persisted Codex reasoning effort for this conversation. An empty value restores "
        "automatic selection. The atomic panel save is save_codex_model_settings."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def set_next_codex_effort(
    effort: Annotated[
        str, Field(description="Codex reasoning effort to persist. An empty string restores automatic selection.")
    ],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    return _route_result(lambda: monitor_actions.invoke("codex_model", conversation_id, effort=effort), conversation_id, cwd=cwd)


@mcp.tool(
    name="set_codex_dispatch_speed",
    title="设置对话 Codex 速度 / Set Codex speed",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use open_codex_monitor instead for per-dispatch "
        "Codex speed. "
        "Persist the selected Codex speed for this conversation. A supplied dispatch ID also applies it to that "
        "dispatch, which must still be pending."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def set_codex_dispatch_speed(
    speed: Annotated[str, Field(description="Conversation Codex speed: fast, standard, or inherit.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    dispatch_id: Annotated[
        str, Field(description="Optional pending dispatch ID to update in addition to the conversation preference.")
    ] = "",
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    return _route_result(lambda: monitor_actions.invoke("codex_speed", conversation_id, speed, dispatch_id), conversation_id, cwd=cwd)


@mcp.tool(
    name="cancel_pending_dispatch",
    title="撤销这笔待派单 / Cancel pending task",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use cancel_monitor_dispatch instead. "
        "Withdraw the selected first dispatch while it is still awaiting an executor choice in this conversation."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
)
def cancel_pending_dispatch(
    dispatch_id: Annotated[str, Field(description="ID of the dispatch still awaiting executor selection.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    return _route_result(lambda: monitor_actions.invoke("cancel_pending", conversation_id, dispatch_id), conversation_id, cwd=cwd)


@mcp.tool(
    name="confirm_monitor_dispatch",
    title="确认首次派单 / Confirm first dispatch",
    description=(
        "Panel-UI-only tool (visibility=['app']); LLM agents must use open_codex_monitor instead. "
        "Launch the pending first dispatch after the user chooses an available executor. Repeating the same "
        "dispatch ID and executor returns the original receipt."
    ),
    meta=APP_ONLY_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def confirm_monitor_dispatch(
    dispatch_id: Annotated[str, Field(description="ID of the pending dispatch. Reuse it to recover the existing receipt.")],
    executor: Annotated[str, Field(description="Executor to select: codex, dsh, claude or agy.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")],
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
    codex_speed: Annotated[
        str | None, Field(description="Optional speed override for this pending Codex dispatch: fast, standard, or inherit.")
    ] = None,
    conversation_speed: Annotated[
        str | None, Field(description="Optional Codex speed preference to save for this conversation when launching the dispatch.")
    ] = None,
    agy_model: Annotated[
        str | None, Field(description="Optional Antigravity model override for this pending dispatch. An empty string uses the CLI default; null inherits the pending or conversation setting.")
    ] = None,
) -> CallToolResult:
    extra = {"agy_model": agy_model} if agy_model is not None else {}
    return _route_result(lambda: monitor_actions.invoke("confirm", conversation_id, dispatch_id, executor,
                                                       codex_speed=codex_speed, conversation_speed=conversation_speed, **extra),
                         conversation_id, dispatch_id, cwd=cwd)


@mcp.tool(
    name="set_monitor_executor",
    title="更改后续执行器 / Change the next executor",
    description=(
        "Set the executor for future new dispatches after the first launch in this conversation. An active "
        "dispatch or continued native session keeps its executor. A pending first dispatch requires the user's "
        "panel choice. The switch is remembered for the next dispatch; when the executor is unavailable the "
        "switch fails and new dispatches stay paused until an available executor is selected again — tasks are "
        "never rerouted automatically."
    ),
    meta={"ui": {"visibility": ["model", "app"]}},
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def set_monitor_executor(
    executor: Annotated[str, Field(description="Executor to select: codex, dsh, claude or agy.")],
    conversation_id: Annotated[str, Field(description="Current Antigravity conversation ID that scopes this call.")] = "",
    cwd: Annotated[str, Field(description="Absolute workspace path for executor configuration and model discovery.")] = "",
) -> CallToolResult:
    return _route_result(lambda: monitor_actions.invoke("executor", conversation_id, executor), conversation_id, cwd=cwd)


@mcp.resource(
    APP_URI,
    name="Codex Monitor UI",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def codex_monitor_html() -> str:
    return APP_HTML_PATH.read_text(encoding="utf-8")


if __name__ == "__main__":
    # ``--ensure-http`` is a non-blocking launcher entry used by tests and
    # diagnostics; it never starts the stdio protocol loop.
    if "--ensure-http" in sys.argv:
        port = None
        if "--port" in sys.argv:
            index = sys.argv.index("--port")
            port = int(sys.argv[index + 1]) if index + 1 < len(sys.argv) else None
        result = _start_host_http_server(port)
        print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(0 if result.get("started") or result.get("reused") else 1)
    routing.migrate_existing_database()
    if "--enable-http" in sys.argv or os.environ.get("CODEX_MONITOR_ENABLE_HTTP") == "1":
        _start_host_http_server()
    mcp.run()
