from __future__ import annotations

import asyncio
import copy
import json
import math
import re
import time
from dataclasses import replace
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .config import DecisionConfig
from .models import DecisionResult
from .diagnostics import sanitize_http_response
from .prompts import render_system_template, validate_template
from .text_context import dumps, drop_oldest, estimate_tokens, over_budget, text_only

HTTP_ERROR_BODY_LIMIT = 64 * 1024
HTTP_ERROR_SUMMARY_LIMIT = 300


def http_error_diagnostic(raw: bytes, headers, *, complete: bool, truncated: bool, secrets=()) -> tuple[dict, dict]:
    """Return a credential-safe body for replay and a short summary for ordinary logs."""
    content_type = str(headers.get("Content-Type", ""))
    charset = re.search(r"charset\s*=\s*[\"']?([^\s;\"']+)", content_type, re.IGNORECASE)
    encoding = charset[1] if charset else "utf-8-sig"
    encoding_fallback = False
    try:
        decoded = raw.decode(encoding, errors="replace")
    except (LookupError, UnicodeError):
        encoding_fallback = True
        encoding = "utf-8"
        decoded = raw.decode(encoding, errors="replace")
    decoding_error = "\ufffd" in decoded and decoded != raw.decode(encoding, errors="ignore")

    def reject_constant(value):
        raise ValueError("non-finite JSON constant")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        payload = json.loads(decoded, parse_constant=reject_constant, object_pairs_hook=unique_object)
        response_format = "json"
    except (ValueError, RecursionError):
        payload = decoded
        response_format = "text" if raw else "empty"
    payload = sanitize_http_response(payload, secrets)
    upstream_code = None
    request_id = next((headers.get(key) for key in ("x-request-id", "request-id", "x-goog-request-id") if headers.get(key)), None)
    excerpt = payload
    if isinstance(payload, dict):
        error = payload.get("error")
        if not isinstance(error, dict):
            error = payload.get("detail") if isinstance(payload.get("detail"), dict) else payload
        code = error.get("code") or error.get("type") or error.get("status") or payload.get("detail")
        if isinstance(code, str) and re.fullmatch(r"[\w.-]{1,128}", code, flags=re.ASCII):
            upstream_code = code
        elif type(code) is int:
            upstream_code = code
        if request_id is None and isinstance(payload.get("request_id"), str):
            request_id = payload["request_id"]
        excerpt = error.get("message") or payload.get("message") or payload.get("detail") or payload.get("error")
        if isinstance(excerpt, list):
            excerpt = "；".join(str(row.get("msg") or row.get("message")) for row in excerpt
                               if isinstance(row, dict) and (row.get("msg") or row.get("message")))
        if not isinstance(excerpt, str):
            excerpt = "服务返回 JSON 错误响应，正文见决策回放"
    elif response_format == "json":
        excerpt = "服务返回 JSON 错误响应，正文见决策回放"
    summary = excerpt if isinstance(excerpt, str) else json.dumps(excerpt, ensure_ascii=False, separators=(",", ":"))
    summary = " ".join(summary.split()) or ("响应正文只有空白" if raw else "响应正文为空" if complete else "未读到错误正文")
    summary_truncated = len(summary) > HTTP_ERROR_SUMMARY_LIMIT
    summary = summary[:HTTP_ERROR_SUMMARY_LIMIT - 1] + "…" if summary_truncated else summary
    details = {"service_summary": summary}
    if upstream_code is not None:
        details["upstream_code"] = upstream_code
    if request_id is not None:
        safe_id = sanitize_http_response(str(request_id), secrets)
        details["request_id"] = safe_id[:256]
        if len(safe_id) > 256:
            details["request_id_truncated"] = True
    if truncated:
        details["response_truncated"] = True
    replay = {"content_type": sanitize_http_response(content_type, secrets)[:256], "response_format": response_format,
              "response_encoding": encoding, "encoding_fallback": encoding_fallback, "body_decoding_error": decoding_error,
              "body_complete": complete, "body_truncated": truncated,
              "summary_truncated": summary_truncated, "response_body": payload}
    return replay, details


DECISION_FAILURE_REASONS = {
    "score must be a number": "分数必须是数字",
    "score must be finite and within 0..1": "分数必须是 0～1 的有限数字",
    "invalid code block": "返回的代码块格式无效",
    "response must be JSON": "返回内容不是有效 JSON",
    "use a complete HTTPS endpoint (HTTP only on loopback); no URL credentials, query, or fragment":
        "接口须为完整 HTTPS 地址（本机回环可用 HTTP），不能含凭据、查询参数或片段",
    "fixed instructions exceed input budget": "提示词和当前输入仍超过预算",
    "choose a supported judgment mode": "请选择有效的判断模式",
    "judgment request timed out": "判断请求超过时间上限",
    "select a judgment provider": "尚未选择判断模型提供商",
    "judgment provider is unavailable": "所选判断模型提供商不可用",
    "AstrBot decision service is unavailable": "当前 AstrBot 不支持判断模型，请升级到 v4.29.4 或更新版本",
    "AstrBot decision provider is unavailable": "请在 AstrBot 的“模型提供商 → 判断”中配置并启用判断模型，或检查所填提供商 ID",
    "provider request failed": "模型提供商请求失败",
    "provider did not return an assistant response": "模型未返回正常助手响应",
    "response is not text": "模型响应不是文本",
    "provide a valid API key": "密钥为空或含有换行",
    "provide a model name": "尚未填写模型名称",
    "invalid Gemini authentication mode": "Gemini 鉴权方式无效",
    "request rejected": "服务返回了非成功 HTTP 状态",
    "response exceeds 1 MiB": "响应大小超过 1 MiB",
    "model declined the judgment": "模型拒绝本次判断",
    "invalid decision response": "判断响应结构或字段无效",
    "decision transport failed": "判断接口连接或传输失败",
    "invalid proxy URL": "代理须为 HTTP/HTTPS 地址，不能含凭据、路径、查询参数或片段",
}


class DecisionError(Exception):
    """Safe, structured failure metadata; never raw provider exception text."""

    def __init__(self, message: str, *, details=None, retryable=False, retry_after=None):
        super().__init__(message)
        self.code = message.split(":", 1)[0]
        self.details = details or {}
        reason = DECISION_FAILURE_REASONS.get(message.partition(":")[2].strip())
        if reason:
            self.details.setdefault("reason", reason)
        self.retryable = retryable
        self.retry_after = retry_after


def validate_score(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionError("MODEL_INVALID: score must be a number")
    score = float(value)
    if not math.isfinite(score) or score < 0 or score > 1:
        raise DecisionError("MODEL_INVALID: score must be finite and within 0..1")
    return score


def parse_llm_score(text: str) -> tuple[float, str]:
    stripped = text.strip()
    if stripped.startswith("```"):
        match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.DOTALL)
        if not match:
            raise DecisionError("MODEL_INVALID: invalid code block")
        stripped = match.group(1)
    try:
        payload = json.loads(stripped)
    except (ValueError, TypeError):
        raise DecisionError("MODEL_INVALID: response must be JSON") from None
    if isinstance(payload, dict):
        score = validate_score(payload.get("score"))
        reason = payload.get("reason", "")
        return score, reason if isinstance(reason, str) else ""
    return validate_score(payload), ""


def parse_decision_score(payload: object, mode: str) -> float:
    """Read the requested answer using the selected backend's protocol."""
    try:
        answers = payload["answers"]
        if mode == "openai" and isinstance(answers, list):
            matches = [item for item in answers if isinstance(item, dict) and item.get("name") == "should_speak"]
            if not matches and len(answers) == 1 and isinstance(answers[0], dict) and answers[0].get("name") in {None, ""}:
                matches = answers
            if len(matches) != 1:
                raise ValueError
            answer = matches[0]
        else:
            answer = answers["should_speak"]
        if answer.get("type") == "refusal":
            raise DecisionError("MODEL_REFUSAL: model declined the judgment")
        expected_type, score_key = ("predicate", "probability") if mode == "openai" else ("noul", "noul")
        if answer.get("type", expected_type) != expected_type:
            raise ValueError
        return validate_score(answer[score_key])
    except DecisionError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise DecisionError("MODEL_INVALID: invalid decision response") from None


def validate_decision_endpoint(endpoint: str) -> str:
    """Accept explicitly configured relays; never forward credentials on redirects."""
    import ipaddress
    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname
        local = host == "localhost"
        if host and not local:
            try:
                local = ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
        if not host or parsed.scheme not in {"https", "http"} or (parsed.scheme == "http" and not local):
            raise ValueError
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.path:
            raise ValueError
        _ = parsed.port
        if any(c.isspace() for c in endpoint):
            raise ValueError
    except ValueError:
        raise DecisionError("DECISION_CONFIG: use a complete HTTPS endpoint (HTTP only on loopback); no URL credentials, query, or fragment") from None
    return endpoint


def validate_decision_proxy(value: str) -> str | None:
    """An empty value explicitly bypasses environment proxies."""
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError
        if parsed.port == 0:
            raise ValueError
    except ValueError:
        raise DecisionError("DECISION_CONFIG: invalid proxy URL") from None
    return value


def prepare_request(config: DecisionConfig, values: dict) -> tuple[str, str, dict]:
    """Fit the final rendered request, including repeated custom placeholders."""
    validate_template(config.prompt, decision=True)
    values = copy.deepcopy(values)
    payload = values.get("_context_payload", {})
    removed = 0
    while True:
        values["conversation_history"] = dumps(payload.get("conversation_history", []))
        values["recent_messages"] = dumps(payload.get("recent_group_messages", []))
        values["image_descriptions"] = dumps(payload.get("image_descriptions", []))
        instructions, references = render_system_template(config.prompt, values)
        instructions = text_only(instructions)
        if config.mode == "llm":
            instructions += '\n仅输出 JSON 对象：{"score": 0 到 1 的数字, "reason": "简短理由"}。不要使用工具，不生成聊天回复。'
        state = dumps({"template_references": references, "current_message": values.get("current_message", ""),
                       "context": payload})
        combined = instructions + "\n" + state
        metrics = {"mode": config.mode, "input_chars": len(combined), "input_bytes": len(combined.encode("utf-8")),
                   "estimated_tokens": estimate_tokens(combined), "max_chars": config.max_input_chars,
                   "max_tokens": config.max_input_tokens, "budget_removed_records": removed,
                   "history_submitted": len(payload.get("conversation_history", [])),
                   "recent_submitted": len(payload.get("recent_group_messages", [])),
                   "explanation": f"判断请求已准备：群消息 {len(payload.get('recent_group_messages', []))} 条、对话历史 {len(payload.get('conversation_history', []))} 条；合并提示词后另移除 {removed} 条较旧资料。",
                   "token_count_kind": "conservative_estimate"}
        if not over_budget(combined, config.max_input_chars, config.max_input_tokens):
            return instructions, state, metrics
        if not drop_oldest(payload):
            raise DecisionError("INPUT_TOO_LARGE: fixed instructions exceed input budget", details=metrics)
        removed += 1


class DecisionClient:
    def __init__(self, context: object, capture=None, report=None) -> None:
        self.context = context
        self.capture = capture or (lambda *args, **kwargs: None)
        self.report = report or (lambda *args, **kwargs: None)
        self._http = None

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def decide_llm_review(self, config: DecisionConfig, provider_id: str, values: dict,
                                *, image_paths=(), timeout_seconds: float) -> DecisionResult:
        """Isolated multimodal judgment; media never enters captures or tool context."""
        from .review import safe_review_text

        config = replace(config, mode="llm", provider_id=provider_id)
        if not provider_id:
            raise DecisionError("REVIEW_PROVIDER_MISSING: select a review provider")
        provider = self.context.get_provider_by_id(provider_id)
        if provider is None or not callable(getattr(provider, "text_chat", None)):
            raise DecisionError("REVIEW_PROVIDER_MISSING: review provider unavailable")
        instructions, state, _ = prepare_request(config, values)
        started = time.monotonic()
        try:
            async with asyncio.timeout(timeout_seconds):
                for attempt in range(config.retry_attempts + 1):
                    try:
                        response = await provider.text_chat(prompt=state, system_prompt=instructions,
                                                            image_urls=list(image_paths), contexts=[], func_tool=None)
                    except TimeoutError:
                        raise
                    except Exception as exc:
                        status = getattr(exc, "status_code", None)
                        retryable = status in {429, 500, 502, 503, 504, 529} or isinstance(exc, ConnectionError)
                        if not retryable or attempt >= config.retry_attempts:
                            raise DecisionError("REVIEW_MODEL_ERROR: review request failed") from None
                        await asyncio.sleep(config.retry_delay_seconds * (2 ** attempt))
                        continue
                    if getattr(response, "role", "assistant") != "assistant":
                        raise DecisionError("REVIEW_MODEL_INVALID: non-assistant response")
                    text = getattr(response, "completion_text", None)
                    if not isinstance(text, str):
                        raise DecisionError("REVIEW_MODEL_INVALID: non-text response")
                    score, reason = parse_llm_score(text)
                    model = provider.get_model() if callable(getattr(provider, "get_model", None)) else provider_id
                    return DecisionResult(score, safe_review_text(reason, config.api_keys), "llm_review",
                                          safe_review_text(str(model), config.api_keys, 256),
                                          (time.monotonic() - started) * 1000)
        except TimeoutError:
            raise DecisionError("REVIEW_TIMEOUT: review request timed out") from None

    async def decide(self, config: DecisionConfig, values: dict) -> DecisionResult:
        started = time.monotonic()
        instructions, state, metrics = prepare_request(config, values)
        run_id, sid = values.get("_run_id"), values.get("sid", "")
        self.report(run_id, "JUDGMENT_INPUT", sid=sid, **metrics)
        attempts = 0
        response_details = {}
        try:
            async with asyncio.timeout(config.timeout_seconds):
                for attempt in range(config.retry_attempts + 1):
                    attempts = attempt + 1
                    response_details = {}
                    try:
                        if config.mode == "llm":
                            score, reason, model = await self._llm(config, instructions, state, run_id)
                        elif config.mode == "astrbot_decision":
                            score, model = await self._astrbot_decision(config, instructions, state, run_id)
                            reason = "未提供"
                        elif config.mode in {"jev", "openai", "gemini", "perplexity"}:
                            score, model = await self._decision(config, instructions, state, run_id=run_id,
                                                               attempt=attempts, response_details=response_details)
                            reason = "未提供"
                        else:
                            raise DecisionError("MODE_INVALID: choose a supported judgment mode")
                        break
                    except DecisionError as exc:
                        if not exc.retryable or attempt >= config.retry_attempts:
                            exc.details.update(attempts=attempts, **metrics)
                            raise
                        delay = exc.retry_after if exc.retry_after is not None else config.retry_delay_seconds * (2 ** attempt)
                        self.report(run_id, "MODEL_RETRY", sid=sid,
                                    **{**exc.details, "mode": config.mode, "retry_code": exc.code,
                                       "attempt": attempts, "delay_seconds": delay})
                        await asyncio.sleep(delay)
        except TimeoutError:
            raise DecisionError("MODEL_TIMEOUT: judgment request timed out", details={**metrics, **response_details, "attempts": attempts,
                                "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}) from None
        return DecisionResult(score, reason, config.mode, str(model), (time.monotonic() - started) * 1000)

    async def _astrbot_decision(self, config: DecisionConfig, instructions: str, state: str,
                               run_id=None) -> tuple[float, str]:
        # Older AstrBot versions can still use the other modes without these symbols.
        service = getattr(self.context, "decision", None)
        if not callable(getattr(service, "ask", None)):
            raise DecisionError("PROVIDER_MISSING: AstrBot decision service is unavailable")
        try:
            from astrbot.api.provider import (
                DecisionBooleanAnswer, DecisionBooleanQuestion, DecisionProvider, ProviderType,
                DecisionError as AstrBotDecisionError,
            )
        except ImportError:
            raise DecisionError("PROVIDER_MISSING: AstrBot decision service is unavailable") from None

        if config.decision_provider_id:
            provider = self.context.get_provider_by_id(config.decision_provider_id)
        else:
            manager = getattr(self.context, "provider_manager", None)
            resolve = getattr(manager, "get_using_provider_async", None)
            if not callable(resolve):
                raise DecisionError("PROVIDER_MISSING: AstrBot decision service is unavailable")
            provider = await resolve(ProviderType.DECISION)
        if not isinstance(provider, DecisionProvider):
            raise DecisionError("PROVIDER_MISSING: AstrBot decision provider is unavailable")

        meta = provider.meta()
        provider_id = str(meta.id)
        self.capture(run_id, "AstrBot 判断调用快照（非最终网络报文）", {
            "provider_id": provider_id,
            "questions": {"should_speak": {"instructions": instructions}}, "state": state,
        })
        try:
            answers = await service.ask({"should_speak": DecisionBooleanQuestion(instructions)},
                                        state=state, provider_id=provider_id)
        except TimeoutError:
            raise
        except Exception as exc:
            cause = exc.__cause__ if isinstance(exc, AstrBotDecisionError) else exc
            status = getattr(getattr(cause, "response", None), "status_code", None)
            if status is None:
                status = getattr(cause, "status_code", None)
            details = {"provider_id": provider_id, "exception_type": type(exc).__name__}
            if isinstance(status, int):
                details["http_status"] = status
            if isinstance(cause, TimeoutError):
                raise DecisionError("MODEL_TIMEOUT: judgment request timed out", details=details,
                                    retryable=True) from None
            retryable = status in {429, 500, 502, 503, 504, 529} or isinstance(cause, ConnectionError)
            raise DecisionError("MODEL_ERROR: provider request failed", details=details,
                                retryable=retryable) from None

        answer = answers.get("should_speak") if isinstance(answers, Mapping) else None
        if not isinstance(answer, DecisionBooleanAnswer):
            raise DecisionError("MODEL_INVALID: invalid decision response")
        score = validate_score(answer.probability)
        self.capture(run_id, "AstrBot 判断模型响应", {"provider_id": provider_id, "probability": score},
                     tone="response")
        return score, str(getattr(meta, "model", "") or provider_id)

    async def _llm(self, config, instructions, state, run_id):
        if not config.provider_id:
            raise DecisionError("PROVIDER_MISSING: select a judgment provider")
        provider = self.context.get_provider_by_id(config.provider_id)
        if provider is None or not callable(getattr(provider, "text_chat", None)):
            raise DecisionError("PROVIDER_MISSING: judgment provider is unavailable")
        self.capture(run_id, "LLM 调用文字快照（非最终网络报文）", {
            "provider_id": config.provider_id, "system_prompt": instructions, "prompt": state, "contexts": [], "func_tool": None})
        try:
            response = await provider.text_chat(prompt=state, system_prompt=instructions, contexts=[], func_tool=None)
        except TimeoutError:
            raise
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            details = {"exception_type": type(exc).__name__}
            if isinstance(status, int):
                details["http_status"] = status
            retryable = status in {429, 500, 502, 503, 504, 529} or isinstance(exc, ConnectionError)
            raise DecisionError("MODEL_ERROR: provider request failed", details=details, retryable=retryable) from None
        if getattr(response, "role", "assistant") != "assistant":
            raise DecisionError("MODEL_INVALID: provider did not return an assistant response")
        text = getattr(response, "completion_text", None)
        self.capture(run_id, "判断模型文字响应", text, tone="response")
        if not isinstance(text, str):
            raise DecisionError("MODEL_INVALID: response is not text")
        score, reason = parse_llm_score(text)
        model = provider.get_model() if callable(getattr(provider, "get_model", None)) else config.provider_id
        return score, reason, model

    async def _capture_http_error(self, response, config: DecisionConfig, run_id, attempt: int, details: dict) -> None:
        raw = bytearray()
        complete, read_error = False, None
        try:
            while len(raw) <= HTTP_ERROR_BODY_LIMIT:
                chunk = await response.content.read(min(8192, HTTP_ERROR_BODY_LIMIT + 1 - len(raw)))
                if not chunk:
                    complete = True
                    break
                raw.extend(chunk)
        except BaseException as exc:
            read_error = type(exc).__name__
            raise
        finally:
            truncated = len(raw) > HTTP_ERROR_BODY_LIMIT
            replay, summary = http_error_diagnostic(bytes(raw[:HTTP_ERROR_BODY_LIMIT]), response.headers,
                                                   complete=complete, truncated=truncated, secrets=config.api_keys)
            details.update(summary)
            if read_error:
                details["response_read_error"] = read_error
            self.capture(run_id, f"第 {attempt} 次判断接口错误响应", {
                "kind": "decision_http_response", "attempt": attempt, "mode": config.mode,
                "model": getattr(config, config.mode + "_model"),
                "http_status": response.status, **summary,
                "body_bytes_read": len(raw), "body_limit_bytes": HTTP_ERROR_BODY_LIMIT,
                **({"body_read_error": read_error} if read_error else {}), **replay,
            }, tone="warning")

    async def _decision(self, config: DecisionConfig, instructions: str, state: str, *, run_id=None,
                        attempt: int = 1, response_details=None) -> tuple[float, str]:
        import aiohttp

        endpoint = validate_decision_endpoint(getattr(config, config.mode + "_endpoint"))
        proxy = validate_decision_proxy(getattr(config, config.mode + "_proxy"))
        api_key = getattr(config, config.mode + "_api_key")
        model = getattr(config, config.mode + "_model")
        if not api_key or any(c in api_key for c in "\r\n"):
            raise DecisionError("DECISION_CONFIG: provide a valid API key")
        if not model:
            raise DecisionError("DECISION_CONFIG: provide a model name")
        headers = {"Authorization": f"Bearer {api_key}"}
        if config.mode == "gemini":
            if config.gemini_auth == "x-goog-api-key":
                headers = {"x-goog-api-key": api_key}
            elif config.gemini_auth != "bearer":
                raise DecisionError("DECISION_CONFIG: invalid Gemini authentication mode")
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(trust_env=False)
        body = {"model": model, "state" if config.mode in {"jev", "perplexity"} else "input": state,
                "questions": {"should_speak": {"type": "noul", "instructions": instructions}}}
        if config.mode == "openai":
            body["questions"] = [{"type": "predicate", "name": "should_speak", "instructions": instructions}]
        self.capture(run_id, "判断 HTTP 文字请求快照（无鉴权头）", {"endpoint": endpoint, "body": body})
        details = response_details if response_details is not None else {}
        try:
            async with self._http.post(endpoint, headers=headers, proxy=proxy,
                                       json=body, timeout=aiohttp.ClientTimeout(total=config.timeout_seconds),
                                       allow_redirects=False) as response:
                if not 200 <= response.status < 300:
                    details["http_status"] = response.status
                    await self._capture_http_error(response, config, run_id, attempt, details)
                    retry_after = None
                    try:
                        number = float(response.headers.get("Retry-After", ""))
                        if math.isfinite(number) and number >= 0:
                            retry_after = number
                    except (ValueError, TypeError):
                        try:
                            retry_at = parsedate_to_datetime(response.headers.get("Retry-After", ""))
                            retry_after = max(0.0, retry_at.timestamp() - time.time())
                        except (ValueError, TypeError, OverflowError):
                            pass
                    raise DecisionError("DECISION_HTTP: request rejected", details=details,
                                        retryable=response.status in {429, 500, 502, 503, 504, 529}, retry_after=retry_after)
                chunks, total = [], 0
                async for chunk in response.content.iter_chunked(8192):
                    total += len(chunk)
                    if total > 1024 * 1024:
                        raise DecisionError("MODEL_INVALID: response exceeds 1 MiB")
                    chunks.append(chunk)
                try:
                    payload = json.loads(b"".join(chunks))
                except (ValueError, TypeError):
                    raise DecisionError("MODEL_INVALID: invalid decision response") from None
                self.capture(run_id, "判断 JSON 响应", payload, tone="response")
                score = parse_decision_score(payload, config.mode)
                return score, str(payload.get("model", model))
        except aiohttp.ClientError as exc:
            raise DecisionError("MODEL_ERROR: decision transport failed", details={**details, "exception_type": type(exc).__name__},
                                retryable=isinstance(exc, aiohttp.ClientConnectionError)) from None
