"""Stage 2 schemas: deterministic lesson_spec/material_pack and structured teaching script."""

from __future__ import annotations

from pydantic import BaseModel, Field

from doc2lecture.schemas.stage1 import KnowledgePoint, SourceMappingItem


class LessonSpec(BaseModel):
    """Deterministically derived from CurriculumPlan (closes upstream gap #1)."""

    course_id: str
    course_title: str
    module_id: str
    curriculum_chapter_id: str
    lesson_id: str
    lesson_title: str
    previous_lesson_title: str | None = None
    next_lesson_title: str | None = None
    previous_lesson_summary: str = ""
    next_lesson_preview: str = ""
    duration_minutes: int
    is_optional: bool = False
    learning_objectives: list[str] = Field(default_factory=list)
    knowledge_points: list[str] = Field(default_factory=list)
    prerequisites: list[str] = Field(default_factory=list)
    teaching_sequence: list[str] = Field(default_factory=list)
    teaching_method: list[str] = Field(default_factory=list)
    visualization_requirements: list[str] = Field(default_factory=list)
    practical_examples: list[str] = Field(default_factory=list)
    source_mapping: list[SourceMappingItem] = Field(default_factory=list)


class RelatedKnowledgePack(BaseModel):
    """Deterministically sliced from KnowledgeMaster (closes upstream gap #2)."""

    lesson_id: str
    target_knowledge: list[KnowledgePoint] = Field(default_factory=list)
    prerequisite_knowledge: list[KnowledgePoint] = Field(default_factory=list)


class PageExcerpt(BaseModel):
    pdf_page: int
    text: str


class MaterialPack(BaseModel):
    """Lossless material bundle assembled by code from structured KPs + raw PDF pages."""

    lesson_spec: LessonSpec
    target_knowledge: list[KnowledgePoint] = Field(default_factory=list)
    prerequisite_knowledge: list[KnowledgePoint] = Field(default_factory=list)
    source_page_excerpts: list[PageExcerpt] = Field(default_factory=list)
    missing_knowledge_ids: list[str] = Field(default_factory=list)


class ParagraphSourceRef(BaseModel):
    knowledge_id: str
    pdf_pages: list[int] = Field(default_factory=list)


class ScriptParagraph(BaseModel):
    """Unified paragraph unit using P-xxx ID across Script, Audio (Qwen3-TTS/ASR), and Storyboard."""

    paragraph_id: str  # P-001
    segment_title: str
    related_knowledge_ids: list[str] = Field(default_factory=list)
    narration: str
    teaching_purpose: str
    estimated_duration_seconds: int = 30
    source_mapping: list[ParagraphSourceRef] = Field(default_factory=list)
    visual_hint: str = ""


class LessonScript(BaseModel):
    lesson_id: str
    title: str
    version: int = 1
    paragraphs: list[ScriptParagraph] = Field(default_factory=list)

    def to_markdown(self) -> str:
        lines = [f"# {self.lesson_id}：{self.title}（v{self.version}）", ""]
        for p in self.paragraphs:
            kps = ", ".join(p.related_knowledge_ids) if p.related_knowledge_ids else "过渡/总结"
            lines.append(f"## {p.paragraph_id} {p.segment_title}")
            lines.append(f"- **关联知识点**：`{kps}`")
            lines.append(f"- **教学目的**：{p.teaching_purpose}")
            if p.visual_hint:
                lines.append(f"- **画面提示**：{p.visual_hint}")
            lines.append("")
            lines.append(p.narration.strip())
            lines.append("")
        return "\n".join(lines)


class RevisionRecord(BaseModel):
    round_index: int
    modified_paragraph_ids: list[str] = Field(default_factory=list)
    addressed_issue_ids: list[str] = Field(default_factory=list)
    summary: str = ""


class RevisionLog(BaseModel):
    lesson_id: str
    records: list[RevisionRecord] = Field(default_factory=list)
