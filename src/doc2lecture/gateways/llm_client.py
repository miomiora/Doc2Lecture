"""OpenAI-compatible LLM client with universal structured JSON extraction and schema self-repair."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Protocol, TypeVar

from openai import APIStatusError, AsyncOpenAI
from pydantic import BaseModel, ValidationError

from doc2lecture.config import LLMConfig

TModel = TypeVar("TModel", bound=BaseModel)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:[a-zA-Z0-9_-]+)?\s*\n(.*?)```", re.DOTALL)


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
        primary_key = config.resolve_api_key_for_role("default") or "EMPTY_KEY"
        primary_url = config.resolve_base_url_for_role("default")
        self._client = AsyncOpenAI(
            api_key=primary_key,
            base_url=primary_url,
            timeout=config.timeout_seconds,
            max_retries=2,
        )
        visual_key = config.resolve_api_key_for_role("visual_coder") or "EMPTY_KEY"
        visual_url = config.resolve_base_url_for_role("visual_coder")
        if visual_key == primary_key and visual_url == primary_url:
            self._visual_client = self._client
        else:
            self._visual_client = AsyncOpenAI(
                api_key=visual_key,
                base_url=visual_url,
                timeout=config.timeout_seconds,
                max_retries=2,
            )
        self._json_object_supported: bool = config.structured_mode in ("auto", "json_object")

    def _client_for_role(self, role: str) -> AsyncOpenAI:
        return self._visual_client if self.config.is_visual_role(role) else self._client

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

    async def complete_structured(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[TModel],
    ) -> TModel:
        model = self.config.model_for_role(role)
        schema_json = json.dumps(response_model.model_json_schema(), ensure_ascii=False, indent=2)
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
        client = self._client_for_role(role)
        schema_json = json.dumps(response_model.model_json_schema(), ensure_ascii=False, indent=2)
        content_parts: list[dict[str, object]] = [{"type": "text", "text": user_prompt}]
        for img_path in image_paths[:8]:
            if img_path.exists():
                b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
                content_parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
                )

        resp = await client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": f"{system_prompt.strip()}\n仅输出符合此 JSON Schema 的 JSON：\n{schema_json}",
                },
                {"role": "user", "content": content_parts},  # type: ignore[misc]
            ],
            temperature=self.config.temperature,
            max_tokens=self.config.max_tokens,
        )
        raw = resp.choices[0].message.content or "{}"
        return response_model.model_validate_json(extract_json_payload(raw))

    async def _chat_call(
        self,
        role: str,
        model: str,
        messages: list[dict[str, str]],
        want_json: bool,
    ) -> str:
        client = self._client_for_role(role)
        use_json_fmt = want_json and self._json_object_supported and self.config.structured_mode != "prompt_only"
        try:
            kwargs: dict[str, object] = {
                "model": model,
                "messages": messages,
                "temperature": self.config.temperature,
                "max_tokens": self.config.max_tokens,
            }
            if use_json_fmt:
                kwargs["response_format"] = {"type": "json_object"}
            resp = await client.chat.completions.create(**kwargs)  # type: ignore[arg-type]
            return resp.choices[0].message.content or ""
        except APIStatusError as exc:
            if exc.status_code in (400, 422) and self.config.max_tokens > 32768 and "max_tokens" in str(exc).lower():
                self.config.max_tokens = 32768
                return await self._chat_call(role=role, model=model, messages=messages, want_json=want_json)
            # Automatic graceful fallback if provider rejects response_format={"type": "json_object"}
            if use_json_fmt and exc.status_code in (400, 422) and self.config.structured_mode == "auto":
                self._json_object_supported = False
                resp = await client.chat.completions.create(
                    model=model,
                    messages=messages,  # type: ignore[arg-type]
                    temperature=self.config.temperature,
                    max_tokens=self.config.max_tokens,
                )
                return resp.choices[0].message.content or ""
            raise
