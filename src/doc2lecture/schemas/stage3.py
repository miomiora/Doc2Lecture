"""Stage 3 schemas: Audio alignment (Qwen3-TTS/ASR), Storyboard, AssetManifest, Timeline (FFmpeg), and SRT."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class WordAlignment(BaseModel):
    word: str
    start_ms: int
    end_ms: int
    confidence: float = 1.0
    aligned: bool = True


class ParagraphAlignment(BaseModel):
    paragraph_id: str
    alignment_status: Literal["FULL", "PARTIAL", "FAILED", "SKIPPED"] = "FULL"
    words: list[WordAlignment] = Field(default_factory=list)


class AudioParagraphItem(BaseModel):
    paragraph_id: str
    narration: str = ""
    status: Literal["SUCCESS", "FAILED"] = "SUCCESS"
    audio_path: str = ""
    duration_ms: int
    start_ms: int
    end_ms: int
    gap_after_ms: int = 250
    sha256: str = ""


class AudioManifest(BaseModel):
    lesson_id: str
    voice_id: str = "teacher_01"
    combined_audio_path: str = ""
    total_duration_ms: int = 0
    paragraphs: list[AudioParagraphItem] = Field(default_factory=list)


class TranscriptVerifyReport(BaseModel):
    lesson_id: str
    transcript_recommendation: Literal["accept", "manual_review", "regenerate"] = "accept"
    term_mismatches: list[dict[str, str | int | float]] = Field(default_factory=list)
    summary: str = ""


VisualCategory = Literal[
    "title_card",
    "concept_diagram",
    "architecture",
    "flowchart",
    "sequence",
    "comparison",
    "code_walkthrough",
    "summary_card",
    "motion_clip",
]

AssetType = Literal["svg", "html_anim", "remotion_motion"]


class TransitionSpec(BaseModel):
    type: Literal["cut", "fade"] = "fade"
    duration_ms: int = 300


class SceneSpec(BaseModel):
    scene_id: str  # SCENE-001
    sequence: int  # 1-based contiguous
    paragraph_ids: list[str] = Field(default_factory=list)
    knowledge_ids: list[str] = Field(default_factory=list)
    narration: str
    audio_start_ms: int
    audio_end_ms: int
    visual_type: VisualCategory = "concept_diagram"
    visual_purpose: str
    visual_description: str
    composition: str
    on_screen_text: list[str] = Field(default_factory=list)
    asset_ids: list[str] = Field(default_factory=list)
    transition_out: TransitionSpec = Field(default_factory=TransitionSpec)

    @property
    def audio_span_ms(self) -> int:
        return self.audio_end_ms - self.audio_start_ms


class Storyboard(BaseModel):
    lesson_id: str
    mode: Literal["fast", "pro"] = "fast"
    total_audio_ms: int
    scenes: list[SceneSpec] = Field(default_factory=list)

    def to_markdown(self) -> str:
        lines = [
            f"# {self.lesson_id} 分镜脚本（模式：{self.mode}，总时长：{self.total_audio_ms / 1000:.1f}s）",
            "",
        ]
        for s in self.scenes:
            span_s = s.audio_span_ms / 1000.0
            lines.append(
                f"## {s.scene_id}（#{s.sequence} | {s.audio_start_ms}ms–{s.audio_end_ms}ms | {span_s:.1f}s | {s.visual_type}）"
            )
            lines.append(f"- **段落**：`{', '.join(s.paragraph_ids)}` | **知识点**：`{', '.join(s.knowledge_ids)}`")
            lines.append(f"- **教学目的**：{s.visual_purpose}")
            lines.append(f"- **画面描述**：{s.visual_description}")
            lines.append(f"- **构图布局**：{s.composition}")
            lines.append(f"- **屏幕文字**：{' / '.join(s.on_screen_text)}")
            lines.append(f"- **关联资产**：`{', '.join(s.asset_ids)}`")
            lines.append(f"- **旁白原文**：{s.narration}")
            lines.append("")
        return "\n".join(lines)


class AssetSpec(BaseModel):
    asset_id: str  # ASSET-001
    scene_ids: list[str] = Field(default_factory=list)
    asset_type: AssetType = "svg"
    visual_type: VisualCategory = "concept_diagram"
    title: str
    description: str
    composition: str = ""
    required_elements: list[str] = Field(default_factory=list)
    on_screen_text: list[str] = Field(default_factory=list)
    knowledge_ids: list[str] = Field(default_factory=list)
    duration_ms: int = 0
    width: int = 1920
    height: int = 1080
    motion_plan: str = ""
    remotion_style: str | None = None


class AssetManifest(BaseModel):
    lesson_id: str
    assets: list[AssetSpec] = Field(default_factory=list)


class TimelineSource(BaseModel):
    type: Literal["image", "frames", "video"]
    path: str


class TimelineScene(BaseModel):
    scene_id: str
    start_ms: int
    duration_ms: int
    source: TimelineSource
    transition_out: TransitionSpec | None = None


class TimelineAudio(BaseModel):
    path: str = "assets/narration.wav"


class TimelineSubtitles(BaseModel):
    path: str = "assets/lesson.srt"
    mode: Literal["burn", "soft"] = "burn"


class Timeline(BaseModel):
    """Exact payload consumed by local video_production FFmpeg composer."""

    lesson_id: str
    profile: str = "1080p30"
    audio: TimelineAudio = Field(default_factory=TimelineAudio)
    subtitles: TimelineSubtitles = Field(default_factory=TimelineSubtitles)
    scenes: list[TimelineScene] = Field(default_factory=list)


class SubtitleEntry(BaseModel):
    index: int
    start_ms: int
    end_ms: int
    text: str


class TimelineValidationReport(BaseModel):
    lesson_id: str
    is_valid: bool
    expected_audio_duration_ms: int
    effective_video_duration_ms: int
    drift_ms: int
    subtitle_count: int
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
