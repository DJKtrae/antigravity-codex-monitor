"""Dispatch actions shared by the HTTP and MCP adapters."""
import asyncio
import os
import re
from contextlib import contextmanager

from monitor_language import localize
import model_catalog
import monitor_context
import panel_auth
import routing


@contextmanager
def bind_scope(scope=None):
    """Explicitly bind a resolved ownership scope for one action.

    The HTTP handler and the stdio adapter pass their resolved scope here so
    every database, log and worker lookup in the action uses that ledger.
    """
    if scope is None:
        yield
        return
    with monitor_context.use_scope(scope), routing.use_ledger(scope.ledger_path):
        yield


CAPABILITIES = {"dispatch": True, "models": True, "delete": True, "compact": True,
                "agy_models": True, "agy_quota": True}
SAFE_CAPABILITIES = dict(panel_auth.SAFE_CAPABILITIES)


def state_capabilities(ticket=None):
    """Publish capabilities for a resolved panel scope.

    Without a valid ticket the panel is read-only. The Antigravity MCP host
    keeps its legacy full set through ``CAPABILITIES`` when it is not hosted by
    DSH, so callers that need that behavior use ``stdio_capabilities``.
    """
    if ticket is None:
        return dict(SAFE_CAPABILITIES)
    return panel_auth.capabilities_for(ticket.get("allowed_actions"))


def stdio_capabilities():
    """Capabilities for the stdio server; ``None`` means the legacy full set."""
    return panel_auth.stdio_capabilities()


def trusted_conversation(action, conversation_id="", scope=None):
    """Use the host-issued call scope for DSH stdio writes.

    Outside a DSH host the model-supplied conversation is the existing
    contract. Under DSH, the trusted metadata must exist and the supplied ID is
    only a consistency check.
    """
    with bind_scope(scope):
        if monitor_context.current_scope().host != "dsh":
            return conversation_id
        return panel_auth.trusted_scope_allowed(panel_auth.read_trusted_scope(), action, conversation_id)


def invoke(action, conversation, *args, scope=None, **kwargs):
    with bind_scope(scope):
        return _invoke(action, conversation, *args, **kwargs)


def _invoke(action, conversation, *args, **kwargs):
    handler = {
        "prepare": routing.prepare,
        "confirm": confirm,
        "continue": routing.continue_dispatch,
        "steer": routing.submit_steer,
        "question_reply": routing.submit_question_reply,
        "cancel_pending": routing.cancel_pending,
        "executor": routing.choose,
        "codex_speed": routing.set_speed,
        "codex_model": routing.save_model_settings,
        "dsh_model": routing.save_dsh_model_settings,
        "dsh_allow_subagents": routing.save_dsh_model_settings,
        "agy_model": routing.save_agy_model_settings,
    }.get(action)
    if handler is None:
        raise ValueError(localize("无效的派单设置动作"))
    return handler(conversation, *args, **kwargs)


def confirm(conversation, dispatch_id, executor, *, prompt=None, cwd="", mode="write", effort="medium",
            codex_speed=None, conversation_speed=None, model=None, dsh_model=None, dsh_allow_subagents=None,
            agy_model=routing._UNSET):
    if executor not in routing.EXECUTORS:
        raise ValueError(localize("请选择 Codex、DSH、Claude Code 或 Antigravity"))
    if codex_speed is not None and (executor != "codex" or codex_speed not in routing.CODEX_SPEEDS):
        raise ValueError(localize("请仅为这笔 Codex 派单选择随配置、标准或 Fast"))
    routing.identity(dispatch_id)
    # For confirmation, null means "no new override": keep any value already
    # stored on the pending dispatch. Clearing is the settings action's job.
    agy_supplied = agy_model is not routing._UNSET and agy_model is not None
    if prompt is not None:
        model = routing.normalize_model(model)
        dsh_model = routing.normalize_model(dsh_model)
        if agy_supplied:
            agy_model = routing.normalize_agy_model(agy_model)
        routing.normalize_bool_flag(dsh_allow_subagents)
        if (model and executor != "codex") or (dsh_model and executor != "dsh"):
            raise ValueError("The model override must match the selected executor")
        if agy_supplied and agy_model is not None and executor != "agy":
            raise ValueError("The model override must match the selected executor")
        if agy_supplied and agy_model is not None and (model or dsh_model):
            raise ValueError(localize("单次派单不能同时指定多个执行器模型"))
        if effort and effort not in routing.EFFORTS and not (
                executor == "dsh" and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", effort)):
            raise ValueError(localize("无效的推理档位"))
        initial_effort = effort if effort in routing.EFFORTS else "medium"
        receipt = routing.prepare(conversation, dispatch_id, prompt, cwd, mode, initial_effort, codex_speed=codex_speed,
                                  codex_model=model, followup_mode="timer", dsh_model=dsh_model,
                                  dsh_allow_subagents=dsh_allow_subagents,
                                  agy_model=agy_model if agy_supplied else routing._UNSET,
                                  defer_start=True)
        if receipt["status"] != "pending":
            return receipt
        return routing.choose(conversation, executor, dispatch_id, codex_speed=codex_speed,
                              replay_existing=True, effort=effort, model=model, dsh_model=dsh_model,
                              dsh_allow_subagents=dsh_allow_subagents,
                              agy_model=agy_model if agy_supplied else routing._UNSET)
    return routing.choose(conversation, executor, dispatch_id, codex_speed=codex_speed,
                          conversation_speed=conversation_speed,
                          agy_model=agy_model if agy_supplied else routing._UNSET)


def _text_field(data, name, default=None):
    value = data.get(name, default)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def confirm_request(data, scope=None):
    prompt = _text_field(data, "prompt")
    if prompt is None:
        raise ValueError("prompt must be a string")
    extra = {"agy_model": data["agy_model"]} if "agy_model" in data else {}
    return invoke("confirm", data.get("conversation_id"), data.get("dispatch_id"), data.get("executor"),
                  prompt=prompt, cwd=_text_field(data, "cwd") or "", mode=_text_field(data, "mode", "write"),
                  effort=_text_field(data, "effort", "medium"), codex_speed=data.get("codex_speed"),
                  model=data.get("model"), dsh_model=data.get("dsh_model"),
                  dsh_allow_subagents=data.get("dsh_allow_subagents"), scope=scope, **extra)


def settings_request(data, scope=None):
    with bind_scope(scope):
        return _settings_request(data)


def _settings_request(data):
    conversation = _text_field(data, "conversation_id")
    if conversation != "":
        routing.identity(conversation)
    action = _text_field(data, "action")
    cwd = _text_field(data, "cwd") or ""
    if cwd:
        model_catalog.project_directory(conversation, cwd)
    if action == "executor":
        invoke(action, conversation, data.get("executor"))
    elif action == "codex_speed":
        invoke(action, conversation, data.get("speed", data.get("codex_speed")),
               _text_field(data, "dispatch_id") or "")
    elif action in ("claude_model", "claude_effort", "claude_fallback"):
        if not conversation:
            raise ValueError(localize("请先选择对话再保存 Claude Code 设置"))
        settings = {}
        if action == "claude_model":
            settings["model"] = _text_field(data, "model", data.get("value"))
        elif action == "claude_effort":
            settings["effort"] = _text_field(data, "effort", data.get("value"))
        else:
            settings["fallback"] = _text_field(data, "fallback", data.get("value"))
        dispatch_id = _text_field(data, "dispatch_id") or ""
        if dispatch_id:
            settings["dispatch_id"] = dispatch_id
        routing.save_claude_settings(conversation, **settings)
    elif action == "agy_model":
        if not conversation:
            raise ValueError(localize("请先选择对话再保存 Antigravity 设置"))
        if "model" not in data:
            raise ValueError(localize("请输入 Antigravity 模型 ID"))
        model = _text_field(data, "model")
        dispatch_id = _text_field(data, "dispatch_id") or ""
        if dispatch_id:
            if model is None:
                routing.save_agy_model_settings(conversation, dispatch_id=dispatch_id, clear_override=True)
            else:
                routing.save_agy_model_settings(conversation, model=model, dispatch_id=dispatch_id)
        else:
            if model is None:
                raise ValueError(localize("请输入 Antigravity 模型 ID"))
            routing.save_agy_model_settings(conversation, model=model)
    elif action in ("codex_model", "dsh_model", "dsh_allow_subagents"):
        settings = {}
        if action != "dsh_allow_subagents":
            settings.update(policy=_text_field(data, "policy"), model=data.get("model", data.get(action)),
                            effort=_text_field(data, "effort"))
        if action != "codex_model":
            settings["allow_subagents"] = data.get("allow_subagents", data.get("dsh_allow_subagents"))
            if action == "dsh_allow_subagents" and not isinstance(settings["allow_subagents"], bool):
                raise ValueError("dsh_allow_subagents must be a boolean")
        dispatch_id = _text_field(data, "dispatch_id") or ""
        if dispatch_id and (action != "codex_model" or not conversation):
            raise ValueError("dispatch_id requires a conversation and the codex_model action")
        if dispatch_id:
            settings["dispatch_id"] = dispatch_id
        if conversation:
            invoke(action, conversation, **settings)
        else:
            routing.save_new_chat_models("codex" if action == "codex_model" else "dsh", **settings)
    else:
        raise ValueError(localize("无效的派单设置动作"))
    return panel_context(conversation, cwd)


def panel_context(conversation, cwd="", scope=None):
    with bind_scope(scope):
        return _panel_context(conversation, cwd)


def _panel_context(conversation, cwd=""):
    context, cli = routing.context_with_cli(conversation)
    if conversation:
        pending = context["pending_choice"]
        if pending and pending["requested_dsh_allow_subagents"] is not None:
            pending["requested_dsh_allow_subagents"] = bool(pending["requested_dsh_allow_subagents"])
        if cwd:
            context["catalog_cwd"] = cwd
        if context["executors"]["codex"]["available"] and (pending or context["route_executor"] in (None, "codex")):
            context["configured_fast"] = model_catalog.configured_fast(
                conversation, pending["cwd"] if pending else cwd, pending, cli=cli)
    return context


async def models(executor, conversation="", cwd="", scope=None):
    with bind_scope(scope):
        return await _models(executor, conversation, cwd)


async def _models(executor, conversation="", cwd=""):
    if executor == "codex":
        return await model_catalog.available_models(conversation, cwd)
    if executor == "dsh":
        return {"models": await asyncio.to_thread(model_catalog.dsh_models, conversation, cwd)}
    if executor == "claude":
        return await asyncio.to_thread(model_catalog.claude_models, conversation, cwd)
    if executor == "agy":
        return await asyncio.to_thread(model_catalog.agy_models, conversation, cwd)
    raise ValueError(localize("请选择 Codex、DSH、Claude Code 或 Antigravity"))


def configured_model(executor, conversation, scope=None):
    with bind_scope(scope):
        return _configured_model(executor, conversation)


def _configured_model(executor, conversation):
    state = routing.context_state(conversation)
    if executor == "claude":
        return {"model": state["default_claude_model"], "effort": state["next_claude_effort"],
                "fallback": state["claude_fallback"]}
    if executor == "agy":
        pending = state.get("pending_choice") or {}
        return {"model": state["default_agy_model"],
                "requested_model": pending.get("requested_agy_model")}
    configured = {"model": state[f"default_{executor}_model"], "policy": state[f"{executor}_model_policy"],
                  "effort": state[f"next_{executor}_effort"]}
    if executor == "codex":
        configured.update(speed=state["next_codex_speed"], policy_managed=state["model_policy_managed"])
        if model := os.environ.get("ANTIGRAVITY_MONITOR_CODEX_MODEL", "").strip():
            configured["environment_model"] = model
    else:
        configured["allow_subagents"] = state["dsh_allow_subagents"]
    return configured
