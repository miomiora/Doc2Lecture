"""OpenAI-compatible LLM client with structured JSON extraction, token audit, timeout retry, and quota cooldown resume."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from datetime import timedelta
import hashlib
import io
import json
import logging
import random
import re
import time
from types import SimpleNamespace
import uuid
from pathlib import Path
from typing import Any, Protocol, TypeVar

import httpx
from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    InternalServerError,
    PermissionDeniedError,
    RateLimitError,
)
from pydantic import BaseModel, ValidationError

try:
    import json_repair as _json_repair
except ImportError:  # pragma: no cover - optional fallback if env has not synced deps yet
    _json_repair = None

from doc2lecture.config import LLMConfig, watch_config_changes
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


class StructuredOutputError(RuntimeError):
    """Raised when structured JSON output fails schema validation or is truncated mid-JSON."""

    def __init__(self, message: str, *, truncated: bool = False) -> None:
        super().__init__(message)
        self.truncated = truncated


class VisionUnsupportedError(RuntimeError):
    """Raised when the active visual_qa route is known not to support image/vision inputs or tripped circuit breaker."""


class _ConfigReloadRetry(Exception):
    """Internal control-flow signal: live LLM config changed mid-retry/cooldown, rebuild request."""


class _NormalizedCompletion:
    """Normalized ChatCompletion facade shared by both streaming SSE and non-streaming responses."""

    def __init__(
        self,
        *,
        content: str,
        model: str,
        usage: Any = None,
        finish_reason: str | None = None,
    ) -> None:
        self.model = model
        self.usage = usage
        self.finish_reason = finish_reason
        self.choices = [
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ]


def _extract_delta_text(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                txt = getattr(item, "text", None)
                if isinstance(txt, str):
                    parts.append(txt)
        return "".join(parts)
    return ""


async def _consume_completion_response(
    raw_resp: Any,
    *,
    requested_model: str,
    idle_timeout_seconds: float,
) -> Any:
    """Consume an OpenAI AsyncStream with per-chunk idle timeout & heartbeat refresh, or pass through non-stream responses."""
    if not hasattr(raw_resp, "__aiter__"):
        return raw_resp

    idle_timeout = max(30.0, float(idle_timeout_seconds))
    content_parts: list[str] = []
    actual_model = requested_model
    final_usage: Any = None
    finish_reason: str | None = None
    last_hb = time.monotonic()

    ait = raw_resp.__aiter__()
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(ait.__anext__(), timeout=idle_timeout)
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError as exc:
                raise httpx.ReadTimeout(
                    f"LLM stream idle timeout: no chunk received for {int(idle_timeout)}s"
                ) from exc

            chunk_model = getattr(chunk, "model", None)
            if chunk_model:
                actual_model = str(chunk_model)
            chunk_usage = getattr(chunk, "usage", None)
            if chunk_usage is not None:
                final_usage = chunk_usage

            choices = getattr(chunk, "choices", None) or []
            if choices:
                ch0 = choices[0]
                fr = getattr(ch0, "finish_reason", None)
                if fr:
                    finish_reason = str(fr)
                delta = getattr(ch0, "delta", None)
                if delta is not None:
                    delta_text = _extract_delta_text(getattr(delta, "content", None))
                    if delta_text:
                        content_parts.append(delta_text)

            now = time.monotonic()
            if now - last_hb >= 5.0:
                last_hb = now
                job = get_active_job()
                if job is not None and hasattr(job, "touch_heartbeat"):
                    try:
                        job.touch_heartbeat()
                    except Exception:
                        pass
                runtime_heartbeat.mark_progress()
    finally:
        close_fn = getattr(raw_resp, "close", None) or getattr(raw_resp, "aclose", None)
        if callable(close_fn):
            try:
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    return _NormalizedCompletion(
        content="".join(content_parts),
        model=actual_model,
        usage=final_usage,
        finish_reason=finish_reason,
    )


def _secret_hash(secret: str) -> str:
    return hashlib.sha256((secret or "").encode("utf-8")).hexdigest()[:16]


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


_TRUNCATED_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})
_COMPLETED_FINISH_REASONS = frozenset({"stop", "end_turn", "eos", "completed"})


def _is_truncated_finish_reason(finish_reason: str | None) -> bool:
    return (finish_reason or "").strip().lower() in _TRUNCATED_FINISH_REASONS


def _can_safely_repair_json(json_str: str, finish_reason: str | None) -> bool:
    """Allow local 0-token JSON repair only when the response finished normally (never truncated)."""
    fr_low = (finish_reason or "").strip().lower()
    if fr_low in _TRUNCATED_FINISH_REASONS:
        return False
    stripped = json_str.strip()
    if not stripped or not stripped.startswith("{"):
        return False
    if fr_low in _COMPLETED_FINISH_REASONS:
        return True
    # When a proxy omits finish_reason, require a visibly closed root object to avoid
    # silently closing a mid-stream truncated list or object.
    return stripped.endswith("}")


def _validate_structured_json(
    raw_content: str,
    response_model: type[TModel],
    *,
    finish_reason: str | None,
    role: str,
) -> TModel:
    """Validate structured JSON with safe 0-token local syntax repair on completed responses."""
    json_str = extract_json_payload(raw_content)
    try:
        return response_model.model_validate_json(json_str)
    except (ValidationError, ValueError) as primary_exc:
        # Only attempt local JSON syntax repair when the error is actually invalid JSON syntax,
        # never when JSON parsed cleanly and only Pydantic field validation failed.
        if isinstance(primary_exc, ValidationError) and not any(
            err.get("type") == "json_invalid" for err in primary_exc.errors()
        ):
            raise
        if not _can_safely_repair_json(json_str, finish_reason):
            raise

        # Step 1: Tolerant stdlib JSON decode (handles raw unescaped control chars inside strings)
        try:
            obj = json.loads(json_str, strict=False)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            try:
                parsed = response_model.model_validate(obj)
                _log_to_active_job(f"🔧 [{role}] 本地 0-token 宽松解析修复了控制字符并通过 Schema 校验")
                return parsed
            except (ValidationError, ValueError):
                pass

        # Step 2: json-repair 0-token local syntax repair (unescaped quotes, missing/trailing commas, etc.)
        if _json_repair is not None:
            try:
                repaired = _json_repair.loads(json_str)
            except Exception:
                repaired = None
            if isinstance(repaired, dict) and repaired:
                try:
                    parsed = response_model.model_validate(repaired)
                    _log_to_active_job(f"🔧 [{role}] 本地 0-token json-repair 修复了非标准 JSON 并通过 Schema 校验")
                    return parsed
                except (ValidationError, ValueError):
                    pass

        raise primary_exc


def extract_code_payload(raw_text: str, expected_tag: str | None = None) -> str:
    cleaned = _THINK_TAG_RE.sub("", raw_text).strip()
    if expected_tag == "patch":
        # SEARCH/REPLACE repair patches: keep raw text (may span several fenced blocks).
        return cleaned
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


_PROVIDER_INVALID_JSON_STRONG_PATTERNS = (
    "model did not return valid json",
    "did not return valid json",
    "json_validate_failed",
    "failed to generate json",
    "failed to produce valid json",
    "failed to parse json",
    "model output is not valid json",
    "response is not valid json",
    "expecting ',' delimiter",
    "expecting ':' delimiter",
    "expecting property name enclosed in double quotes",
    "expecting value: line ",
    "unterminated string starting at",
    "extra data: line ",
    "jsondecodeerror",
)


def _extract_api_error_info(exc: APIError) -> tuple[int | None, str, str]:
    """Extract (status_code_hint, error_code_low, combined_msg_low) from APIError / APIStatusError."""
    status_hint: int | None = None
    raw_status = getattr(exc, "status_code", None)
    if isinstance(raw_status, int):
        status_hint = raw_status

    code_parts: list[str] = []
    msg_parts: list[str] = [str(exc)]

    exc_code = getattr(exc, "code", None)
    if exc_code is not None:
        code_parts.append(str(exc_code))
        msg_parts.append(str(exc_code))
    exc_type = getattr(exc, "type", None)
    if exc_type is not None:
        msg_parts.append(str(exc_type))

    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err_obj = body.get("error") if isinstance(body.get("error"), dict) else body
        for k in ("status", "status_code", "http_status", "code"):
            val = err_obj.get(k)
            if status_hint is None and isinstance(val, int) and 400 <= val <= 599:
                status_hint = val
            elif status_hint is None and isinstance(val, str) and val.isdigit():
                iv = int(val)
                if 400 <= iv <= 599:
                    status_hint = iv
        for k in ("code", "type"):
            val = err_obj.get(k)
            if val is not None:
                code_parts.append(str(val))
                msg_parts.append(str(val))
        for k in ("message", "detail", "error"):
            val = err_obj.get(k)
            if isinstance(val, str):
                msg_parts.append(val)

    code_low = " ".join(code_parts).strip().lower()
    msg_low = " ".join(msg_parts).strip().lower()
    return status_hint, code_low, msg_low


def is_provider_invalid_json_error(exc: BaseException) -> bool:
    """Detect upstream provider/gateway JSON-output validation failures (SSE APIError or HTTP 400/422)."""
    if not isinstance(exc, APIError):
        return False
    if isinstance(exc, APIStatusError) and exc.status_code not in (400, 422, 500, 502):
        return False
    status_hint, code_low, msg_low = _extract_api_error_info(exc)
    if status_hint in (401, 402, 403, 429):
        return False
    if any(tok in code_low for tok in ("json_validate_failed", "invalid_json", "json_parse_error")):
        return True
    if any(pat in msg_low for pat in _PROVIDER_INVALID_JSON_STRONG_PATTERNS):
        return True
    if any(pat in msg_low for pat in ("invalid json", "malformed json", "not valid json")):
        # Exclude unsupported-parameter or client request-body errors.
        if any(
            excl in msg_low
            for excl in (
                "not supported",
                "unsupported",
                "does not support",
                "unknown parameter",
                "unrecognized",
                "request body",
                "request payload",
            )
        ):
            return False
        return True
    return False


def is_quota_or_rate_limit_error(exc: BaseException) -> bool:
    """Vendor-agnostic detection of HTTP 429 / rolling-window quota exhaustion / rate limits."""
    if isinstance(exc, RateLimitError):
        return True
    if is_provider_invalid_json_error(exc):
        return False
    if isinstance(exc, APIStatusError):
        if exc.status_code == 429:
            return True
        msg = str(exc).lower()
        if exc.status_code in (402, 403, 503, 529) and any(kw in msg for kw in _QUOTA_ERROR_KEYWORDS):
            return True
        if any(kw in msg for kw in ("insufficient_quota", "usage limit", "5小时", "5-hour", "quota exceeded", "配额", "额度已用完")):
            return True
    elif isinstance(exc, APIError):
        status_hint, code_low, msg_low = _extract_api_error_info(exc)
        if status_hint == 429 or any(
            tok in code_low for tok in ("rate_limit_exceeded", "insufficient_quota", "quota_exceeded", "too_many_requests")
        ):
            return True
        if status_hint in (402, 403, 503, 529) and any(kw in msg_low for kw in _QUOTA_ERROR_KEYWORDS):
            return True
        if any(
            kw in msg_low
            for kw in (
                "insufficient_quota",
                "usage limit",
                "5小时",
                "5-hour",
                "quota exceeded",
                "rate_limit_exceeded",
                "too many requests",
                "配额",
                "额度已用完",
            )
        ):
            return True
    return False


def is_fatal_auth_error(exc: BaseException) -> bool:
    """Detect non-retryable API key / auth errors (excluding quota-worded 403s)."""
    if is_quota_or_rate_limit_error(exc) or is_provider_invalid_json_error(exc):
        return False
    if isinstance(exc, (AuthenticationError, PermissionDeniedError)):
        return True
    if isinstance(exc, APIStatusError) and exc.status_code in (401, 403):
        return True
    if isinstance(exc, APIError) and not isinstance(exc, APIStatusError):
        status_hint, code_low, _ = _extract_api_error_info(exc)
        if status_hint in (401, 403) or any(
            tok in code_low for tok in ("invalid_api_key", "authentication_error", "permission_denied", "unauthorized")
        ):
            return True
    return False


def is_transient_llm_error(exc: BaseException) -> bool:
    """Detect retryable network, timeout, and upstream 5xx transient failures."""
    if is_provider_invalid_json_error(exc):
        return False
    if isinstance(exc, (APITimeoutError, APIConnectionError, InternalServerError, httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, APIStatusError) and exc.status_code in (408, 409, 500, 502, 503, 504, 520, 522, 524, 529):
        return True
    if isinstance(exc, APIError) and not isinstance(exc, APIStatusError):
        status_hint, code_low, msg_low = _extract_api_error_info(exc)
        if status_hint in (408, 409, 500, 502, 503, 504, 520, 522, 524, 529):
            return True
        if any(
            tok in code_low
            for tok in (
                "server_error",
                "internal_error",
                "overloaded_error",
                "service_unavailable",
                "bad_gateway",
                "gateway_timeout",
            )
        ):
            return True
        if any(
            kw in msg_low
            for kw in (
                "internal server error",
                "bad gateway",
                "service unavailable",
                "gateway timeout",
                "overloaded",
                "upstream error",
                "temporarily unavailable",
            )
        ):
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


_MAX_TOKENS_FALLBACK_LADDER: tuple[int, ...] = (65536, 32768, 16384, 8192, 4096)
_MAX_TOKENS_RANGE_RE = re.compile(r"\[\s*\d+\s*,\s*(\d{3,7})\s*\]")
_MAX_TOKENS_UPPER_RE = re.compile(
    r"(?:<=|at\s+most|maximum(?:\s+value|\s+allowed|\s+is)?|max(?:imum)?\s+(?:is|of|limit)|exceeds?(?:\s+the)?\s+(?:maximum|limit)(?:\s+of)?|less\s+than\s+or\s+equal\s+to|must\s+be\s+<=)\s*(\d{3,7})",
    re.IGNORECASE,
)


def _next_lower_max_tokens(error_text: str, current_max_tokens: int) -> int | None:
    """Derive a safe lower max_tokens cap from a provider 400/422 error message or fallback ladder."""
    cur = int(current_max_tokens)
    for rx in (_MAX_TOKENS_RANGE_RE, _MAX_TOKENS_UPPER_RE):
        m = rx.search(error_text or "")
        if m:
            try:
                parsed = int(m.group(1))
                if 1024 <= parsed < cur:
                    return parsed
            except ValueError:
                pass
    for tier in _MAX_TOKENS_FALLBACK_LADDER:
        if tier < cur:
            return tier
    return None


def _build_reasoning_kwargs(base_url: str, model: str, effort: str | None) -> dict[str, Any]:
    """Build vendor-aware reasoning/thinking control kwargs for OpenAI-compatible Chat Completions."""
    eff = (effort or "").strip().lower()
    if not eff or eff == "auto":
        return {}
    url_low = (base_url or "").lower()
    mod_low = (model or "").lower()

    if "deepseek.com" in url_low or "deepseek" in mod_low:
        if eff == "none":
            # DeepSeek docs: omit reasoning_effort when explicitly disabling thinking to avoid parameter conflicts.
            return {
                "extra_body": {"thinking": {"type": "disabled"}},
            }
        # DeepSeek V4 supports low / high / max (medium maps to high upstream)
        ds_eff = eff if eff in ("low", "high", "max") else "high"
        return {
            "reasoning_effort": ds_eff,
            "extra_body": {"thinking": {"type": "enabled"}},
        }

    if "dashscope" in url_low or "qwen" in mod_low:
        if eff == "none":
            return {"extra_body": {"enable_thinking": False}}
        return {"extra_body": {"enable_thinking": True}, "reasoning_effort": eff}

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


async def _sleep_or_wake_on_config_change(
    seconds: float,
    *,
    wake_event: asyncio.Event | None = None,
    has_changed: Callable[[], bool] | None = None,
) -> bool:
    """Sleep up to `seconds`, waking early (returning True) if LLM config changes."""
    if wake_event is None and has_changed is None:
        await _sleep_cancellable(seconds)
        return False

    total = max(0.0, float(seconds))
    if has_changed is not None and has_changed():
        return True
    if total <= 0:
        return False

    deadline = time.monotonic() + total
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return bool(has_changed is not None and has_changed())
        step = min(5.0, remaining)
        if wake_event is not None:
            if wake_event.is_set():
                wake_event.clear()
                if has_changed is None or has_changed():
                    return True
                continue
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=step)
                wake_event.clear()
                if has_changed is None or has_changed():
                    return True
                continue
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(step)

        if has_changed is not None and has_changed():
            return True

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
        *,
        model_override: str | None = None,
        reasoning_override: str | None = None,
    ) -> TModel: ...

    async def complete_code(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        expected_tag: str | None = None,
        *,
        reasoning_override: str | None = None,
    ) -> str: ...

    async def complete_vision_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path],
        response_model: type[TModel],
    ) -> TModel: ...


def _encode_vision_image_data_url(
    img_path: Path,
    *,
    max_width: int = 1024,
    jpeg_quality: int = 82,
) -> str:
    """Downscale and JPEG-compress a Vision QA image into a base64 data URL.

    Cuts 1080p PNG vision token cost & payload size substantially while keeping text and layout
    edges sharp for collision/balance auditing; falls back to raw bytes if Pillow is unavailable
    or the file is not a decodable raster image.
    """
    raw_bytes = img_path.read_bytes()
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            else:
                rgb = img.convert("RGB")

            w, h = rgb.size
            resized = False
            if max_width > 0 and w > max_width:
                new_h = max(1, round(h * (max_width / float(w))))
                resampling = getattr(Image, "Resampling", Image).LANCZOS
                rgb = rgb.resize((max_width, new_h), resampling)
                resized = True

            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
            encoded = buf.getvalue()
            if encoded and (resized or len(encoded) < len(raw_bytes)):
                b64 = base64.b64encode(encoded).decode("ascii")
                return f"data:image/jpeg;base64,{b64}"
    except Exception:
        pass

    suffix = img_path.suffix.lower()
    mime = "image/jpeg" if suffix in (".jpg", ".jpeg") else ("image/webp" if suffix == ".webp" else "image/png")
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return f"data:{mime};base64,{b64}"


class OpenAICompatClient:
    """Stateless cognitive worker gateway speaking standard OpenAI Chat Completions API.

    When constructed with `config_loader`, resolves live LLMConfig before every call and retry,
    reuses `AsyncOpenAI` connection pools by `(base_url, key_hash, timeout)` fingerprint, and
    wakes quota cooldown loops immediately when routing/credentials change.
    """

    def __init__(
        self,
        config: LLMConfig,
        *,
        config_loader: Callable[[], LLMConfig] | None = None,
    ) -> None:
        self.config = config
        self._config_loader = config_loader
        self._client_pool: dict[tuple[str, str, float], AsyncOpenAI] = {}
        self._client_inflight: dict[tuple[str, str, float], int] = {}
        self._evicted_clients: dict[tuple[str, str, float], AsyncOpenAI] = {}

        primary_key = config.resolve_api_key_for_role("default") or "EMPTY_KEY"
        primary_url = config.resolve_base_url_for_role("default")
        primary_fp = self._client_fingerprint(primary_url, primary_key, float(config.timeout_seconds))
        self._client = self._get_or_create_client(primary_url, primary_key, float(config.timeout_seconds))

        visual_key = config.resolve_api_key_for_role("visual_coder") or "EMPTY_KEY"
        visual_url = config.resolve_base_url_for_role("visual_coder")
        visual_fp = self._client_fingerprint(visual_url, visual_key, float(config.timeout_seconds))
        if visual_fp == primary_fp:
            self._visual_client = self._client
        else:
            self._visual_client = self._get_or_create_client(visual_url, visual_key, float(config.timeout_seconds))

        self._json_object_supported: bool = config.structured_mode in ("auto", "json_object")
        self._json_object_supported_map: dict[str, bool] = {}
        self._reasoning_param_supported: dict[str, bool] = {}
        self._streaming_supported_map: dict[str, bool] = {}
        self._stream_options_supported_map: dict[str, bool] = {}
        self._vision_unsupported_map: dict[str, str] = {}
        self._vision_consecutive_errors: dict[str, int] = {}
        self._max_tokens_cap_map: dict[str, int] = {}
        self._last_role_route: dict[str, tuple[str, str, str, str | None, int]] = {}
        self._last_finish_reason: str | None = None
        self._quota_locks: dict[str, asyncio.Lock] = {}
        self._quota_recovered_at: dict[str, float] = {}

    @staticmethod
    def _client_fingerprint(base_url: str, api_key: str, timeout_seconds: float) -> tuple[str, str, float]:
        return (base_url.strip(), _secret_hash(api_key), float(timeout_seconds))

    def _get_or_create_client(self, base_url: str, api_key: str, timeout_seconds: float) -> AsyncOpenAI:
        fp = self._client_fingerprint(base_url, api_key, timeout_seconds)
        existing = self._client_pool.get(fp)
        if existing is not None:
            return existing
        timeout = httpx.Timeout(timeout_seconds, connect=30.0)
        # Use max_retries=0 on SDK so all timeout retries & quota cooldowns are explicitly logged & cancellable.
        created = AsyncOpenAI(
            api_key=api_key or "EMPTY_KEY",
            base_url=base_url,
            timeout=timeout,
            max_retries=0,
        )
        self._client_pool[fp] = created
        # Keep client pool bounded while safely draining evicted clients once in-flight calls finish.
        while len(self._client_pool) > 8:
            oldest_fp = next(iter(self._client_pool))
            if oldest_fp == fp:
                break
            old_client = self._client_pool.pop(oldest_fp)
            if self._client_inflight.get(oldest_fp, 0) <= 0:
                self._schedule_close_client(old_client)
            else:
                self._evicted_clients[oldest_fp] = old_client
        return created

    @staticmethod
    def _schedule_close_client(client: AsyncOpenAI) -> None:
        try:
            loop = asyncio.get_running_loop()
            if not loop.is_closed():
                loop.create_task(client.close())
        except RuntimeError:
            pass

    def _resolve_live_config(self, role: str | None = None, *, log_change: bool = True) -> LLMConfig:
        if self._config_loader is not None:
            try:
                fresh = self._config_loader()
                if fresh is not None:
                    self.config = fresh
            except Exception as exc:
                _logger.warning("Failed to hot-reload live LLM config, keeping previous snapshot: %s", exc)
        cfg = self.config
        if role is not None:
            base_url = cfg.resolve_base_url_for_role(role)
            model = cfg.model_for_role(role)
            key_hash = _secret_hash(cfg.resolve_api_key_for_role(role))
            effort = cfg.reasoning_effort_for_role(role)
            max_tok = cfg.max_tokens_for_role(role, effective_effort=effort)
            cur_route = (base_url, model, key_hash, effort, max_tok)
            prev_route = self._last_role_route.get(role)
            if prev_route is not None and prev_route != cur_route and log_change:
                old_url, old_model, old_kh, old_eff, old_mt = prev_route
                key_note = "（API Key 已更新）" if old_kh != key_hash else ""
                _log_to_active_job(
                    f"🔄 [{role}] 检测到 LLM 配置已热更新："
                    f"{old_model} ({old_url}, effort={old_eff or 'auto'}, max_tok={old_mt}) → "
                    f"{model} ({base_url}, effort={effort or 'auto'}, max_tok={max_tok}){key_note}"
                )
            self._last_role_route[role] = cur_route
        return cfg

    def _route_identity(self, role: str, cfg: LLMConfig | None = None) -> tuple[str, str, str]:
        eff_cfg = cfg or self.config
        return (
            eff_cfg.resolve_base_url_for_role(role),
            eff_cfg.model_for_role(role),
            _secret_hash(eff_cfg.resolve_api_key_for_role(role)),
        )

    def _client_for_role(
        self,
        role: str,
        cfg: LLMConfig | None = None,
    ) -> tuple[AsyncOpenAI, tuple[str, str, float]]:
        eff_cfg = cfg or self.config
        api_key = eff_cfg.resolve_api_key_for_role(role) or "EMPTY_KEY"
        base_url = eff_cfg.resolve_base_url_for_role(role)
        timeout_s = float(eff_cfg.timeout_seconds)
        fp = self._client_fingerprint(base_url, api_key, timeout_s)
        if self._config_loader is None and fp in self._client_pool:
            return self._client_pool[fp], fp
        client = self._get_or_create_client(base_url, api_key, timeout_s)
        if eff_cfg.is_visual_role(role):
            self._visual_client = client
        else:
            self._client = client
        return client, fp

    def _quota_lock_for(self, key: str) -> asyncio.Lock:
        lock = self._quota_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._quota_locks[key] = lock
        return lock

    async def ping(self) -> tuple[bool, str]:
        cfg = self._resolve_live_config(log_change=False)
        api_key = cfg.resolve_api_key()
        if not api_key:
            return False, f"Missing API key (set {cfg.api_key_env} in .env or Settings)."
        try:
            model = cfg.model_for_role("default")
            primary_client, _ = self._client_for_role("default", cfg)
            resp = await primary_client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Reply with OK"}],
                max_tokens=8,
                temperature=0.0,
            )
            content = (resp.choices[0].message.content or "").strip()
            msg = f"写稿模型 OK ({cfg.resolve_base_url()} | {model} | '{content[:12]}')"
        except Exception as exc:
            return False, f"写稿模型连通失败: {exc}"

        aux_model = cfg.model_for_role("storyboard_designer")
        vis_url = cfg.resolve_base_url_for_role("visual_coder")
        vis_model = cfg.model_for_role("visual_coder")
        vis_own_key = cfg.resolve_visual_own_api_key()
        primary_url = cfg.resolve_base_url()

        aux_tested_content: str | None = None
        if aux_model != model:
            try:
                aux_client, _ = self._client_for_role("storyboard_designer", cfg)
                a_resp = await aux_client.chat.completions.create(
                    model=aux_model,
                    messages=[{"role": "user", "content": "Reply with OK"}],
                    max_tokens=8,
                    temperature=0.0,
                )
                aux_tested_content = (a_resp.choices[0].message.content or "").strip()
                msg += f" | 辅助模型 OK ({primary_url} | {aux_model} | '{aux_tested_content[:12]}')"
            except Exception as exc:
                return False, f"{msg} | 辅助模型连通失败 ({primary_url} | {aux_model}): {exc}"

        if vis_url != primary_url or vis_own_key or vis_model != model:
            if aux_tested_content is not None and vis_model == aux_model and vis_url == primary_url and not vis_own_key:
                msg += f" | 视觉模型 OK ({vis_url} | {vis_model} | '{aux_tested_content[:12]}')"
            else:
                try:
                    vis_client, _ = self._client_for_role("visual_coder", cfg)
                    v_resp = await vis_client.chat.completions.create(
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
        cfg: LLMConfig,
        route_identity: tuple[str, str, str],
        trigger_exc: BaseException,
    ) -> bool:
        """Vendor-agnostic cooldown & lightweight probe loop (spans 5h rolling windows or any rate limit).

        Returns True if exited early because live LLM config changed to a new route/key, False if quota recovered.
        """
        lock_key = f"{base_url}|{model}"
        hit_time = time.monotonic()
        lock = self._quota_lock_for(lock_key)

        def _route_changed() -> bool:
            if self._config_loader is None:
                return False
            fresh = self._resolve_live_config(role, log_change=False)
            return self._route_identity(role, fresh) != route_identity

        async with lock:
            # If user already switched provider/model/key while we waited for the lock, exit immediately!
            if _route_changed():
                return True
            # If another concurrent coroutine already waited out the quota window and recovered, resume immediately.
            last_ok = self._quota_recovered_at.get(lock_key, 0.0)
            if last_ok > hit_time:
                return False

            initial_s = max(0.01, float(cfg.quota_cooldown_initial_seconds))
            max_interval_s = max(initial_s, float(cfg.quota_cooldown_max_seconds))
            max_wait_s = max(initial_s, float(cfg.quota_max_wait_seconds))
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
                    if _route_changed():
                        _log_to_active_job(
                            f"🔄 [{role}] 冷却等待期间检测到 LLM 配置已热更新，立即终止旧模型 ({model}) 探活并切换新配置重试！"
                        )
                        return True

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
                        f"已等待 {int(elapsed)}s，额度恢复或修改 LLM 配置后将自动续跑）"
                    )
                    if self._config_loader is not None:
                        with watch_config_changes() as wake_ev:
                            woken = await _sleep_or_wake_on_config_change(
                                wait_s,
                                wake_event=wake_ev,
                                has_changed=_route_changed,
                            )
                        if woken or _route_changed():
                            _log_to_active_job(
                                f"🔄 [{role}] 冷却等待期间检测到 LLM 配置已热更新，立即终止旧模型 ({model}) 探活并切换新配置重试！"
                            )
                            return True
                    else:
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
                        return False
                    except Exception as probe_exc:
                        if _route_changed():
                            _log_to_active_job(
                                f"🔄 [{role}] 探活期间检测到 LLM 配置已热更新，立即切换新配置重试！"
                            )
                            return True
                        if is_fatal_auth_error(probe_exc):
                            raise FatalLLMAuthError(f"[{role}/{model}] 认证失败（401/403）：{probe_exc}") from probe_exc
                        if is_quota_or_rate_limit_error(probe_exc) or is_transient_llm_error(probe_exc):
                            trigger_exc = probe_exc
                            continue
                        # Non-quota error during probe (e.g. provider dislikes max_tokens=1) -> treat as recovered and let real call run
                        self._quota_recovered_at[lock_key] = time.monotonic()
                        _log_to_active_job(f"▶ [{role}/{model}] 冷却结束，恢复执行原请求。")
                        return False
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
        cfg: LLMConfig,
        kwargs: dict[str, Any],
    ) -> Any:
        """Execute one Chat Completions request with in-flight tracking, token audit, timeout retry, and quota cooldown."""
        client, client_fp = self._client_for_role(role, cfg)
        base_url = cfg.resolve_base_url_for_role(role)
        orig_route_id = self._route_identity(role, cfg)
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
        max_transient = max(0, int(cfg.transient_max_retries))
        transient_attempt = 0

        def _route_changed() -> bool:
            if self._config_loader is None:
                return False
            fresh = self._resolve_live_config(role, log_change=False)
            return self._route_identity(role, fresh) != orig_route_id

        while True:
            op_id = f"llm-{uuid.uuid4().hex[:8]}"
            t0 = time.monotonic()
            self._client_inflight[client_fp] = self._client_inflight.get(client_fp, 0) + 1
            try:
                with runtime_heartbeat.track_inflight(
                    op_id,
                    "llm",
                    f"{role} · {label_target}",
                    scope_key=scope_key,
                    model=model,
                ):
                    raw_resp = await client.chat.completions.create(**kwargs)
                    resp = await _consume_completion_response(
                        raw_resp,
                        requested_model=model,
                        idle_timeout_seconds=float(cfg.timeout_seconds),
                    )
                latency_ms = int((time.monotonic() - t0) * 1000)
                pt, ct, tt, cached_t, reasoning_t = _extract_usage_tokens(resp)
                actual_model = str(getattr(resp, "model", "") or model)
                resp_choices = getattr(resp, "choices", None) or []
                finish_reason = (
                    getattr(resp, "finish_reason", None)
                    or (getattr(resp_choices[0], "finish_reason", None) if resp_choices else None)
                )
                self._last_finish_reason = str(finish_reason) if finish_reason else None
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
                    if _route_changed():
                        _log_to_active_job(f"🔄 [{role}] 鉴权失败后检测到 LLM 配置已更新，立即使用新配置重试！")
                        raise _ConfigReloadRetry() from exc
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
                    config_changed = await self._wait_for_quota_recovery(
                        client=client,
                        base_url=base_url,
                        model=model,
                        role=role,
                        cfg=cfg,
                        route_identity=orig_route_id,
                        trigger_exc=exc,
                    )
                    if config_changed:
                        raise _ConfigReloadRetry()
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
                    if self._config_loader is not None:
                        with watch_config_changes() as wake_ev:
                            woken = await _sleep_or_wake_on_config_change(
                                backoff,
                                wake_event=wake_ev,
                                has_changed=_route_changed,
                            )
                        if woken or _route_changed():
                            raise _ConfigReloadRetry()
                    else:
                        await _sleep_cancellable(backoff)
                    continue

                if _route_changed():
                    _log_to_active_job(f"🔄 [{role}] 请求失败后检测到 LLM 配置已更新，立即使用新配置重试！")
                    raise _ConfigReloadRetry() from exc
                raise
            finally:
                rem = max(0, self._client_inflight.get(client_fp, 1) - 1)
                if rem == 0:
                    self._client_inflight.pop(client_fp, None)
                    evicted = self._evicted_clients.pop(client_fp, None)
                    if evicted is not None:
                        self._schedule_close_client(evicted)
                else:
                    self._client_inflight[client_fp] = rem

    async def complete_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[TModel],
        *,
        model_override: str | None = None,
        reasoning_override: str | None = None,
    ) -> TModel:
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
        last_truncated = False
        last_provider_json_err = False
        force_prompt_only = False
        cfg_init = self._resolve_live_config(role, log_change=False)
        max_attempts = max(1, int(cfg_init.max_retries) + 1)
        for attempt in range(max_attempts):
            self._last_finish_reason = None
            try:
                raw_content = await self._chat_call(
                    role=role,
                    messages=messages,
                    want_json=True,
                    model=model_override,
                    reasoning_override=reasoning_override,
                    force_prompt_only=force_prompt_only,
                )
            except APIError as exc:
                if not is_provider_invalid_json_error(exc):
                    raise
                last_err = exc
                last_truncated = False
                last_provider_json_err = True
                cur_max = max(1, int(self.config.max_retries) + 1)
                if attempt >= cur_max - 1:
                    break
                cfg_now = self._resolve_live_config(role, log_change=False)
                if cfg_now.structured_mode == "auto":
                    force_prompt_only = True
                _log_to_active_job(
                    f"⚠ [{role}] 服务端 JSON 校验失败（{str(exc)[:120]}），"
                    f"{'临时切换纯 Prompt 约束并' if force_prompt_only else ''}精简重试（第 {attempt + 2}/{cur_max} 次）..."
                )
                retry_note = (
                    f"\n\n【格式纠错重试（第 {attempt + 2}/{cur_max} 次）】\n"
                    f"上一次输出因 JSON 语法错误被服务端拒绝（{str(exc)[:240]}）。\n"
                    "请大幅精简各列表描述字数（每项 1~2 句），严禁在字符串值内使用未转义的英文双引号 `\"`"
                    "（如需引号请改用中文引号「」或单引号），确保所有逗号与括号严格闭合，仅重新输出完整的合法 JSON 对象。"
                )
                messages = [
                    {"role": "system", "content": full_system},
                    {"role": "user", "content": user_prompt + retry_note},
                ]
                continue

            was_truncated = _is_truncated_finish_reason(self._last_finish_reason)
            try:
                return _validate_structured_json(
                    raw_content,
                    response_model,
                    finish_reason=self._last_finish_reason,
                    role=role,
                )
            except (ValidationError, ValueError) as exc:
                last_err = exc
                last_truncated = was_truncated
                last_provider_json_err = False
                cur_max = max(1, int(self.config.max_retries) + 1)
                if attempt >= cur_max - 1:
                    break
                if was_truncated:
                    # Truncated outputs hit the model's output token cap: do not echo the giant partial
                    # JSON back into context; instead ask for a strictly tighter valid JSON object.
                    trunc_retry_note = (
                        f"\n\n【输出截断重试（第 {attempt + 2}/{cur_max} 次）】\n"
                        "上一次输出因达到长度上限被截断，导致 JSON 不完整。"
                        "请大幅精简各列表描述字数（每项 1~2 句精炼要点），仅重新输出完整且闭合的合法 JSON 对象。"
                    )
                    messages = [
                        {"role": "system", "content": full_system},
                        {"role": "user", "content": user_prompt + trunc_retry_note},
                    ]
                else:
                    assistant_echo = raw_content if len(raw_content) <= 12000 else (raw_content[:12000] + "\n...[truncated]")
                    messages.append({"role": "assistant", "content": assistant_echo})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"上一次输出未通过 JSON Schema 校验，具体错误如下：\n{exc}\n"
                                "请修正并仅重新输出完整的合法 JSON 对象。"
                            ),
                        }
                    )
        trunc_note = " (output truncated at finish_reason=length)" if last_truncated else ""
        provider_note = " (provider rejected invalid JSON)" if last_provider_json_err else ""
        raise StructuredOutputError(
            f"[{role}] Structured output failed after {max_attempts} attempts{trunc_note}{provider_note}: {last_err}",
            truncated=last_truncated,
        )

    async def complete_code(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        expected_tag: str | None = None,
        *,
        reasoning_override: str | None = None,
    ) -> str:
        messages = [
            {"role": "system", "content": system_prompt.strip()},
            {"role": "user", "content": user_prompt},
        ]
        raw = await self._chat_call(
            role=role,
            messages=messages,
            want_json=False,
            reasoning_override=reasoning_override,
        )
        return extract_code_payload(raw, expected_tag=expected_tag)

    async def complete_vision_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path],
        response_model: type[TModel],
    ) -> TModel:
        schema_json = json.dumps(response_model.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
        content_parts: list[dict[str, object]] = [{"type": "text", "text": user_prompt}]
        for img_path in image_paths[:8]:
            if img_path.exists():
                data_url = _encode_vision_image_data_url(img_path)
                content_parts.append(
                    {"type": "image_url", "image_url": {"url": data_url}}
                )

        for _reload_round in range(12):
            cfg = self._resolve_live_config(role)
            model = cfg.model_for_role(role)
            base_url = cfg.resolve_base_url_for_role(role)
            r_key = f"{base_url}|{model}"
            if r_key in self._vision_unsupported_map:
                raise VisionUnsupportedError(self._vision_unsupported_map[r_key])
            effort = cfg.reasoning_effort_for_role(role)
            mt_key = f"{r_key}|{effort or 'auto'}"
            max_tok = min(
                cfg.max_tokens_for_role(role, effective_effort=effort),
                self._max_tokens_cap_map.get(mt_key, 10**9),
            )
            use_stream = bool(cfg.stream) and self._streaming_supported_map.get(r_key, True)
            kwargs: dict[str, Any] = {
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": f"{system_prompt.strip()}\n仅输出符合此 JSON Schema 的 JSON：\n{schema_json}",
                    },
                    {"role": "user", "content": content_parts},
                ],
                "temperature": cfg.temperature,
                "max_tokens": max_tok,
            }
            if use_stream:
                kwargs["stream"] = True
                if self._stream_options_supported_map.get(r_key, True):
                    kwargs["stream_options"] = {"include_usage": True}
            if effort and self._reasoning_param_supported.get(r_key, True):
                kwargs.update(_build_reasoning_kwargs(base_url, model, effort))
            try:
                resp = await self._execute_completion(role=role, model=model, cfg=cfg, kwargs=kwargs)
            except _ConfigReloadRetry:
                continue
            except APIStatusError as exc:
                err_low = str(exc).lower()
                if exc.status_code in (400, 422) and "stream_options" in kwargs and any(
                    tok in err_low for tok in ("stream_options", "include_usage")
                ):
                    self._stream_options_supported_map[r_key] = False
                    continue
                if exc.status_code in (400, 422) and kwargs.get("stream") and "stream" in err_low and "stream_options" not in err_low:
                    self._streaming_supported_map[r_key] = False
                    continue
                if exc.status_code in (400, 422) and "max_tokens" in err_low:
                    lower_cap = _next_lower_max_tokens(str(exc), max_tok)
                    if lower_cap is not None:
                        self._max_tokens_cap_map[mt_key] = lower_cap
                        continue
                # Never misclassify unsupported image/multimodal errors as reasoning_effort failures.
                # Cache per (base_url, model) so subsequent assets immediately fall back to DOM-only QA.
                if exc.status_code in (400, 404, 415, 422) and any(
                    tok in err_low
                    for tok in (
                        "image_url",
                        "vision",
                        "multimodal",
                        "unknown variant",
                        "image",
                        "content must be a string",
                        "expected a string",
                        "does not support",
                        "not a multimodal",
                        "invalid content type",
                        "unsupported media",
                    )
                ):
                    reason = f"模型 {model} 不支持图片多模态输入（HTTP {exc.status_code}），已自动回退为纯 DOM 几何检查"
                    self._vision_unsupported_map[r_key] = reason
                    _log_to_active_job(f"⚠ [{role}] {reason}（后续镜头将跳过视觉审图，若切换多模态模型自动恢复）")
                    raise
                if exc.status_code in (400, 422) and ("reasoning_effort" in kwargs or "extra_body" in kwargs):
                    self._reasoning_param_supported[r_key] = False
                    continue
                fail_cnt = self._vision_consecutive_errors.get(r_key, 0) + 1
                self._vision_consecutive_errors[r_key] = fail_cnt
                if fail_cnt >= 2:
                    reason = f"模型 {model} 连续 {fail_cnt} 次视觉检查调用失败（HTTP {exc.status_code}），已自动回退为纯 DOM 几何检查"
                    self._vision_unsupported_map[r_key] = reason
                    _log_to_active_job(f"⚠ [{role}] {reason}")
                raise
            except Exception as exc:
                fail_cnt = self._vision_consecutive_errors.get(r_key, 0) + 1
                self._vision_consecutive_errors[r_key] = fail_cnt
                if fail_cnt >= 2:
                    reason = f"模型 {model} 连续 {fail_cnt} 次视觉检查异常（{type(exc).__name__}），已自动回退为纯 DOM 几何检查"
                    self._vision_unsupported_map[r_key] = reason
                    _log_to_active_job(f"⚠ [{role}] {reason}")
                raise
            raw = resp.choices[0].message.content or "{}"
            resp_choices = getattr(resp, "choices", None) or []
            vision_fr = (
                getattr(resp, "finish_reason", None)
                or (getattr(resp_choices[0], "finish_reason", None) if resp_choices else None)
            )
            try:
                parsed = _validate_structured_json(
                    raw,
                    response_model,
                    finish_reason=str(vision_fr) if vision_fr else None,
                    role=role,
                )
                self._vision_consecutive_errors[r_key] = 0
                return parsed
            except (ValidationError, ValueError) as exc:
                fail_cnt = self._vision_consecutive_errors.get(r_key, 0) + 1
                self._vision_consecutive_errors[r_key] = fail_cnt
                if fail_cnt >= 2:
                    reason = f"模型 {model} 连续 {fail_cnt} 次视觉检查返回非标准 JSON，已自动回退为纯 DOM 几何检查"
                    self._vision_unsupported_map[r_key] = reason
                    _log_to_active_job(f"⚠ [{role}] {reason}")
                raise
        raise RuntimeError(f"[{role}] Vision structured call exceeded live config reload retries.")

    async def _chat_call(
        self,
        role: str,
        messages: list[dict[str, str]],
        want_json: bool,
        *,
        model: str | None = None,
        reasoning_override: str | None = None,
        force_prompt_only: bool = False,
    ) -> str:
        cur_reasoning_override = reasoning_override
        for _reload_round in range(12):
            cfg = self._resolve_live_config(role)
            eff_model = model or cfg.model_for_role(role)
            base_url = cfg.resolve_base_url_for_role(role)
            r_key = f"{base_url}|{eff_model}"
            default_json_ok = cfg.structured_mode in ("auto", "json_object")
            json_supported = self._json_object_supported_map.get(r_key, default_json_ok)
            use_json_fmt = want_json and json_supported and cfg.structured_mode != "prompt_only" and not force_prompt_only
            effort = cur_reasoning_override if cur_reasoning_override is not None else cfg.reasoning_effort_for_role(role)
            apply_reasoning = bool(effort) and self._reasoning_param_supported.get(r_key, True)
            mt_key = f"{r_key}|{effort or 'auto'}"
            max_tok = min(
                cfg.max_tokens_for_role(role, effective_effort=effort),
                self._max_tokens_cap_map.get(mt_key, 10**9),
            )

            use_stream = bool(cfg.stream) and self._streaming_supported_map.get(r_key, True)
            kwargs: dict[str, Any] = {
                "model": eff_model,
                "messages": messages,
                "temperature": cfg.temperature,
                "max_tokens": max_tok,
            }
            if use_stream:
                kwargs["stream"] = True
                if self._stream_options_supported_map.get(r_key, True):
                    kwargs["stream_options"] = {"include_usage": True}
            if use_json_fmt:
                kwargs["response_format"] = {"type": "json_object"}
            if apply_reasoning:
                kwargs.update(_build_reasoning_kwargs(base_url, eff_model, effort))

            try:
                resp = await self._execute_completion(role=role, model=eff_model, cfg=cfg, kwargs=kwargs)
                return resp.choices[0].message.content or ""
            except _ConfigReloadRetry:
                # Reset per-call overrides so the freshly loaded provider/model uses its own config cleanly.
                model = None
                cur_reasoning_override = None
                continue
            except APIStatusError as exc:
                err_low = str(exc).lower()
                if exc.status_code in (400, 422) and "stream_options" in kwargs and any(
                    tok in err_low for tok in ("stream_options", "include_usage")
                ):
                    self._stream_options_supported_map[r_key] = False
                    continue
                if exc.status_code in (400, 422) and kwargs.get("stream") and "stream" in err_low and "stream_options" not in err_low:
                    self._streaming_supported_map[r_key] = False
                    continue
                if exc.status_code in (400, 422) and "max_tokens" in err_low:
                    lower_cap = _next_lower_max_tokens(str(exc), max_tok)
                    if lower_cap is not None:
                        self._max_tokens_cap_map[mt_key] = lower_cap
                        continue
                # Graceful downgrade if a provider rejects disabling thinking ("none") or rejects reasoning_effort/thinking altogether
                if apply_reasoning and exc.status_code in (400, 422) and "response_format" not in err_low and "json_object" not in err_low:
                    if effort == "none" and any(tok in err_low for tok in ("adaptive", "cannot disable", "thinking", "must be enabled")):
                        cur_reasoning_override = "low"
                        continue
                    self._reasoning_param_supported[r_key] = False
                    cur_reasoning_override = ""
                    continue
                # Automatic graceful fallback if provider rejects response_format={"type": "json_object"}
                # (do not permanently disable json_object on per-output JSON validation errors;
                # let complete_structured handle retry + per-call prompt-only fallback cleanly)
                if (
                    use_json_fmt
                    and exc.status_code in (400, 422)
                    and cfg.structured_mode == "auto"
                    and not is_provider_invalid_json_error(exc)
                ):
                    self._json_object_supported_map[r_key] = False
                    self._json_object_supported = False
                    continue
                raise
        raise RuntimeError(f"[{role}] Chat call exceeded fallback/config-reload retry limit.")
