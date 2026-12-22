"""原生未来任务 Agent 的主动聊天适配、执行跟踪与取消清理。"""
from __future__ import annotations

from .i18n import catalog

import json
import asyncio
import copy
import inspect
import time
from contextlib import aclosing
from typing import Any
from astrbot.api import FunctionTool
from .native import (
    _optional_framework_module, confirmed_current_session_send, ensure_session_conversation,
    event_allowed_plugins, platform_for_sid, session_agent_config, session_allows_plugin,
    session_llm_enabled, tool_response_text,
)
from .prompts import render_template
from .diagnostics import exception_details


FINISH_ARGUMENT = "finish_after_send"
SILENCE_TOOL_NAME = "skip_proactive_chat"
PROACTIVE_SYSTEM_PROMPT = (
    "你是一个自主行动的 Agent，本次由主动聊天功能唤醒。\n"
    "请结合聊天历史和记忆，理解你与用户的关系、偏好及当前上下文。"
)
PROACTIVE_USER_PROMPT = (
    "# PROACTIVE CHAT CONTEXT\n"
    "The following object describes this opportunity to start a natural conversation:\n"
    "{cron_job}\n\n"
    "Use the original conversation, persona and available tools. Decide whether to send a message based on the context. "
    "Use the same language as the previous conversation. "
    "Do not produce a task report. Send user-visible messages through send_message_to_user. "
    "When sending your final message, set finish_after_send=true only if no further actions are needed. "
    "For multiple messages, finish only on the last send. The current batch of tools will finish first; "
    "a failed send or failed tool does not complete the conversation. "
    "To end this run without sending a message, call skip_proactive_chat with a brief reason. "
    "The reason is recorded internally, not sent to the user. An empty response is not a completion signal."
)


def completion_send_tool(native: Any) -> Any:
    """Extend a run-local copy; the native sender and global registry stay intact."""
    tool = copy.copy(native)
    tool.parameters = copy.deepcopy(native.parameters)
    tool.parameters.setdefault("properties", {})[FINISH_ARGUMENT] = {
        "type": "boolean",
        "description": "Set true on the final send to the current session when all work is done. "
                       "After successful delivery and the current tool batch completes without errors, "
                       "end this proactive conversation without a summary model request. Default false.",
    }
    return tool


class SkipProactiveChatTool(FunctionTool):
    """A completion action bound to one proactive run, never globally registered."""

    def __init__(self, progress: RunProgress) -> None:
        super().__init__(
            name=SILENCE_TOOL_NAME,
            description="End the current proactive chat without sending a message. Include a brief reason. "
                        "Available before any message has been sent in this run; completion waits for the current tool batch.",
            parameters={"type": "object", "properties": {
                "reason": {"type": "string", "description": "Reason for ending this run without sending a message.",
                           "minLength": 1, "maxLength": 1000},
            }, "required": ["reason"], "additionalProperties": False},
        )
        self.progress = progress

    async def call(self, context: Any, **kwargs: Any) -> str:
        progress = self.progress
        progress.check_deadline()
        event = context.context.event
        meta = event.get_extra("_active_message_meta", {})
        if meta.get("progress") is not progress or event.unified_msg_origin != progress.sid:
            return "error: this action belongs to a different proactive run."
        if progress.sent or event.get_extra("_active_message_sent", False):
            return "error: a message has already been sent in this run."
        reason = kwargs.get("reason")
        if set(kwargs) != {"reason"} or not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
            return "error: reason must be a nonempty string of at most 1000 characters."
        progress.silence_reason = reason.strip()
        # The native runner must finish this batch and its hooks before the
        # completion adapter decides whether this request can be committed.
        return json.dumps({"status": "silence_requested", "reason": progress.silence_reason}, ensure_ascii=False)


def _load_legacy_proactive_apis() -> tuple | None:
    main = _optional_framework_module("astrbot.core.astr_main_agent")
    if main is None:
        return None
    events = _optional_framework_module("astrbot.core.cron.events")
    tools = _optional_framework_module("astrbot.core.tools.message_tools")
    if events is None or tools is None:
        return None
    return main.MainAgentBuildConfig, main.build_main_agent, events.CronMessageEvent, tools.SendMessageToUserTool


def _load_v430_proactive_apis() -> tuple:
    from astrbot.core.astr_agent_runtime.main_agent.builder import build_main_agent
    from astrbot.core.astr_agent_runtime.main_agent.config import MainAgentBuildConfig
    from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
    from astrbot.core.astr_agent_runtime.tools.message_tools import SendMessageToUserTool

    return MainAgentBuildConfig, build_main_agent, AgentWakeupEvent, SendMessageToUserTool


async def run_proactive_agent(plugin: Any, sid: str, meta: dict[str, Any]) -> None:
    # Follow CronJobManager._woke_main_agent for request construction, tools
    # and execution. Only delivered messages belong in chat history.
    from astrbot.core.agent.tool import ToolSet
    from astrbot.core.config.agent_runner import resolve_context_compression_config
    from astrbot.core.log import log_context
    from astrbot.core.platform.astr_message_event import event_context
    from astrbot.core.platform.message_session import MessageSession
    from astrbot.core.provider.entities import ProviderRequest
    from astrbot.core.utils.config_number import coerce_int_config
    from astrbot.core.utils.active_event_registry import active_event_registry
    from astrbot.core.utils.session_lock import session_lock_manager
    from astrbot.core.utils.trace import trace_execution

    config = plugin._config_for(sid)
    progress: RunProgress = meta["progress"]
    context = plugin.context
    apis = _load_legacy_proactive_apis()
    legacy = apis is not None
    MainAgentBuildConfig, build_main_agent, WakeupEvent, SendMessageToUserTool = apis or _load_v430_proactive_apis()
    session = MessageSession.from_str(sid)
    manual_test = bool(meta.get("manual_test"))
    name = "主动聊天 · 手动测试" if manual_test else "主动聊天"
    if legacy:
        event = WakeupEvent(
            context=context, session=session, message=name,
            extras={"_active_message_meta": meta}, message_type=session.message_type,
        )
    else:
        platform = platform_for_sid(context, sid)
        if platform is None:
            raise RuntimeError("主动聊天的目标平台不存在：" + session.platform_id)
        # The rendered note is filled below after reading this conversation.
        event = WakeupEvent(context=context, session=session, platform_meta=platform.meta(),
                            prompt=name, source="plugin", source_id=plugin.PLUGIN_ID, role="member")
        event.set_extra("_active_message_meta", meta)
    event.role = "member"
    runner = None
    with (log_context(event.get_platform_id(), event.get_platform_name()),
          event_context(event), trace_execution(event.trace)):
        progress.enter("session_lock")
        cfg = context.get_config(umo=sid)
        async with session_lock_manager.acquire_lock(sid):
            event.plugins_name = event_allowed_plugins(context, sid)
            progress.enter("checks")
            if not manual_test and meta.get("scheduled_date", plugin._now(sid).date().isoformat()) != plugin._now(sid).date().isoformat():
                progress.result = "skipped"
                progress.outcome = "跳过：这次预约属于前一天"
                return
            block_reason = plugin._proactive_block_reason(sid, manual_test=manual_test)
            allowed = not block_reason
            if not allowed or not session_allows_plugin(context, sid, plugin.PLUGIN_ID):
                progress.result = "skipped"
                progress.outcome = "跳过：运行条件已变化"
                plugin.observer.log("debug", "PROACTIVE_SKIPPED", sid=sid, run_id=meta["run_id"],
                                    explanation=block_reason or "主框架未允许本会话使用插件或 LLM。")
                return
            if not await session_llm_enabled(context, sid):
                progress.result = "skipped"
                progress.outcome = "跳过：会话 LLM 已关闭"
                plugin.observer.log("info", "SESSION_LLM_DISABLED", sid=sid, run_id=meta["run_id"])
                return
            cfg = context.get_config(umo=sid)
            agent_cfg = session_agent_config(context, sid)
            if not agent_cfg.is_builtin:
                progress.result = "skipped"
                progress.outcome = "跳过：不支持的 Agent 类型"
                plugin.observer.log("warning", "PROACTIVE_RUNNER_UNSUPPORTED", sid=sid, run_id=meta["run_id"])
                return
            settings = cfg.get("provider_settings", {}) or {}
            runner_settings = agent_cfg.runner_config
            persona_settings = runner_settings.get("persona", {})
            misc = runner_settings.get("misc", {})
            model = runner_settings.get("model", {})
            build_kwargs = dict(
                tool_call_timeout=misc.get("tool_call_timeout", 120),
                fallback_provider_ids=model.get("fallback_provider_ids", []),
                **resolve_context_compression_config(runner_settings.get("compression", {})),
                llm_safety_mode=persona_settings.get("safety_mode", True),
                safety_mode_strategy=persona_settings.get("safety_mode_strategy", "system_prompt"),
                streaming_response=False,
                computer_use_runtime=settings.get("computer_use_runtime", "none"),
                sandbox_cfg=settings.get("sandbox", {}),
                provider_settings=settings,
            )
            if legacy:
                build_cfg = MainAgentBuildConfig(**build_kwargs)
            else:
                from_config = getattr(MainAgentBuildConfig, "from_config", None)
                if callable(from_config):
                    build_cfg = from_config(copy.deepcopy(cfg))
                else:
                    build_cfg = MainAgentBuildConfig(**build_kwargs)
                build_cfg.streaming_response = False
                build_cfg.call_request_hook = False
                build_cfg.enable_message_delivery = False
                build_cfg.provider_settings = copy.deepcopy(build_cfg.provider_settings)
                build_cfg.provider_settings["plugin_set"] = list(cfg.get("plugin_set", ["*"]))
                build_cfg.provider_settings["disabled_plugins"] = list(cfg.get("disabled_plugins", []))
            max_steps = coerce_int_config(misc.get("max_steps", 128), default=128, min_value=1,
                                         field_name=agent_cfg.max_steps_field)
            progress.enter("conversation")
            conversation = await ensure_session_conversation(context, sid, session.platform_id)
            progress.enter("context")
            values = await plugin._values(event, conversation, "主动聊天")
            values.update(model_score="不适用", score="不适用", decision_reason="手动测试主动聊天" if manual_test else "定时主动聊天")
            note = render_template(config.proactive_task_prompt, values)
            description = render_template(meta["activation_template"], values)
            cron_meta = {
                "id": meta["run_id"], "name": name, "type": "active_agent", "run_once": True,
                "description": description, "note": note,
                "run_started_at": plugin._now(sid).isoformat(), "run_at": meta.get("scheduled_at"),
                "session": sid,
            }
            # Reuse the event already registered above, including its single trace.
            from astrbot.core.message.components import Plain
            event.message_str = note
            event.message_obj.message = [Plain(note)]
            event.message_obj.message_str = event.message_obj.raw_message = note
            event.set_extra("cron_job", cron_meta)
            event.set_extra("cron_payload", {"session": sid, "note": note})
            event.trace.record("event_received", message_outline=event.get_message_outline())
            request = ProviderRequest(
                conversation=conversation, contexts=json.loads(conversation.history or "[]"),
                system_prompt=PROACTIVE_SYSTEM_PROMPT,
                prompt=PROACTIVE_USER_PROMPT.format(cron_job=json.dumps(cron_meta, ensure_ascii=False)),
            )
            request.func_tool = ToolSet()
            # Proactive runs bypass the ordinary request hook.
            await plugin.delivery_history.project(request)
            request.func_tool.add_tool(context.get_llm_tool_manager().get_builtin_tool(SendMessageToUserTool)
                                       if legacy else SendMessageToUserTool())
            progress.enter("build", tool_timeout_seconds=build_cfg.tool_call_timeout,
                           request_max_retries=build_cfg.request_max_retries)
            runtime = None
            if legacy:
                result = await build_main_agent(event=event, plugin_context=context, config=build_cfg, req=request, apply_reset=False)
            else:
                runtime = getattr(getattr(context, "agent", None), "_runtimes", {}).get("astrbot")
                if runtime is None and cfg.get("subagents", {}).get("enabled", False):
                    plugin.observer.log("warning", "PROACTIVE_RUNTIME_UNAVAILABLE", sid=sid, run_id=meta["run_id"],
                                        explanation="已启用子代理，但框架没有提供 astrbot runtime。")
                result = await build_main_agent(event=event, plugin_context=context, config=build_cfg, req=request, runtime=runtime)
            if result is None:
                progress.outcome = "失败：原生 Agent 构建未完成"
                plugin.observer.log("warning", "PROACTIVE_AGENT_BUILD_FAILED", sid=sid, run_id=meta["run_id"])
                raise NativeAgentError("PROACTIVE_AGENT_BUILD_FAILED")
            runner = result.agent_runner
            reset = getattr(result, "reset_coro", None)
            stop_callback = runner.request_stop
            try:
                # build_main_agent may supply the native tool again. Replace
                # only this request's schema before reset (including skills-like).
                tools = result.provider_request.func_tool
                if tools is not None:
                    result.provider_request.func_tool = ToolSet(list(tools.tools))
                    if (sender := tools.get_tool("send_message_to_user")) is not None:
                        result.provider_request.func_tool.add_tool(completion_send_tool(sender))
                    result.provider_request.func_tool.add_tool(SkipProactiveChatTool(progress))
                if not legacy:
                    # v4.30 builds an initialized runner; replace all references
                    # and discard lazily cached schemas before its first step.
                    runner.req.func_tool = result.provider_request.func_tool
                    if hasattr(runner.run_context, "tools"):
                        runner.run_context.tools = result.provider_request.func_tool
                    for attr in ("_light_tool_set", "_tool_schema_param_set"):
                        if hasattr(runner, attr):
                            setattr(runner, attr, None)
                    agent_context = runner.run_context.context
                    if (runtime is not None and getattr(conversation, "cid", None)
                            and hasattr(agent_context, "agent_session") and agent_context.agent_session is None):
                        from astrbot.core.agent.runtime import AgentSessionRef
                        agent_context.agent_session = AgentSessionRef("astrbot", conversation.cid)
                    # Keep only confirmed deliveries in this run's history. Do
                    # not remove MainAgentHooks: runtime and plugin hooks still run.
                    for attr in ("_conversation_event_sink", "_pending_assistant_event"):
                        if hasattr(runner, attr):
                            setattr(runner, attr, None)
                    manager_config = getattr(runner, "request_context_manager_config", None)
                    if manager_config is not None and hasattr(manager_config, "request_event_emitter"):
                        manager_config.request_event_emitter = None
                    compressor = getattr(getattr(runner, "request_context_manager", None), "compressor", None)
                    if compressor is not None and hasattr(compressor, "request_event_emitter"):
                        compressor.request_event_emitter = None
                    if hasattr(getattr(runner, "agent_hooks", None), "_context_observer"):
                        runner.agent_hooks._context_observer = None
                meta["history_conversation_id"] = getattr(result.provider_request.conversation, "cid", None)
                plugin._capture(meta["run_id"], "主动聊天请求（非最终网络报文）", {
                    "system_prompt": result.provider_request.system_prompt,
                    "prompt": result.provider_request.prompt,
                    "contexts": result.provider_request.contexts,
                    "tools": [tool.name for tool in result.provider_request.func_tool.tools]
                             if result.provider_request.func_tool else [],
                })
                if reset is not None:
                    progress.enter("reset")
                    await reset
                    reset = None
                observe_runner(runner, progress, plugin=plugin)
                active_event_registry.register_agent_stop_callback(event, stop_callback)
                plugin.runtime.get(sid).agent_active = True
                plugin.observer.log("debug", "AGENT_STARTED", sid=sid, run_id=meta["run_id"], role="member", trigger_type="主动聊天")
                progress.enter("agent")
                async with aclosing(runner.step_until_done(max_steps)) as steps:
                    async for _ in steps:
                        pass
                if runner.was_aborted():
                    raise asyncio.CancelledError
                if getattr(getattr(runner, "state", None), "name", "") == "ERROR":
                    raise NativeAgentError("NATIVE_AGENT_ERROR")
                if getattr(getattr(runner, "state", None), "name", "") != "DONE":
                    raise NativeAgentError("NATIVE_AGENT_NOT_COMPLETED")
                progress.sent = progress.sent or event.get_extra("_active_message_sent", False)
                if meta.get("history_failed"):
                    raise NativeAgentError("PROACTIVE_HISTORY_FAILED")
                if not progress.sent:
                    plugin.observer.log("debug", "PROACTIVE_NO_SEND", sid=sid, run_id=meta["run_id"])
                progress.outcome = ("已发送，任务完成" if progress.sent else
                                    "选择不发言" if event.get_extra("_active_message_finished_without_send", False) else
                                    "正常完成，未发送")
                progress.enter("complete")
                progress.completed = True
                progress.result = "completed"
            finally:
                unregister = active_event_registry.unregister_agent_stop_callback
                if len(inspect.signature(unregister).parameters) == 1:
                    unregister(event)
                else:
                    unregister(event, stop_callback)
                try:
                    if legacy and not progress.done_called and isinstance(runner.agent_hooks, _ObservedHooks):
                        # Old runners notify only on successful/explicit-stop
                        # completion. Match v4.30's single exit hook on errors
                        # and task cancellation too, without re-running a hook.
                        runner.stats.end_time = time.time()
                        try:
                            await runner.agent_hooks.on_agent_done(runner.run_context, runner.final_llm_resp)
                        finally:
                            runner._resolve_unconsumed_follow_ups()
                    if reset is not None:
                        reset.close()
                    if runner is not None and getattr(runner, "state", None) is not None and not runner.done():
                        runner.request_stop()
                finally:
                    try:
                        await progress.cancel_tools()
                    finally:
                        remaining = {task for task in progress.active_tools if not task.done()}
                        if remaining:
                            plugin._valid = False
                            plugin._unfinished_tools.update(remaining)
                            def forget(task):
                                plugin._unfinished_tools.discard(task)
                                if not task.cancelled():
                                    task.exception()
                            for task in remaining:
                                task.add_done_callback(forget)
                        plugin.runtime.get(sid).agent_active = False

async def persist_proactive_message(
    plugin: Any, event: Any, key: str, content: str | list[dict[str, Any]],
) -> None:
    """Append confirmed delivery to the bound conversation, never a task report."""
    meta = event.get_extra("_active_message_meta", {})
    if (meta.get("plugin") != plugin.PLUGIN_ID or meta.get("trigger_type") != "主动聊天"
            or not meta.get("history_conversation_id")):
        return
    from astrbot.core.agent.message import AssistantMessageSegment, TextPart

    if isinstance(content, list):
        # Match native path-free message history: text plus objective media marks.
        marks = {"image": "[Image]", "record": "[Record]", "video": "[Video]",
                 "file": "[File]", "mention_user": "[At]"}
        parts = []
        for component in content:
            if not isinstance(component, dict):
                continue
            kind = str(component.get("type", "")).lower()
            text = str(component.get("text", "")).strip() if kind == "plain" else marks.get(kind, "")
            if text:
                parts.append(text)
        content = " ".join(parts)
    if not isinstance(content, str) or not content:
        return
    sid, cid = event.unified_msg_origin, meta["history_conversation_id"]
    sent_at = plugin._now(sid)
    # The caller already owns the session lock. Serialize callbacks within this
    # run too, and bind writes to its original branch rather than a new selection.
    async with meta.setdefault("history_lock", asyncio.Lock()):
        saved = meta.setdefault("history_saved", set())
        if key in saved:
            return
        try:
            manager = plugin.context.conversation_manager
            conversation = await manager.get_conversation(sid, cid)
            if conversation is None:
                raise ValueError("proactive conversation no longer exists")
            history = json.loads(conversation.history or "[]")
            if not isinstance(history, list):
                raise ValueError("conversation history must be a list")
            history.append(
                AssistantMessageSegment(content=[TextPart(text=content)]).model_dump()
            )
            await manager.update_conversation(sid, cid, history=history)
            saved.add(key)
            meta.setdefault("history_failed", set()).discard(key)
            await plugin.delivery_history.record(cid, history, meta, sent_at)
            plugin.observer.log("debug", "PROACTIVE_HISTORY_SAVED", sid=sid, run_id=meta["run_id"], conversation_id=cid)
        except Exception as exc:
            # Delivery already succeeded; a storage failure must not retry a send.
            meta.setdefault("history_failed", set()).add(key)
            plugin.observer.error("PROACTIVE_HISTORY_FAILED", exc, sid=sid, run_id=meta["run_id"])


PHASES = catalog()["phases"]


class NativeAgentError(RuntimeError):
    """原生 Agent 返回失败或未确认完成；不能当作正常完成来消耗额度。"""


class RunProgress:
    def __init__(self, observer: Any, sid: str, run_id: str, timeout: float | None, *, capture=None) -> None:
        self.observer, self.sid, self.run_id = observer, sid, run_id
        self.capture = capture
        self.started = self.phase_started = time.monotonic()
        self.phase = "queue"
        self.details: dict[str, Any] = {}
        self.timings: dict[str, float] = {}
        self.timeout = timeout
        self.calls = 0
        self.tools = 0
        self.sent = False
        self.completed = False
        self.outcome = ""
        self.result = "failed"
        self.last_failure: dict[str, Any] | None = None
        self.deadline_at: float | None = None
        self.active_tools: set[asyncio.Task] = set()
        self.cleanup_completed = False
        self.cleanup_seconds = 0.0
        self.owner_task = asyncio.current_task()
        self.finish_after_send = False
        self.silence_reason: str | None = None
        self.batch_failed = False
        self.done_called = False

    def check_deadline(self) -> None:
        # Some framework hook dispatchers swallow CancelledError. Recheck at
        # native-operation boundaries so a swallowed cancellation cannot start
        # another model request or send after the budget has elapsed.
        if self.deadline_at is not None and time.monotonic() >= self.deadline_at:
            raise TimeoutError("PROACTIVE_DEADLINE_EXCEEDED")
        # An unload/settings cancellation may happen before the time budget.
        # Native hook dispatch can swallow it, but Task.cancelling keeps evidence.
        current = asyncio.current_task()
        if any(task is not None and task.cancelling() for task in (self.owner_task, current)):
            raise asyncio.CancelledError

    async def cancel_tools(self) -> None:
        # AstrBot 4.28.2 can orphan the task awaiting a tool iterator when the
        # runner is cancelled. Track only our own executor tasks, never all_tasks.
        started = time.monotonic()
        pending = [task for task in self.active_tools
                   if task is not asyncio.current_task() and not task.done()]
        for task in pending:
            task.cancel()
        try:
            if pending:
                done, _ = await asyncio.wait(pending, timeout=5)
                for task in done:
                    if not task.cancelled():
                        task.exception()  # Retrieve failures without exposing text.
        finally:
            # A reload can cancel us again while cleanup is waiting. Always
            # expose unfinished work, even when this wait itself is cancelled.
            remaining = [task for task in pending if not task.done()]
            self.cleanup_seconds = round(time.monotonic() - started, 3)
            self.cleanup_completed = not remaining
            if remaining:
                self.emit("PROACTIVE_CLEANUP_PENDING", "error", pending_tools=len(remaining))

    def emit(self, code: str, level: str = "debug", **fields: Any) -> None:
        self.observer.log(level, code, sid=self.sid, run_id=self.run_id, **fields)

    def enter(self, phase: str, **details: Any) -> None:
        self.check_deadline()
        now = time.monotonic()
        self.timings[self.phase] = self.timings.get(self.phase, 0) + now - self.phase_started
        self.phase, self.phase_started, self.details = phase, now, details
        self.emit("PROACTIVE_PROGRESS", **self.snapshot())

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        durations = dict(self.timings)
        durations[self.phase] = durations.get(self.phase, 0) + now - self.phase_started
        return {"phase": self.phase, "phase_label": PHASES.get(self.phase, self.phase),
                "phase_seconds": round(now - self.phase_started, 3),
                "elapsed_seconds": round(now - self.started, 3),
                "execution_seconds": round(max(0, now - self.started - durations.get("queue", 0)), 3),
                "timeout_seconds": self.timeout,
                "phase_totals_seconds": {k: round(v, 3) for k, v in durations.items()},
                "provider_calls": self.calls, "tool_calls": self.tools,
                "tracked_tools_cleanup_completed": self.cleanup_completed,
                "cleanup_seconds": self.cleanup_seconds,
                "sent": self.sent, "result": self.result, **self.details,
                **({"silence_reason": self.silence_reason} if self.completed and not self.sent and self.silence_reason else {}),
                **({"last_failure": self.last_failure} if self.last_failure else {})}

    def failure(self, code: str, exc: BaseException | None = None, **fields: Any) -> None:
        self.last_failure = {"phase": self.phase, **self.details, **fields,
                             **(exception_details(exc) if exc else {})}
        self.emit(code, "warning", **self.last_failure)


class _Delegate:
    def __init__(self, original: Any, progress: RunProgress) -> None:
        self.original, self.progress = original, progress

    def __getattr__(self, name: str) -> Any:
        return getattr(self.original, name)


class _ObservedProvider(_Delegate):
    """Only installed on this runner, never on the shared provider registry."""

    async def text_chat(self, *args: Any, **kwargs: Any) -> Any:
        p = self.progress
        p.check_deadline()
        p.calls += 1
        provider_config = getattr(self.original, "provider_config", {})
        provider_id = str(provider_config.get("id", ""))[:160]
        model = kwargs.get("model") or self.original.get_model()
        p.enter("llm", provider_id=provider_id, model=str(model)[:160], call=p.calls)
        p.emit("PROACTIVE_LLM_STARTED", **p.details,
               request_max_retries=kwargs.get("request_max_retries"))
        start = time.monotonic()
        try:
            response = await self.original.text_chat(*args, **kwargs)
        except asyncio.CancelledError:
            # Preserve the in-flight phase for the enclosing deadline report.
            raise
        except Exception as exc:
            p.failure("PROACTIVE_LLM_ATTEMPT_ERROR", exc, call_seconds=round(time.monotonic() - start, 3))
            p.enter("agent")
            raise
        role = getattr(response, "role", None)
        p.emit("PROACTIVE_LLM_FINISHED", **p.details, response_role=role,
               call_seconds=round(time.monotonic() - start, 3),
               requested_tools=len(getattr(response, "tools_call_name", None) or []))
        if p.capture is not None:
            p.capture(p.run_id, "第 " + str(p.calls) + " 次模型调用", {
                "response": {"role": role, "text": getattr(response, "completion_text", ""),
                             "reasoning": getattr(response, "reasoning_content", None),
                             "tool_names": getattr(response, "tools_call_name", []) or [],
                             "tool_arguments": getattr(response, "tools_call_args", []) or []},
            }, key="llm:" + str(p.calls), tone="warning" if role == "err" else "response")
        if role == "err":
            p.failure("PROACTIVE_LLM_ATTEMPT_ERROR", response_role="err")
        p.enter("agent")
        return response


class _ObservedContext(_Delegate):
    async def process(self, *args: Any, **kwargs: Any) -> Any:
        self.progress.check_deadline()
        self.progress.enter("context_processing")
        result = await self.original.process(*args, **kwargs)
        self.progress.enter("agent")
        return result


class _ObservedExecutor(_Delegate):
    def __init__(self, original: Any, progress: RunProgress, plugin: Any = None) -> None:
        super().__init__(original, progress)
        self.plugin = plugin

    async def execute(self, *args: Any, **kwargs: Any):
        p = self.progress
        p.check_deadline()
        p.tools += 1
        tool = kwargs.get("tool", args[0] if args else None)
        name = str(getattr(tool, "name", ""))[:160]
        # The extra argument belongs to our runner, not the native sender.
        finish = False
        if name == "send_message_to_user":
            finish = kwargs.pop(FINISH_ARGUMENT, False) is True
        p.enter("tool", tool=name, tool_call=p.tools)
        iterator = self.original.execute(*args, **kwargs)
        try:
            while True:
                task = asyncio.current_task()
                if task is not None:
                    p.active_tools.add(task)
                try:
                    response = await anext(iterator)
                    # Retain delivery before a deadline or cancellation can
                    # prevent the native result hooks from processing it.
                    if self.plugin is not None and name == "send_message_to_user" and not getattr(response, "isError", False):
                        run_context = kwargs.get("run_context", args[1] if len(args) > 1 else None)
                        event = run_context.context.event
                        if confirmed_current_session_send(event, response):
                            key = f"tool:{id(event)}:{event.get_extra('_active_message_send_seq', 0)}"
                            try:
                                await self.plugin._record_sent(event, key)
                            finally:
                                await persist_proactive_message(self.plugin, event, key, kwargs.get("messages", []))
                            p.finish_after_send = p.finish_after_send or finish
                except StopAsyncIteration:
                    break
                finally:
                    p.active_tools.discard(task)
                # Native tools often return an "error:" text block without
                # setting MCP's isError flag. Classify only the prefix, not text.
                parts = getattr(response, "content", None)
                error_prefix = isinstance(parts, list) and any(
                    isinstance(getattr(part, "text", None), str)
                    and part.text.lstrip().lower().startswith("error:") for part in parts)
                if getattr(response, "isError", False) or error_prefix:
                    p.batch_failed = True
                    p.failure("PROACTIVE_TOOL_FAILED", tool=name, result_is_error=bool(getattr(response, "isError", False)),
                              result_error_prefix=bool(error_prefix))
                yield response
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            p.batch_failed = True
            p.failure("PROACTIVE_TOOL_FAILED", exc, tool=name)
            p.enter("agent")
            raise
        else:
            p.enter("agent")
        finally:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()


class _ObservedHooks(_Delegate):
    async def _call(self, name: str, *args: Any, cleanup: bool = False) -> None:
        if not cleanup:
            self.progress.check_deadline()
            self.progress.enter("agent_hooks", hook=name)
        try:
            await getattr(self.original, name)(*args)
        except Exception as exc:
            self.progress.batch_failed = True
            self.progress.failure("PROACTIVE_HOOK_FAILED", exc, hook=name)
            raise
        if not cleanup:
            self.progress.check_deadline()
            self.progress.enter("agent")

    async def on_agent_begin(self, *args: Any) -> None:
        await self._call("on_agent_begin", *args)

    async def on_agent_done(self, *args: Any) -> None:
        self.progress.done_called = True
        await self._call("on_agent_done", *args, cleanup=True)

    async def on_tool_start(self, *args: Any) -> None:
        await self._call("on_tool_start", *args)

    async def on_tool_end(self, *args: Any) -> None:
        await self._call("on_tool_end", *args)


def observe_runner(runner: Any, progress: RunProgress, *, plugin: Any = None) -> None:
    """Native local runner adapter, verified against AstrBot v4.29.3.

    The proactive adapter explicitly disables streaming. Provider-level calls
    include SDK retries; these counters are NOT individual HTTP attempts.
    Compression stays inside its own phase, including any summarizing model.
    """
    if getattr(runner, "provider", None) is not None:
        runner.provider = _ObservedProvider(runner.provider, progress)
    if hasattr(runner, "fallback_providers"):
        runner.fallback_providers = [_ObservedProvider(p, progress) for p in runner.fallback_providers]
    if getattr(runner, "request_context_manager", None) is not None:
        runner.request_context_manager = _ObservedContext(runner.request_context_manager, progress)
    if getattr(runner, "tool_executor", None) is not None:
        runner.tool_executor = _ObservedExecutor(runner.tool_executor, progress, plugin)
    if getattr(runner, "agent_hooks", None) is not None:
        runner.agent_hooks = _ObservedHooks(runner.agent_hooks, progress)
    if plugin is not None:
        runner.step = _CompletionStep(runner, progress)


class _CompletionStep:
    """Finish only at a native step boundary, after every tool result/hook.

    AstrBot has no public normal-finish API for tools. Keep this small adapter
    aligned with ToolLoopAgentRunner._complete_with_assistant_response: update
    state/stats, notify done hooks once, and resolve follow-ups. There is no
    artificial assistant message or model summary to persist.
    """

    def __init__(self, runner: Any, progress: RunProgress) -> None:
        self.runner, self.progress, self.original = runner, progress, runner.step

    async def __call__(self):
        from astrbot.core.agent.runners.base import AgentState
        from astrbot.core.provider.entities import LLMResponse

        runner, progress = self.runner, self.progress
        progress.finish_after_send = progress.batch_failed = False
        progress.silence_reason = None
        start = len(runner.run_context.messages)
        async with aclosing(self.original()) as steps:
            async for response in steps:
                yield response
        progress.check_deadline()
        event = runner.run_context.context.event
        silence = bool(progress.silence_reason) and not (progress.sent or event.get_extra("_active_message_sent", False))
        if (not (progress.finish_after_send or silence) or progress.batch_failed or progress.done_called
                or runner.state == AgentState.ERROR
                or runner._is_stop_requested()):
            return
        # Missing/denied tools are handled inside the native runner without
        # entering our executor. Their error results must block early completion.
        for message in runner.run_context.messages[start:]:
            if message.role == "tool" and str(message.content).lstrip().lower().startswith("error:"):
                return
        event.set_extra("_active_message_finished_without_send" if silence else "_active_message_finished_on_send", True)
        runner.final_llm_resp = LLMResponse(role="assistant", completion_text="")
        runner._transition_state(AgentState.DONE)
        if hasattr(runner, "_finish_run"):
            await runner._finish_run()
            return
        runner.stats.end_time = time.time()
        try:
            await runner.agent_hooks.on_agent_done(runner.run_context, runner.final_llm_resp)
        finally:
            runner._resolve_unconsumed_follow_ups()
