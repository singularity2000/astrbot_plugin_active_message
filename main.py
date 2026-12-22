from __future__ import annotations

# 本文件的插件版本只改这里；对外发布时请同步 metadata.yaml 的 version。
PLUGIN_VERSION = "1.10.0"

import asyncio
import copy
import hashlib
import json
import random
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from astrbot.api import AstrBotConfig, ToolSet, logger as fallback_logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.platform.message_type import MessageType

from .active_message.agenda import (
    AgendaStore, AgendaStoreError, ScheduleTool,
    AgendaEvent, context_text, prepare_events, publish_agenda_schema,
    global_owned, manage_parameters, parameter_error, query_parameters, rule_details, session_owned,
)
from .active_message.i18n import TOOL_LOCALE_KEY, normalize_locale, tool_text
from .active_message.context_input import ContextUnavailable, group_history_limit, read_context
from .active_message.settings import Settings
from .active_message.text_context import text_only
from .active_message.diagnostics import MESSAGES, Observability, TraceStore
from .active_message.proactive import NativeAgentError, RunProgress, persist_proactive_message, run_proactive_agent
from .active_message.decisions import DecisionClient, DecisionError
from .active_message.models import DecisionResult, MessageObservation
from .active_message.native import (
    confirmed_current_session_send,
    current_conversation, platform_for_sid, resolve_persona,
    session_agent_config, session_allows_plugin, session_llm_enabled, tool_response_text,
)
from .active_message.prompts import make_values
from .active_message.runtime import RuntimeStore
from .active_message.review import (
    caption_status, collect_batch, current_caption, extract_images,
    resolve_images, review_reasons, safe_review_text,
)
from .active_message.storage import JsonStateFile
from .active_message.history import DeliveryHistory
from .active_message.schedule import (
    DeadlineAlarm, PROACTIVE_SCHEDULE_VERSION, choose_proactive_schedule,
    current_mood, get_timezone, in_time_ranges, parse_time_ranges,
)
from .active_message.scoring import build_score_breakdown, calculate_activity_score, calculate_energy_score, exceeds_threshold

PLUGIN_ID = "astrbot_plugin_active_message"
META_KEY = "_active_message_meta"


class ActiveMessagePlugin(Star):
    """三项加权智能插话，以及使用原生主 Agent 的主动聊天。"""

    PLUGIN_ID = PLUGIN_ID

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        # The framework retries a constructor without config after a TypeError.
        # A configured plugin must never turn that fallback into an empty owner.
        AgendaStore.require_config_owner(config)
        super().__init__(context)
        self.config_raw = config
        self.settings = Settings(self.config_raw)
        self.plugin_config = self.settings.config
        self.runtime = RuntimeStore()
        self.state_file = JsonStateFile(StarTools.get_data_dir(PLUGIN_ID) / "runtime_state.json")
        self.agenda_store = AgendaStore(StarTools.get_data_dir(PLUGIN_ID) / "agenda.json")
        self.scopes = self.settings.scopes
        self._scope_error = bool(self.settings.scope_error)
        self.traces = TraceStore(self.settings.raw.get("diagnostics"), self.plugin_config.decision.api_keys)
        self.decision_client = DecisionClient(context, capture=self._capture, report=self._decision_report)
        self.observer = Observability(getattr(self, "logger", fallback_logger))
        self.delivery_history = DeliveryHistory(
            StarTools.get_data_dir(PLUGIN_ID) / "proactive_history.json",
            context.conversation_manager, self.observer,
        )
        self.observer.sink = self._trace_log
        self._settings_lock = asyncio.Lock()
        self._updating = False
        self._persist_lock = asyncio.Lock()
        self._tick_lock = asyncio.Lock()
        self._model_slots = asyncio.Semaphore(self.plugin_config.judgment_concurrency)
        self._review_slots = asyncio.Semaphore(max(1, min(self.plugin_config.judgment_concurrency, 2)))
        self._proactive_slots = asyncio.Semaphore(self.plugin_config.proactive_concurrency)
        self._alarm = DeadlineAlarm(self._tick, self._next_delay,
                                    lambda exc: self.observer.error("SCHEDULER_FAILED", exc))
        self._proactive_tasks: dict[str, asyncio.Task] = {}
        self._unfinished_tools: set[asyncio.Task] = set()
        self._agent_events: dict[str, set[int]] = {}
        self._agent_tasks: dict[int, tuple[asyncio.Task, Any]] = {}
        self._closed = False
        self._ready = False
        self._valid = not self._scope_error and not self.settings.shape_errors
        self._state_valid = True
        self._interjection_valid = True
        self._proactive_valid = True
        self._config_errors = {}
        self._warned: set[str] = set()
        self._agenda_tool_locale = "zh-CN"
        # Native future tasks build their own Agent without OnLLMRequest. The
        # registered tools derive their SID from that Agent's event as well.
        self._agenda_tools = [ScheduleTool(self), ScheduleTool(self, manage=True)]
        self.context.add_llm_tools(*self._agenda_tools)

    async def set_agenda_tool_locale(self, locale: str) -> None:
        """Remember the console's explicit language choice for all Agent entries."""
        locale = normalize_locale(locale)
        await self.put_kv_data(TOOL_LOCALE_KEY, locale)
        self._agenda_tool_locale = locale
        for tool in self._agenda_tools:
            tool.refresh_schema()

    def _entry_for(self, sid: str | None = None):
        return self.settings.for_sid(sid) if sid else self.settings.global_entry

    def _config_for(self, sid: str | None = None):
        return self._entry_for(sid).config

    def _feature_valid(self, sid: str, feature: str) -> bool:
        return self._entry_for(sid).valid(feature)

    def _now(self, sid: str | None = None) -> datetime:
        cfg = self._config_for(sid)
        name = cfg.timezone or self.context.get_config(umo=sid).get("timezone", "") or ""
        return datetime.now(get_timezone(name))

    def _agenda_now(self, sid: str | None = None) -> datetime:
        """Schedules keep their timezone even when proactive chat is disabled."""
        name = self._config_for(sid).timezone or self.context.get_config(umo=sid).get("timezone", "") or ""
        try:
            return datetime.now(get_timezone(name))
        except (ValueError, KeyError):
            self._warn_once("AGENDA_TIMEZONE_INVALID", sid or "")
            return datetime.now(get_timezone(""))

    def _agenda_block(self, sid: str, feature: str) -> str:
        cfg = self._config_for(sid)
        if in_time_ranges(self._now(sid), parse_time_ranges(cfg.sleep_hours)):
            return "当前处于睡眠时段，暂停智能插话和主动聊天。"
        if feature == "proactive" and not in_time_ranges(self._now(sid), parse_time_ranges(cfg.active_hours)):
            return "当前处于正常时段，只允许智能插话。"
        agenda = self._entry_for(sid).agenda
        if not agenda.enabled:
            return ""
        titles = agenda.blocked(feature, self._agenda_now(sid))
        return "日程暂停：" + "、".join(titles) if titles else ""

    def agenda_allowed(self, sid: str) -> bool:
        entry = self._entry_for(sid)
        return (self._available() and entry.valid("agenda") and entry.agenda.enabled
                and (self.scopes.match(sid)[0] or self.settings.raw["agenda"]["outside_scope"])
                and session_allows_plugin(self.context, sid, PLUGIN_ID))

    async def create_schedules(self, sid: str, events: Any, event: AstrMessageEvent, *, scope: str = "session") -> dict:
        locale = getattr(self, "_agenda_tool_locale", "zh-CN")
        async with self._settings_lock:
            if event.unified_msg_origin != sid or not self.agenda_allowed(sid):
                raise ValueError(tool_text("disabled", locale))
            allow_global = self.settings.raw["agenda"]["allow_global_management"]
            if scope == "global" and not allow_global:
                raise ValueError(tool_text("global_disabled", locale))
            rows = prepare_events(events, sid, scope=scope, locale=locale)
            # Repeated tool calls in the same Agent event must not duplicate a batch.
            signature = json.dumps({"scope": scope, "events": events}, sort_keys=True, ensure_ascii=False)
            created = event.get_extra("_active_message_created_schedules", {})
            if signature in created:
                return created[signature]
            raw = self.agenda_store.view(self.config_raw)
            raw["agenda"]["events"].extend(rows)
            candidate = Settings(raw)
            errors = candidate.all_errors()
            agenda_errors = [hint for sections in errors.values() for name, items in sections.items()
                             if name in {"agenda", "shared"} for _, hint in items]
            if agenda_errors:
                raise ValueError("；".join(dict.fromkeys(agenda_errors)))
            candidate.scopes.inherit_observations(self.scopes)
            await self.agenda_store.append(self.config_raw, rows, expected_revision=self.agenda_store.revision)
            self.settings = candidate
            self.scopes = candidate.scopes
            self.plugin_config = candidate.config
            publish_agenda_schema(self.config_raw, candidate.schema)
            self._alarm.wake()
            result = {"created": [rule_details(row, sid, allow_global=allow_global) for row in rows],
                      "sid": sid, "scope": scope,
                      "timezone": str(self._agenda_now(None if scope == "global" else sid).tzinfo), "saved": True}
            created[signature] = result
            event.set_extra("_active_message_created_schedules", created)
            return result

    async def query_schedules(self, sid: str, arguments: dict) -> dict:
        from jsonschema import Draft202012Validator
        locale = getattr(self, "_agenda_tool_locale", "zh-CN")
        async with self._settings_lock:
            if not self.agenda_allowed(sid):
                raise ValueError(tool_text("disabled", locale))
            allow_global = self.settings.raw["agenda"]["allow_global_management"]
            error = next(Draft202012Validator(query_parameters(allow_global, locale)).iter_errors(arguments), None)
            if error:
                if not allow_global and isinstance(arguments, dict) and arguments.get("scope") == "global":
                    raise ValueError(tool_text("global_disabled", locale))
                raise ValueError(parameter_error(error, locale))
            arguments = dict(arguments)
            scope = arguments.pop("scope", "session")
            entry = self.settings.global_entry if scope == "global" else self._entry_for(sid)
            if not entry.valid("agenda"):
                raise ValueError(tool_text("configuration_invalid", locale))
            now = self._agenda_now(None if scope == "global" else sid)
            rows = {row["id"]: row for row in entry.raw["agenda"]["events"]}
            if arguments.get("mode") == "catalog":
                keyword = arguments.get("keyword", "").casefold()
                records = [rule_details(row, sid, allow_global=allow_global) | {"title": row["title"], "enabled": row["enabled"]}
                           for row in rows.values()
                           if not keyword or keyword in (row["title"] + " " + row.get("description", "")).casefold()]
                return {"now": now.isoformat(), "timezone": str(now.tzinfo), "scope": scope,
                        "mode": "catalog", "events": records,
                        "note": tool_text("catalog_note", locale)}
            result = await asyncio.to_thread(entry.agenda.query, now, **arguments)
            result.update(scope=scope, timezone=str(now.tzinfo))
            result["events"] = [row | rule_details(rows[row["id"]], sid, allow_global=allow_global) for row in result["events"]]
            result["occurrences"] = tool_text("occurrences", locale)
            for row in result["events"]:
                if row.get("status") in {"ended", "ongoing", "upcoming"}:
                    row["status_label"] = tool_text("status_" + row["status"], locale)
            return result

    async def manage_schedules(self, sid: str, arguments: dict, event: AstrMessageEvent) -> dict:
        """Validate scope and every field in code, regardless of model instructions."""
        from jsonschema import Draft202012Validator
        locale = getattr(self, "_agenda_tool_locale", "zh-CN")
        if event.unified_msg_origin != sid:
            raise ValueError(tool_text("conversation_mismatch", locale))
        allow_global = self.settings.raw["agenda"]["allow_global_management"]
        action = arguments.get("action") if isinstance(arguments, dict) else None
        if action in {"create", "update", "delete"}:
            required = {"action", "events"} if action == "create" else {"action", "id", "revision"} | ({"changes"} if action == "update" else set())
            if set(arguments) - {"scope"} != required:
                missing = required - set(arguments)
                extra = set(arguments) - required - {"scope"}
                raise ValueError(tool_text("action_fields", locale, action=action, required=", ".join(sorted(required)),
                                           missing=", ".join(sorted(missing)) or "—", extra=", ".join(sorted(extra)) or "—"))
        error = next(Draft202012Validator(manage_parameters(allow_global, locale)).iter_errors(arguments), None)
        if error:
            if not allow_global and isinstance(arguments, dict) and arguments.get("scope") == "global":
                raise ValueError(tool_text("global_disabled", locale))
            raise ValueError(parameter_error(error, locale))
        action = arguments["action"]
        scope = arguments.get("scope", "session")
        if action == "create":
            return await self.create_schedules(sid, arguments["events"], event, scope=scope)
        signature = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
        async with self._settings_lock:
            if not self.agenda_allowed(sid):
                raise ValueError(tool_text("disabled", locale))
            # Recheck after acquiring the lock: authorization can change while
            # this Agent is waiting, even if its tool schema still offers global.
            allow_global = self.settings.raw["agenda"]["allow_global_management"]
            if scope == "global" and not allow_global:
                raise ValueError(tool_text("global_disabled", locale))
            previous = event.get_extra("_active_message_managed_schedules", {})
            if signature in previous:
                return previous[signature]
            raw = self.agenda_store.view(self.config_raw)
            rows = raw["agenda"]["events"]
            row = next((row for row in rows if row["id"] == arguments["id"]), None)
            if row is None or not (global_owned(row) if scope == "global" else session_owned(row, sid)):
                raise ValueError(tool_text("read_only_or_scope", locale))
            if rule_details(row, sid)["revision"] != arguments["revision"]:
                raise ValueError(tool_text("revision_changed", locale))
            if action == "update":
                replacement = row | arguments["changes"]
                AgendaEvent.from_raw(replacement, "全局" if scope == "global" else "指定会话")
                rows[rows.index(row)] = replacement
            else:
                rows.remove(row)
            candidate = Settings(raw)
            agenda_errors = [hint for sections in candidate.all_errors().values() for name, items in sections.items()
                             if name in {"agenda", "shared"} for _, hint in items]
            if action == "update" and agenda_errors:
                raise ValueError("; ".join(dict.fromkeys(agenda_errors)))
            await self.apply_agenda(candidate, expected_revision=self.agenda_store.revision,
                                    expected_config_revision=self.agenda_store.config_revision(self.config_raw))
            result = {"action": action, "id": row["id"], "scope": scope, "saved": True, "entire_series": True,
                      **({"schedule": rule_details(replacement, sid, allow_global=allow_global)} if action == "update" else {})}
            previous[signature] = result
            event.set_extra("_active_message_managed_schedules", previous)
            return result

    def _inject_agenda(self, event: AstrMessageEvent, run_context: Any) -> None:
        sid = event.unified_msg_origin
        entry = self._entry_for(sid)
        if (not self.agenda_allowed(sid) or event.get_extra("_active_message_agenda_injected", False)):
            return
        from astrbot.core.agent.message import TextPart
        text = context_text(entry.agenda.snapshot(self._agenda_now(sid), agent=True),
                            self.settings.raw["agenda"]["background_description"])
        if not text:
            return
        # The native temporary content API excludes these details from saved history.
        if not hasattr(TextPart, "mark_as_temp"):
            self._warn_once("AGENDA_CONTEXT_UNSUPPORTED", sid)
            return
        for message in reversed(run_context.messages):
            if message.role != "user":
                continue
            part = TextPart(text=text).mark_as_temp()
            if isinstance(message.content, str):
                message.content = [TextPart(text=message.content), part]
            elif isinstance(message.content, list):
                message.content.append(part)
            else:
                continue
            event.set_extra("_active_message_agenda_injected", True)
            return

    def _capture(self, run_id, label, data, **options):
        try:
            self.traces.add(run_id, label, data, raw=True, **options)
        except Exception:
            self._warn_once("DIAGNOSTIC_CAPTURE_FAILED")

    def _decision_report(self, run_id, code, **fields):
        self.observer.log("debug", code, run_id=run_id, **fields)

    def _trace_log(self, record):
        run_id = record.get("run_id")
        if run_id:
            try:
                code = record["code"]
                label = record.get("message", code)
                key = None
                tone = "error" if record.get("level") == "error" else "warning" if record.get("level") == "warning" else "neutral"
                data = record
                if code == "PROACTIVE_PROGRESS":
                    # Live progress still updates; routine transitions do not need their own history rows.
                    if record.get("phase") in {"agent", "agent_hooks", "context_processing", "llm", "tool", "send", "history", "complete"}:
                        return
                    label = "主动聊天 · " + record.get("phase_label", "执行中")
                elif code == "JUDGMENT_INPUT":
                    label = f"判断输入已准备 · {record.get('recent_submitted', 0)} 条群消息"
                elif code in {"PROACTIVE_LLM_STARTED", "PROACTIVE_LLM_FINISHED", "PROACTIVE_LLM_ATTEMPT_ERROR"} and record.get("call"):
                    key = "llm:" + str(record["call"])
                    label = "第 " + str(record["call"]) + " 次模型调用"
                    data = {"开始" if code.endswith("STARTED") else "异常" if code.endswith("ERROR") else "结果": record}
                    if code.endswith("ERROR"):
                        tone = "warning"
                elif code == "MESSAGE_SENT":
                    label, tone = "已确认发送成功", "success"
                elif code in {"DECISION_COMPLETED", "AGENT_REQUESTED", "AGENT_STARTED"}:
                    label = {"DECISION_COMPLETED": "插话评分与结论", "AGENT_REQUESTED": "判断通过，准备插话", "AGENT_STARTED": "开始主动聊天"}[code]
                    tone = "decision"
                elif code == "PROACTIVE_COMPLETED":
                    label = "本轮结果：" + record.get("outcome", "已结束")
                    tone = "error" if record.get("failed") else "success" if record.get("sent") else "warning" if record.get("result") == "skipped" else "neutral"
                elif code in {"PROACTIVE_SEND_SKIPPED", "PROACTIVE_SKIPPED", "DECISION_STALE"}:
                    tone = "warning"
                self.traces.add(run_id, label, data, key=key, tone=tone,
                                terminal=code in {"PROACTIVE_TIMEOUT", "PROACTIVE_RUN_FAILED", "PROACTIVE_NATIVE_ERROR", "PROACTIVE_COMPLETED", "MESSAGE_SENT"})
            except Exception:
                return
            if record["code"] == "MESSAGE_SENT":
                if not record.get("proactive"):
                    self.traces.finish(run_id, "已发送", result="sent", sent=True)

    async def initialize(self) -> None:
        """Validate effective settings once; a bad group does not disable other groups."""
        links_ready = False
        try:
            async with self._settings_lock:
                default_warnings = [warning for warning in self.settings.warnings if warning["code"] == "CONFIG_DEFAULTED"]
                view = await self.agenda_store.initialize(self.config_raw)
                if self.agenda_store.recovered_configless_pending:
                    self.observer.log("info", "AGENDA_CONFIGLESS_RECOVERED")
                self.settings = Settings(view)
                self.settings.warnings.extend(warning for warning in default_warnings if warning not in self.settings.warnings)
                self.plugin_config = self.settings.config
                self.scopes = self.settings.scopes
                self._scope_error = bool(self.settings.scope_error)
                self._model_slots = asyncio.Semaphore(self.plugin_config.judgment_concurrency)
                self._review_slots = asyncio.Semaphore(max(1, min(self.plugin_config.judgment_concurrency, 2)))
                self._proactive_slots = asyncio.Semaphore(self.plugin_config.proactive_concurrency)
                self.traces = TraceStore(self.settings.raw.get("diagnostics"), self.plugin_config.decision.api_keys)
                links_ready = True
        except Exception as exc:
            self.observer.error("AGENDA_RESTORE_FAILED", exc,
                                explanation=str(exc) if isinstance(exc, AgendaStoreError) else "请检查日程文件和配置写入权限。")
            for entry in [self.settings.global_entry, *self.settings.groups]:
                entry.errors["agenda"].append(("agenda", "日程数据加载或保存恢复未完成；已保护原数据。请检查 agenda.json 和配置写入权限后重载。"))
        if links_ready:
            try:
                read_kv = getattr(self, "get_kv_data", None)
                self._agenda_tool_locale = normalize_locale(await read_kv(TOOL_LOCALE_KEY, "zh-CN") if read_kv else None)
            except Exception as exc:
                self._agenda_tool_locale = "zh-CN"
                self.observer.error("PAGE_PREFERENCES_FAILED", exc)
            for tool in self._agenda_tools:
                tool.refresh_schema()
            publish_agenda_schema(self.config_raw, self.settings.schema)
        self._config_errors = self.settings.blocking_errors()
        self._valid = links_ready and not self._scope_error and not self.settings.shape_errors
        self._interjection_valid = self.settings.global_entry.valid("interjection")
        self._proactive_valid = self.settings.global_entry.valid("proactive")
        for scope, sections in self._config_errors.items():
            for section, errors in sections.items():
                for path, hint in errors:
                    self.observer.log("warning", "CONFIG_INVALID", scope=scope, feature=section, field=path, explanation=hint)
        try:
            payload = await self.state_file.load()
            self.runtime.restore(payload, self.plugin_config.max_recent_messages)
            if payload.get("proactive_schedule_version") != PROACTIVE_SCHEDULE_VERSION:
                # Replace only unstarted slots when the sampling algorithm
                # changes. Retain all attempted outcomes and their quota cost.
                for state in self.runtime.sessions.values():
                    state.proactive_next_run = None
                    state.proactive_schedule_key = ""
                    state.proactive_schedule = [row for row in state.proactive_schedule if row["status"] != "pending"]
        except Exception as exc:
            self._valid = False
            self._state_valid = False
            self.observer.error("STATE_RESTORE_FAILED", exc)
        self._ready = True
        for warning in self.settings.warnings:
            self.observer.log("warning", warning["code"], group_index=warning["group_index"], explanation=warning["message"])
        default_cfg = self.context.get_config()
        if default_cfg.get("provider_ltm_settings", {}).get("active_reply", {}).get("enable", False):
            self._warn_once("ORIGINAL_ACTIVE_REPLY_ENABLED")
        self.observer.log("info", "PLUGIN_INITIALIZED", version=PLUGIN_VERSION, global_enabled=self.plugin_config.enabled, effective_enabled=self.settings.any_enabled(),
                          valid=self._valid, mode=self.plugin_config.decision.mode,
                          threshold=self.plugin_config.threshold, weights=self.plugin_config.weights(),
                          groups=len(self.plugin_config.groups))
        from .active_message.web import PageAPI
        self.page_api = PageAPI(self)
        await self.page_api.refresh_session_names()
        self.page_api.register()
        await self._start_scheduler()

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self) -> None:
        """启动后补偿平台初始化顺序。"""
        await self._start_scheduler()

    async def terminate(self) -> None:
        self._closed = True
        manager = self.context.get_llm_tool_manager()
        for tool in self._agenda_tools:
            if manager.get_func(tool.name) is tool:
                manager.remove_func(tool.name)
        if hasattr(self, "page_api"):
            self.page_api.unregister()
        self.traces.clear()
        for task, callback in self._agent_tasks.values():
            task.remove_done_callback(callback)
        self._agent_tasks.clear()
        await self._alarm.close()
        await self.runtime.cancel_pending()
        tasks = list(self._proactive_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._persist_state()
        await self.decision_client.close()
        self.observer.log("info", "PLUGIN_TERMINATED")

    @filter.event_message_type(filter.EventMessageType.ALL, priority=50)
    async def observe_message(self, event: AstrMessageEvent) -> None:
        """先记活动、不等待模型，让主框架随后正常记录群聊上下文。"""
        if not self._available() or event.get_message_type() not in {MessageType.GROUP_MESSAGE, MessageType.FRIEND_MESSAGE}:
            return
        sid = event.unified_msg_origin
        cfg = self._config_for(sid)
        if event.get_self_id() and event.get_self_id() == event.get_sender_id():
            return
        platform_ids = {str(item.meta().id) for item in getattr(self.context.platform_manager, "platform_insts", [])}
        bare_ids = {event.get_session_id(), event.get_group_id() or ""}
        configured_bare = {value for group in self.plugin_config.groups for value in group.sids if ":" not in value}
        if len(platform_ids) > 1 and bare_ids & configured_bare:
            self._warn_once("BARE_SID_AMBIGUOUS", sid)
        else:
            self.scopes.observe(sid, event.get_session_id(), event.get_group_id() or "")
        matched, _ = self.scopes.match(sid)
        if not matched:
            self.observer.log("debug", "SCOPE_MISS", sid=sid)
            return
        cfg = self._config_for(sid)
        if not cfg.enabled or not (cfg.interjection_enabled or cfg.proactive_enabled):
            return
        is_new_session = sid not in self.runtime.sessions
        try:
            state = self.runtime.get(sid)
        except ValueError:
            self._warn_once("SESSION_CAPACITY", sid)
            return
        if is_new_session:
            self._alarm.wake()
        self.ensure_scheduler(sid)
        message_id = str(getattr(event.message_obj, "message_id", "") or f"event-{id(event)}")
        review_images = (extract_images(event) if cfg.interjection_enabled and cfg.decision.review.enabled
                         and cfg.model_weight != 0 and not state.judging
                         and event.get_message_type() == MessageType.GROUP_MESSAGE and self._eligible(event) else ())
        added = self.runtime.incoming(sid, MessageObservation(
            time.time(), message_id, event.get_sender_id(), event.get_sender_name(),
            text_only(event.get_message_outline() or event.get_message_str(), cfg.message_max_chars),
            # Inline image bytes only live in the bounded current batch, never history.
            images=tuple(ref for ref in review_images if not ref.startswith(("base64://", "data:"))),
        ), cfg, context_limit=group_history_limit(self.context, sid))
        if not added:
            event.set_extra("_active_message_duplicate", True)
            return
        if review_images:
            collect_batch(state, message_id, review_images, cfg.decision.review.max_images)
        run_id = uuid.uuid4().hex
        event.set_extra("_active_message_run_id", run_id)
        self.traces.begin(run_id, sid, "收到消息")
        self._capture(run_id, "收到的消息摘要", {"sender":event.get_sender_id(), "message":event.get_message_outline() or event.get_message_str()})
        self.traces.finish(run_id, "已接收，未进入插话判断")
        # 正常唤醒/命令可能在主框架中提前结束，回放分类不能依赖后面的插话钩子。
        if event.get_message_type() != MessageType.GROUP_MESSAGE or not self._eligible(event):
            self.traces.finish(run_id, "正常唤醒或命令已交给框架", kind="ordinary")
        if not self._eligible(event):
            self.runtime.invalidate(sid)
        elif not state.judging:
            self.runtime.invalidate(sid, preserve_batch=True)
        self.observer.log("debug", "INCOMING_RECORDED", sid=sid, message_id=message_id,
                          sender_id=event.get_sender_id(), generation=state.generation)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-100)
    async def handle_message(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """在主框架群消息记录之后判断，直接使用真实发送者的原事件。"""
        sid = event.unified_msg_origin
        cfg = self._config_for(sid)
        def skip(reason, kind=None):
            run_id = event.get_extra("_active_message_run_id")
            self.traces.add(run_id, "前置检查", {"reason":reason})
            self.traces.finish(run_id, reason, kind=kind)
        if not self._available() or not cfg.enabled or not cfg.interjection_enabled or not self._feature_valid(sid, "interjection"):
            skip("插话已关闭或配置无效")
            return
        if event.get_message_type() != MessageType.GROUP_MESSAGE or not self._eligible(event):
            skip("正常唤醒或命令已交给框架", kind="ordinary")
            return
        matched, group = self.scopes.match(sid)
        if not matched:
            return
        agenda_reason = self._agenda_block(sid, "interjection")
        if agenda_reason:
            skip(agenda_reason)
            return
        native_cfg = self.context.get_config(umo=sid)
        if native_cfg.get("provider_ltm_settings", {}).get("active_reply", {}).get("enable", False):
            self._warn_once("ORIGINAL_ACTIVE_REPLY_ENABLED", sid)
            skip("原版主动回复未关闭，本插件让出插话")
            return
        if not session_allows_plugin(self.context, sid, PLUGIN_ID):
            skip("主框架未允许该会话使用插件或 LLM")
            return
        state = self.runtime.sessions.get(sid)
        if state is None:
            return
        if cfg.decision.review.enabled and cfg.model_weight != 0 and not state.judging:
            message_id = str(getattr(event.message_obj, "message_id", "") or f"event-{id(event)}")
            if message_id in state.batch_image_counts:
                state.batch_captions[message_id] = await current_caption(self.context, event)
        if state.judging and state.pending_task is not None and not state.pending_task.done():
            self.traces.finish(event.get_extra("_active_message_run_id"), "已记入上下文；已有判断进行中")
            return
        if state.batch_started_at is None:
            state.batch_started_at = time.monotonic()
        generation = state.generation
        task = asyncio.create_task(self._evaluate(event, generation), name="active-message-judge")
        state.pending_task = task
        try:
            request = await task
            if request is not None:
                try:
                    # AstrBot consumes this request in the original pipeline;
                    # sender ID/role, media, native tools and history are retained.
                    yield request
                finally:
                    # Also release the reservation when the native build fails
                    # before on_agent_done, or another plugin stops the event.
                    self._release_agent(sid, id(event))
        except asyncio.CancelledError:
            if not task.cancelled():
                task.cancel()
                raise
        except Exception as exc:
            state.agent_active = False
            run_id = event.get_extra("_active_message_run_id")
            self.observer.error("INTERJECTION_FAILED", exc, sid=sid, run_id=run_id)
            self.traces.finish(run_id, MESSAGES["INTERJECTION_FAILED"], result="failed", error=True)
        finally:
            if state.pending_task is task:
                state.pending_task = None
                state.judging = False
                state.batch_started_at = None
                if cfg.decision.review.enabled and cfg.model_weight != 0:
                    state.batch_images.clear()
                    state.batch_image_counts.clear()
                    state.batch_captions.clear()
            run_id = event.get_extra("_active_message_run_id")
            run = self.traces.describe(run_id)
            if run and run["result"] == "running":
                self.traces.finish(run_id, "已取消或未满足触发条件")

    async def _evaluate(self, event: AstrMessageEvent, generation: int) -> ProviderRequest | None:
        sid = event.unified_msg_origin
        cfg = self._config_for(sid)
        state = self.runtime.get(sid)
        run_id = event.get_extra("_active_message_run_id") or uuid.uuid4().hex
        event.set_extra("_active_message_run_id", run_id)
        self.traces.begin(run_id, sid, "智能插话")
        remaining = max(0, cfg.debounce_max_seconds - (time.monotonic() - (state.batch_started_at or time.monotonic())))
        wait = min(cfg.debounce_seconds, remaining)
        self.traces.add(run_id, "合并消息，等待群聊停顿", {"wait_seconds":round(wait, 3), "max_seconds":cfg.debounce_max_seconds})
        await asyncio.sleep(wait)
        async with state.ensure_lock():
            if not self._available() or generation != state.generation or event.is_stopped():
                return None
            if state.agent_active or self._cooling(state, sid):
                self.observer.log("debug", "AGENT_ACTIVE" if state.agent_active else "COOLDOWN", sid=sid, run_id=run_id)
                self.traces.finish(run_id, "Agent 正在运行" if state.agent_active else "仍在共享冷却")
                return None
            agenda_reason = self._agenda_block(sid, "interjection")
            if agenda_reason:
                self.traces.finish(run_id, agenda_reason)
                return None
            state.judging = True  # Ordinary new messages no longer cancel this request.
            review_enabled = cfg.decision.review.enabled and cfg.model_weight != 0
            batch_images, batch_counts, batch_captions = (), {}, {}
            if review_enabled:
                batch_images = tuple(state.batch_images) or extract_images(event)
                batch_counts = dict(state.batch_image_counts)
                batch_captions = dict(state.batch_captions)
                state.batch_images.clear()
                state.batch_image_counts.clear()
                state.batch_captions.clear()
            snapshot_at = time.monotonic()
            try:
                async with (asyncio.timeout(cfg.decision_max_age_seconds) if review_enabled else nullcontext()):
                    conversation = await current_conversation(self.context, sid)
            except TimeoutError:
                if not review_enabled:
                    raise
                self.observer.log("warning", "MODEL_TIMEOUT", sid=sid, run_id=run_id)
                self.traces.finish(run_id, "读取会话已超过整轮有效期", result="failed", error=True)
                return None
            if conversation is None:
                self._warn_once("NO_CONVERSATION", sid)
                self.observer.log("debug", "NO_CONVERSATION", sid=sid, run_id=run_id)
                self.traces.finish(run_id, "缺少原生对话分支")
                return None
            try:
                async with (asyncio.timeout(max(0, cfg.decision_max_age_seconds - (time.monotonic() - snapshot_at)))
                            if review_enabled else nullcontext()):
                    values = await self._values(event, conversation, "智能插话")
                decision = DecisionResult(0, "模型权重为零，未调用", "disabled")
                if cfg.model_weight != 0:
                    queued_at = time.monotonic()
                    age_left = cfg.decision_max_age_seconds - (time.monotonic() - snapshot_at)
                    async with (asyncio.timeout(max(0, age_left)) if review_enabled else nullcontext()), self._model_slots:
                        self.traces.add(run_id, "取得判断额度", {"queue_ms": round((time.monotonic() - queued_at) * 1000, 1)})
                        if generation != state.generation or time.monotonic() - snapshot_at > cfg.decision_max_age_seconds:
                            self.traces.finish(run_id, "排队后快照已过期")
                            return None
                        if self._agenda_block(sid, "interjection"):
                            self.traces.finish(run_id, "排队期间进入暂停插话日程")
                            return None
                        primary_cfg = cfg.decision
                        if review_enabled:
                            age_left = cfg.decision_max_age_seconds - (time.monotonic() - snapshot_at)
                            primary_cfg = replace(primary_cfg, timeout_seconds=min(primary_cfg.timeout_seconds, max(0, age_left)))
                        decision = await self.decision_client.decide(primary_cfg, values)
            except ContextUnavailable as exc:
                self._warn_once(str(exc), sid)
                self.traces.add(run_id, "上下文不可用", {"code":str(exc)})
                self.traces.finish(run_id, "上下文不可用：" + str(exc), result="failed", error=True)
                return None
            except DecisionError as exc:
                self.observer.log("warning", exc.code, sid=sid, run_id=run_id, **exc.details)
                self.traces.finish(run_id, "判断未成功：" + exc.code, result="failed", error=True)
                return None
            except TimeoutError:
                if not review_enabled:
                    raise
                self.observer.log("warning", "MODEL_TIMEOUT", sid=sid, run_id=run_id)
                self.traces.finish(run_id, "初筛已超过整轮有效期", result="failed", error=True)
                return None
            current = await current_conversation(self.context, sid)
            stale = (current is None or getattr(current, "cid", None) != getattr(conversation, "cid", None)
                     or time.monotonic() - snapshot_at > cfg.decision_max_age_seconds)
            if stale or generation != state.generation or not self._available() or event.is_stopped() or state.agent_active or self._cooling(state, sid):
                reason = ("原会话对话记录已不存在" if current is None else
                          "原会话对话分支已切换" if getattr(current, "cid", None) != getattr(conversation, "cid", None) else
                          "判断结果已超过有效期" if stale else
                          "会话状态已变化" if generation != state.generation else
                          "插件已停止、暂停或正在更新" if not self._available() else
                          "当前消息处理已停止" if event.is_stopped() else
                          "本会话聊天助手已在运行" if state.agent_active else "已进入发言冷却期")
                self.observer.log("debug", "DECISION_STALE", sid=sid, run_id=run_id, explanation=reason)
                self.traces.finish(run_id, "旧判断已作废")
                return None
            score = build_score_breakdown(model_score=decision.score, activity_score=float(values["activity_score"]),
                energy_score=float(values["energy_score"]), model_weight=cfg.model_weight,
                activity_weight=cfg.activity_weight, energy_weight=cfg.energy_weight)
            threshold = cfg.threshold
            review_meta = None
            if review_enabled:
                caption = caption_status(cfg, self.context.get_config(umo=sid), batch_counts, batch_captions)
                reasons = review_reasons(cfg, score.final_score, threshold, batch_images, caption)
                self.traces.add(run_id, "二次复核触发检查", {"triggered": bool(reasons), "reasons": reasons,
                                "caption_status": caption, "image_mode": cfg.decision.review.image_mode,
                                "images_candidate": len(batch_images)})
                if reasons:
                    reviewed = await self._review_result(event, cfg, state, generation, conversation,
                                                         snapshot_at, values, decision, score, batch_images, reasons, caption)
                    if reviewed is None:
                        return None
                    decision, score, review_meta = reviewed
                    if not await self._review_snapshot_valid(event, state, generation, conversation, snapshot_at, cfg, run_id):
                        return None
            self.observer.log("debug", "DECISION_COMPLETED", sid=sid, run_id=run_id, model=decision.model,
                              score=score.as_dict(), threshold=threshold, latency_ms=round(decision.latency_ms, 1),
                              triggered=exceeds_threshold(score.final_score, threshold),
                              **({"review": review_meta} if review_meta is not None else {}))
            if not exceeds_threshold(score.final_score, threshold):
                self.traces.finish(run_id, "未超过插话阈值")
                return None
            agenda_reason = self._agenda_block(sid, "interjection")
            if agenda_reason:
                self.traces.finish(run_id, agenda_reason)
                return None
            # Match the native active-reply handoff. The score replaces only
            # its probability gate; native hooks supply the group context.
            if not await self.context.get_using_provider_async(sid):
                self.traces.finish(run_id, "当前会话未配置聊天模型", result="failed", error=True)
                return None
            image_urls = []
            for component in event.get_messages():
                if isinstance(component, Image):
                    try:
                        image_urls.append(await component.convert_to_file_path())
                    except Exception as exc:
                        self.observer.error("INTERJECTION_IMAGE_FAILED", exc, sid=sid, run_id=run_id)
            if review_enabled and not await self._review_snapshot_valid(
                    event, state, generation, conversation, snapshot_at, cfg, run_id):
                return None
            event.set_extra(META_KEY, {"plugin":PLUGIN_ID, "run_id":run_id, "trigger_type":"智能插话"})
            request = event.request_llm(prompt=event.message_str, session_id=event.session_id,
                                        image_urls=image_urls, conversation=current)
            state.agent_active = True
            self.traces.finish(run_id, "已交给原生 Agent", result="running")
            self.observer.log("info", "AGENT_REQUESTED", sid=sid, run_id=run_id, role=event.role)
            return request

    @filter.on_llm_request(priority=-100)
    async def prepare_schedule_tools(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        sid = event.unified_msg_origin
        if self._available():
            await self.delivery_history.project(req)
        if req.func_tool:
            # Copy the request's tool set; never mutate the global/native registry.
            req.func_tool = ToolSet(list(req.func_tool.tools))
            for name, manage in (("query_schedule", False), ("manage_schedule", True)):
                tool = req.func_tool.get_tool(name)
                if tool is not None and any(
                    tool is registered or (tool.handler_module_path and tool.handler_module_path == registered.handler_module_path)
                    for registered in self._agenda_tools if registered.name == name
                ):
                    if self.agenda_allowed(sid):
                        # Preserve native permission wrappers and plugin metadata.
                        # Only this request's description/schema are replaced.
                        bound = copy.copy(tool)
                        template = ScheduleTool(self, sid, manage=manage)
                        bound.description, bound.parameters = template.description, template.parameters
                        if isinstance(bound, ScheduleTool):
                            bound.sid, bound.locale = sid, template.locale
                        req.func_tool.add_tool(bound)
                    else:
                        req.func_tool.remove_tool(name)
        meta = event.get_extra(META_KEY, {})
        if not isinstance(meta, dict) or meta.get("plugin") != PLUGIN_ID:
            return
        if meta.get("trigger_type") == "智能插话":
            scene_prompt = self._config_for(sid).interjection_scene_prompt
            if scene_prompt:
                from astrbot.core.agent.message import TextPart
                # This turn's scene is provider-facing only, never saved in history.
                req.extra_user_content_parts.append(TextPart(text=scene_prompt).mark_as_temp())
        tools = getattr(req, "func_tool", None)
        self._capture(meta["run_id"], "插件请求钩子快照（非最终网络报文）", {
            "system_prompt":req.system_prompt, "prompt":getattr(req, "prompt", ""), "contexts":getattr(req, "contexts", []),
            "image_urls":getattr(req,"image_urls",[]), "audio_urls":getattr(req,"audio_urls",[]),
            "extra_user_content_parts":[part.model_dump() if hasattr(part, "model_dump") else str(part) for part in req.extra_user_content_parts],
            "tools":[{"name":getattr(tool,"name",""), "description":getattr(tool,"description",""), "parameters":getattr(tool,"parameters",{})} for tool in getattr(tools,"tools",[])]})

    def _release_agent(self, sid: str, event_id: int) -> None:
        """框架错误路径可能不发 done 钩子；事件任务结束后也必须释放忙碌标记。"""
        entry = self._agent_tasks.pop(event_id, None)
        if entry:
            entry[0].remove_done_callback(entry[1])
        ids = self._agent_events.get(sid, set())
        ids.discard(event_id)
        if not ids:
            self._agent_events.pop(sid, None)
        if sid in self.runtime.sessions:
            self.runtime.get(sid).agent_active = bool(ids)

    @filter.on_agent_begin(priority=-100)
    async def on_agent_begin(self, event: AstrMessageEvent, run_context: Any) -> None:
        self._inject_agenda(event, run_context)
        sid = event.unified_msg_origin
        if sid not in self.runtime.sessions:
            return
        if event.get_extra(META_KEY, {}).get("plugin") != PLUGIN_ID:
            self.runtime.invalidate(sid)
        event_id = id(event)
        self._agent_events.setdefault(sid, set()).add(event_id)
        task = asyncio.current_task()
        if task is not None and event_id not in self._agent_tasks:
            callback = lambda _: self._release_agent(sid, event_id)
            self._agent_tasks[event_id] = (task, callback)
            task.add_done_callback(callback)
        self.runtime.get(sid).agent_active = True
        meta = event.get_extra(META_KEY, {})
        if meta.get("trigger_type") == "主动聊天":
            event.role = "member"
        self.observer.log("debug", "NATIVE_AGENT_BEGIN", sid=sid, role=event.role)

    @filter.on_agent_done()
    async def on_agent_done(self, event: AstrMessageEvent, run_context: Any, response: Any) -> None:
        sid = event.unified_msg_origin
        self._release_agent(sid, id(event))
        meta = event.get_extra(META_KEY, {})
        if meta.get("plugin") == PLUGIN_ID:
            if event.get_extra("_active_message_finished_on_send", False):
                self._capture(meta["run_id"], "最后一条消息已发送，进入程序收尾", {
                    "source": "程序收尾", "sent": True, "summary_model_call": False,
                    "history_saved": not bool(meta.get("history_failed")),
                }, tone="warning" if meta.get("history_failed") else "success")
            elif event.get_extra("_active_message_finished_without_send", False):
                self._capture(meta["run_id"], "选择不发言，进入程序收尾", {
                    "source": "程序收尾", "sent": False, "summary_model_call": False,
                    "explanation": meta["progress"].silence_reason,
                }, tone="decision")
            else:
                final_response = {"role": getattr(response, "role", None), "text": getattr(response, "completion_text", "")}
                end_reason = getattr(run_context, "run_end_reason", None)
                run_error = getattr(run_context, "run_error", None)
                if end_reason is not None:
                    final_response["end_reason"] = end_reason
                if run_error is not None:
                    final_response["run_error"] = run_error
                self._capture(meta["run_id"], "Agent 最终响应", final_response, tone="response")
            self.observer.log("debug", "AGENT_DONE", sid=sid, run_id=meta["run_id"],
                              trigger_type=meta["trigger_type"], role=event.role, response_role=getattr(response, "role", None))
            if meta.get("trigger_type") == "智能插话":
                sent = bool(event.get_extra("_active_message_sent", False))
                end_reason = getattr(run_context, "run_end_reason", None)
                failed = (getattr(response, "role", None) == "err"
                          or end_reason in {"error", "cancelled"}
                          or (response is None
                              and not event.get_extra("_active_message_finished_on_send", False)
                              and not event.get_extra("_active_message_finished_without_send", False)
                              and end_reason not in {None, "completed"}))
                status = ("已发送，后续原生 Agent 最终失败" if sent else MESSAGES["INTERJECTION_FAILED"]) if failed else "已发送" if sent else "正常完成，未发送"
                self.traces.finish(meta["run_id"], status,
                                   result="sent" if sent else "failed" if failed else "quiet", sent=sent, error=failed)

    @filter.on_using_llm_tool()
    async def on_using_tool(self, event: AstrMessageEvent, tool: Any, tool_args: dict | None) -> None:
        meta = event.get_extra(META_KEY, {})
        if meta.get("plugin") == PLUGIN_ID:
            name = getattr(tool, "name", "")
            seq = meta["trace_tool_seq"] = meta.get("trace_tool_seq", 0) + 1
            key = "tool:" + str(seq)
            meta.setdefault("trace_tools", {})[(asyncio.current_task(), name)] = (key, time.monotonic())
            self._capture(meta["run_id"], "调用工具 · " + name,
                          {"tool": name, "arguments": tool_args, "state": "执行中"}, key=key)
        if getattr(tool, "name", "") == "send_message_to_user":
            event.set_extra("_active_message_send_seq", event.get_extra("_active_message_send_seq", 0) + 1)

    @filter.on_llm_tool_respond()
    async def on_tool_response(self, event: AstrMessageEvent, tool: Any, tool_args: dict | None, tool_result: Any) -> None:
        meta = event.get_extra(META_KEY, {})
        if meta.get("plugin") == PLUGIN_ID:
            if isinstance(tool_result, (str, dict, list, int, float, bool)) or tool_result is None:
                captured = tool_result
            else:
                captured = {"text_parts":tool_response_text(tool_result), "type":type(tool_result).__name__,
                            "note":"非纯文本工具结果仅展示文本部分，不代表媒体或二进制全文。"}
            name = getattr(tool, "name", "")
            key, start = meta.get("trace_tools", {}).pop((asyncio.current_task(), name), (None, time.monotonic()))
            error = bool(getattr(tool_result, "isError", False)) or tool_response_text(tool_result).lstrip().lower().startswith("error:")
            self._capture(meta["run_id"], "调用工具 · " + name,
                          {"tool": name, "result": captured, "state": "返回异常" if error else "已返回",
                           "seconds": round(time.monotonic() - start, 3)}, key=key, tone="warning" if error else "neutral")
        if getattr(tool, "name", "") != "send_message_to_user":
            return
        if not confirmed_current_session_send(event, tool_result):
            return
        key = f"tool:{id(event)}:{event.get_extra('_active_message_send_seq', 0)}"
        try:
            await self._record_sent(event, key)
        finally:
            # Keep confirmed content even if later state persistence is cancelled.
            await persist_proactive_message(self, event, key, (tool_args or {}).get("messages", []))

    @filter.after_message_sent()
    async def after_message_sent(self, event: AstrMessageEvent) -> None:
        result = event.get_result()
        if result is None or not getattr(result, "chain", None):
            return
        key = f"final:{id(event)}"
        try:
            await self._record_sent(event, key)
        finally:
            await persist_proactive_message(self, event, key, result.get_plain_text(with_other_comps_mark=True))

    async def _record_sent(self, event: AstrMessageEvent, key: str) -> None:
        sid = event.unified_msg_origin
        cfg = self._config_for(sid)
        if sid not in self.runtime.sessions:
            return
        meta = event.get_extra(META_KEY, {})
        proactive = meta.get("trigger_type") == "主动聊天"
        # 自动聊天已发送即消耗一轮额度；分段不重复计数，手动测试不计额度。
        count_turn = proactive and not meta.get("manual_test") and not event.get_extra("_active_message_sent", False)
        date = meta.get("scheduled_date", self._now(sid).date().isoformat()) if proactive else self._now(sid).date().isoformat()
        if self.runtime.sent(sid, key, date, cfg, proactive=count_turn):
            event.set_extra("_active_message_sent", True)
            if meta.get("progress"):
                meta["progress"].sent = True
            plugin_initiated = meta.get("plugin") == PLUGIN_ID and meta.get("trigger_type") in {"智能插话", "主动聊天"}
            self.observer.log("info" if plugin_initiated else "debug", "MESSAGE_SENT", sid=sid, run_id=meta.get("run_id"), proactive=proactive,
                              daily_proactive_sent=self.runtime.get(sid).daily_proactive_sent,
                              trigger_type=meta.get("trigger_type", "普通回复"), manual_test=bool(meta.get("manual_test")),
                              quota_counted=count_turn)
            await self._persist_state()

    async def _review_snapshot_valid(self, event, state, generation, conversation, snapshot_at, cfg, run_id) -> bool:
        sid = event.unified_msg_origin
        try:
            remaining = cfg.decision_max_age_seconds - (time.monotonic() - snapshot_at)
            async with asyncio.timeout(max(0, remaining)):
                current = await current_conversation(self.context, sid)
        except TimeoutError:
            current = None
        invalid = (current is None or getattr(current, "cid", None) != getattr(conversation, "cid", None)
                   or time.monotonic() - snapshot_at > cfg.decision_max_age_seconds
                   or generation != state.generation or not self._available() or event.is_stopped()
                   or state.agent_active or self._cooling(state, sid) or self._agenda_block(sid, "interjection"))
        if invalid:
            self.observer.log("debug", "DECISION_STALE", sid=sid, run_id=run_id)
            self.traces.finish(run_id, "复核期间会话状态变化或快照过期，旧判断已作废")
        return not invalid

    async def _review_result(self, event, cfg, state, generation, conversation, snapshot_at, values,
                             primary_decision, primary_score, refs, reasons, caption):
        """Only replace the model factor; never reserve sending resources here."""
        sid, run_id = event.unified_msg_origin, values.get("_run_id")
        review = cfg.decision.review
        meta = {"triggered": True, "reasons": reasons,
                "primary_model_score": primary_decision.score, "primary_final_score": primary_score.final_score,
                "primary_model": safe_review_text(primary_decision.model, cfg.decision.api_keys, 256),
                "review_model": safe_review_text(review.provider_id, cfg.decision.api_keys, 256),
                "images_candidate": len(refs), "images_submitted": 0, "images_skipped": 0,
                "fallback_used": False}
        self.observer.log("debug", "REVIEW_TRIGGERED", sid=sid, run_id=run_id, **meta, caption_status=caption)
        self.traces.add(run_id, "一阶段初筛完成，进入二次复核", {**meta, "caption_status": caption})
        started = time.monotonic()
        try:
            remaining = cfg.decision_max_age_seconds - (time.monotonic() - snapshot_at)
            async with asyncio.timeout(max(0, remaining)), self._review_slots:
                if not await self._review_snapshot_valid(event, state, generation, conversation, snapshot_at, cfg, run_id):
                    return None
                def skipped(reason):
                    self.observer.log("debug", "REVIEW_IMAGE_SKIPPED", sid=sid, run_id=run_id, reason=reason)
                async with resolve_images(refs, review, meta, skipped) as paths:
                    self.traces.add(run_id, "复核图片处理统计", {key: meta[key] for key in
                                    ("images_candidate", "images_submitted", "images_skipped")})
                    if not await self._review_snapshot_valid(event, state, generation, conversation, snapshot_at, cfg, run_id):
                        return None
                    if any(reason in reasons for reason in ("missing_image_description", "image_attached")) and not paths:
                        raise DecisionError("REVIEW_IMAGES_UNAVAILABLE: no usable images")
                    remaining = cfg.decision_max_age_seconds - (time.monotonic() - snapshot_at)
                    decision = await self.decision_client.decide_llm_review(
                        replace(cfg.decision, prompt=review.prompt), review.provider_id, values,
                        image_paths=paths, timeout_seconds=min(review.timeout_seconds, max(0, remaining)))
        except (DecisionError, TimeoutError) as exc:
            meta["review_latency_ms"] = round((time.monotonic() - started) * 1000, 1)
            meta["images_skipped"] = meta["images_candidate"] - meta["images_submitted"]
            code = exc.code if isinstance(exc, DecisionError) else "REVIEW_TIMEOUT"
            if review.on_failure != "fallback_primary":
                self.observer.log("warning", "REVIEW_FAILED", sid=sid, run_id=run_id, reason=code)
                self.traces.finish(run_id, "二次复核失败：" + code, result="failed", error=True)
                return None
            meta.update(fallback_used=True, fallback_error=code)
            self.observer.log("warning", "REVIEW_FALLBACK", sid=sid, run_id=run_id, **meta)
            self.traces.add(run_id, "复核失败，沿用初筛结果", meta, tone="warning")
            return primary_decision, primary_score, meta
        meta.update(review_model=safe_review_text(decision.model, cfg.decision.api_keys, 256), review_model_score=decision.score,
                    review_reason=safe_review_text(decision.reason, cfg.decision.api_keys),
                    review_latency_ms=round((time.monotonic() - started) * 1000, 1))
        score = build_score_breakdown(model_score=decision.score, activity_score=primary_score.activity_score,
                                     energy_score=primary_score.energy_score, model_weight=cfg.model_weight,
                                     activity_weight=cfg.activity_weight, energy_weight=cfg.energy_weight)
        return decision, score, meta

    async def _values(self, event: AstrMessageEvent, conversation: Any, trigger_type: str) -> dict[str, Any]:
        sid = event.unified_msg_origin
        cfg = self._config_for(sid)
        state = self.runtime.get(sid)
        now = self._now(sid)
        self.runtime.prune(state, cfg, now.timestamp())
        platform = platform_for_sid(self.context, sid)
        platform_name = platform.meta().name if platform else event.get_platform_name()
        name, prompt = await resolve_persona(self.context, sid, conversation, platform_name)
        silence = max(0, now.timestamp() - state.last_human_at) if state.last_human_at else None
        activity = calculate_activity_score(message_count=len(state.recent_human), seconds_since_latest=silence,
                                            target_messages=cfg.activity_target_messages,
                                            freshness_seconds=cfg.activity_freshness_seconds)
        energy = calculate_energy_score(recent_bot_count=len(state.recent_bot_timestamps), target_messages=cfg.energy_target_messages)
        del state.recent_context[:-group_history_limit(self.context, sid)]
        bundle = await read_context(self.context, sid, conversation, cfg, state.recent_context)
        if bundle.source == "runtime_group_history":
            self._warn_once("CONTEXT_RUNTIME_FALLBACK", sid)
        self.observer.log("debug", "CONTEXT_PREPARED", sid=sid, trigger_type=trigger_type, **bundle.counts())
        if bundle.image_source == "unavailable":
            self._warn_once("IMAGE_CONTEXT_UNAVAILABLE", sid)
        recent = json.dumps(bundle.recent, ensure_ascii=False)
        prompt = text_only(prompt, cfg.message_max_chars)
        proactive = trigger_type == "主动聊天"
        values = make_values(now=now, sid=sid, platform=platform_name, group_id=event.get_group_id() or "",
                           session_name=self.page_api.session_names.get(sid, ""),
                           sender_id="" if proactive else event.get_sender_id(), sender_name="" if proactive else event.get_sender_name(),
                           current_message=text_only(event.get_message_outline() or event.get_message_str(), cfg.message_max_chars),
                           message_time=getattr(event.message_obj, "timestamp", now.timestamp()),
                           persona_prompt=prompt, persona_name=name, conversation_history=json.dumps(bundle.history, ensure_ascii=False),
                           recent_messages=recent, message_count=len(state.recent_human), silence_seconds=silence,
                           activity_score=activity, energy_score=energy, threshold=self._threshold(sid),
                           routine_state=current_mood(now, cfg.sleep_hours, cfg.active_hours), trigger_type=trigger_type,
                           last_human_at=state.last_human_at, last_bot_at=state.last_bot_at, unreplied_count=self.runtime.unreplied.get(sid, 0),
                           proactive_remaining=max(0, cfg.proactive_daily_limit - (state.daily_proactive_sent if state.last_bot_date == now.date().isoformat() else 0)))
        values["image_descriptions"] = json.dumps(bundle.images, ensure_ascii=False)
        values["_context_payload"] = bundle.payload()
        agenda = self._entry_for(sid).agenda.snapshot(self._agenda_now(sid), agent=True)
        values["schedule_current"] = json.dumps(agenda["current"], ensure_ascii=False)
        values["schedule_upcoming"] = json.dumps(agenda["upcoming"], ensure_ascii=False)
        if agenda.get("current") or agenda.get("upcoming"):
            values["_context_payload"]["schedule"] = agenda
        run_id = event.get_extra("_active_message_run_id") or event.get_extra(META_KEY, {}).get("run_id")
        values["_run_id"] = run_id
        counts = bundle.counts()
        label = ("群消息已回退 · " if bundle.fallback_reasons else "群消息参考 · ") + counts["source_label"]
        self.traces.add(run_id, label if bundle.group_limit else "原会话历史已准备", counts,
                        tone="warning" if bundle.fallback_reasons else "neutral")
        self._capture(run_id, "判断用文字上下文（非原生完整历史）", bundle.payload())
        return values

    def _available(self) -> bool:
        return self._ready and self._valid and self.agenda_store.ready and self.plugin_config.enabled and self.settings.any_enabled() and not self._closed and not self._updating

    def _eligible(self, event: AstrMessageEvent) -> bool:
        return not (event.is_at_or_wake_command or event.is_stopped() or event.get_extra("handlers_parsed_params", {})
                    or event.get_extra("_active_message_duplicate", False) or (event.get_message_str() or "").startswith("/")
                    or (event.get_self_id() and event.get_sender_id() == event.get_self_id()))

    def _cooling(self, state: Any, sid: str) -> bool:
        return bool(state.last_bot_at and time.time() - state.last_bot_at < self._config_for(sid).cooldown_seconds)

    def _threshold(self, sid: str) -> float:
        return self._config_for(sid).threshold

    def _warn_once(self, code: str, sid: str = "") -> None:
        key = code + sid
        if key not in self._warned:
            if len(self._warned) >= 1000:
                self._warned.clear()
            self._warned.add(key)
            self.observer.log("warning", code, sid=sid)

    async def _start_scheduler(self) -> None:
        if self._available() and self.settings.any_enabled("proactive"):
            self._alarm.start()
            self._alarm.wake()

    def _next_delay(self) -> float | None:
        if not self._available():
            return None
        deadlines = []
        for sid in self.scopes.targets(self.runtime.sessions):
            cfg = self._config_for(sid)
            if not self._feature_valid(sid, "proactive") or not cfg.enabled or not cfg.proactive_enabled:
                continue
            now = self._now(sid)
            # A midnight wake creates the next day's plan even if today has no slots.
            state = self.runtime.sessions.get(sid)
            if state is None and len(self.runtime.sessions) >= self.runtime.MAX_SESSIONS:
                continue
            if (state is None or state.proactive_schedule_date != now.date().isoformat()
                    or state.proactive_schedule_key != self._schedule_key(sid, now)):
                return 1.0
            deadlines.append((now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp())
            if state and state.proactive_next_run:
                deadlines.append(datetime.fromisoformat(state.proactive_next_run).timestamp())
        return max(0.0, min(deadlines) - time.time()) if deadlines else None

    def ensure_scheduler(self, sid: str | None = None) -> None:
        """Recover a stopped alarm or an outdated plan; never resample valid slots."""
        if not self._available() or not self.settings.any_enabled("proactive"):
            return
        needs_wake = self._alarm.task is None or self._alarm.task.done()
        for target in ([sid] if sid else self.scopes.targets(self.runtime.sessions)):
            if not self._feature_valid(target, "proactive") or not self._config_for(target).proactive_enabled:
                continue
            state = self.runtime.sessions.get(target)
            if state is None and len(self.runtime.sessions) >= self.runtime.MAX_SESSIONS:
                continue
            now = self._now(target)
            if (state is None or state.proactive_schedule_date != now.date().isoformat()
                    or state.proactive_schedule_key != self._schedule_key(target, now)):
                needs_wake = True
                break
        if needs_wake:
            self._alarm.start()
            self._alarm.wake()

    def _proactive_block_reason(self, sid: str, *, manual_test: bool = False) -> str:
        cfg = self._config_for(sid)
        if not self._available() or not cfg.enabled or not cfg.proactive_enabled or not self._feature_valid(sid, "proactive"):
            return "主动聊天未开启、配置无效或插件正在停止。"
        matched, group = self.scopes.match(sid)
        if not matched:
            return "会话不在白名单中，或本组主动聊天已关闭。"
        platform = platform_for_sid(self.context, sid)
        if platform is None or not getattr(platform.meta(), "support_proactive_message", False):
            self._warn_once("PLATFORM_PROACTIVE_UNAVAILABLE", sid)
            return "目标平台未连接或不支持主动消息。"
        if not session_allows_plugin(self.context, sid, PLUGIN_ID):
            return "主框架未允许本会话使用插件或 LLM。"
        state = self.runtime.get(sid)
        now = self._now(sid)
        if not manual_test and current_mood(now, cfg.sleep_hours, cfg.active_hours) == "睡眠":
            return "当前处于睡眠时段。"
        if not manual_test and state.last_bot_date == now.date().isoformat() and state.daily_proactive_sent >= cfg.proactive_daily_limit:
            return "本会话已用完今日主动尝试额度。"
        agenda_reason = "" if manual_test else self._agenda_block(sid, "proactive")
        if agenda_reason:
            return agenda_reason
        if state.agent_active:
            return "本会话 Agent 仍在处理另一轮任务。"
        if not manual_test and self._cooling(state, sid):
            return "机器人最近发送后仍在共享冷却期。"
        return ""

    def proactive_allowed_now(self, sid: str) -> bool:
        return not self._proactive_block_reason(sid)

    def proactive_test_block_reason(self, sid: str) -> str:
        """Manual tests skip timing/quota gates, but never session permissions or busy work."""
        if sid in self._proactive_tasks:
            return "本会话上一轮主动任务仍在进行。"
        reason = self._proactive_block_reason(sid, manual_test=True)
        if reason:
            return reason
        if not session_agent_config(self.context, sid).is_builtin:
            return "不支持的 Agent 类型，请使用框架内置聊天助手（旧版 local / 新版 astrbot）。"
        return ""

    async def trigger_proactive(self, sid: str) -> dict[str, str]:
        """Caller holds _settings_lock. Reserve atomically with the automatic scheduler."""
        async with self._tick_lock:
            reason = self.proactive_test_block_reason(sid)
            if reason:
                raise ValueError(reason)
            if not await session_llm_enabled(self.context, sid):
                raise ValueError("本会话 LLM 已关闭。")
            # A native conversation may have started while reading session permissions.
            reason = self.proactive_test_block_reason(sid)
            if reason:
                raise ValueError(reason)
            run_id = uuid.uuid4().hex
            meta = {"plugin": PLUGIN_ID, "run_id": run_id, "trigger_type": "主动聊天", "manual_test": True,
                    "activation_template": random.choice(self._config_for(sid).proactive_prompts)}
            self.runtime.invalidate(sid)
            self.traces.begin(run_id, sid, "主动聊天", source="manual_test")
            self.traces.add(run_id, "从 Pages 手动触发主动聊天", {
                "sid": sid, "source": "manual_test",
                "explanation": "本次跳过抽卡等待、睡眠、日程暂停、冷却和每日额度限制；不消耗正常额度，不重排预约。",
            }, tone="decision")
            # No await between reservation and returning the run ID: an HTTP
            # disconnect cannot leave a half-created or untracked test.
            task = asyncio.create_task(self._run_proactive(sid, meta), name="active-message-manual-test")
            self._proactive_tasks[sid] = task
            def release_unstarted(done: asyncio.Task) -> None:
                # Cancellation before the coroutine's first step cannot enter
                # _run_proactive's finally block (e.g. an immediate reload).
                if self._proactive_tasks.get(sid) is not done:
                    return
                self._proactive_tasks.pop(sid, None)
                if not done.cancelled() and (exc := done.exception()) is not None:
                    self.observer.error("PROACTIVE_RUN_FAILED", exc, sid=sid, run_id=run_id)
                self.traces.finish(run_id, "任务已取消" if done.cancelled() else "任务结束，未确认发送",
                                   result="cancelled" if done.cancelled() else "failed", error=True)
            task.add_done_callback(release_unstarted)
            return {"run_id": run_id, "sid": sid}

    async def _tick(self, **_: Any) -> None:
        if not self._available() or not self.settings.any_enabled("proactive") or self._tick_lock.locked():
            return
        async with self._tick_lock:
            for sid in self.scopes.targets(self.runtime.sessions):
                matched, _ = self.scopes.match(sid)
                cfg = self._config_for(sid)
                if not matched or not self._feature_valid(sid, "proactive") or not cfg.enabled or not cfg.proactive_enabled:
                    continue
                try:
                    state = self.runtime.get(sid)
                except ValueError:
                    self._warn_once("SESSION_CAPACITY", sid)
                    continue
                self._schedule_next(sid)
                now = self._now(sid)
                due = [row for row in state.proactive_schedule if row["status"] == "pending"
                       and datetime.fromisoformat(row["at"]).timestamp() <= now.timestamp()]
                for row in due:
                    # An overdue slot must never turn into a burst after a stall.
                    late = now.timestamp() - datetime.fromisoformat(row["at"]).timestamp()
                    reason = ("预约时间已过去。" if late > 60 else
                              "本会话上一轮主动任务仍在进行。" if sid in self._proactive_tasks else
                              self._proactive_block_reason(sid))
                    if reason:
                        row.update(status="missed" if late > 60 else "skipped", reason=reason)
                        self.observer.log("debug", "PROACTIVE_SKIPPED", sid=sid, explanation=reason)
                        continue
                    row["status"] = "running"
                    self.runtime.invalidate(sid)
                    run_id = uuid.uuid4().hex
                    meta = {"plugin": PLUGIN_ID, "run_id": run_id, "trigger_type": "主动聊天",
                            "scheduled_at": row["at"], "scheduled_date": state.proactive_schedule_date,
                            "activation_template": random.choice(cfg.proactive_prompts)}
                    self._schedule_next(sid)
                    # Reserve before dispatch: a restart must not send this slot again.
                    if not await self._persist_state():
                        self._state_valid = self._valid = False
                        return
                    self.traces.begin(run_id, sid, "主动聊天")
                    self.traces.add(run_id, "预约到期，开始主动聊天", {"due": row["at"]}, tone="decision")
                    state.proactive_run_id = run_id
                    self._proactive_tasks[sid] = asyncio.create_task(self._run_proactive(sid, meta), name="active-message-proactive")
                self._schedule_next(sid)
            await self._persist_state()

    def _schedule_next(self, sid: str) -> None:
        """Retain today's sampled slots; rebuild only on a new day or changed rules."""
        cfg = self._config_for(sid)
        state = self.runtime.get(sid)
        now = self._now(sid)
        today = now.date().isoformat()
        key = self._schedule_key(sid, now)
        if state.proactive_schedule_date != today or state.proactive_schedule_key != key:
            history = ([row for row in state.proactive_schedule if row["status"] != "pending"]
                       if state.proactive_schedule_date == today else [])
            used = max(len(history), state.daily_proactive_sent if state.last_bot_date == today else 0)
            points = choose_proactive_schedule(now=now, timezone_name=cfg.timezone,
                sleep_hours=cfg.sleep_hours, active_hours=cfg.active_hours, attempts=cfg.proactive_daily_limit,
                cooldown_seconds=cfg.cooldown_seconds)
            points = points[:max(0, cfg.proactive_daily_limit - used)]
            state.proactive_schedule = history + [{"at": point.isoformat(), "status": "pending"} for point in points]
            state.proactive_schedule_date, state.proactive_schedule_key = today, key
            self.observer.log("debug", "PROACTIVE_SCHEDULED", sid=sid, opportunities=len(points), date=today)
        state.proactive_next_run = next((row["at"] for row in state.proactive_schedule if row["status"] == "pending"), None)

    def _schedule_key(self, sid: str, now: datetime) -> str:
        cfg = self._config_for(sid)
        return json.dumps([str(now.tzinfo), cfg.sleep_hours, cfg.active_hours, cfg.proactive_daily_limit,
                           cfg.cooldown_seconds], ensure_ascii=False)

    def proactive_reallocation(self, sid: str) -> dict[str, Any]:
        """Read-only eligibility and a snapshot token; elapsed slots change the token too."""
        now = self._now(sid)
        today = now.date().isoformat()
        cfg = self._config_for(sid)
        state = self.runtime.sessions.get(sid)
        rows = state.proactive_schedule if state else []
        future = [row["at"] for row in rows if row["status"] == "pending"
                  and datetime.fromisoformat(row["at"]).astimezone(now.tzinfo).date() == now.date()
                  and datetime.fromisoformat(row["at"]).timestamp() > now.timestamp()]
        key = self._schedule_key(sid, now)
        revision = hashlib.sha256(json.dumps(
            [today, key, rows, future], ensure_ascii=False, sort_keys=True,
        ).encode()).hexdigest()
        reason = ""
        if not self._available() or not self._state_valid:
            reason = "插件未开启或当前不可用，请先检查运行状态。"
        elif not self.scopes.match(sid)[0] or not cfg.enabled or not cfg.proactive_enabled or not self._feature_valid(sid, "proactive"):
            reason = "此会话的主动聊天未开启，或当前设置无效。"
        elif not state or state.proactive_schedule_date != today or state.proactive_schedule_key != key:
            reason = "当天预约尚未准备好，请稍后刷新。"
        elif state.agent_active or sid in self._proactive_tasks or any(row["status"] == "running" for row in rows):
            reason = "此会话正在处理任务，请结束后再重新分配。"
        elif not future:
            reason = "今天已经没有待执行的主动聊天机会。"
        else:
            used = max(len(rows) - len(future), state.daily_proactive_sent if state.last_bot_date == today else 0)
            if len(future) > max(0, cfg.proactive_daily_limit - used):
                reason = "剩余预约与今日额度不一致，请刷新并检查运行状态。"
        return {"date": today, "timezone": str(now.tzinfo), "count": len(future),
                "revision": revision, "reason": reason}

    async def redistribute_proactive(self, sid: str, revision: str) -> dict[str, Any]:
        """Caller holds _settings_lock; finish the disk/memory commit on disconnect."""
        task = asyncio.create_task(self._redistribute_proactive_transaction(sid, revision))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _redistribute_proactive_transaction(self, sid: str, revision: str) -> dict[str, Any]:
        async with self._tick_lock, self._persist_lock:
            snapshot = self.proactive_reallocation(sid)
            if snapshot["revision"] != revision:
                raise ValueError("预约已经变化，或有预约时间已到。请刷新后重新确认。")
            if snapshot["reason"]:
                raise ValueError(snapshot["reason"])
            now = self._now(sid)
            cfg = self._config_for(sid)
            state = self.runtime.sessions[sid]
            # Never revive elapsed, skipped, failed or completed opportunities.
            retained = [row for row in state.proactive_schedule if row["status"] != "pending"
                        or datetime.fromisoformat(row["at"]).timestamp() <= now.timestamp()
                        or datetime.fromisoformat(row["at"]).astimezone(now.tzinfo).date() != now.date()]
            count = len(state.proactive_schedule) - len(retained)
            if count != snapshot["count"] or now.date().isoformat() != snapshot["date"]:
                raise ValueError("预约时间已到或已经跨天，请刷新后重新确认。")
            points = choose_proactive_schedule(now=now, timezone_name=cfg.timezone,
                sleep_hours=cfg.sleep_hours, active_hours=cfg.active_hours, attempts=count,
                cooldown_seconds=cfg.cooldown_seconds, remaining_only=True)
            if len(points) != count:
                raise ValueError("今天没有足够的剩余活跃时间，原预约保持不变。")
            rows = sorted(retained + [{"at": point.isoformat(), "status": "pending"} for point in points],
                          key=lambda row: datetime.fromisoformat(row["at"]).timestamp())
            next_run = next((row["at"] for row in rows if row["status"] == "pending"), None)
            # Stage a standalone payload. Readers and the scheduler keep the old
            # plan until the atomic disk write succeeds; failures need no rollback.
            payload = self.runtime.dump()
            payload["proactive_schedule_version"] = PROACTIVE_SCHEDULE_VERSION
            payload["sessions"][sid].update(proactive_schedule=rows, proactive_next_run=next_run)
            await self.state_file.save(payload)
            state.proactive_schedule = rows
            state.proactive_next_run = next_run
            self._alarm.wake()
            self.observer.log("info", "PROACTIVE_REALLOCATED", sid=sid, opportunities=count, date=snapshot["date"])
            return {"sid": sid, "count": count, "date": snapshot["date"]}

    async def _run_proactive(self, sid: str, meta: dict[str, Any]) -> None:
        cfg = self._config_for(sid)
        progress = RunProgress(self.observer, sid, meta["run_id"], cfg.proactive_timeout_seconds, capture=self._capture)
        meta["progress"] = progress
        self.traces.watch(meta["run_id"], sid, "主动聊天", progress.snapshot,
                          source="manual_test" if meta.get("manual_test") else None)
        deadline = None
        try:
            progress.enter("queue")
            async with self._proactive_slots:
                if self._available():
                    if cfg.proactive_timeout_seconds is None:
                        await run_proactive_agent(self, sid, meta)
                    else:
                        progress.deadline_at = time.monotonic() + cfg.proactive_timeout_seconds
                        async with asyncio.timeout(cfg.proactive_timeout_seconds) as deadline:
                            await run_proactive_agent(self, sid, meta)
                            progress.check_deadline()
                    progress.check_deadline()
                    if not meta.get("manual_test") and progress.completed and not progress.sent and not any(not task.done() for task in progress.active_tools):
                        # 此处已完成整轮且通过截止时间检查；失败、取消、前置跳过不计。
                        self.runtime.consume_proactive(sid, meta.get("scheduled_date", self._now(sid).date().isoformat()))
                        self.observer.log("info", "PROACTIVE_QUOTA_USED", sid=sid, run_id=meta["run_id"],
                                          daily_proactive_sent=self.runtime.get(sid).daily_proactive_sent)
                else:
                    progress.result = "skipped"
                    progress.outcome = "跳过：插件已停止或正在更新"
        except asyncio.CancelledError:
            progress.result = "cancelled"
            progress.outcome = "已发送，后续执行被取消" if progress.sent else "任务已取消"
            raise
        except ContextUnavailable as exc:
            progress.result = "failed"
            progress.outcome = "上下文不可用：" + str(exc)
            self._warn_once(str(exc), sid)
            self.observer.error("PROACTIVE_RUN_FAILED", exc, sid=sid, run_id=meta["run_id"], **progress.snapshot())
        except Exception as exc:
            timed_out = ((deadline is not None and deadline.expired()) or
                         (isinstance(exc, (TimeoutError, NativeAgentError)) and progress.deadline_at is not None
                          and time.monotonic() >= progress.deadline_at))
            native_failed = isinstance(exc, NativeAgentError) and not timed_out
            progress.result = "timeout" if timed_out else "failed"
            failure_reasons = {
                "PROACTIVE_AGENT_BUILD_FAILED": "聊天助手构建未完成",
                "NATIVE_AGENT_ERROR": "聊天助手最终返回错误状态",
                "NATIVE_AGENT_NOT_COMPLETED": "聊天助手未正常完成",
                "PROACTIVE_HISTORY_FAILED": "已发送消息的会话历史保存失败",
            }
            failure_code = (exc.args[0] if native_failed and exc.args and isinstance(exc.args[0], str)
                            and exc.args[0] in failure_reasons else None)
            if native_failed and str(exc) == "PROACTIVE_HISTORY_FAILED":
                progress.outcome = "已发送，任务结束；聊天历史保存失败"
            elif native_failed:
                reason = failure_reasons.get(failure_code, "聊天助手未正常完成")
                progress.outcome = ("已发送；后续失败：" if progress.sent else "本轮失败：") + reason
            else:
                suffix = "超时" if timed_out else "失败"
                phase = progress.snapshot()["phase_label"]
                progress.outcome = ("已发送，后续" if progress.sent else "任务") + suffix + "：" + phase
            code = "PROACTIVE_TIMEOUT" if timed_out else "PROACTIVE_NATIVE_ERROR" if native_failed else "PROACTIVE_RUN_FAILED"
            self.observer.error(code, exc,
                                sid=sid, run_id=meta["run_id"],
                                **({"failure_code": failure_code, "explanation": failure_reasons[failure_code]} if failure_code else {}),
                                **progress.snapshot())
        finally:
            outcome = progress.outcome or ("已发送，未确认任务完成" if progress.sent else "任务结束，未确认发送")
            if any(not task.done() for task in progress.active_tools):
                progress.result = "failed"
                outcome += "；工具未退出，插件已暂停"
            self.observer.log("info", "PROACTIVE_COMPLETED", sid=sid, run_id=meta["run_id"],
                              outcome=outcome, failed=progress.result in {"failed", "timeout", "cancelled"}, **progress.snapshot())
            state = self.runtime.get(sid)
            if not meta.get("manual_test"):
                for row in state.proactive_schedule:
                    if row["at"] == meta.get("scheduled_at"):
                        status = ("sent" if progress.sent else "quiet" if progress.completed else
                                  "skipped" if progress.result == "skipped" else "failed")
                        row.update(status=status, reason=outcome)
                        break
            self.traces.finish(meta["run_id"], outcome,
                               result="sent" if progress.sent else "quiet" if progress.completed else progress.result,
                               sent=progress.sent, error=progress.result in {"failed", "timeout", "cancelled"})
            self._proactive_tasks.pop(sid, None)
            self._agent_events.pop(sid, None)
            self.runtime.get(sid).agent_active = False
            if not self._closed:
                if not meta.get("manual_test"):
                    if self._available():
                        self._schedule_next(sid)
                        self._alarm.wake()
                    else:
                        self.runtime.get(sid).proactive_next_run = None
                await self._persist_state()

    async def apply_agenda(self, candidate: Settings, *, expected_revision: str,
                           expected_config_revision: str) -> None:
        """Swap agenda rules after durable write without cancelling live work."""
        async def commit():
            await self.agenda_store.save_data(self.config_raw, candidate.raw,
                                              expected_revision=expected_revision,
                                              expected_config_revision=expected_config_revision)
            candidate.scopes.inherit_observations(self.scopes)
            self.settings = candidate
            self.scopes = candidate.scopes
            self.plugin_config = candidate.config
            self._config_errors = candidate.blocking_errors()
            self._interjection_valid = candidate.global_entry.valid("interjection")
            self._proactive_valid = candidate.global_entry.valid("proactive")
            publish_agenda_schema(self.config_raw, candidate.schema)
            self._alarm.wake()
        task = asyncio.create_task(commit())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def apply_settings(self, candidate: Settings) -> None:
        # A disconnected browser must not leave disk and running settings divergent.
        task = asyncio.create_task(self._apply_settings_transaction(candidate))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _apply_settings_transaction(self, candidate: Settings) -> None:
        """Apply only while idle, preserving counters and the native config file owner."""
        if not self._state_valid:
            raise ValueError("运行状态恢复失败；请先备份、检查 runtime_state.json 并重载，避免重新计数后重复主动发言。")
        if not self.agenda_store.ready:
            raise ValueError("日程数据尚未就绪，请检查日志并重载后再保存。")
        if any(not task.done() for task in self._unfinished_tools):
            raise ValueError("上一轮工具未响应取消；插件已暂停，请先处理工具或重启 AstrBot，避免重复执行。")
        if any(state.agent_active for state in self.runtime.sessions.values()):
            raise ValueError("有会话正在运行 Agent，请等待结束后再保存。")
        if not callable(getattr(self.config_raw, "save_config_async", None)) and not callable(getattr(self.config_raw, "save_config", None)):
            raise ValueError("当前框架没有可用的原生配置保存接口；请在插件配置页保存并重载。")
        self._updating = True
        try:
            await self._alarm.close()
            await self.runtime.cancel_pending()
            tasks = list(self._proactive_tasks.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await self.agenda_store.save(self.config_raw, candidate.raw,
                                             expected_revision=candidate.agenda_revision,
                                             expected_config_revision=candidate.config_revision)
            except BaseException as exc:
                # Data may already be durably committed. Preserve the recovery
                # transaction; never overwrite it with a stale in-memory copy.
                self._valid = False
                self.observer.error("AGENDA_SAVE_FAILED", exc,
                                    plugin_paused=not self._valid, agenda_ready=self.agenda_store.ready,
                                    explanation=str(exc) if isinstance(exc, AgendaStoreError) else "保存中断；请重载恢复。")
                raise
            candidate.scopes.inherit_observations(self.scopes)
            self.settings = candidate
            publish_agenda_schema(self.config_raw, candidate.schema)
            for tool in self._agenda_tools:
                tool.refresh_schema()
            self.plugin_config = candidate.config
            self.scopes = candidate.scopes
            self._scope_error = bool(candidate.scope_error)
            self._valid = not self._scope_error and not self.settings.shape_errors
            self._config_errors = candidate.blocking_errors()
            self._interjection_valid = candidate.global_entry.valid("interjection")
            self._proactive_valid = candidate.global_entry.valid("proactive")
            self._model_slots = asyncio.Semaphore(self.plugin_config.judgment_concurrency)
            self._review_slots = asyncio.Semaphore(max(1, min(self.plugin_config.judgment_concurrency, 2)))
            self._proactive_slots = asyncio.Semaphore(self.plugin_config.proactive_concurrency)
            self.traces = TraceStore(candidate.raw.get("diagnostics"), self.plugin_config.decision.api_keys)
            self._warned.clear()
            for warning in candidate.warnings:
                self.observer.log("warning", warning["code"], group_index=warning["group_index"], explanation=warning["message"])
            self.observer.log("info", "CONFIG_APPLIED", enabled=candidate.any_enabled())
            for sid, state in self.runtime.sessions.items():
                state.proactive_next_run = None
                self.runtime.prune(state, self._config_for(sid), time.time())
                del state.recent_context[:-group_history_limit(self.context, sid)]
        finally:
            self._updating = False
            await self._start_scheduler()

    async def _persist_state(self) -> bool:
        async with self._persist_lock:
            try:
                payload = self.runtime.dump()
                payload["proactive_schedule_version"] = PROACTIVE_SCHEDULE_VERSION
                await self.state_file.save(payload)
                return True
            except Exception as exc:
                self.observer.error("STATE_SAVE_FAILED", exc)
                return False

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("active_status")
    async def active_status(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """查看当前会话的生效范围、最近判断和下次主动时间。"""
        sid = event.unified_msg_origin
        cfg = self._config_for(sid)
        matched, group = self.scopes.match(sid)
        state = self.runtime.sessions.get(sid)
        yield event.plain_result(
            f"主动会话 v{PLUGIN_VERSION}\n总开关：{'开启' if cfg.enabled else '关闭'}；配置有效：{self._valid}\n"
            f"SID：{sid}\n范围：{'生效' if matched else '不生效'}；会话组：{group.name if group else '全局'}\n"
            f"智能插话配置：{'有效' if self._feature_valid(sid, 'interjection') else '无效，已暂停智能插话'}；主动聊天配置：{'有效' if self._feature_valid(sid, 'proactive') else '无效，已暂停主动聊天'}\n"
            f"配置问题：{self._config_errors}\n"
            f"权重：{cfg.weights()}\n"
            f"下次主动尝试：{state.proactive_next_run if state else '尚未安排'}\n"
            f"最近日志原因：{self.observer.latest.get(sid, {}).get('message', '暂无')}"
        )
