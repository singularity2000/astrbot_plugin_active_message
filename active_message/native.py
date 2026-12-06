from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
from dataclasses import dataclass
from typing import Any


async def current_conversation(context: Any, sid: str) -> Any:
    manager = context.conversation_manager
    cid = await manager.get_curr_conversation_id(sid)
    if not cid:
        return None
    return await manager.get_conversation(sid, cid)


async def resolve_persona(
    context: Any, sid: str, conversation: Any, platform: str
) -> tuple[str, str]:
    """只读取当前 SID 的人格；明确禁用时不回退到默认人格。"""

    manager = getattr(context, "persona_manager", None)
    if manager is None or conversation is None:
        return "", ""
    config = context.get_config(umo=sid)
    resolver = getattr(manager, "resolve_selected_persona", None)
    if callable(resolver):
        parameters = inspect.signature(resolver).parameters
        kwargs = {"umo": sid, "platform_name": platform}
        for name, value in (
            ("conversation_persona_id", getattr(conversation, "persona_id", None)),
            ("provider_settings", config.get("provider_settings", {})),
        ):
            if name in parameters and parameters[name].kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY
            ):
                kwargs[name] = value
        resolved = await resolver(**kwargs)
        if not isinstance(resolved, (tuple, list)) or len(resolved) not in (3, 4):
            raise RuntimeError("PERSONA_API_INVALID_RESULT: expected a 3- or 4-item tuple/list")
        persona = resolved[1]
    else:
        # Older frameworks may lack the native resolver. Do not guess a persona
        # and pass a wrong identity to the judgment model.
        raise RuntimeError("PERSONA_API_MISSING")
    if not persona:
        return "", ""
    if isinstance(persona, dict):
        return str(persona.get("name", "")), str(persona.get("prompt", ""))
    return str(getattr(persona, "persona_id", "")), str(getattr(persona, "system_prompt", ""))


def history_json(conversation: Any) -> str:
    if conversation is None:
        return "[]"
    raw = getattr(conversation, "history", "[]") or "[]"
    if isinstance(raw, str):
        parsed = json.loads(raw)
    else:
        parsed = raw
    if not isinstance(parsed, list):
        raise ValueError("conversation history must be a list")
    return json.dumps(parsed, ensure_ascii=False)


def platform_for_sid(context: Any, sid: str) -> Any:
    platform_id = sid.split(":", 1)[0]
    manager = getattr(context, "platform_manager", None)
    for platform in getattr(manager, "platform_insts", []):
        if str(platform.meta().id) == platform_id:
            return platform
    return None


async def ensure_session_conversation(context: Any, sid: str, platform_id: str) -> Any:
    """Use public conversation APIs across both native Agent generations."""
    manager = context.conversation_manager
    cid = await manager.get_curr_conversation_id(sid)
    if not cid:
        cid = await manager.new_conversation(sid, platform_id)
    conversation = await manager.get_conversation(sid, cid)
    if conversation is None:
        cid = await manager.new_conversation(sid, platform_id)
        conversation = await manager.get_conversation(sid, cid)
    if conversation is None:
        raise RuntimeError("无法创建新的对话。")
    return conversation


def _optional_framework_module(name: str) -> Any:
    """Only absence is optional; errors inside an existing module propagate."""
    try:
        spec = importlib.util.find_spec(name)
    except ModuleNotFoundError as exc:
        if exc.name and (name == exc.name or name.startswith(exc.name + ".")):
            return None
        raise
    if spec is None:
        return None
    return importlib.import_module(name)


async def session_llm_enabled(context: Any, sid: str) -> bool:
    module = _optional_framework_module("astrbot.core.star.session_llm_manager")
    if module is not None:
        return await module.SessionServiceManager.is_llm_enabled_for_session(sid)
    return bool(context.get_config(umo=sid).get("provider_settings", {}).get("enable", True))


def _registered_plugins() -> list:
    module = _optional_framework_module("astrbot.core.star.star")
    return getattr(module, "star_registry", []) if module is not None else []


def event_allowed_plugins(context: Any, sid: str) -> list[str] | None:
    config = context.get_config(umo=sid)
    selected = config.get("plugin_set", ["*"])
    disabled = config.get("disabled_plugins", [])
    if disabled:
        # An unavailable registry must never expand a restricted event to all plugins.
        return [plugin.name for plugin in _registered_plugins()
                if plugin.reserved or (plugin.name not in disabled
                                       and ("*" in selected or plugin.name in selected))]
    return None if selected == ["*"] else list(selected)


def session_allows_plugin(context: Any, sid: str, plugin_name: str) -> bool:
    config = context.get_config(umo=sid)
    selected = config.get("plugin_set", ["*"])
    if not config.get("provider_settings", {}).get("enable", True):
        return False
    if plugin_name in config.get("disabled_plugins", []):
        if not any(plugin.name == plugin_name and plugin.reserved for plugin in _registered_plugins()):
            return False
    if selected != ["*"] and "*" not in selected and plugin_name not in selected:
        return False
    return True


@dataclass(frozen=True)
class SessionAgentConfig:
    runtime_type: str
    is_builtin: bool
    runner_config: dict
    max_steps_field: str


def session_agent_config(context: Any, sid: str) -> SessionAgentConfig:
    config = context.get_config(umo=sid)
    if "agent" in config:
        agent = config.get("agent") or {}
        runtime_type = agent.get("runtime", "astrbot")
        return SessionAgentConfig(runtime_type, runtime_type == "astrbot",
                                  agent.get("config", {}) or {}, "agent.config.misc.max_steps")
    agent = config.get("agent_runner", {}) or {}
    runtime_type = agent.get("runner_type", "local")
    return SessionAgentConfig(runtime_type, runtime_type == "local",
                              agent.get("config", {}) or {}, "agent_runner.config.misc.max_steps")


def tool_response_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    parts = getattr(result, "content", None)
    if isinstance(parts, list):
        return "\n".join(str(getattr(part, "text", "")) for part in parts)
    return ""


def confirmed_current_session_send(event: Any, result: Any) -> bool:
    """Trust the native resolved target receipt, never just the tool invocation."""
    return (not getattr(result, "isError", False)
            and tool_response_text(result).strip() == "Message sent to session " + event.unified_msg_origin)
