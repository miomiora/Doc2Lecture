"""Application configuration loader with YAML + ENV override support."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


def _load_dotenv_file(dotenv_path: Path) -> None:
    """Lightweight .env loader without external side effects."""
    if not dotenv_path.exists():
        return
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _normalize_model_id(raw_model: str, base_url: str) -> str:
    """Normalize display model names (e.g. DeepSeek-V4.1-Flash-1017 -> deepseek-flash) for DeepSeek API."""
    m = raw_model.strip()
    if "deepseek.com" in base_url.lower():
        low = m.lower()
        if "flash" in low and low != "deepseek-flash":
            return "deepseek-flash"
        if ("v4-pro" in low or "v4 pro" in low or "v4_pro" in low) and low != "deepseek-v4-pro":
            return "deepseek-v4-pro"
    return m


class LLMConfig(BaseModel):
    base_url: str = "https://api.deepseek.com"
    api_key_env: str = "D2L_LLM_API_KEY"
    api_key: str | None = None
    default_model: str = "deepseek-flash"
    role_models: dict[str, str | None] = Field(default_factory=dict)
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout_seconds: float = 240.0
    max_retries: int = 2
    structured_mode: Literal["auto", "json_object", "prompt_only"] = "auto"

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        return os.environ.get(self.api_key_env, "") or os.environ.get("OPENAI_API_KEY", "")

    def resolve_base_url(self) -> str:
        return os.environ.get("D2L_LLM_BASE_URL", self.base_url)

    def model_for_role(self, role: str) -> str:
        b_url = self.resolve_base_url()
        env_override = os.environ.get(f"D2L_LLM_MODEL_{role.upper()}")
        if env_override:
            return _normalize_model_id(env_override, b_url)
        role_model = self.role_models.get(role)
        if role_model:
            return _normalize_model_id(role_model, b_url)
        return _normalize_model_id(self.default_model, b_url)


class PipelineConfig(BaseModel):
    chapter_concurrency: int = 3
    asset_concurrency: int = 3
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
    auto_start_local: bool = True
    tts_url: str = "http://127.0.0.1:8016"
    asr_url: str = "http://127.0.0.1:8012"
    audio_url: str = "http://127.0.0.1:8020"
    video_url: str = "http://127.0.0.1:8021"
    qa_url: str = "http://127.0.0.1:8022"
    render_url: str = "http://127.0.0.1:8023"
    motion_url: str = "http://127.0.0.1:8024"
    audio_data_root: str = "services_data/audio-processing/data"
    visual_render_root: str = "services_data/visual-render"
    video_production_data_root: str = "services_data/video-production/data"
    media_qa_data_root: str = "services_data/media-qa/data"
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
    _load_dotenv_file(repo_root / ".env")
    if project_dir:
        _load_dotenv_file(project_dir / ".env")

    default_yaml = repo_root / "configs" / "default_config.yaml"
    data: dict[str, Any] = {}
    if default_yaml.exists():
        data = yaml.safe_load(default_yaml.read_text(encoding="utf-8")) or {}

    if os.environ.get("D2L_LLM_MODEL"):
        data.setdefault("llm", {})["default_model"] = os.environ["D2L_LLM_MODEL"]

    if project_dir and (project_dir / "config.yaml").exists():
        proj_data = yaml.safe_load((project_dir / "config.yaml").read_text(encoding="utf-8")) or {}
        data = _deep_merge(data, proj_data)

    if explicit_config_path and explicit_config_path.exists():
        override_data = yaml.safe_load(explicit_config_path.read_text(encoding="utf-8")) or {}
        data = _deep_merge(data, override_data)

    return AppConfig.model_validate(data)
