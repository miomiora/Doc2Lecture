"""Deterministic context adapters replacing the lossy 'Material Researcher' LLM role."""

from __future__ import annotations

from pathlib import Path

from doc2lecture.schemas.stage1 import CurriculumPlan, KnowledgeMaster, LessonPlanItem, ParsedBook
from doc2lecture.schemas.stage2 import (
    LessonScript,
    LessonSpec,
    MaterialPack,
    PageExcerpt,
    RelatedKnowledgePack,
)


def _format_lesson_kp_brief(
    lesson: LessonPlanItem,
    kp_name_map: dict[str, str],
    *,
    max_items: int = 8,
) -> str:
    labels: list[str] = []
    for kid in lesson.knowledge_points[:max_items]:
        name = kp_name_map.get(kid, "")
        labels.append(f"{name}({kid})" if name else kid)
    if len(lesson.knowledge_points) > max_items:
        labels.append(f"等共{len(lesson.knowledge_points)}项")
    return "、".join(labels)


def _load_delivered_segment_outline(project_dir: Path | None, lesson_id: str, max_chars: int = 220) -> str:
    """Read finalized segment_titles of an already-written prerequisite/previous lesson if present."""
    if project_dir is None:
        return ""
    script_path = project_dir / "lessons" / lesson_id / "stage2_script" / "script_final.json"
    if not script_path.exists():
        return ""
    try:
        prev_script = LessonScript.model_validate_json(script_path.read_text(encoding="utf-8"))
        titles = [p.segment_title.strip() for p in prev_script.paragraphs if p.segment_title.strip()]
        if not titles:
            return ""
        joined = " → ".join(titles)
        if len(joined) > max_chars:
            joined = joined[: max_chars - 1].rstrip() + "…"
        return joined
    except Exception:
        return ""


def derive_lesson_spec(
    plan: CurriculumPlan,
    lesson_id: str,
    *,
    master: KnowledgeMaster | None = None,
    project_dir: Path | None = None,
) -> LessonSpec:
    """Mechanically derive LessonSpec with rich prev/next/prereq lesson context for smooth, non-repetitive transitions."""
    flat_lessons = plan.iter_lessons()
    target_idx = -1
    for i, (_, _, item) in enumerate(flat_lessons):
        if item.lesson_id == lesson_id:
            target_idx = i
            break

    if target_idx < 0:
        available = ", ".join(item.lesson_id for _, _, item in flat_lessons[:15])
        raise KeyError(f"Lesson '{lesson_id}' not found in curriculum_plan.json (available: {available})")

    kp_name_map = {kp.knowledge_id: kp.name for kp in master.knowledge_points} if master else {}
    lesson_by_id = {item.lesson_id: item for _, _, item in flat_lessons}

    mod_id, ch_id, lesson = flat_lessons[target_idx]
    prev_item = flat_lessons[target_idx - 1][2] if target_idx > 0 else None
    next_item = flat_lessons[target_idx + 1][2] if target_idx + 1 < len(flat_lessons) else None
    prev_title = prev_item.lesson_title if prev_item else None
    next_title = next_item.lesson_title if next_item else None

    prev_parts: list[str] = []
    if prev_item is not None:
        kp_brief = _format_lesson_kp_brief(prev_item, kp_name_map)
        seg_outline = _load_delivered_segment_outline(project_dir, prev_item.lesson_id)
        part = f"上一课 {prev_item.lesson_id}《{prev_item.lesson_title}》已讲：{kp_brief or '（无KP）'}"
        if seg_outline:
            part += f"；已讲段落主线：{seg_outline}"
        prev_parts.append(part)

    # Also surface explicit DAG prerequisite lessons beyond the immediately preceding lesson
    extra_prereq_briefs: list[str] = []
    for pre_id in lesson.prerequisites:
        if prev_item is not None and pre_id == prev_item.lesson_id:
            continue
        pre_les = lesson_by_id.get(pre_id)
        if pre_les is not None:
            extra_prereq_briefs.append(
                f"{pre_les.lesson_id}《{pre_les.lesson_title}》（{_format_lesson_kp_brief(pre_les, kp_name_map, max_items=4)}）"
            )
    if extra_prereq_briefs:
        prev_parts.append("其他前置已学课程：" + "；".join(extra_prereq_briefs[:4]))

    previous_lesson_summary = " | ".join(prev_parts)

    next_lesson_preview = ""
    if next_item is not None:
        nxt_brief = _format_lesson_kp_brief(next_item, kp_name_map)
        next_lesson_preview = f"下一课 {next_item.lesson_id}《{next_item.lesson_title}》将讲：{nxt_brief or '（待定）'}"

    return LessonSpec(
        course_id=plan.course_id,
        course_title=plan.course_title,
        module_id=mod_id,
        curriculum_chapter_id=ch_id,
        lesson_id=lesson.lesson_id,
        lesson_title=lesson.lesson_title,
        previous_lesson_title=prev_title,
        next_lesson_title=next_title,
        previous_lesson_summary=previous_lesson_summary,
        next_lesson_preview=next_lesson_preview,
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

    page_map = {p.pdf_page: p for p in parsed_book.pages}
    excerpts: list[PageExcerpt] = []
    for pno in sorted(needed_pages)[:max_excerpt_pages]:
        page = page_map.get(pno)
        if page is None:
            continue
        body = page.text.strip()
        if not body and not page.figure_captions:
            continue
        header_notes: list[str] = []
        if page.figure_captions:
            caps = "；".join(page.figure_captions[:4])
            header_notes.append(
                f"[原书本页配图/图表：{caps}（注意：听众看不到原书截图，口播提及该图时必须先用语言讲清结构，并在 visual_hint 要求重绘）]"
            )
        elif page.has_images:
            header_notes.append(
                "[原书本页含示意图/配图（听众看不到原书原图，严禁悬空说“如图所示/见图外层”而不作口语解释）]"
            )
        rendered_text = ("\n".join(header_notes) + "\n" + body).strip() if header_notes else page.text
        excerpts.append(PageExcerpt(pdf_page=pno, text=rendered_text))

    return MaterialPack(
        lesson_spec=spec,
        target_knowledge=related.target_knowledge,
        prerequisite_knowledge=related.prerequisite_knowledge,
        source_page_excerpts=excerpts,
        missing_knowledge_ids=missing_ids,
    )
