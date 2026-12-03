"""Stage 4 schemas: Produced visual assets, video compose report, and local media QA."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from doc2lecture.schemas.stage3 import AssetType


class ProducedAsset(BaseModel):
    asset_id: str
    scene_ids: list[str] = Field(default_factory=list)
    asset_type: AssetType = "svg"
    source_code_path: str = ""
    rendered_path: str = ""
    staged_timeline_source_type: Literal["image", "frames", "video"] = "image"
    staged_timeline_rel_path: str = ""
    width: int = 1920
    height: int = 1080
    duration_ms: int = 0
    render_status: Literal["SUCCESS", "FAILED"] = "SUCCESS"
    repair_attempts: int = 0
    error_message: str = ""


class ProductionAssetsManifest(BaseModel):
    lesson_id: str
    assets: list[ProducedAsset] = Field(default_factory=list)


class MediaQaReport(BaseModel):
    lesson_id: str
    overall_status: Literal["PASS", "WARN", "FAIL"] = "PASS"
    anomalies: list[dict[str, Any]] = Field(default_factory=list)
    warning_assessment: list[str] = Field(default_factory=list)
    raw_report: dict[str, Any] = Field(default_factory=dict)


class ExtractedFrameItem(BaseModel):
    frame_path: str
    timestamp_ms: int
    scene_id: str = ""
    frame_role: str = ""


class ExtractedFramesManifest(BaseModel):
    lesson_id: str
    frames: list[ExtractedFrameItem] = Field(default_factory=list)


class ProductionManifest(BaseModel):
    project_id: str
    lesson_id: str
    lesson_title: str
    storyboard_mode: str
    video_path: str
    srt_path: str
    video_sha256: str
    total_duration_ms: int
    scene_count: int
    asset_count: int
    qa_status: str
    unresolved_warnings: list[str] = Field(default_factory=list)
