"""OpenAI-compatible LLM client with structured JSON extraction, token audit, timeout retry, and quota cooldown resume."""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
import json
import logging
import random
import re
import time
import uuid
from pathlib import Path
from typing import Any, Protocol, TypeVar

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    InternalServerError,
    PermissionDeniedError,
    RateLimitError,
)
from pydantic import BaseModel, ValidationError

from doc2lecture.config import LLMConfig
from doc2lecture.engine.observability import (
    append_llm_audit,
    get_active_job,
    get_current_audit_scope,
    record_incident,
    runtime_heartbeat,
)
from doc2lecture.engine.state import local_now, local_now_iso

TModel = TypeVar("TModel", bound=BaseModel)

_logger = logging.getLogger("doc2lecture.llm")

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:[a-zA-Z0-9_-]+)?\s*\n(.*?)```", re.DOTALL)

_QUOTA_ERROR_KEYWORDS = (
    "rate limit",
    "ratelimit",
    "rate_limit",
    "too many requests",
    "quota",
    "limit reached",
    "usage limit",
    "insufficient_quota",
    "insufficient balance",
    "exceeded",
    "frequency",
    "overloaded",
    "capacity",
    "tpm",
    "rpm",
    "5小时",
    "5-hour",
    "5 hour",
    "限流",
    "额度",
    "超限",
    "配额",
)


class FatalLLMAuthError(RuntimeError):
    """Non-retryable authentication or permission error (L3: requires human intervention)."""


class QuotaWaitExhaustedError(RuntimeError):
    """Raised when continuous quota cooldown exceeded configured maximum wait duration."""


def extract_json_payload(raw_text: str) -> str:
    """Robustly extract JSON object from OpenAI-compatible responses (handles <think> tags and fences)."""
    cleaned = _THINK_TAG_RE.sub("", raw_text).strip()
    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match:
        candidate = fence_match.group(1).strip()
        if candidate.startswith("{") or candidate.startswith("["):
            return candidate

    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace >= 0 and last_brace > first_brace:
        return cleaned[first_brace : last_brace + 1]
    return cleaned


def extract_code_payload(raw_text: str, expected_tag: str | None = None) -> str:
    cleaned = _THINK_TAG_RE.sub("", raw_text).strip()
    if expected_tag == "svg":
        start = cleaned.lower().find("<svg")
        end = cleaned.lower().rfind("</svg>")
        if start >= 0 and end > start:
            return cleaned[start : end + 6].strip()
    if expected_tag == "html":
        lower = cleaned.lower()
        start = lower.find("<!doctype")
        if start < 0:
            start = lower.find("<html")
        end = lower.rfind("</html>")
        if start >= 0 and end > start:
            return cleaned[start : end + 7].strip()
    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match:
        return fence_match.group(1).strip()
    return cleaned


def is_quota_or_rate_limit_error(exc: BaseException) -> bool:
    """Vendor-agnostic detection of HTTP 429 / rolling-window quota exhaustion / rate limits."""
    if isinstance(exc, RateLimitError):
        return True
    if isinstance(exc, APIStatusError):
        if exc.status_code == 429:
            return True
        msg = str(exc).lower()
        if exc.status_code in (402, 403, 503, 529) and any(kw in msg for kw in _QUOTA_ERROR_KEYWORDS):
            return True
        if any(kw in msg for kw in ("insufficient_quota", "usage limit", "5小时", "5-hour", "quota exceeded", "配额", "额度已用完")):
            return True
    return False


def is_fatal_auth_error(exc: BaseException) -> bool:
    """Detect non-retryable API key / auth errors (excluding quota-worded 403s)."""
    if is_quota_or_rate_limit_error(exc):
        return False
    if isinstance(exc, (AuthenticationError, PermissionDeniedError)):
        return True
    if isinstance(exc, APIStatusError) and exc.status_code in (401, 403):
        return True
    return False


def is_transient_llm_error(exc: BaseException) -> bool:
    """Detect retryable network, timeout, and upstream 5xx transient failures."""
    if isinstance(exc, (APITimeoutError, APIConnectionError, InternalServerError, httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, APIStatusError) and exc.status_code in (408, 409, 500, 502, 503, 504, 520, 522, 524, 529):
        return True
    return False


def parse_retry_after_seconds(exc: BaseException) -> float | None:
    """Extract standard Retry-After or x-ratelimit-reset-* header hint in seconds, if present."""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    for key in ("retry-after", "Retry-After", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        val = headers.get(key)
        if not val:
            continue
        raw = str(val).strip().lower()
        try:
            sec = float(raw)
            if sec > 0:
                return min(sec, 21600.0)
        except ValueError:
            # Handle Go-style duration strings like "1m30s" or "45s"
            m = re.findall(r"(\d+(?:\.\d+)?)(h|m|s|ms)", raw)
            if m:
                total = 0.0
                for num_s, unit in m:
                    num = float(num_s)
                    if unit == "h":
                        total += num * 3600.0
                    elif unit == "m":
                        total += num * 60.0
                    elif unit == "s":
                        total += num
                    elif unit == "ms":
                        total += num / 1000.0
                if total > 0:
                    return min(total, 21600.0)
    return None


def _extract_usage_tokens(resp: Any) -> tuple[int, int, int, int, int]:
    """Return (prompt_tokens, completion_tokens, total_tokens, cached_tokens, reasoning_tokens)."""
    usage = getattr(resp, "usage", None)
    if usage is None:
        return 0, 0, 0, 0, 0
    prompt_t = int(getattr(usage, "prompt_tokens", 0) or 0)
    comp_t = int(getattr(usage, "completion_tokens", 0) or 0)
    total_t = int(getattr(usage, "total_tokens", 0) or (prompt_t + comp_t))
    cached_t = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        cached_t = int(getattr(details, "cached_tokens", 0) or 0)
    elif hasattr(usage, "prompt_cache_hit_tokens"):
        cached_t = int(getattr(usage, "prompt_cache_hit_tokens", 0) or 0)
    reasoning_t = 0
    comp_details = getattr(usage, "completion_tokens_details", None)
    if comp_details is not None:
        reasoning_t = int(getattr(comp_details, "reasoning_tokens", 0) or 0)
    elif hasattr(usage, "reasoning_tokens"):
        reasoning_t = int(getattr(usage, "reasoning_tokens", 0) or 0)
    return prompt_t, comp_t, total_t, cached_t, reasoning_t


def _build_reasoning_kwargs(base_url: str, model: str, effort: str | None) -> dict[str, Any]:
    """Build vendor-aware reasoning/thinking control kwargs for OpenAI-compatible Chat Completions."""
    eff = (effort or "").strip().lower()
    if not eff or eff == "auto":
        return {}
    url_low = (base_url or "").lower()
    mod_low = (model or "").lower()

    if "deepseek.com" in url_low or "deepseek" in mod_low:
        if eff == "none":
            return {
                "reasoning_effort": "none",
                "extra_body": {"thinking": {"type": "disabled"}},
            }
        # DeepSeek V4 supports low / high / max (medium maps to high upstream)
        ds_eff = eff if eff in ("low", "high", "max") else "high"
        return {
            "reasoning_effort": ds_eff,
            "extra_body": {"thinking": {"type": "enabled"}},
        }

    if "minimax" in url_low or "minimax" in mod_low:
        # MiniMax-M3.1-Flash requires adaptive thinking and rejects "none"/disabled with HTTP 400;
        # clamping "none" -> "low" keeps latency & thinking tokens minimal without 400 rejections.
        mm_eff = "low" if eff == "none" else eff
        return {"reasoning_effort": mm_eff}

    return {"reasoning_effort": eff}


def _log_to_active_job(msg: str) -> None:
    job = get_active_job()
    if job is not None and hasattr(job, "log"):
        try:
            job.log(msg)
            return
        except Exception:
            pass
    _logger.info(msg)


async def _sleep_cancellable(seconds: float) -> None:
    """Sleep in small chunks so cancellation stays responsive and heartbeats remain fresh."""
    remaining = max(0.0, float(seconds))
    if remaining <= 0:
        return
    if remaining <= 1.0:
        await asyncio.sleep(remaining)
        return
    while remaining > 0:
        step = min(5.0, remaining)
        await asyncio.sleep(step)
        remaining -= step
        job = get_active_job()
        if job is not None and hasattr(job, "touch_heartbeat"):
            try:
                job.touch_heartbeat()
            except Exception:
                pass
        runtime_heartbeat.mark_progress()


class LLMGatewayProtocol(Protocol):
    async def complete_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[TModel],
    ) -> TModel: ...

    async def complete_code(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        expected_tag: str | None = None,
    ) -> str: ...

    async def complete_vision_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path],
        response_model: type[TModel],
    ) -> TModel: ...


class OpenAICompatClient:
    """Stateless cognitive worker gateway speaking standard OpenAI Chat Completions API."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        timeout = httpx.Timeout(config.timeout_seconds, connect=30.0)
        primary_key = config.resolve_api_key_for_role("default") or "EMPTY_KEY"
        primary_url = config.resolve_base_url_for_role("default")
        # Use max_retries=0 on SDK so all timeout retries & quota cooldowns are explicitly logged & cancellable.
        self._client = AsyncOpenAI(
            api_key=primary_key,
            base_url=primary_url,
            timeout=timeout,
            max_retries=0,
        )
        visual_key = config.resolve_api_key_for_role("visual_coder") or "EMPTY_KEY"
        visual_url = config.resolve_base_url_for_role("visual_coder")
        if visual_key == primary_key and visual_url == primary_url:
            self._visual_client = self._client
        else:
            self._visual_client = AsyncOpenAI(
                api_key=visual_key,
                base_url=visual_url,
                timeout=timeout,
                max_retries=0,
            )
        self._json_object_supported: bool = config.structured_mode in ("auto", "json_object")
        self._reasoning_param_supported: dict[str, bool] = {}
        self._quota_locks: dict[str, asyncio.Lock] = {}
        self._quota_recovered_at: dict[str, float] = {}

    def _client_for_role(self, role: str) -> AsyncOpenAI:
        return self._visual_client if self.config.is_visual_role(role) else self._client

    def _quota_lock_for(self, key: str) -> asyncio.Lock:
        lock = self._quota_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._quota_locks[key] = lock
        return lock

    async def ping(self) -> tuple[bool, str]:
        api_key = self.config.resolve_api_key()
        if not api_key:
            return False, f"Missing API key (set {self.config.api_key_env} in .env or Settings)."
        try:
            model = self.config.model_for_role("default")
            resp = await self._client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Reply with OK"}],
                max_tokens=8,
                temperature=0.0,
            )
            content = (resp.choices[0].message.content or "").strip()
            msg = f"写稿模型 OK ({self.config.resolve_base_url()} | {model} | '{content[:12]}')"
        except Exception as exc:
            return False, f"写稿模型连通失败: {exc}"

        vis_url = self.config.resolve_base_url_for_role("visual_coder")
        vis_model = self.config.model_for_role("visual_coder")
        vis_own_key = self.config.resolve_visual_own_api_key()
        if vis_url != self.config.resolve_base_url() or vis_own_key or vis_model != model:
            try:
                v_resp = await self._visual_client.chat.completions.create(
                    model=vis_model,
                    messages=[{"role": "user", "content": "Reply with OK"}],
                    max_tokens=8,
                    temperature=0.0,
                )
                v_content = (v_resp.choices[0].message.content or "").strip()
                msg += f" | 视觉模型 OK ({vis_url} | {vis_model} | '{v_content[:12]}')"
            except Exception as exc:
                return False, f"{msg} | 视觉模型连通失败 ({vis_url} | {vis_model}): {exc}"
        return True, msg

    async def _wait_for_quota_recovery(
        self,
        *,
        client: AsyncOpenAI,
        base_url: str,
        model: str,
        role: str,
        trigger_exc: BaseException,
    ) -> None:
        """Vendor-agnostic cooldown & lightweight probe loop (spans 5h rolling windows or any rate limit)."""
        lock_key = f"{base_url}|{model}"
        hit_time = time.monotonic()
        lock = self._quota_lock_for(lock_key)

        async with lock:
            # If another concurrent coroutine already waited out the quota window and recovered, resume immediately.
            last_ok = self._quota_recovered_at.get(lock_key, 0.0)
            if last_ok > hit_time:
                return

            initial_s = max(0.01, float(self.config.quota_cooldown_initial_seconds))
            max_interval_s = max(initial_s, float(self.config.quota_cooldown_max_seconds))
            max_wait_s = max(initial_s, float(self.config.quota_max_wait_seconds))
            retry_after_hint = parse_retry_after_seconds(trigger_exc)

            since_iso = local_now_iso()
            waited_start = time.monotonic()
            attempt = 0
            scope = get_current_audit_scope()
            record_incident(
                "quota_exhausted",
                f"模型 {model} ({role}) 触发限流/额度上限，进入自动冷却探活等待：{str(trigger_exc)[:240]}",
                severity="warning",
                project_id=scope.project_id if scope else "",
                lesson_id=scope.lesson_id if scope else "",
                step_id=scope.step_id if scope else "",
                details={"model": model, "base_url": base_url, "retry_after_hint": retry_after_hint},
            )

            job = get_active_job()
            try:
                while True:
                    attempt += 1
                    elapsed = time.monotonic() - waited_start
                    if elapsed >= max_wait_s:
                        raise QuotaWaitExhaustedError(
                            f"[{role}/{model}] 额度冷却等待已超过上限 {int(max_wait_s)}s，仍未恢复：{trigger_exc}"
                        )

                    if attempt == 1 and retry_after_hint is not None:
                        wait_s = min(retry_after_hint, max_wait_s - elapsed)
                    else:
                        # Progressive backoff: 1x -> 3x -> 5x -> 10x -> capped at max_interval_s (e.g. 15m)
                        multipliers = (1.0, 3.0, 5.0, 10.0, 15.0)
                        mult = multipliers[min(attempt - 1, len(multipliers) - 1)]
                        wait_s = min(initial_s * mult, max_interval_s, max_wait_s - elapsed)

                    next_probe_iso = (local_now() + timedelta(seconds=wait_s)).isoformat(timespec="seconds")
                    wait_info = {
                        "reason": str(trigger_exc)[:220],
                        "model": model,
                        "base_url": base_url,
                        "attempt": attempt,
                        "wait_seconds": round(wait_s, 1),
                        "since": since_iso,
                        "next_probe_at": next_probe_iso,
                    }
                    if job is not None and hasattr(job, "set_quota_wait"):
                        job.set_quota_wait(wait_info)
                    else:
                        runtime_heartbeat.set_quota_wait(wait_info)

                    _log_to_active_job(
                        f"⏸ [{role}/{model}] 触发模型限额/限流，进入自动冷却等待（第 {attempt} 次，{int(round(wait_s))}s 后轻量探活；"
                        f"已等待 {int(elapsed)}s，额度恢复后将自动从断点续跑）"
                    )
                    await _sleep_cancellable(wait_s)

                    # Lightweight 1-token probe to check if quota window has reopened
                    probe_op_id = f"probe-{uuid.uuid4().hex[:8]}"
                    try:
                        with runtime_heartbeat.track_inflight(
                            probe_op_id,
                            "quota_wait",
                            f"探活 {model} (第 {attempt} 次)",
                            scope_key=getattr(job, "scope_key", ""),
                            model=model,
                        ):
                            probe_resp = await client.chat.completions.create(
                                model=model,
                                messages=[{"role": "user", "content": "OK"}],
                                max_tokens=1,
                                temperature=0.0,
                            )
                        pt, ct, tt, cached_t, reasoning_t = _extract_usage_tokens(probe_resp)
                        append_llm_audit(
                            role=f"{role}:quota_probe",
                            base_url=base_url,
                            model_requested=model,
                            model_actual=str(getattr(probe_resp, "model", "") or model),
                            prompt_tokens=pt,
                            completion_tokens=ct,
                            reasoning_tokens=reasoning_t,
                            total_tokens=tt,
                            cached_tokens=cached_t,
                            latency_ms=0,
                            status="success",
                        )
                        self._quota_recovered_at[lock_key] = time.monotonic()
                        _log_to_active_job(f"▶ [{role}/{model}] 模型额度探活成功！窗口已恢复，自动继续断点生产。")
                        return
                    except Exception as probe_exc:
                        if is_fatal_auth_error(probe_exc):
                            raise FatalLLMAuthError(f"[{role}/{model}] 认证失败（401/403）：{probe_exc}") from probe_exc
                        if is_quota_or_rate_limit_error(probe_exc) or is_transient_llm_error(probe_exc):
                            trigger_exc = probe_exc
                            continue
                        # Non-quota error during probe (e.g. provider dislikes max_tokens=1) -> treat as recovered and let real call run
                        self._quota_recovered_at[lock_key] = time.monotonic()
                        _log_to_active_job(f"▶ [{role}/{model}] 冷却结束，恢复执行原请求。")
                        return
            finally:
                if job is not None and hasattr(job, "set_quota_wait"):
                    job.set_quota_wait(None)
                else:
                    runtime_heartbeat.set_quota_wait(None)

    async def _execute_completion(
        self,
        *,
        role: str,
        model: str,
        kwargs: dict[str, Any],
    ) -> Any:
        """Execute one Chat Completions request with in-flight tracking, token audit, timeout retry, and quota cooldown."""
        client = self._client_for_role(role)
        base_url = self.config.resolve_base_url_for_role(role)
        scope = get_current_audit_scope()
        job = get_active_job()
        scope_key = getattr(job, "scope_key", "") if job is not None else ""
        if job is not None and hasattr(job, "set_current_model"):
            try:
                job.set_current_model(model, role)
            except Exception:
                pass
        label_target = (scope.asset_id or scope.lesson_id or scope.step_id) if scope is not None else role
        label_target = label_target or role
        max_transient = max(0, int(self.config.transient_max_retries))
        transient_attempt = 0

        while True:
            op_id = f"llm-{uuid.uuid4().hex[:8]}"
            t0 = time.monotonic()
            try:
                with runtime_heartbeat.track_inflight(
                    op_id,
                    "llm",
                    f"{role} · {label_target}",
                    scope_key=scope_key,
                    model=model,
                ):
                    resp = await client.chat.completions.create(**kwargs)
                latency_ms = int((time.monotonic() - t0) * 1000)
                pt, ct, tt, cached_t, reasoning_t = _extract_usage_tokens(resp)
                actual_model = str(getattr(resp, "model", "") or model)
                if job is not None and hasattr(job, "set_current_model"):
                    try:
                        job.set_current_model(actual_model, role)
                    except Exception:
                        pass
                append_llm_audit(
                    role=role,
                    base_url=base_url,
                    model_requested=model,
                    model_actual=actual_model,
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    reasoning_tokens=reasoning_t,
                    total_tokens=tt,
                    cached_tokens=cached_t,
                    latency_ms=latency_ms,
                    status="success",
                )
                return resp
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                latency_ms = int((time.monotonic() - t0) * 1000)
                append_llm_audit(
                    role=role,
                    base_url=base_url,
                    model_requested=model,
                    model_actual=model,
                    latency_ms=latency_ms,
                    status="failed",
                    error=f"{type(exc).__name__}: {exc}",
                )

                if is_fatal_auth_error(exc):
                    record_incident(
                        "llm_auth_error",
                        f"模型 {model} 认证/权限失败（不可自动恢复）：{exc}",
                        severity="critical",
                        project_id=scope.project_id if scope else "",
                        lesson_id=scope.lesson_id if scope else "",
                        step_id=scope.step_id if scope else "",
                    )
                    raise FatalLLMAuthError(f"[{role}/{model}] API 鉴权或权限失败（请检查 API Key/余额）：{exc}") from exc

                if is_quota_or_rate_limit_error(exc):
                    await self._wait_for_quota_recovery(
                        client=client,
                        base_url=base_url,
                        model=model,
                        role=role,
                        trigger_exc=exc,
                    )
                    continue

                if is_transient_llm_error(exc) and transient_attempt < max_transient:
                    transient_attempt += 1
                    backoff = min(60.0, (5.0 * (2 ** (transient_attempt - 1))) + random.uniform(0.5, 2.5))
                    _log_to_active_job(
                        f"⚠ [{role}/{label_target}] {type(exc).__name__}: {str(exc)[:120]} "
                        f"（耗时 {latency_ms // 1000}s，将在 {backoff:.0f}s 后第 {transient_attempt}/{max_transient} 次自动重试）"
                    )
                    record_incident(
                        "llm_timeout" if isinstance(exc, (APITimeoutError, httpx.TimeoutException)) else "llm_transient_error",
                        f"[{role}/{label_target}] {type(exc).__name__}: {str(exc)[:200]}",
                        severity="warning",
                        project_id=scope.project_id if scope else "",
                        lesson_id=scope.lesson_id if scope else "",
                        step_id=scope.step_id if scope else "",
                        details={"model": model, "attempt": transient_attempt, "latency_ms": latency_ms},
                    )
                    await _sleep_cancellable(backoff)
                    continue

                raise

    async def complete_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[TModel],
    ) -> TModel:
        model = self.config.model_for_role(role)
        # Compact JSON Schema saves ~25-35% prompt tokens on every structured call without losing semantics
        schema_json = json.dumps(response_model.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
        full_system = (
            f"{system_prompt.strip()}\n\n"
            "【输出格式硬约束】\n"
            "你必须且只能输出一个符合下列 JSON Schema 的合法 JSON 对象，禁止输出任何额外说明文字：\n"
            f"```json\n{schema_json}\n```"
        )
        messages: list[dict[str, str]] = [
            {"role": "system", "content": full_system},
            {"role": "user", "content": user_prompt},
        ]

        last_err: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            raw_content = await self._chat_call(role=role, model=model, messages=messages, want_json=True)
            json_str = extract_json_payload(raw_content)
            try:
                return response_model.model_validate_json(json_str)
            except (ValidationError, ValueError) as exc:
                last_err = exc
                if attempt >= self.config.max_retries:
                    break
                messages.append({"role": "assistant", "content": raw_content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"上一次输出未通过 JSON Schema 校验，具体错误如下：\n{exc}\n"
                            "请修正并仅重新输出完整的合法 JSON 对象。"
                        ),
                    }
                )
        raise RuntimeError(f"[{role}] Structured output failed after {self.config.max_retries + 1} attempts: {last_err}")

    async def complete_code(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        expected_tag: str | None = None,
    ) -> str:
        model = self.config.model_for_role(role)
        messages = [
            {"role": "system", "content": system_prompt.strip()},
            {"role": "user", "content": user_prompt},
        ]
        raw = await self._chat_call(role=role, model=model, messages=messages, want_json=False)
        return extract_code_payload(raw, expected_tag=expected_tag)

    async def complete_vision_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path],
        response_model: type[TModel],
    ) -> TModel:
        model = self.config.model_for_role(role)
        base_url = self.config.resolve_base_url_for_role(role)
        schema_json = json.dumps(response_model.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
        content_parts: list[dict[str, object]] = [{"type": "text", "text": user_prompt}]
        for img_path in image_paths[:8]:
            if img_path.exists():
                b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
                content_parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
                )

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": f"{system_prompt.strip()}\n仅输出符合此 JSON Schema 的 JSON：\n{schema_json}",
                },
                {"role": "user", "content": content_parts},
            ],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens_for_role(role),
        }
        r_key = f"{base_url}|{model}"
        effort = self.config.reasoning_effort_for_role(role)
        if effort and self._reasoning_param_supported.get(r_key, True):
            kwargs.update(_build_reasoning_kwargs(base_url, model, effort))
        try:
            resp = await self._execute_completion(role=role, model=model, kwargs=kwargs)
        except APIStatusError as exc:
            if exc.status_code in (400, 422) and ("reasoning_effort" in kwargs or "extra_body" in kwargs):
                self._reasoning_param_supported[r_key] = False
                kwargs.pop("reasoning_effort", None)
                kwargs.pop("extra_body", None)
                resp = await self._execute_completion(role=role, model=model, kwargs=kwargs)
            else:
                raise
        raw = resp.choices[0].message.content or "{}"
        return response_model.model_validate_json(extract_json_payload(raw))

    async def _chat_call(
        self,
        role: str,
        model: str,
        messages: list[dict[str, str]],
        want_json: bool,
        *,
        reasoning_override: str | None = None,
    ) -> str:
        use_json_fmt = want_json and self._json_object_supported and self.config.structured_mode != "prompt_only"
        base_url = self.config.resolve_base_url_for_role(role)
        r_key = f"{base_url}|{model}"
        effort = reasoning_override if reasoning_override is not None else self.config.reasoning_effort_for_role(role)
        apply_reasoning = bool(effort) and self._reasoning_param_supported.get(r_key, True)
        max_tok = self.config.max_tokens_for_role(role)

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.config.temperature,
            "max_tokens": max_tok,
        }
        if use_json_fmt:
            kwargs["response_format"] = {"type": "json_object"}
        if apply_reasoning:
            kwargs.update(_build_reasoning_kwargs(base_url, model, effort))

        try:
            resp = await self._execute_completion(role=role, model=model, kwargs=kwargs)
            return resp.choices[0].message.content or ""
        except APIStatusError as exc:
            err_low = str(exc).lower()
            if exc.status_code in (400, 422) and max_tok > 32768 and "max_tokens" in err_low:
                self.config.max_tokens = 32768
                return await self._chat_call(
                    role=role, model=model, messages=messages, want_json=want_json, reasoning_override=reasoning_override
                )
            # Graceful downgrade if a provider rejects disabling thinking ("none") or rejects reasoning_effort/thinking altogether
            if apply_reasoning and exc.status_code in (400, 422) and "response_format" not in err_low and "json_object" not in err_low:
                if effort == "none" and any(tok in err_low for tok in ("adaptive", "cannot disable", "thinking", "must be enabled")):
                    return await self._chat_call(
                        role=role, model=model, messages=messages, want_json=want_json, reasoning_override="low"
                    )
                self._reasoning_param_supported[r_key] = False
                return await self._chat_call(
                    role=role, model=model, messages=messages, want_json=want_json, reasoning_override=""
                )
            # Automatic graceful fallback if provider rejects response_format={"type": "json_object"}
            if use_json_fmt and exc.status_code in (400, 422) and self.config.structured_mode == "auto":
                self._json_object_supported = False
                return await self._chat_call(
                    role=role, model=model, messages=messages, want_json=want_json, reasoning_override=reasoning_override
                )
            raise
