"""Application configuration loader with YAML + ENV override support."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field


# Tracks values previously loaded from .env by this module so manual edits to .env
# hot-reload cleanly without ever clobbering shell-exported or test-monkeypatched env vars.
_DOTENV_MANAGED_VALUES: dict[str, str] = {}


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


VISUAL_LLM_ROLES = {"visual_coder", "visual_qa"}


class LLMConfig(BaseModel):
    base_url: str = "https://api.deepseek.com"
    api_key_env: str = "D2L_LLM_API_KEY"
    api_key: str | None = None
    default_model: str = "deepseek-flash"
    # Optional dedicated endpoint & API key for visual/video code generation (visual_coder, visual_qa)
    visual_base_url: str | None = None
    visual_api_key_env: str = "D2L_VISUAL_LLM_API_KEY"
    visual_api_key: str | None = None
    role_models: dict[str, str | None] = Field(default_factory=dict)
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout_seconds: float = 240.0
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

    def model_for_role(self, role: str) -> str:
        b_url = self.resolve_base_url_for_role(role)
        role_model = (self.role_models.get(role) or "").strip()
        if role_model:
            return _normalize_model_id(role_model, b_url)
        if "role_models" not in self.model_fields_set:
            env_override = os.environ.get(f"D2L_LLM_MODEL_{role.upper()}", "").strip()
            if env_override:
                return _normalize_model_id(env_override, b_url)
        if role == "visual_qa" and self.resolve_visual_own_base_url():
            vis_coder = (self.role_models.get("visual_coder") or "").strip()
            if vis_coder:
                return _normalize_model_id(vis_coder, b_url)
        return _normalize_model_id(self.default_model, b_url)


class PipelineConfig(BaseModel):
    chapter_concurrency: int = 3
    asset_concurrency: int = 6
    stage4_llm_concurrency: int = 3
    max_stage1_repair_rounds: int = 3
    max_stage2_repair_rounds: int = 3
    max_stage4_asset_repair_rounds: int = 2
    storyboard_mode: Literal["fast", "pro"] = "fast"
    enable_vision_qa: bool = False
    default_transition_type: Literal["cut", "fade"] = "fade"
    default_transition_ms: int = 300
    max_scene_seconds_fast: float = 24.0
    max_scene_seconds_pro: float = 36.0


class TTSConfig(BaseModel):
    voice_id: str = "teacher_01"
    gap_ms: int = 480
    reuse_raw: bool = True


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


def get_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_app_config(
    project_dir: Path | None = None,
    explicit_config_path: Path | None = None,
) -> AppConfig:
    repo_root = get_repo_root()
    _load_dotenv_file(repo_root / ".env", track_managed=True)
    if project_dir:
        _load_dotenv_file(project_dir / ".env", track_managed=False)

    default_yaml = repo_root / "configs" / "default_config.yaml"
    data: dict[str, Any] = {}
    if default_yaml.exists():
        data = yaml.safe_load(default_yaml.read_text(encoding="utf-8")) or {}

    if project_dir and (project_dir / "config.yaml").exists():
        proj_data = yaml.safe_load((project_dir / "config.yaml").read_text(encoding="utf-8")) or {}
        data = _deep_merge(data, proj_data)

    # Apply .env / process environment LLM overrides consistently across global and project configs.
    llm_data = data.setdefault("llm", {})
    if os.environ.get("D2L_LLM_BASE_URL", "").strip():
        llm_data["base_url"] = os.environ["D2L_LLM_BASE_URL"].strip()
    if os.environ.get("D2L_LLM_MODEL", "").strip():
        llm_data["default_model"] = os.environ["D2L_LLM_MODEL"].strip()
    if os.environ.get("D2L_VISUAL_LLM_BASE_URL", "").strip():
        llm_data["visual_base_url"] = os.environ["D2L_VISUAL_LLM_BASE_URL"].strip()
    role_models = llm_data.setdefault("role_models", {})
    for env_k, env_v in os.environ.items():
        if env_k.startswith("D2L_LLM_MODEL_") and env_v.strip():
            role_name = env_k[len("D2L_LLM_MODEL_") :].lower()
            if role_name:
                role_models[role_name] = env_v.strip()

    if explicit_config_path and explicit_config_path.exists():
        override_data = yaml.safe_load(explicit_config_path.read_text(encoding="utf-8")) or {}
        data = _deep_merge(data, override_data)

    return AppConfig.model_validate(data)
