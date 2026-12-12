"""Application configuration loader with YAML + ENV override support."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import threading
from typing import Any, Literal
from urllib.parse import urlparse
import uuid

import yaml
from pydantic import BaseModel, ConfigDict, Field


# Tracks values previously loaded from .env by this module so manual edits to .env
# hot-reload cleanly without ever clobbering shell-exported or test-monkeypatched env vars.
_DOTENV_MANAGED_VALUES: dict[str, str] = {}

# Process-wide lock & monotonic generation bus for atomic settings writes and live LLM config hot-reload.
_CONFIG_LOCK = threading.RLock()
_CONFIG_GENERATION: int = 0
_CONFIG_WAITERS: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
_LLM_ENV_PREFIXES = ("D2L_LLM_", "D2L_VISUAL_LLM_")


@contextmanager
def config_write_lock() -> Iterator[None]:
    """Serialize multi-file settings writes (.env + YAML) against concurrent live config reloads."""
    with _CONFIG_LOCK:
        yield


def get_config_generation() -> int:
    with _CONFIG_LOCK:
        return _CONFIG_GENERATION


def notify_config_changed() -> int:
    """Increment config generation and immediately wake any coroutines waiting on config changes."""
    global _CONFIG_GENERATION
    with _CONFIG_LOCK:
        _CONFIG_GENERATION += 1
        gen = _CONFIG_GENERATION
        waiters = list(_CONFIG_WAITERS)
    for loop, ev in waiters:
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(ev.set)
        except Exception:
            pass
    return gen


@contextmanager
def watch_config_changes() -> Iterator[asyncio.Event]:
    """Subscribe the current asyncio loop to immediate config-change wake-ups."""
    loop = asyncio.get_running_loop()
    ev = asyncio.Event()
    entry = (loop, ev)
    with _CONFIG_LOCK:
        _CONFIG_WAITERS.add(entry)
    try:
        yield ev
    finally:
        with _CONFIG_LOCK:
            _CONFIG_WAITERS.discard(entry)


def _stat_sig(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def config_files_fingerprint(
    project_dir: Path | None = None,
    explicit_config_path: Path | None = None,
) -> tuple[Any, ...]:
    """Cheap stat + generation + LLM-env fingerprint to detect config edits without re-parsing YAML."""
    repo_root = get_repo_root()
    with _CONFIG_LOCK:
        gen = _CONFIG_GENERATION
        env_sig = tuple(
            sorted(
                (k, v)
                for k, v in os.environ.items()
                if k.startswith(_LLM_ENV_PREFIXES) or k == "OPENAI_API_KEY"
            )
        )
    return (
        gen,
        _stat_sig(repo_root / ".env"),
        _stat_sig(repo_root / "configs" / "default_config.yaml"),
        _stat_sig(project_dir / ".env") if project_dir else None,
        _stat_sig(project_dir / "config.yaml") if project_dir else None,
        _stat_sig(explicit_config_path),
        env_sig,
    )


def make_live_llm_config_loader(
    project_dir: Path | None = None,
    explicit_config_path: Path | None = None,
) -> Callable[[], LLMConfig]:
    """Return a cached callable that reloads LLMConfig only when config files, env, or generation change."""
    cache_lock = threading.Lock()
    cached_fp: list[Any] = [None]
    cached_cfg: list[LLMConfig | None] = [None]

    def _load() -> LLMConfig:
        fp = config_files_fingerprint(project_dir=project_dir, explicit_config_path=explicit_config_path)
        with cache_lock:
            if cached_cfg[0] is not None and cached_fp[0] == fp:
                return cached_cfg[0]
        with _CONFIG_LOCK:
            fresh_llm = load_app_config(
                project_dir=project_dir,
                explicit_config_path=explicit_config_path,
            ).llm
            fp_after = config_files_fingerprint(project_dir=project_dir, explicit_config_path=explicit_config_path)
        with cache_lock:
            cached_fp[0] = fp_after
            cached_cfg[0] = fresh_llm
        return fresh_llm

    return _load


def _parse_dotenv_file(dotenv_path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not dotenv_path.exists():
        return parsed
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            parsed[key] = value
    return parsed


def _load_dotenv_file(dotenv_path: Path, *, track_managed: bool = False) -> None:
    """Lightweight .env loader with safe hot-reload for keys managed by .env."""
    parsed = _parse_dotenv_file(dotenv_path)

    if track_managed:
        # If a previously .env-loaded key was removed from .env (and not externally overridden),
        # drop it from os.environ too.
        for key in list(_DOTENV_MANAGED_VALUES.keys()):
            if key not in parsed:
                prev_val = _DOTENV_MANAGED_VALUES.pop(key)
                if os.environ.get(key) == prev_val:
                    os.environ.pop(key, None)

    for key, value in parsed.items():
        if key not in os.environ:
            os.environ[key] = value
            if track_managed:
                _DOTENV_MANAGED_VALUES[key] = value
        elif track_managed and key in _DOTENV_MANAGED_VALUES and os.environ.get(key) == _DOTENV_MANAGED_VALUES[key]:
            os.environ[key] = value
            _DOTENV_MANAGED_VALUES[key] = value


def _normalize_model_id(raw_model: str, base_url: str) -> str:
    """Normalize display model names (e.g. DeepSeek-V4.1-Flash-1017 -> deepseek-flash) for DeepSeek API."""
    m = raw_model.strip()
    if "deepseek.com" in base_url.lower():
        low = m.lower()
        if "deepseek" in low and "flash" in low and low != "deepseek-flash":
            return "deepseek-flash"
        if ("v4-pro" in low or "v4 pro" in low or "v4_pro" in low) and low != "deepseek-v4-pro":
            return "deepseek-v4-pro"
    return m


def mask_secret(secret: str) -> str:
    """Mask an API key for safe display in UI/logs (e.g. sk-****8f2a)."""
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}****{s[-4:]}"


def _format_dotenv_value(value: str) -> str:
    sanitized = value.replace("\r", "").replace("\n", "").replace('"', r'\"')
    return f'"{sanitized}"'


def upsert_dotenv_file(dotenv_path: Path, updates: dict[str, str | None]) -> None:
    """Update or remove keys in .env and sync os.environ immediately (no server restart needed)."""
    with _CONFIG_LOCK:
        existing_lines = dotenv_path.read_text(encoding="utf-8").splitlines() if dotenv_path.exists() else []
        remaining = dict(updates)
        handled: set[str] = set()
        new_lines: list[str] = []

        for raw_line in existing_lines:
            stripped = raw_line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k = stripped.split("=", 1)[0].strip()
                if k in handled:
                    # Deduplicate repeated entries for updated keys
                    continue
                if k in remaining:
                    handled.add(k)
                    val = remaining.pop(k)
                    if val is None or val.strip() == "":
                        os.environ.pop(k, None)
                        _DOTENV_MANAGED_VALUES.pop(k, None)
                        continue
                    cleaned = val.strip()
                    new_lines.append(f"{k}={_format_dotenv_value(cleaned)}")
                    os.environ[k] = cleaned
                    _DOTENV_MANAGED_VALUES[k] = cleaned
                    continue
            new_lines.append(raw_line)

        for k, val in remaining.items():
            if val is None or val.strip() == "":
                os.environ.pop(k, None)
                _DOTENV_MANAGED_VALUES.pop(k, None)
                continue
            cleaned = val.strip()
            new_lines.append(f"{k}={_format_dotenv_value(cleaned)}")
            os.environ[k] = cleaned
            _DOTENV_MANAGED_VALUES[k] = cleaned

        dotenv_path.parent.mkdir(parents=True, exist_ok=True)
        dotenv_path.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")


WRITING_LLM_ROLES = {"script_writer", "curriculum_architect"}
AUXILIARY_LLM_ROLES = {"book_analyst", "curriculum_auditor", "script_auditor", "storyboard_designer"}
VISUAL_LLM_ROLES = {"visual_coder", "visual_qa"}

ReasoningEffort = Literal["auto", "none", "low", "medium", "high", "max"]

_VALID_REASONING_EFFORTS: set[str] = {"auto", "none", "low", "medium", "high", "max"}

DEFAULT_ROLE_MAX_TOKENS: dict[str, int] = {
    "book_analyst": 131072,
    "curriculum_architect": 131072,
    "curriculum_auditor": 131072,
    "script_writer": 131072,
    "script_auditor": 131072,
    "storyboard_designer": 131072,
    "visual_coder": 131072,
    "visual_qa": 131072,
}

# Runaway repetition-loop guardrail when thinking is genuinely disabled ("none").
# Non-thinking outputs carry zero hidden reasoning tokens, so 16K-64K gives 3x-5x headroom
# over normal code/JSON (~3k-9k tokens) while stopping degenerate repeat loops cleanly.
NON_THINKING_ROLE_MAX_TOKENS: dict[str, int] = {
    "book_analyst": 32768,
    "curriculum_architect": 65536,
    "curriculum_auditor": 16384,
    "script_writer": 32768,
    "script_auditor": 16384,
    "storyboard_designer": 32768,
    # Legit HTML/SVG/TSX visuals are 2k-7k tokens; anything past ~10K is already >30K chars (treated as runaway).
    "visual_coder": 10240,
    "visual_qa": 8192,
}


def _normalize_reasoning_effort(raw: str | None) -> str | None:
    val = (raw or "").strip().lower()
    if not val or val == "auto":
        return None
    if val in _VALID_REASONING_EFFORTS:
        return val
    return None


class LLMConfig(BaseModel):
    base_url: str = "https://api.deepseek.com"
    api_key_env: str = "D2L_LLM_API_KEY"
    api_key: str | None = None
    # Primary pure-text writing model (used by `script_writer` & `curriculum_architect`)
    default_model: str = "deepseek-flash"
    # Optional lightweight model for non-writing structured tasks (`book_analyst`, `curriculum_auditor`, `script_auditor`, `storyboard_designer`)
    auxiliary_model: str | None = None
    # Optional dedicated endpoint & API key for visual/video code generation (visual_coder, visual_qa)
    visual_base_url: str | None = None
    visual_api_key_env: str = "D2L_VISUAL_LLM_API_KEY"
    visual_api_key: str | None = None
    role_models: dict[str, str | None] = Field(default_factory=dict)
    # Per-role reasoning/thinking intensity ("auto" | "none" | "low" | "medium" | "high" | "max").
    # Default "none" disables hidden thinking on providers that support it (e.g. DeepSeek thinking=disabled,
    # Qwen enable_thinking=false) to save 70-80% output tokens while auto-clamping to "low" on adaptive-only models.
    reasoning_effort: ReasoningEffort = "none"
    role_reasoning_effort: dict[str, ReasoningEffort | None] = Field(default_factory=dict)
    role_max_tokens: dict[str, int | None] = Field(default_factory=dict)
    temperature: float = 0.2
    # Total model context window in tokens (32K ~ 1M+); drives Stage 1 chunk/batch budgets & safe output ceiling.
    context_window: int = 131072
    max_tokens: int = 131072
    timeout_seconds: float = 240.0
    stream: bool = True
    max_retries: int = 2
    transient_max_retries: int = 4
    quota_cooldown_initial_seconds: float = 60.0
    quota_cooldown_max_seconds: float = 900.0
    quota_max_wait_seconds: float = 28800.0
    structured_mode: Literal["auto", "json_object", "prompt_only"] = "auto"

    @staticmethod
    def is_visual_role(role: str) -> bool:
        return role in VISUAL_LLM_ROLES

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        return os.environ.get(self.api_key_env, "").strip() or os.environ.get("OPENAI_API_KEY", "").strip()

    def resolve_visual_own_api_key(self) -> str:
        if self.visual_api_key:
            return self.visual_api_key
        return os.environ.get(self.visual_api_key_env, "").strip()

    def resolve_api_key_for_role(self, role: str) -> str:
        if self.is_visual_role(role):
            own = self.resolve_visual_own_api_key()
            if own:
                return own
        return self.resolve_api_key()

    def resolve_base_url(self) -> str:
        if "base_url" not in self.model_fields_set:
            env_url = os.environ.get("D2L_LLM_BASE_URL", "").strip()
            if env_url:
                return env_url
        return self.base_url.strip()

    def resolve_visual_own_base_url(self) -> str | None:
        if self.visual_base_url and self.visual_base_url.strip():
            return self.visual_base_url.strip()
        if "visual_base_url" not in self.model_fields_set:
            env_url = os.environ.get("D2L_VISUAL_LLM_BASE_URL", "").strip()
            if env_url:
                return env_url
        return None

    def resolve_base_url_for_role(self, role: str) -> str:
        if self.is_visual_role(role):
            own = self.resolve_visual_own_base_url()
            if own:
                return own
        return self.resolve_base_url()

    def resolve_auxiliary_model(self) -> str | None:
        if self.auxiliary_model and self.auxiliary_model.strip():
            return self.auxiliary_model.strip()
        if "auxiliary_model" not in self.model_fields_set:
            env_aux = os.environ.get("D2L_LLM_AUXILIARY_MODEL", "").strip()
            if env_aux:
                return env_aux
        return None

    def model_for_role(self, role: str) -> str:
        b_url = self.resolve_base_url_for_role(role)
        role_model = (self.role_models.get(role) or "").strip()
        if role_model:
            return _normalize_model_id(role_model, b_url)
        if "role_models" not in self.model_fields_set:
            env_override = os.environ.get(f"D2L_LLM_MODEL_{role.upper()}", "").strip()
            if env_override:
                return _normalize_model_id(env_override, b_url)
        if role == "visual_qa":
            vis_coder = (self.role_models.get("visual_coder") or "").strip()
            if vis_coder:
                return _normalize_model_id(vis_coder, b_url)
        if role in AUXILIARY_LLM_ROLES:
            aux_model = self.resolve_auxiliary_model()
            if aux_model:
                return _normalize_model_id(aux_model, b_url)
        return _normalize_model_id(self.default_model, b_url)

    def reasoning_effort_for_role(self, role: str) -> str | None:
        """Resolve effective reasoning_effort for a role (None means omit parameter / provider default)."""
        explicit = self.role_reasoning_effort.get(role)
        if explicit is not None:
            return _normalize_reasoning_effort(explicit)
        if role not in self.role_reasoning_effort:
            env_role = os.environ.get(f"D2L_LLM_REASONING_EFFORT_{role.upper()}", "").strip()
            if env_role:
                return _normalize_reasoning_effort(env_role)
        if role == "visual_qa":
            vis_eff = self.role_reasoning_effort.get("visual_coder")
            if vis_eff is not None:
                return _normalize_reasoning_effort(vis_eff)
        return _normalize_reasoning_effort(self.reasoning_effort)

    def effective_output_ceiling(self) -> int:
        """Derive a safe per-request output token ceiling from `context_window`.

        Prevents 1M-context endpoints from failing with HTTP 400 when sent `max_tokens=1048576`,
        while shrinking the output cap proportionally for smaller (32K / 64K) context models.
        """
        ctx = max(16384, int(self.context_window or 131072))
        if ctx >= 131072:
            return 131072
        return max(8192, ctx // 2)

    def stage1_effective_budgets(self, pipeline: PipelineConfig) -> tuple[int, int, int, int]:
        """Return (chunk_max_chars, chunk_max_pages, batch_target_kps, hier_kp_threshold) scaled by `context_window`.

        Explicit non-default overrides set on `pipeline` are always respected.
        """
        ctx = max(16384, int(self.context_window or 131072))
        base_chars = max(8000, int(pipeline.stage1_chapter_chunk_max_chars))
        base_pages = max(5, int(pipeline.stage1_chapter_chunk_max_pages))
        base_batch = max(4, int(pipeline.stage1_batch_target_kps))
        base_hier = max(4, int(pipeline.stage1_hierarchical_kp_threshold))

        fields_set = set(getattr(pipeline, "model_fields_set", set()))
        chars_default = int(PipelineConfig.model_fields["stage1_chapter_chunk_max_chars"].default)
        pages_default = int(PipelineConfig.model_fields["stage1_chapter_chunk_max_pages"].default)
        batch_default = int(PipelineConfig.model_fields["stage1_batch_target_kps"].default)
        hier_default = int(PipelineConfig.model_fields["stage1_hierarchical_kp_threshold"].default)

        chars_is_default = ("stage1_chapter_chunk_max_chars" not in fields_set) and (base_chars == chars_default)
        pages_is_default = ("stage1_chapter_chunk_max_pages" not in fields_set) and (base_pages == pages_default)
        batch_is_default = ("stage1_batch_target_kps" not in fields_set) and (base_batch == batch_default)
        hier_is_default = ("stage1_hierarchical_kp_threshold" not in fields_set) and (base_hier == hier_default)

        if ctx <= 32768:
            eff_chars = min(base_chars, 14000) if chars_is_default else base_chars
            eff_pages = min(base_pages, 12) if pages_is_default else base_pages
            eff_batch = min(base_batch, 14) if batch_is_default else base_batch
            eff_hier = min(base_hier, 16) if hier_is_default else base_hier
        elif ctx <= 65536:
            eff_chars = min(base_chars, 20000) if chars_is_default else base_chars
            eff_pages = min(base_pages, 18) if pages_is_default else base_pages
            eff_batch = min(base_batch, 18) if batch_is_default else base_batch
            eff_hier = min(base_hier, 22) if hier_is_default else base_hier
        elif ctx <= 131072:
            eff_chars, eff_pages, eff_batch, eff_hier = base_chars, base_pages, base_batch, base_hier
        elif ctx <= 262144:
            eff_chars = max(base_chars, 56000) if chars_is_default else base_chars
            eff_pages = max(base_pages, 50) if pages_is_default else base_pages
            eff_batch = max(base_batch, 30) if batch_is_default else base_batch
            eff_hier = max(base_hier, 34) if hier_is_default else base_hier
        elif ctx <= 524288:
            eff_chars = max(base_chars, 110000) if chars_is_default else base_chars
            eff_pages = max(base_pages, 95) if pages_is_default else base_pages
            eff_batch = max(base_batch, 36) if batch_is_default else base_batch
            eff_hier = max(base_hier, 40) if hier_is_default else base_hier
        else:
            eff_chars = max(base_chars, 200000) if chars_is_default else base_chars
            eff_pages = max(base_pages, 160) if pages_is_default else base_pages
            eff_batch = max(base_batch, 40) if batch_is_default else base_batch
            eff_hier = max(base_hier, 44) if hier_is_default else base_hier

        return eff_chars, eff_pages, eff_batch, eff_hier

    def max_tokens_for_role(self, role: str, *, effective_effort: str | None = None) -> int:
        """Resolve per-role output token cap bounded by global max_tokens & context_window ceiling.

        Thinking modes keep the full safe output ceiling so hidden reasoning never truncates output;
        genuinely non-thinking ("none") calls apply `NON_THINKING_ROLE_MAX_TOKENS` to stop
        degenerate repetition loops without constraining normal code/JSON generation.
        """
        explicit_cap = self.role_max_tokens.get(role)
        if explicit_cap is not None and int(explicit_cap) > 0:
            cap = int(explicit_cap)
        else:
            cap = DEFAULT_ROLE_MAX_TOKENS.get(role, self.max_tokens)
            eff = effective_effort if effective_effort is not None else self.reasoning_effort_for_role(role)
            url_low = self.resolve_base_url_for_role(role).lower()
            mod_low = self.model_for_role(role).lower()
            # MiniMax clamps "none" -> "low" (always thinks), so only apply non-thinking cap when thinking is off.
            thinking_actually_off = (eff == "none") and ("minimax" not in url_low and "minimax" not in mod_low)
            if thinking_actually_off:
                cap = min(cap, NON_THINKING_ROLE_MAX_TOKENS.get(role, cap))
        cap = min(cap, self.effective_output_ceiling())
        if self.max_tokens > 0:
            return min(int(self.max_tokens), cap)
        return cap


TTSProvider = Literal["local", "openai_compat", "dashscope", "minimax"]
ASRProvider = Literal["local", "openai_compat", "dashscope", "disabled"]

_DEFAULT_TTS_BASE_URLS: dict[str, str] = {
    "openai_compat": "https://api.openai.com/v1",
    "dashscope": "https://dashscope.aliyuncs.com/api/v1",
    "minimax": "https://api.minimax.cn/v1",
}
_DEFAULT_TTS_MODELS: dict[str, str] = {
    "local": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
    "openai_compat": "tts-1",
    "dashscope": "qwen3-tts-flash",
    "minimax": "speech-2.8-hd",
}
_DEFAULT_TTS_VOICES: dict[str, str] = {
    "local": "teacher_01",
    "openai_compat": "alloy",
    "dashscope": "Serena",
    "minimax": "presenter_male",
}
_LOCAL_TO_DASHSCOPE_VOICE: dict[str, str] = {
    "teacher_01": "Serena",
    "teacher_female": "Vivian",
    "teacher_male": "Uncle_Fu",
    "teacher_young_male": "Dylan",
    "narrator_en": "Ryan",
}

_DEFAULT_ASR_BASE_URLS: dict[str, str] = {
    "openai_compat": "https://api.openai.com/v1",
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
}
_DEFAULT_ASR_MODELS: dict[str, str] = {
    "local": "Qwen/Qwen3-ASR-0.6B",
    "openai_compat": "whisper-1",
    "dashscope": "qwen3-asr-flash",
    "disabled": "disabled",
}


def _url_host(raw_url: str | None) -> str:
    if not raw_url:
        return ""
    try:
        return (urlparse(raw_url.strip()).netloc or "").lower()
    except Exception:
        return ""


class PipelineConfig(BaseModel):
    chapter_concurrency: int = 3
    asset_concurrency: int = 6
    stage4_llm_concurrency: int = 3
    max_stage1_repair_rounds: int = 3
    # When False (default), Stage 1 pauses right after A4 audit so the user decides whether to approve or revise.
    auto_repair_after_stage1_audit: bool = False
    max_stage2_repair_rounds: int = 3
    max_stage4_asset_repair_rounds: int = 3
    storyboard_mode: Literal["fast", "pro"] = "fast"
    enable_vision_qa: bool = False
    unified_script_audit: bool = True
    enable_deterministic_card_templates: bool = True
    stage4_cache_warmup: bool = True
    # Stage 4 repair rounds ask for SEARCH/REPLACE patches instead of full regeneration (~80% fewer output tokens).
    stage4_patch_repair: bool = True
    # Reasoning effort to escalate to on the last repair round ("none" = never re-enable thinking; e.g. "medium").
    stage4_repair_reasoning_effort: str = "none"
    # Max LLM static-SVG fallback attempts before Level-3 0-token deterministic whiteboard template (0 = template immediately).
    stage4_svg_fallback_rounds: int = 1
    default_transition_type: Literal["cut", "fade"] = "fade"
    default_transition_ms: int = 300
    max_scene_seconds_fast: float = 24.0
    max_scene_seconds_pro: float = 36.0
    # Stage 1 scalability knobs: sub-chapter chunking & hierarchical per-module planning
    stage1_chapter_chunk_max_chars: int = 28000
    stage1_chapter_chunk_max_pages: int = 25
    stage1_hierarchical_kp_threshold: int = 28
    stage1_batch_target_kps: int = 24


class TTSConfig(BaseModel):
    provider: TTSProvider = "local"
    voice_id: str = "teacher_01"
    gap_ms: int = 480
    reuse_raw: bool = True
    # Online TTS settings (used when provider != "local")
    base_url: str | None = None
    api_key_env: str = "D2L_TTS_API_KEY"
    api_key: str | None = None
    model: str | None = None
    online_voice: str | None = None
    speed: float = 1.0
    response_format: str = "wav"
    timeout_seconds: float = 120.0
    concurrency: int = 4

    def is_local(self) -> bool:
        return self.provider == "local"

    def resolve_base_url(self) -> str:
        if self.provider == "local":
            return "local"
        if self.base_url and self.base_url.strip():
            return self.base_url.strip().rstrip("/")
        if "base_url" not in self.model_fields_set:
            env_url = os.environ.get("D2L_TTS_BASE_URL", "").strip()
            if env_url:
                return env_url.rstrip("/")
        return _DEFAULT_TTS_BASE_URLS.get(self.provider, "https://api.openai.com/v1")

    def resolve_model(self) -> str:
        if self.provider == "local":
            return os.environ.get("TTS_MODEL_ID", _DEFAULT_TTS_MODELS["local"]).strip()
        if self.model and self.model.strip():
            return self.model.strip()
        if "model" not in self.model_fields_set:
            env_m = os.environ.get("D2L_TTS_MODEL", "").strip()
            if env_m:
                return env_m
        return _DEFAULT_TTS_MODELS.get(self.provider, "tts-1")

    def resolve_voice(self) -> str:
        if self.provider == "local":
            return (self.voice_id or "teacher_01").strip()
        if self.online_voice and self.online_voice.strip():
            return self.online_voice.strip()
        if "online_voice" not in self.model_fields_set:
            env_v = os.environ.get("D2L_TTS_VOICE", "").strip()
            if env_v:
                return env_v
        if self.provider == "dashscope":
            return _LOCAL_TO_DASHSCOPE_VOICE.get(self.voice_id, "Serena")
        return _DEFAULT_TTS_VOICES.get(self.provider, "alloy")

    def resolve_own_api_key(self) -> str:
        if self.api_key and self.api_key.strip():
            return self.api_key.strip()
        return os.environ.get(self.api_key_env, "").strip()

    def resolve_api_key(self, llm_cfg: LLMConfig | None = None) -> str:
        if self.provider == "local":
            return ""
        own = self.resolve_own_api_key()
        if own:
            return own
        if self.provider == "dashscope":
            ds_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
            if ds_key:
                return ds_key
        elif self.provider == "minimax":
            mm_key = os.environ.get("MINIMAX_API_KEY", "").strip()
            if mm_key:
                return mm_key
        target_host = _url_host(self.resolve_base_url())
        if llm_cfg is not None:
            llm_host = _url_host(llm_cfg.resolve_base_url())
            if target_host and llm_host and target_host == llm_host:
                llm_key = llm_cfg.resolve_api_key()
                if llm_key:
                    return llm_key
        if target_host == "api.openai.com":
            return os.environ.get("OPENAI_API_KEY", "").strip()
        return ""

    def uses_shared_llm_key(self, llm_cfg: LLMConfig | None = None) -> bool:
        if self.provider == "local" or self.resolve_own_api_key():
            return False
        return bool(self.resolve_api_key(llm_cfg))


class ASRConfig(BaseModel):
    provider: ASRProvider = "local"
    base_url: str | None = None
    api_key_env: str = "D2L_ASR_API_KEY"
    api_key: str | None = None
    model: str | None = None
    language: str | None = None
    timeout_seconds: float = 120.0

    def is_local(self) -> bool:
        return self.provider == "local"

    def is_disabled(self) -> bool:
        return self.provider == "disabled"

    def resolve_base_url(self) -> str:
        if self.provider in ("local", "disabled"):
            return self.provider
        if self.base_url and self.base_url.strip():
            return self.base_url.strip().rstrip("/")
        if "base_url" not in self.model_fields_set:
            env_url = os.environ.get("D2L_ASR_BASE_URL", "").strip()
            if env_url:
                return env_url.rstrip("/")
        return _DEFAULT_ASR_BASE_URLS.get(self.provider, "https://api.openai.com/v1")

    def resolve_model(self) -> str:
        if self.provider == "local":
            return os.environ.get("ASR_MODEL_ID", _DEFAULT_ASR_MODELS["local"]).strip()
        if self.provider == "disabled":
            return "disabled"
        if self.model and self.model.strip():
            return self.model.strip()
        if "model" not in self.model_fields_set:
            env_m = os.environ.get("D2L_ASR_MODEL", "").strip()
            if env_m:
                return env_m
        return _DEFAULT_ASR_MODELS.get(self.provider, "whisper-1")

    def resolve_own_api_key(self) -> str:
        if self.api_key and self.api_key.strip():
            return self.api_key.strip()
        return os.environ.get(self.api_key_env, "").strip()

    def resolve_api_key(
        self,
        tts_cfg: TTSConfig | None = None,
        llm_cfg: LLMConfig | None = None,
    ) -> str:
        if self.provider in ("local", "disabled"):
            return ""
        own = self.resolve_own_api_key()
        if own:
            return own
        if self.provider == "dashscope":
            ds_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
            if ds_key:
                return ds_key
            if tts_cfg is not None and tts_cfg.provider == "dashscope":
                tts_key = tts_cfg.resolve_api_key(llm_cfg)
                if tts_key:
                    return tts_key
        target_host = _url_host(self.resolve_base_url())
        if tts_cfg is not None and not tts_cfg.is_local():
            if target_host and target_host == _url_host(tts_cfg.resolve_base_url()):
                tts_key = tts_cfg.resolve_api_key(llm_cfg)
                if tts_key:
                    return tts_key
        if llm_cfg is not None:
            if target_host and target_host == _url_host(llm_cfg.resolve_base_url()):
                llm_key = llm_cfg.resolve_api_key()
                if llm_key:
                    return llm_key
        if target_host == "api.openai.com":
            return os.environ.get("OPENAI_API_KEY", "").strip()
        return ""

    def uses_shared_key(
        self,
        tts_cfg: TTSConfig | None = None,
        llm_cfg: LLMConfig | None = None,
    ) -> bool:
        if self.provider in ("local", "disabled") or self.resolve_own_api_key():
            return False
        return bool(self.resolve_api_key(tts_cfg=tts_cfg, llm_cfg=llm_cfg))


class VideoConfig(BaseModel):
    profile: str = "1080p30"
    width: int = 1920
    height: int = 1080
    fps: int = 30
    codec: str = "h264"
    subtitle_mode: Literal["burn", "soft"] = "burn"
    max_subtitle_chars_per_line: int = 24


class MediaServicesConfig(BaseModel):
    """Local in-process media runtime paths (ignores legacy port/URL keys in older project configs)."""

    model_config = ConfigDict(extra="ignore")

    fonts_dir: str = "services_data/fonts"
    motion_render_root: str = "services_data/motion-render"

    def resolve_path(self, raw_path: str) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            return p
        return (get_repo_root() / p).resolve()


class AppConfig(BaseModel):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    asr: ASRConfig = Field(default_factory=ASRConfig)
    video: VideoConfig = Field(default_factory=VideoConfig)
    media_services: MediaServicesConfig = Field(default_factory=MediaServicesConfig)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


class LLMPreset(BaseModel):
    """Saved local LLM configuration preset (stored in gitignored configs/llm_presets.local.json)."""

    id: str
    name: str
    description: str = ""
    base_url: str = "https://api.deepseek.com"
    default_model: str = "deepseek-v4-pro"
    auxiliary_model: str | None = None
    api_key: str | None = None
    visual_base_url: str | None = None
    visual_model: str | None = None
    visual_api_key: str | None = None
    reasoning_effort: ReasoningEffort = "none"
    visual_reasoning_effort: ReasoningEffort = "none"
    context_window: int = 131072
    max_tokens: int = 131072
    enable_vision_qa: bool | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize preset for API/UI consumption without ever exposing raw API keys."""
        raw_key = (self.api_key or "").strip()
        raw_vis_key = (self.visual_api_key or "").strip()
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "base_url": self.base_url,
            "default_model": self.default_model,
            "auxiliary_model": self.auxiliary_model,
            "visual_base_url": self.visual_base_url,
            "visual_model": self.visual_model,
            "reasoning_effort": self.reasoning_effort,
            "visual_reasoning_effort": self.visual_reasoning_effort,
            "context_window": self.context_window,
            "max_tokens": self.max_tokens,
            "enable_vision_qa": self.enable_vision_qa,
            "has_api_key": bool(raw_key),
            "api_key_masked": mask_secret(raw_key),
            "has_visual_api_key": bool(raw_vis_key),
            "visual_api_key_masked": mask_secret(raw_vis_key),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def matches_live_llm(self, cfg: LLMConfig) -> bool:
        """Return True if the live LLMConfig matches this preset's endpoints, models, options, and stored keys."""
        live_vis_model = (cfg.role_models.get("visual_coder") or "").strip()
        live_vis_effort = cfg.role_reasoning_effort.get("visual_coder") or cfg.reasoning_effort
        if (
            self.base_url.strip() != cfg.resolve_base_url().strip()
            or self.default_model.strip() != (cfg.default_model or "").strip()
            or (self.auxiliary_model or "").strip() != (cfg.resolve_auxiliary_model() or "").strip()
            or (self.visual_base_url or "").strip() != (cfg.resolve_visual_own_base_url() or "").strip()
            or (self.visual_model or "").strip() != live_vis_model
            or self.reasoning_effort != cfg.reasoning_effort
            or self.visual_reasoning_effort != live_vis_effort
            or int(self.context_window) != int(cfg.context_window)
        ):
            return False

        preset_key = (self.api_key or "").strip()
        if preset_key and preset_key != cfg.resolve_api_key().strip():
            return False

        preset_vis_key = (self.visual_api_key or "").strip()
        live_vis_key = cfg.resolve_visual_own_api_key().strip()
        if preset_vis_key:
            if live_vis_key != preset_vis_key:
                return False
        elif live_vis_key:
            return False
        return True


def _local_iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_llm_preset_id() -> str:
    return f"preset_{uuid.uuid4().hex[:10]}"


def get_llm_presets_path(repo_root: Path | None = None) -> Path:
    root = repo_root or get_repo_root()
    return root / "configs" / "llm_presets.local.json"


def load_llm_presets_store(repo_root: Path | None = None) -> tuple[list[LLMPreset], str | None]:
    """Load saved local LLM presets and the last applied preset ID."""
    path = get_llm_presets_path(repo_root)
    with _CONFIG_LOCK:
        if not path.exists():
            return [], None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return [], None
    if not isinstance(raw, dict):
        return [], None
    presets: list[LLMPreset] = []
    for item in raw.get("presets") or []:
        if not isinstance(item, dict):
            continue
        try:
            presets.append(LLMPreset.model_validate(item))
        except Exception:
            continue
    active_id = raw.get("active_preset_id")
    active_str = str(active_id).strip() if active_id else None
    return presets, active_str or None


def save_llm_presets_store(
    presets: list[LLMPreset],
    active_preset_id: str | None = None,
    repo_root: Path | None = None,
) -> None:
    """Persist local LLM presets atomically under _CONFIG_LOCK."""
    path = get_llm_presets_path(repo_root)
    payload = {
        "schema_version": 1,
        "updated_at": _local_iso_now(),
        "active_preset_id": active_preset_id,
        "presets": [p.model_dump() for p in presets],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    with _CONFIG_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".local.json.tmp")
        tmp_path.write_text(text, encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        os.replace(tmp_path, path)


def resolve_active_llm_preset_id(
    cfg: LLMConfig,
    presets: list[LLMPreset],
    recorded_active_id: str | None = None,
) -> str | None:
    """Return the preset ID matching the current live LLMConfig (preferring recorded_active_id)."""
    if recorded_active_id:
        for p in presets:
            if p.id == recorded_active_id and p.matches_live_llm(cfg):
                return p.id
    for p in presets:
        if p.matches_live_llm(cfg):
            return p.id
    return None


def get_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_app_config(
    project_dir: Path | None = None,
    explicit_config_path: Path | None = None,
) -> AppConfig:
    with _CONFIG_LOCK:
        return _load_app_config_unlocked(
            project_dir=project_dir,
            explicit_config_path=explicit_config_path,
        )


def _load_app_config_unlocked(
    project_dir: Path | None = None,
    explicit_config_path: Path | None = None,
) -> AppConfig:
    repo_root = get_repo_root()
    _load_dotenv_file(repo_root / ".env", track_managed=True)
    proj_env: dict[str, str] = _parse_dotenv_file(project_dir / ".env") if project_dir else {}

    def _get_env(key: str) -> str:
        if key in proj_env and proj_env[key].strip():
            return proj_env[key].strip()
        return os.environ.get(key, "").strip()

    default_yaml = repo_root / "configs" / "default_config.yaml"
    data: dict[str, Any] = {}
    if default_yaml.exists():
        data = yaml.safe_load(default_yaml.read_text(encoding="utf-8")) or {}

    if project_dir and (project_dir / "config.yaml").exists():
        proj_data = yaml.safe_load((project_dir / "config.yaml").read_text(encoding="utf-8")) or {}
        data = _deep_merge(data, proj_data)

    # Apply .env / process environment overrides consistently across global and project configs.
    llm_data = data.setdefault("llm", {})
    if _get_env("D2L_LLM_BASE_URL"):
        llm_data["base_url"] = _get_env("D2L_LLM_BASE_URL")
    if _get_env("D2L_LLM_MODEL"):
        llm_data["default_model"] = _get_env("D2L_LLM_MODEL")
    if _get_env("D2L_LLM_AUXILIARY_MODEL"):
        llm_data["auxiliary_model"] = _get_env("D2L_LLM_AUXILIARY_MODEL")
    if _get_env("D2L_VISUAL_LLM_BASE_URL"):
        llm_data["visual_base_url"] = _get_env("D2L_VISUAL_LLM_BASE_URL")
    if proj_env.get(str(llm_data.get("api_key_env") or "D2L_LLM_API_KEY"), "").strip():
        llm_data["api_key"] = proj_env[str(llm_data.get("api_key_env") or "D2L_LLM_API_KEY")].strip()
    if proj_env.get(str(llm_data.get("visual_api_key_env") or "D2L_VISUAL_LLM_API_KEY"), "").strip():
        llm_data["visual_api_key"] = proj_env[str(llm_data.get("visual_api_key_env") or "D2L_VISUAL_LLM_API_KEY")].strip()
    role_models = llm_data.setdefault("role_models", {})
    role_efforts = llm_data.setdefault("role_reasoning_effort", {})
    combined_env = {**os.environ, **proj_env}
    if _get_env("D2L_LLM_REASONING_EFFORT").lower() in _VALID_REASONING_EFFORTS:
        llm_data["reasoning_effort"] = _get_env("D2L_LLM_REASONING_EFFORT").lower()
    if _get_env("D2L_LLM_CONTEXT_WINDOW"):
        try:
            parsed_ctx = int(_get_env("D2L_LLM_CONTEXT_WINDOW"))
            if parsed_ctx >= 16384:
                llm_data["context_window"] = min(2097152, parsed_ctx)
        except ValueError:
            pass
    if _get_env("D2L_LLM_MAX_TOKENS"):
        try:
            parsed_mt = int(_get_env("D2L_LLM_MAX_TOKENS"))
            if parsed_mt >= 1024:
                llm_data["max_tokens"] = min(262144, parsed_mt)
        except ValueError:
            pass
    for env_k, env_v in combined_env.items():
        if env_k.startswith("D2L_LLM_MODEL_") and env_v.strip():
            role_name = env_k[len("D2L_LLM_MODEL_") :].lower()
            if role_name:
                role_models[role_name] = env_v.strip()
        elif env_k.startswith("D2L_LLM_REASONING_EFFORT_") and env_v.strip():
            role_name = env_k[len("D2L_LLM_REASONING_EFFORT_") :].lower()
            low_v = env_v.strip().lower()
            if role_name and low_v in _VALID_REASONING_EFFORTS:
                role_efforts[role_name] = low_v

    # Apply .env / process environment TTS & ASR overrides
    tts_data = data.setdefault("tts", {})
    if _get_env("D2L_TTS_PROVIDER") in ("local", "openai_compat", "dashscope", "minimax"):
        tts_data["provider"] = _get_env("D2L_TTS_PROVIDER")
    if _get_env("D2L_TTS_BASE_URL"):
        tts_data["base_url"] = _get_env("D2L_TTS_BASE_URL")
    if _get_env("D2L_TTS_MODEL"):
        tts_data["model"] = _get_env("D2L_TTS_MODEL")
    if _get_env("D2L_TTS_VOICE"):
        tts_data["online_voice"] = _get_env("D2L_TTS_VOICE")
    if _get_env("D2L_TTS_SPEED"):
        try:
            tts_data["speed"] = float(_get_env("D2L_TTS_SPEED"))
        except ValueError:
            pass
    if proj_env.get(str(tts_data.get("api_key_env") or "D2L_TTS_API_KEY"), "").strip():
        tts_data["api_key"] = proj_env[str(tts_data.get("api_key_env") or "D2L_TTS_API_KEY")].strip()

    asr_data = data.setdefault("asr", {})
    if _get_env("D2L_ASR_PROVIDER") in ("local", "openai_compat", "dashscope", "disabled"):
        asr_data["provider"] = _get_env("D2L_ASR_PROVIDER")
    if _get_env("D2L_ASR_BASE_URL"):
        asr_data["base_url"] = _get_env("D2L_ASR_BASE_URL")
    if _get_env("D2L_ASR_MODEL"):
        asr_data["model"] = _get_env("D2L_ASR_MODEL")
    if _get_env("D2L_ASR_LANGUAGE"):
        asr_data["language"] = _get_env("D2L_ASR_LANGUAGE")
    if proj_env.get(str(asr_data.get("api_key_env") or "D2L_ASR_API_KEY"), "").strip():
        asr_data["api_key"] = proj_env[str(asr_data.get("api_key_env") or "D2L_ASR_API_KEY")].strip()

    if explicit_config_path and explicit_config_path.exists():
        override_data = yaml.safe_load(explicit_config_path.read_text(encoding="utf-8")) or {}
        data = _deep_merge(data, override_data)

    return AppConfig.model_validate(data)
