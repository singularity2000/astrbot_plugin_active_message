"""结构化日志、异常摘要与有容量和时限的内存决策回放。"""
from __future__ import annotations

from .i18n import catalog, display_text

import copy
import json
import math
import re
import time
import traceback
from collections import OrderedDict
from .text_context import project
from typing import Any


HTTP_SECRET_FIELDS = frozenset({
    "authorization", "proxy-authorization", "api_key", "api-key", "apikey", "jev_api_key",
    "openai_api_key", "gemini_api_key", "perplexity_api_key", "x-goog-api-key", "x-api-key", "password", "token",
    "access_token", "refresh_token", "client_secret", "secret", "cookie", "set-cookie",
})
_HTTP_SECRET_PAIR = re.compile(
    r'''(?i)(?<![\w-])(["']?(?:''' + "|".join(re.escape(key) for key in sorted(HTTP_SECRET_FIELDS, key=len, reverse=True))
    + r''')\b["']?\s*[:=]\s*)("(?:\\.|[^"\\])*"?|\'(?:\\.|[^\'\\])*\'?|[^\s,;}&]+)'''
)
_HTTP_AUTH_LINE = re.compile(r"(?im)(\b(?:proxy-authorization|authorization|set-cookie|cookie)\s*:\s*)[^\r\n]+")
_HTTP_BEARER = re.compile(r'''(?i)\bBearer\s+[^\s"'<>,;]+''')


def sanitize_http_response(value: Any, secrets=()) -> Any:
    """Hide known credentials and credential fields before excerpts are shortened."""
    from urllib.parse import quote

    forms = set()
    for secret in secrets:
        if isinstance(secret, str) and secret:
            forms.update((secret, json.dumps(secret, ensure_ascii=False)[1:-1],
                          json.dumps(secret, ensure_ascii=True)[1:-1], quote(secret, safe="")))
    ordered = sorted(forms, key=len, reverse=True)

    def text(source: str) -> str:
        # Invalid JSON Unicode escapes remain visible as escapes, not encoding failures.
        source = source.encode("utf-8", errors="backslashreplace").decode("utf-8")
        for secret in ordered:
            source = source.replace(secret, "[凭据已隐藏]")
        # A bounded read may end in the middle of a known key.
        for secret in ordered:
            for length in range(min(len(secret) - 1, len(source)), 5, -1):
                if source.endswith(secret[:length]):
                    source = source[:-length] + "[凭据已隐藏]"
                    break
        source = _HTTP_BEARER.sub("Bearer [凭据已隐藏]", source)
        source = _HTTP_AUTH_LINE.sub(lambda match: match[1] + "[凭据已隐藏]", source)
        return _HTTP_SECRET_PAIR.sub(lambda match: match[1] + '"[凭据已隐藏]"', source)

    def clean(item: Any, depth: int = 0) -> Any:
        if depth > 24:
            return "[嵌套过深，已省略]"
        if isinstance(item, dict):
            return {text(str(key)): "[凭据已隐藏]" if str(key).lower() in HTTP_SECRET_FIELDS else clean(row, depth + 1)
                    for key, row in item.items()}
        if isinstance(item, (list, tuple)):
            return [clean(row, depth + 1) for row in item]
        return text(item) if isinstance(item, str) else item

    return clean(value)


class TraceStore:
    def __init__(self, options=None, secrets=()):
        options = options or {}
        self.capture_raw = True
        def bound(key, default, low, high):
            try: return min(high, max(low, int(options.get(key, default))))
            except (TypeError, ValueError): return default
        self.ttl = bound("retention_minutes", 1440, 1, 1440) * 60
        self.budget = bound("max_memory_mb", 64, 1, 128) * 1024 * 1024
        self.max_step_chars = bound("max_step_chars", 16000, 256, 1048576)
        self.secrets = tuple(secret for secret in secrets if isinstance(secret, str) and secret)
        self.runs = OrderedDict()
        self.sizes = {}
        # Active summaries refer to already-running tasks. Unlike step history,
        # they remain available while a slow native model is still working.
        self.live = {}
        self.latest_results = {}

    def clear(self):
        self.runs.clear()
        self.sizes.clear()
        self.latest_results.clear()

    def watch(self, run_id, sid, kind, snapshot, *, source=None):
        kind = {"智能插话": "interjection", "主动聊天": "proactive"}.get(kind, kind)
        self.live[run_id] = {"sid": sid, "kind": kind,
                             "created_at": self.runs.get(run_id, {}).get("created_at", time.time()),
                             "source": source or self.runs.get(run_id, {}).get("source"),
                             "snapshot": snapshot}

    def _active_run(self, run_id):
        live = self.live.get(run_id)
        if live is None:
            return None
        return {"run_id": run_id, "sid": live["sid"], "kind": live["kind"], "source": live.get("source"),
                "created_at": live["created_at"], "status": "进行中", "result": "running", "sent": False, "error": False, "steps": [],
                "raw_enabled": self.capture_raw, "history_omitted": True}

    def _summary(self, run):
        result = {k: v for k, v in run.items() if k != "steps"}
        live = self.live.get(run["run_id"])
        if live is not None:
            result["progress"] = live["snapshot"]()
            if result["progress"].get("sent"):
                result.update(sent=True, status="已发送，仍在处理")
        return result

    def _prune(self):
        now = time.time()
        for key in list(self.runs):
            if key not in self.live and now - self.runs[key].get("finished_at", self.runs[key]["created_at"]) > self.ttl:
                self.runs.pop(key, None); self.sizes.pop(key, None)
        while sum(self.sizes.values()) > self.budget:
            key, _ = self.runs.popitem(last=False)
            self.sizes.pop(key, None)

    def begin(self, run_id, sid, kind, *, source=None):
        kind = {"智能插话": "interjection", "主动聊天": "proactive", "收到消息": "other"}.get(kind, kind)
        if run_id in self.runs:
            self.runs[run_id].update(status="进行中", result="running", kind=kind, error=False)
            return
        self.runs[run_id] = {"run_id":run_id, "sid":sid, "kind":kind, "created_at":time.time(),
                             "status":"进行中", "result":"running", "sent":False, "error":False,
                             "steps":[], "raw_enabled":self.capture_raw}
        self.sizes[run_id] = 512
        if source is not None:
            self.runs[run_id]["source"] = source
        self._prune()

    def _safe_json(self, data):
        def clean(value, depth=0):
            if depth > 24:
                return "[嵌套过深，已省略]"
            if isinstance(value, dict):
                return {str(k): "[凭据已隐藏]" if str(k).lower() in {"authorization", "api_key", "jev_api_key", "openai_api_key", "gemini_api_key", "perplexity_api_key", "x-goog-api-key", "password", "token"} else clean(v, depth + 1) for k,v in value.items()}
            if isinstance(value, (list, tuple)): return [clean(v, depth + 1) for v in value]
            if isinstance(value, str):
                for secret in self.secrets:
                    value = value.replace(secret, "[凭据已隐藏]")
            return value
        chunks, used = [], 0
        encoder = json.JSONEncoder(ensure_ascii=False, default=str)
        safe = clean(data)
        # Service JSON/text is not a message chain. Media heuristics would erase
        # valid error fields such as type=image or long plain alphanumeric text.
        projected = safe if isinstance(data, dict) and data.get("kind") == "decision_http_response" else project(safe, self.max_step_chars)
        for chunk in encoder.iterencode(projected):
            take = self.max_step_chars + 1 - used
            chunks.append(chunk[:take])
            used += len(chunks[-1])
            if used > self.max_step_chars:
                break
        return "".join(chunks)

    def _http_response_json(self, data: dict, text: str) -> str:
        """Keep response metadata readable when the replay's character limit trims its body."""
        if len(text) <= self.max_step_chars:
            return text
        body = data.get("response_body", "")
        body = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, indent=2, default=str)
        preview = {**data, "response_body": "", "body_complete": False,
                   "body_truncated": True, "body_truncated_by_replay": True}
        if len(self._safe_json(preview)) > self.max_step_chars:
            return text  # Tiny limits still use the existing, explicitly shortened preview.
        left, right = 0, min(len(body), self.max_step_chars)
        while left < right:
            middle = (left + right + 1) // 2
            preview["response_body"] = body[:middle]
            if len(self._safe_json(preview)) <= self.max_step_chars:
                left = middle
            else:
                right = middle - 1
        preview["response_body"] = body[:left]
        return self._safe_json(preview)

    def _decision_summary(self, data):
        """Read only completed scores, before projecting or trimming the step body."""
        if not isinstance(data, dict) or data.get("code") != "DECISION_COMPLETED":
            return None
        score = data.get("score")
        number = lambda value: type(value) in (int, float) and math.isfinite(value)
        if (not isinstance(score, dict) or not number(score.get("final"))
                or not 0 <= score["final"] <= 1 or not number(data.get("threshold"))
                or not 0 <= data["threshold"] <= 1 or type(data.get("triggered")) is not bool):
            return None
        summary = {"final": score["final"], "threshold": data["threshold"], "triggered": data["triggered"]}
        factors = ("model", "activity", "energy")
        sources = {"raw": score, **{key: score.get(key) for key in ("weights", "effective", "contributions")}}
        for key, source in sources.items():
            if isinstance(source, dict):
                values = {factor: source[factor] for factor in factors if number(source.get(factor))}
                if values:
                    summary[key] = values
        if number(score.get("denominator")) and score["denominator"] > 0:
            summary["denominator"] = score["denominator"]
        if number(data.get("latency_ms")) and data["latency_ms"] >= 0:
            summary["latency_ms"] = data["latency_ms"]
        if isinstance(data.get("model"), str) and data["model"]:
            summary["model"] = sanitize_http_response(data["model"], self.secrets)[:256]
        review = data.get("review")
        if isinstance(review, dict) and type(review.get("triggered")) is bool:
            from .review import safe_review_text
            compact = {"triggered": review["triggered"]}
            for key in ("primary_model_score", "primary_final_score", "review_model_score"):
                if number(review.get(key)) and 0 <= review[key] <= 1:
                    compact[key] = review[key]
            for key in ("review_latency_ms", "images_candidate", "images_submitted", "images_skipped"):
                value = review.get(key)
                if number(value) and value >= 0 and (key == "review_latency_ms" or type(value) is int):
                    compact[key] = min(value, 1e12)
            for key in ("primary_model", "review_model", "review_reason", "fallback_error"):
                if isinstance(review.get(key), str):
                    compact[key] = safe_review_text(review[key], self.secrets, 300 if key == "review_reason" else 256)
            if type(review.get("fallback_used")) is bool:
                compact["fallback_used"] = review["fallback_used"]
            if isinstance(review.get("reasons"), list):
                compact["reasons"] = [item for item in review["reasons"][:3] if isinstance(item, str) and
                                      item in {"gray_zone", "missing_image_description", "image_attached"}]
            summary["review"] = compact
        return summary

    def add(self, run_id, label, data=None, *, raw=False, terminal=False, key=None, tone="neutral"):
        summary = self._decision_summary(data)
        label = display_text(label)
        self._prune()
        run = self.runs.get(run_id)
        if run is None and terminal:
            run = self._active_run(run_id)
            if run is not None:
                self.runs[run_id] = run
                self.sizes[run_id] = 512
        if not run: return
        if run["kind"] == "interjection" and summary is not None:
            previous_summary = run.get("decision_summary")
            def summary_size(value):
                if value is None:
                    return 0
                return len(json.dumps({"decision_summary": value}, ensure_ascii=False).encode("utf-8")) + 128
            self.sizes[run_id] += summary_size(summary) - summary_size(previous_summary)
            run["decision_summary"] = summary
        existing = next((i for i, step in enumerate(run["steps"]) if step.get("key") == key), None) if key else None
        previous = run["steps"][existing] if existing is not None else None
        previous_size = len(json.dumps(previous, ensure_ascii=False).encode("utf-8")) + 128 if previous else 0
        if previous:
            if isinstance(previous.get("data"), dict) and isinstance(data, dict):
                data = {**previous["data"], **data}
            if tone == "neutral":
                tone = previous.get("tone", tone)
        if existing is None and len(run["steps"]) >= (1000 if terminal else 997):
            run["steps_omitted"] = run.get("steps_omitted", 0) + 1
            if not terminal:
                self._prune()
                return
            # Preserve the final failure/summary even after a long tool loop.
            removed = run["steps"].pop()
            self.sizes[run_id] -= len(json.dumps(removed, ensure_ascii=False).encode("utf-8")) + 128
        step = {"label":label, "at":previous["at"] if previous else time.time(), "raw":raw,
                "tone":tone, "key":key, "updated_at":time.time()}
        text = self._safe_json(data)
        if isinstance(data, dict) and data.get("kind") == "decision_http_response":
            text = self._http_response_json(data, text)
        shortened = len(text) > self.max_step_chars
        safe_data = {"preview": text[:self.max_step_chars], "shortened": True, "projected_chars_at_least": len(text)} if shortened else json.loads(text)
        size = len(json.dumps(safe_data, ensure_ascii=False).encode("utf-8"))
        if size + self.sizes.get(run_id, 0) - previous_size + 512 > self.budget:
            step.update(state="超过容量，未保留正文", bytes=size)
        else:
            step.update(state="文字预览已缩减" if shortened else "已记录文字（媒体编码与已知凭据已隐藏）", data=safe_data)
        if existing is None:
            run["steps"].append(step)
        else:
            run["steps"][existing] = step
        self.sizes[run_id] += len(json.dumps(step, ensure_ascii=False).encode("utf-8")) + 128 - previous_size
        self._prune()

    def finish(self, run_id, status, *, result="quiet", sent=False, error=False, kind=None):
        status = display_text(status)
        if run_id not in self.runs:
            active = self._active_run(run_id)
            if active is not None:
                self.runs[run_id] = active
                self.sizes[run_id] = 512
        self.live.pop(run_id, None)
        if run_id in self.runs:
            self.runs[run_id]["status"] = status
            self.runs[run_id].update(result=result, sent=sent, error=error)
            if kind:
                self.runs[run_id]["kind"] = kind
            self.runs[run_id]["finished_at"] = time.time()
            run = self.runs[run_id]
            if run["kind"] in {"interjection", "proactive"} and result != "running":
                if len(self.latest_results) >= 500 and run["sid"] not in self.latest_results:
                    self.latest_results.pop(next(iter(self.latest_results)))
                self.latest_results.setdefault(run["sid"], {})[run["kind"]] = {
                    key: run[key] for key in ("run_id", "kind", "status", "result", "sent", "error", "finished_at")}
            self._prune()

    def list(self):
        self._prune()
        runs = dict(self.runs)
        runs.update({key: self._active_run(key) for key in self.live if key not in runs})
        return [self._summary(run) for run in sorted(runs.values(), key=lambda r: r["created_at"], reverse=True)]

    def describe(self, run_id):
        self._prune()
        run = self.runs.get(run_id) or self._active_run(run_id)
        if run is None:
            return None
        return {**self._summary(run),
                "steps": [{**{k: v for k, v in step.items() if k != "data"}, "has_data": "data" in step}
                          for step in run["steps"]]}

    def step(self, run_id, index):
        self._prune()
        run = self.runs.get(run_id)
        if not run or index < 0 or index >= len(run["steps"]):
            return None
        step = copy.deepcopy(run["steps"][index])
        if "decision_summary" in run:
            step["decision_summary"] = copy.deepcopy(run["decision_summary"])
        return step

    def get(self, run_id):
        self._prune()
        return copy.deepcopy(self.runs.get(run_id))


MESSAGES = {code: row["message"] for code, row in catalog()["diagnostics"].items()}

# The console shows the explanation and the relevant setting beside the event.
# Codes/field names remain available in the expandable technical details.
DIAGNOSTIC_ACTIONS = {code: (row["action"], row["tab"]) for code, row in catalog()["diagnostics"].items() if row["action"]}
REPEAT_CODES = {"COOLDOWN", "AGENT_ACTIVE", "PROVIDER_MISSING", "MODEL_TIMEOUT", "MODEL_INVALID",
                "MODEL_ERROR", "INPUT_TOO_LARGE", "JEV_HTTP", "JEV_CONFIG", "DECISION_HTTP", "DECISION_CONFIG", "MODEL_REFUSAL", "NO_CONVERSATION", "PROACTIVE_SKIPPED",
                "STATE_SAVE_FAILED", "SCHEDULER_FAILED"}


LOG_FIELD_LABELS = {
    "review": "二次复核", "reasons": "复核触发原因", "caption_status": "本批图片描述", "image_mode": "带图触发方式",
    "primary_model_score": "初筛模型分", "primary_final_score": "初筛最终分",
    "primary_model": "初筛模型", "review_model": "复核模型", "review_model_score": "复核模型分",
    "review_reason": "复核理由", "review_latency_ms": "复核耗时(ms)",
    "images_candidate": "候选图片", "images_submitted": "已附图片", "images_skipped": "跳过图片",
    "fallback_used": "沿用初筛", "fallback_error": "复核失败代码",
    "sid": "会话", "run_id": "本轮", "explanation": "说明", "reason": "原因",
    "outcome": "本轮结果", "result": "执行结果", "sent": "已确认发送", "failed": "执行异常",
    "trigger_type": "触发方式", "manual_test": "手动测试", "quota_counted": "本条扣除主动额度",
    "daily_proactive_sent": "今日已用主动尝试", "proactive": "主动聊天", "code": "事件",
    "model": "模型", "mode": "判断模式", "provider_id": "模型提供商", "threshold": "插话阈值",
    "score": "评分明细", "triggered": "评分通过", "latency_ms": "判断耗时(ms)",
    "elapsed_ms": "已用时间(ms)", "attempt": "已尝试次数", "attempts": "尝试次数",
    "retry_code": "重试原因代码", "delay_seconds": "重试等待(秒)",
    "input_chars": "输入字符数", "input_bytes": "输入字节数", "estimated_tokens": "估算token",
    "max_chars": "字符预算", "max_tokens": "token预算", "token_count_kind": "token统计方式",
    "budget_removed_records": "移除旧资料(条)", "shortened_records": "缩短资料(条)",
    "history_submitted": "提交对话历史(条)", "recent_submitted": "提交群消息(条)",
    "history_selected": "选用对话历史(条)", "history_available": "可用对话历史(条)",
    "recent_selected": "选用群消息(条)", "recent_available": "可用群消息(条)",
    "recent_source": "群消息来源", "source_label": "来源说明", "fallback_reasons": "备用来源原因",
    "image_descriptions": "图片转述(条)", "image_source": "图片转述来源", "group_message_limit": "群消息上限(条)",
    "phase": "阶段代码", "phase_label": "当前阶段", "phase_seconds": "阶段耗时(秒)",
    "elapsed_seconds": "总耗时(秒)", "execution_seconds": "执行耗时(秒)", "timeout_seconds": "整轮上限(秒)",
    "phase_totals_seconds": "各阶段耗时(秒)", "provider_calls": "模型调用次数", "tool_calls": "工具调用次数",
    "tracked_tools_cleanup_completed": "工具清理完成", "cleanup_seconds": "清理耗时(秒)",
    "pending_tools": "未退出工具数", "last_failure": "最近异常", "silence_reason": "不发言原因",
    "call": "第几次模型调用", "call_seconds": "模型调用耗时(秒)", "requested_tools": "请求工具数",
    "tool": "工具", "tool_call": "第几次工具调用", "hook": "处理步骤", "response_role": "响应状态",
    "request_max_retries": "框架重试上限", "tool_timeout_seconds": "工具超时(秒)",
    "result_is_error": "工具错误标记", "result_error_prefix": "工具返回错误文本",
    "exception": "异常类型", "exception_type": "异常类型", "stack": "异常位置", "causes": "异常链",
    "http_status": "HTTP状态", "upstream_code": "服务错误码", "failure_code": "失败原因代码",
    "service_summary": "服务摘要", "request_id": "服务请求标识", "response_truncated": "错误正文已截断",
    "request_id_truncated": "服务请求标识已截断",
    "response_read_error": "错误正文读取异常",
    "scope": "配置范围", "feature": "功能", "field": "设置位置", "group_index": "会话组索引",
    "version": "版本", "global_enabled": "总开关开启", "effective_enabled": "存在启用范围",
    "valid": "配置可运行", "enabled": "启用", "weights": "评分权重", "groups": "会话组数",
    "message_id": "消息标识", "sender_id": "发送者", "generation": "会话状态版本", "role": "会话角色",
    "conversation_id": "对话分支", "opportunities": "聊天机会数", "date": "日期",
    "plugin_paused": "插件已暂停", "agenda_ready": "日程存储就绪", "suppressed_repeats": "同类事件另重复次数",
}


def format_log(record: dict[str, Any]) -> str:
    """Keep every diagnostic field while presenting the result before the details."""
    parts = ["[主动会话] " + record["message"]]
    score = record.get("score")
    if record["code"] == "DECISION_COMPLETED" and isinstance(score, dict) and "final" in score:
        parts.append("最终评分=" + str(score["final"]))
    # Metadata already shown by AstrBot is retained in the structured replay.
    # All other fields, including unknown future fields, remain in the log text.
    priority = ("http_status", "upstream_code", "service_summary", "request_id",
                "outcome", "reason", "explanation", "failure_code", "threshold", "triggered", "sent",
                "phase_label", "execution_seconds", "latency_ms", "sid", "run_id", "code")
    keys = list(dict.fromkeys((*priority, *record)))
    for key in keys:
        if key not in record or key in {"message", "level"}:
            continue
        value = record[key]
        if isinstance(value, bool):
            text = "是" if value else "否"
        else:
            text = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
        parts.append(LOG_FIELD_LABELS.get(key, key) + "=" + text)
    return " | ".join(parts)


class Observability:
    """结构化、可分级的日志；不写鉴权头，服务错误正文只写脱敏短摘要。"""

    def __init__(self, logger: Any) -> None:
        self.logger = logger
        self.sink = None
        self.latest: dict[str, dict[str, Any]] = {}
        self._emitted: dict[tuple, tuple[float, int]] = {}

    def log(self, level: str, code: str, **fields: Any) -> None:
        record = {"code": code, "level": level, "message": MESSAGES.get(code, code), **fields}
        if self.sink is not None:
            self.sink(record)
        sid = fields.get("sid")
        if isinstance(sid, str):
            if len(self.latest) >= 500 and sid not in self.latest:
                self.latest.pop(next(iter(self.latest)))
            self.latest[sid] = record
        if code in REPEAT_CODES:
            key = (sid, code)
            now = time.monotonic()
            last, suppressed = self._emitted.get(key, (-float("inf"), 0))
            if now - last < 60:
                self._emitted[key] = (last, suppressed + 1)
                return
            if len(self._emitted) >= 2000:
                self._emitted.clear()
            self._emitted[key] = (now, 0)
            if suppressed:
                record["suppressed_repeats"] = suppressed
        getattr(self.logger, level)("%s", format_log(record))

    def error(self, code: str, exc: BaseException, **fields: Any) -> None:
        # Exception messages can contain full LLM payloads/API keys. Keep only
        # exception type and stack locations; never stringify the exception.
        self.log("error", code, **exception_details(exc), **fields)


def exception_details(exc: BaseException) -> dict[str, Any]:
    """Keep cancellation causes and safe status codes, never exception bodies."""
    chain, seen = [], set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 8:
        seen.add(id(current))
        item = {"exception": type(current).__name__, "stack": [
            {"file": frame.filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
             "line": frame.lineno, "function": frame.name}
            for frame in traceback.extract_tb(current.__traceback__)[-24:]
        ]}
        status = getattr(current, "status_code", None)
        if status is None:
            status = getattr(current, "status", None)
        if status is None:
            status = getattr(getattr(current, "response", None), "status_code", None)
        if type(status) is int and 100 <= status <= 599:
            item["http_status"] = status
        chain.append(item)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return {**chain[0], "causes": chain[1:]}
