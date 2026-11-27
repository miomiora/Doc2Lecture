"""Deterministic context adapters replacing the lossy 'Material Researcher' LLM role."""

from __future__ import annotations

from doc2lecture.schemas.stage1 import CurriculumPlan, KnowledgeMaster, ParsedBook
from doc2lecture.schemas.stage2 import (
    LessonSpec,
    MaterialPack,
    PageExcerpt,
    RelatedKnowledgePack,
)


def derive_lesson_spec(plan: CurriculumPlan, lesson_id: str) -> LessonSpec:
    """Mechanically derive LessonSpec with prev/next lesson context for smooth transitions."""
    flat_lessons = plan.iter_lessons()
    target_idx = -1
    for i, (_, _, item) in enumerate(flat_lessons):
        if item.lesson_id == lesson_id:
            target_idx = i
            break

    if target_idx < 0:
        available = ", ".join(item.lesson_id for _, _, item in flat_lessons[:15])
        raise KeyError(f"Lesson '{lesson_id}' not found in curriculum_plan.json (available: {available})")

    mod_id, ch_id, lesson = flat_lessons[target_idx]
    prev_title = flat_lessons[target_idx - 1][2].lesson_title if target_idx > 0 else None
    next_title = flat_lessons[target_idx + 1][2].lesson_title if target_idx + 1 < len(flat_lessons) else None

    return LessonSpec(
        course_id=plan.course_id,
        course_title=plan.course_title,
        module_id=mod_id,
        curriculum_chapter_id=ch_id,
        lesson_id=lesson.lesson_id,
        lesson_title=lesson.lesson_title,
        previous_lesson_title=prev_title,
        next_lesson_title=next_title,
        duration_minutes=lesson.duration_minutes,
        is_optional=lesson.is_optional,
        learning_objectives=lesson.learning_objectives,
        knowledge_points=lesson.knowledge_points,
        prerequisites=lesson.prerequisites,
        teaching_sequence=lesson.teaching_sequence,
        teaching_method=lesson.teaching_method,
        visualization_requirements=lesson.visualization_requirements,
        practical_examples=lesson.practical_examples,
        source_mapping=lesson.source_mapping,
    )


def derive_related_knowledge(spec: LessonSpec, master: KnowledgeMaster) -> RelatedKnowledgePack:
    kp_index = {kp.knowledge_id: kp for kp in master.knowledge_points}
    target_kps = [kp_index[kid] for kid in spec.knowledge_points if kid in kp_index]

    prereq_ids: set[str] = set(spec.prerequisites)
    for kp in target_kps:
        prereq_ids.update(kp.prerequisites)
    prereq_ids -= set(spec.knowledge_points)

    prereq_kps = [kp_index[kid] for kid in sorted(prereq_ids) if kid in kp_index]
    return RelatedKnowledgePack(
        lesson_id=spec.lesson_id,
        target_knowledge=target_kps,
        prerequisite_knowledge=prereq_kps,
    )


def build_material_pack(
    spec: LessonSpec,
    master: KnowledgeMaster,
    parsed_book: ParsedBook,
    max_excerpt_pages: int = 20,
) -> MaterialPack:
    kp_index = {kp.knowledge_id: kp for kp in master.knowledge_points}
    missing_ids = [kid for kid in spec.knowledge_points if kid not in kp_index]
    related = derive_related_knowledge(spec, master)

    needed_pages: set[int] = set()
    for kp in related.target_knowledge:
        needed_pages.update(kp.source.pdf_pages)
    for sm in spec.source_mapping:
        needed_pages.update(sm.pdf_pages)

    page_map = {p.pdf_page: p.text for p in parsed_book.pages}
    excerpts: list[PageExcerpt] = []
    for pno in sorted(needed_pages)[:max_excerpt_pages]:
        if pno in page_map and page_map[pno].strip():
            excerpts.append(PageExcerpt(pdf_page=pno, text=page_map[pno]))

    return MaterialPack(
        lesson_spec=spec,
        target_knowledge=related.target_knowledge,
        prerequisite_knowledge=related.prerequisite_knowledge,
        source_page_excerpts=excerpts,
        missing_knowledge_ids=missing_ids,
    )
