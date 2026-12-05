"""Stage 1 schemas: PDF parsing, book structure, knowledge points, and curriculum plan."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from doc2lecture.schemas.common import Difficulty, Importance


class TocEntry(BaseModel):
    level: int
    title: str
    pdf_page: int


class SourceDocSummary(BaseModel):
    filename: str
    doc_type: Literal["pdf", "text"] = "pdf"
    start_page: int
    end_page: int
    page_count: int
    sha256: str = ""


class ParsedPage(BaseModel):
    pdf_page: int  # 1-based unified logical page index across all source files
    char_count: int
    text: str
    has_images: bool = False
    is_suspect_scan_or_garbled: bool = False
    source_file: str = ""
    source_page_label: str = ""
    figure_captions: list[str] = Field(default_factory=list)


class ParsedBook(BaseModel):
    source_filename: str
    total_pages: int
    toc: list[TocEntry] = Field(default_factory=list)
    suspect_pages: list[int] = Field(default_factory=list)
    pages: list[ParsedPage] = Field(default_factory=list)
    source_files: list[SourceDocSummary] = Field(default_factory=list)


class ChapterSection(BaseModel):
    section_id: str
    title: str
    start_pdf_page: int
    end_pdf_page: int


class ChapterInfo(BaseModel):
    chapter_id: str  # e.g., CH-001
    title: str
    summary: str = ""
    start_pdf_page: int
    end_pdf_page: int
    depends_on_chapters: list[str] = Field(default_factory=list)
    sections: list[ChapterSection] = Field(default_factory=list)
    source_file: str = ""


class BookStructure(BaseModel):
    book_title: str
    author: str = ""
    core_thread: str = ""
    total_pages: int
    unreadable_pages: list[int] = Field(default_factory=list)
    chapters: list[ChapterInfo] = Field(default_factory=list)


KnowledgeType = Literal[
    "concept",
    "theory",
    "mechanism",
    "algorithm",
    "architecture",
    "implementation",
    "case_study",
    "comparison",
    "limitation",
    "conclusion",
]


class KnowledgeSource(BaseModel):
    pdf_pages: list[int] = Field(default_factory=list)
    printed_pages: list[int] = Field(default_factory=list)
    source_section: str = ""
    evidence: str = ""


class TeachingRequirements(BaseModel):
    recommended_duration: int = 4
    visualization: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)
    must_explain: list[str] = Field(default_factory=list)


class KnowledgePoint(BaseModel):
    knowledge_id: str  # KP-CH001-001
    name: str
    chapter_id: str
    description: str
    importance: Importance = Importance.CORE
    difficulty: Difficulty = Difficulty.MEDIUM
    knowledge_type: KnowledgeType = "concept"
    prerequisites: list[str] = Field(default_factory=list)
    source: KnowledgeSource
    teaching_requirements: TeachingRequirements = Field(default_factory=TeachingRequirements)
    extraction_status: Literal["verified", "needs_verification"] = "verified"


class ChapterKnowledge(BaseModel):
    chapter_id: str
    chapter_title: str
    start_pdf_page: int
    end_pdf_page: int
    empty_reason: str = ""
    knowledge_points: list[KnowledgePoint] = Field(default_factory=list)


class KnowledgeMaster(BaseModel):
    project_id: str
    total_count: int
    knowledge_points: list[KnowledgePoint] = Field(default_factory=list)


class KnowledgeDependencyEdge(BaseModel):
    from_kp_id: str  # Prerequisite KP
    to_kp_id: str    # Dependent KP
    relation: str = "prerequisite"


class KnowledgeDependencyGraph(BaseModel):
    edges: list[KnowledgeDependencyEdge] = Field(default_factory=list)


class SourceMappingItem(BaseModel):
    knowledge_id: str
    chapter_id: str
    pdf_pages: list[int] = Field(default_factory=list)


class LessonPlanItem(BaseModel):
    lesson_id: str  # L001
    lesson_title: str
    duration_minutes: int = 10
    is_optional: bool = False
    learning_objectives: list[str] = Field(default_factory=list)
    knowledge_points: list[str] = Field(default_factory=list)
    prerequisites: list[str] = Field(default_factory=list)
    teaching_sequence: list[str] = Field(default_factory=list)
    teaching_method: list[str] = Field(default_factory=list)
    visualization_requirements: list[str] = Field(default_factory=list)
    practical_examples: list[str] = Field(default_factory=list)
    source_mapping: list[SourceMappingItem] = Field(default_factory=list)


class CurriculumChapter(BaseModel):
    chapter_id: str  # CCH-001
    chapter_title: str
    lessons: list[LessonPlanItem] = Field(default_factory=list)


class CurriculumModule(BaseModel):
    module_id: str  # MOD-001
    module_title: str
    chapters: list[CurriculumChapter] = Field(default_factory=list)


class CurriculumPlan(BaseModel):
    course_id: str
    course_title: str
    source_book: str
    design_rationale: str = ""
    modules: list[CurriculumModule] = Field(default_factory=list)

    def iter_lessons(self) -> list[tuple[str, str, LessonPlanItem]]:
        items: list[tuple[str, str, LessonPlanItem]] = []
        for mod in self.modules:
            for ch in mod.chapters:
                for lesson in ch.lessons:
                    items.append((mod.module_id, ch.chapter_id, lesson))
        return items

    def get_lesson(self, lesson_id: str) -> tuple[str, str, LessonPlanItem] | None:
        for mod_id, ch_id, lesson in self.iter_lessons():
            if lesson.lesson_id == lesson_id:
                return (mod_id, ch_id, lesson)
        return None


class CoverageTierStat(BaseModel):
    total: int
    mapped: int
    unmapped_ids: list[str] = Field(default_factory=list)
    coverage_rate: float


class CoverageReport(BaseModel):
    core: CoverageTierStat
    important: CoverageTierStat
    supplementary: CoverageTierStat
    overall: CoverageTierStat
    dag_is_acyclic: bool
    cycle_nodes: list[str] = Field(default_factory=list)
