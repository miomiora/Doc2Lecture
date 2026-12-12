"""Stage 1: Scalable Multi-Doc PDF/Text -> Per-Doc Structure -> Sub-Chapter Chunked KP Extraction -> Hierarchical Curriculum & Audit."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import shutil
from pathlib import Path
from typing import Callable

import httpx
from openai import APIError, APIStatusError, APITimeoutError
from pydantic import BaseModel, Field

from doc2lecture.compilers.pdf_parser import (
    SUPPORTED_SOURCE_EXTS,
    format_pages_slice,
    parse_source_documents,
    slice_pdf_book,
)
from doc2lecture.config import AppConfig
from doc2lecture.engine.gates import (
    GateError,
    compute_and_validate_curriculum,
    max_curriculum_lessons_for_kps,
    validate_book_structure,
    validate_chapter_knowledge,
)
from doc2lecture.engine.observability import audit_context, local_engine_fingerprint, write_project_usage_summary
from doc2lecture.engine.state import (
    ProjectStatus,
    StepRecord,
    TaskStatus,
    compute_inputs_hash,
    local_now_iso,
    mark_step_finished,
    mark_step_running,
)
from doc2lecture.gateways.llm_client import (
    FatalLLMAuthError,
    LLMGatewayProtocol,
    QuotaWaitExhaustedError,
    StructuredOutputError,
    is_provider_invalid_json_error,
)
from doc2lecture.prompts import (
    BOOK_STRUCTURE_SYSTEM,
    CHAPTER_KP_SYSTEM,
    CURRICULUM_ARCHITECT_SYSTEM,
    CURRICULUM_AUDITOR_SYSTEM,
)
from doc2lecture.schemas.common import AuditIssue, AuditReport, AuditVerdict
from doc2lecture.schemas.stage1 import (
    BookStructure,
    ChapterInfo,
    ChapterKnowledge,
    ChapterSection,
    CoverageReport,
    CurriculumChapter,
    CurriculumModule,
    CurriculumPlan,
    KnowledgeDependencyEdge,
    KnowledgeDependencyGraph,
    KnowledgeMaster,
    KnowledgePoint,
    ParsedBook,
    ParsedPage,
    SourceDocSummary,
    SourceMappingItem,
    TocEntry,
)

_HEADING_LINE_RE = re.compile(
    r"^(?:"
    r"第[一二三四五六七八九十百零\d]+[章节部篇讲]"
    r"|Chapter\s+\d+"
    r"|Part\s+[\dIVX]+"
    r"|Section\s+\d+"
    r"|Appendix\s+[A-Z\d]+"
    r"|附录\s*[A-Z\d一二三四五六七八九十]*"
    r"|\d+(?:\.\d+){0,2}\s+\S+"
    r"|#{1,3}\s+\S+"
    r")",
    re.IGNORECASE,
)
_LESSON_NUM_RE = re.compile(r"(\d+)$")
_SECTION_TRAILING_PAREN_RE = re.compile(r"\s*[\(（]([^()（）]+)[\)）]\s*$")
_SECTION_ANNOTATION_BODY_RE = re.compile(
    r"(?:"
    r"(?:图|表|实验|代码|清单|案例|框)\s*\d"
    r"|(?<![A-Za-z])(?:fig(?:ure)?|table|exp(?:eriment)?|listing)\.?\s*\d"
    r"|含实验|章首|导言|接口补充|工具参考|★"
    r"|^续\s*[:：]"
    r"|(?<!\d)\d+\.\d+(?:\.\d+)+"
    r")",
    re.IGNORECASE,
)


def _normalize_source_section(raw: str | None) -> str:
    """Strip noisy trailing figure/experiment/meta parenthetical suffixes from `source_section`.

    Preserves legitimate short acronym/translation parentheses like `8.5 SFT（监督微调）` or `3.1 检索 (RAG)`.
    """
    text = " ".join((raw or "").split()).strip()
    if not text:
        return ""
    while True:
        m = _SECTION_TRAILING_PAREN_RE.search(text)
        if not m:
            break
        body = m.group(1).strip()
        if not _SECTION_ANNOTATION_BODY_RE.search(body):
            break
        candidate = text[: m.start()].strip()
        if not candidate:
            break
        text = candidate
    return text


def _normalize_chapter_knowledge(ck: ChapterKnowledge, ch: ChapterInfo) -> tuple[int, int]:
    """Deterministically deduplicate & repair LLM KP IDs / missing page refs inside a chapter.

    Returns (dropped_exact_dups, renamed_id_count).
    """
    prefix = f"KP-{ch.chapter_id.replace('-', '')}-"
    deduped: list[KnowledgePoint] = []
    seen_content: set[tuple[str, str]] = set()
    dropped_dups = 0

    for kp in ck.knowledge_points:
        key = (kp.name.strip().lower(), kp.description.strip()[:60].lower())
        if key[0] and key in seen_content:
            dropped_dups += 1
            continue
        seen_content.add(key)
        deduped.append(kp)

    ck.knowledge_points = deduped

    # Reserve valid, unique canonical IDs already belonging to this chapter
    existing_canonical: set[str] = {
        kp.knowledge_id for kp in ck.knowledge_points if kp.knowledge_id.startswith(prefix)
    }
    seen_ids: set[str] = set()
    next_seq = 1
    renamed_count = 0

    for kp in ck.knowledge_points:
        kp.chapter_id = ch.chapter_id
        orig_id = (kp.knowledge_id or "").strip()
        if not orig_id.startswith(prefix) or orig_id in seen_ids:
            while True:
                cand = f"{prefix}{next_seq:03d}"
                next_seq += 1
                if cand not in seen_ids and cand not in existing_canonical:
                    kp.knowledge_id = cand
                    existing_canonical.add(cand)
                    renamed_count += 1
                    break
        seen_ids.add(kp.knowledge_id)
        if not kp.source.pdf_pages:
            kp.source.pdf_pages = [ch.start_pdf_page]
        else:
            # Clamp any out-of-range page numbers safely inside chapter span
            clamped = sorted({max(ch.start_pdf_page, min(ch.end_pdf_page, int(p))) for p in kp.source.pdf_pages})
            kp.source.pdf_pages = clamped or [ch.start_pdf_page]

        # Normalize noisy figure/experiment suffixes & backfill missing source_section from chapter spans
        cleaned_sec = _normalize_source_section(kp.source.source_section)
        if cleaned_sec:
            kp.source.source_section = cleaned_sec
        elif ch.sections:
            first_p = kp.source.pdf_pages[0]
            for sec in ch.sections:
                if sec.start_pdf_page <= first_p <= sec.end_pdf_page:
                    kp.source.source_section = _normalize_source_section(f"{sec.section_id} {sec.title}")
                    break

    return dropped_dups, renamed_count


def _format_compact_kp_digest(master: KnowledgeMaster) -> str:
    """Compact section-aware 1-line-per-KP representation preserving source_section and must_explain count."""
    lines: list[str] = []
    for kp in master.knowledge_points:
        imp = kp.importance.value if hasattr(kp.importance, "value") else str(kp.importance)
        diff = kp.difficulty.value if hasattr(kp.difficulty, "value") else str(kp.difficulty)
        dur = kp.teaching_requirements.recommended_duration
        pre = ",".join(kp.prerequisites) if kp.prerequisites else "-"
        pages = ",".join(str(p) for p in kp.source.pdf_pages[:4]) if kp.source.pdf_pages else "-"
        sec = _normalize_source_section(kp.source.source_section)[:36] or "-"
        desc = " ".join(kp.description.split())[:130]
        must_cnt = len(kp.teaching_requirements.must_explain)
        lines.append(
            f"{kp.knowledge_id} | {kp.chapter_id} | sec:{sec} | {imp} | {diff} | {kp.knowledge_type} | {dur}m | {kp.name} | pre:{pre} | P{pages} | must:{must_cnt} | {desc}"
        )
    return "\n".join(lines)


def _format_rich_batch_kps(kps: list[KnowledgePoint]) -> str:
    """Streamlined structured digest for a planning batch preserving section, prereqs, and must_explain without bloat."""
    items: list[dict[str, object]] = []
    for kp in kps:
        imp = kp.importance.value if hasattr(kp.importance, "value") else str(kp.importance)
        diff = kp.difficulty.value if hasattr(kp.difficulty, "value") else str(kp.difficulty)
        entry: dict[str, object] = {
            "id": kp.knowledge_id,
            "ch": kp.chapter_id,
            "sec": _normalize_source_section(kp.source.source_section)[:48],
            "name": kp.name,
            "imp": imp,
            "diff": diff,
            "type": kp.knowledge_type,
            "dur": kp.teaching_requirements.recommended_duration,
            "desc": " ".join(kp.description.split())[:160],
        }
        if kp.prerequisites:
            entry["pre"] = kp.prerequisites
        if kp.teaching_requirements.must_explain:
            entry["must"] = [" ".join(m.split())[:80] for m in kp.teaching_requirements.must_explain[:4] if m.strip()]
        items.append(entry)
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def format_curriculum_plan_for_audit(plan: CurriculumPlan) -> str:
    """Serialize CurriculumPlan compactly for LLM audit (omits redundant backfilled source_mapping & indent whitespace)."""
    payload = plan.model_dump()
    for mod in payload.get("modules") or []:
        for ch in mod.get("chapters") or []:
            for les in ch.get("lessons") or []:
                les.pop("source_mapping", None)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def build_curriculum_audit_prompt(
    master: KnowledgeMaster,
    kp_payload_text: str,
    plan: CurriculumPlan,
    coverage: CoverageReport,
    round_idx: int,
    *,
    reaudit_note: str = "",
    global_outline_note: str = "",
) -> str:
    """Build Stage 1 A4 audit prompt with static KP table FIRST so multi-round audits hit KV prefix cache."""
    cov_compact = json.dumps(coverage.model_dump(), ensure_ascii=False, separators=(",", ":"))
    plan_compact = format_curriculum_plan_for_audit(plan)
    extra_ctx = f"{global_outline_note}\n\n" if global_outline_note else ""
    return (
        f"知识点主表（共 {master.total_count} 项）：\n{kp_payload_text}\n\n"
        f"当前轮次：第 {round_idx} 轮{reaudit_note}\n"
        f"{extra_ctx}"
        f"程序实算覆盖率报告：\n{cov_compact}\n\n"
        f"待审课程规划：\n{plan_compact}"
    )


def _backfill_plan_source_mapping(plan: CurriculumPlan, master: KnowledgeMaster) -> None:
    """Deterministically populate LessonPlanItem.source_mapping from KnowledgeMaster."""
    kp_map = {kp.knowledge_id: kp for kp in master.knowledge_points}
    for _, _, lesson in plan.iter_lessons():
        if lesson.source_mapping:
            continue
        lesson.source_mapping = [
            SourceMappingItem(
                knowledge_id=kid,
                chapter_id=kp_map[kid].chapter_id,
                pdf_pages=list(kp_map[kid].source.pdf_pages),
            )
            for kid in lesson.knowledge_points
            if kid in kp_map
        ]


def _normalize_plan_prerequisites(plan: CurriculumPlan, master: KnowledgeMaster) -> None:
    """Resolve any KP IDs mistakenly placed in lesson.prerequisites into canonical lesson IDs & drop invalid refs."""
    kp_to_lesson: dict[str, str] = {}
    valid_lids: set[str] = set()
    flat = plan.iter_lessons()
    for _, _, lesson in flat:
        valid_lids.add(lesson.lesson_id)
        for kid in lesson.knowledge_points:
            kp_to_lesson.setdefault(kid, lesson.lesson_id)

    for _, _, lesson in flat:
        cleaned: list[str] = []
        for raw_pre in lesson.prerequisites:
            pre = str(raw_pre or "").strip()
            if not pre:
                continue
            target_lid = pre if pre in valid_lids else kp_to_lesson.get(pre, "")
            if target_lid and target_lid != lesson.lesson_id and target_lid not in cleaned:
                cleaned.append(target_lid)
        lesson.prerequisites = cleaned


def _validate_slice_bundle(
    project_id: str,
    slice_kps: list[KnowledgePoint],
    bundle: _ArchitectBundle,
) -> list[str]:
    """Normalize prerequisites inside a planning slice and run the local curriculum hard gate."""
    slice_master = KnowledgeMaster(
        project_id=project_id,
        total_count=len(slice_kps),
        knowledge_points=slice_kps,
    )
    _normalize_plan_prerequisites(bundle.curriculum_plan, slice_master)
    slice_kp_ids = {k.knowledge_id for k in slice_kps}
    slice_baseline = _build_baseline_kp_dependency_graph(slice_kps, slice_kp_ids)
    _, errs = compute_and_validate_curriculum(
        slice_master,
        _merge_dependency_graphs([slice_baseline, bundle.dependency_graph], slice_kp_ids),
        bundle.curriculum_plan,
    )
    return errs


class _ArchitectBundle(BaseModel):
    """Combined structured output from Curriculum Architect in a single coherent pass."""

    dependency_graph: KnowledgeDependencyGraph = Field(default_factory=KnowledgeDependencyGraph)
    curriculum_plan: CurriculumPlan


def render_curriculum_outline_md(plan: CurriculumPlan, coverage: CoverageReport) -> str:
    lines = [
        f"# {plan.course_title}（课程规划大纲）",
        "",
        f"- **原书**：{plan.source_book}",
        f"- **Core 知识点覆盖率**：{coverage.core.coverage_rate * 100:.1f}% ({coverage.core.mapped}/{coverage.core.total})",
        f"- **Important 知识点覆盖率**：{coverage.important.coverage_rate * 100:.1f}% ({coverage.important.mapped}/{coverage.important.total})",
        f"- **依赖图无环检查**：{'PASS' if coverage.dag_is_acyclic else 'FAIL'}",
        "",
    ]
    if plan.design_rationale:
        lines.extend(["## 设计说明", "", plan.design_rationale, ""])

    total_min = 0
    lesson_cnt = 0
    for mod in plan.modules:
        lines.append(f"## {mod.module_id}：{mod.module_title}")
        lines.append("")
        for ch in mod.chapters:
            lines.append(f"### {ch.chapter_id}：{ch.chapter_title}")
            for les in ch.lessons:
                total_min += les.duration_minutes
                lesson_cnt += 1
                opt = " [选修]" if les.is_optional else ""
                lines.append(
                    f"- **{les.lesson_id}** `{les.lesson_title}`（{les.duration_minutes} 分钟）{opt} — 知识点：`{', '.join(les.knowledge_points)}`"
                )
            lines.append("")
    lines.insert(3, f"- **总课时数**：{lesson_cnt} 节（预计总时长 {total_min} 分钟）")
    return "\n".join(lines)


def _uniform_subsample(items: list[str], limit: int) -> list[str]:
    if len(items) <= limit or limit <= 0:
        return items
    if limit == 1:
        return [items[0]]
    n = len(items)
    idxs = sorted({round(i * (n - 1) / float(limit - 1)) for i in range(limit)})
    return [items[i] for i in idxs]


def _extract_document_heading_samples(pages: list[ParsedPage], max_samples: int = 160) -> str:
    """Extract heading lines uniformly across ALL pages of a document (never truncating past page 135)."""
    heading_hits: list[str] = []
    fallback_snippets: list[str] = []
    for p in pages:
        if p.char_count <= 20:
            continue
        lines = [ln.strip() for ln in p.text.splitlines() if ln.strip()]
        if not lines:
            continue
        matched_on_page = False
        for ln in lines[:12]:
            if 2 <= len(ln) <= 90 and _HEADING_LINE_RE.match(ln):
                heading_hits.append(f"[Page {p.pdf_page}] {ln}")
                matched_on_page = True
        if not matched_on_page:
            snippet = " ".join(lines[:2])[:180]
            fallback_snippets.append(f"[Page {p.pdf_page}] {snippet}")

    if len(heading_hits) >= 6:
        sampled = _uniform_subsample(heading_hits, max_samples)
        return "\n\n全书均匀扫描到的章节/小节标题索引：\n" + "\n".join(sampled)
    combined = heading_hits + _uniform_subsample(fallback_snippets, max(16, max_samples - len(heading_hits)))
    if not combined:
        return ""
    return "\n\n全书均匀采样页面首行索引：\n" + "\n".join(combined[:max_samples])


def _doc_internal_toc(parsed_book: ParsedBook, doc: SourceDocSummary) -> list[TocEntry]:
    """Return TOC entries belonging strictly inside `doc`, excluding synthetic per-file root wrapper entries."""
    stem = Path(doc.filename).stem
    out: list[TocEntry] = []
    for t in parsed_book.toc:
        if not (doc.start_page <= t.pdf_page <= doc.end_page):
            continue
        if len(parsed_book.source_files) > 1 and t.level == 1 and t.pdf_page == doc.start_page and t.title == stem:
            continue
        out.append(t)
    return out


def _split_chapter_into_extraction_chunks(
    parsed_book: ParsedBook,
    ch: ChapterInfo,
    *,
    max_chars: int = 28000,
    max_pages: int = 25,
) -> list[tuple[int, int, list[ChapterSection]]]:
    """Split oversized chapters along section boundaries (or balanced page windows) for lossless KP extraction."""
    pages_by_no = {p.pdf_page: p for p in parsed_book.pages}
    ch_pages = max(1, ch.end_pdf_page - ch.start_pdf_page + 1)
    ch_chars = sum(
        min(pages_by_no[pno].char_count, 4500)
        for pno in range(ch.start_pdf_page, ch.end_pdf_page + 1)
        if pno in pages_by_no
    )
    if ch_chars <= max_chars and ch_pages <= max_pages:
        return [(ch.start_pdf_page, ch.end_pdf_page, list(ch.sections))]

    def _slice_chars(s_p: int, e_p: int) -> int:
        return sum(
            min(pages_by_no[pno].char_count, 4500)
            for pno in range(s_p, e_p + 1)
            if pno in pages_by_no
        )

    def _split_page_range(s_p: int, e_p: int, secs: list[ChapterSection]) -> list[tuple[int, int, list[ChapterSection]]]:
        total_p = e_p - s_p + 1
        total_c = _slice_chars(s_p, e_p)
        n_parts = max(
            1,
            math.ceil(total_p / float(max(1, max_pages))),
            math.ceil(total_c / float(max(2000, max_chars))),
        )
        n_parts = min(n_parts, total_p)
        if n_parts <= 1:
            return [(s_p, e_p, secs)]
        # Partition [s_p..e_p] into n_parts balanced by char count
        target_c = total_c / float(n_parts)
        chunks: list[tuple[int, int, list[ChapterSection]]] = []
        cur_s = s_p
        acc_c = 0
        for pno in range(s_p, e_p + 1):
            acc_c += min(pages_by_no[pno].char_count, 4500) if pno in pages_by_no else 0
            rem_pages = e_p - pno
            rem_chunks = n_parts - len(chunks) - 1
            if rem_chunks > 0 and (
                (acc_c >= target_c and pno >= cur_s)
                or (pno - cur_s + 1 >= max_pages)
                or (rem_pages == rem_chunks)
            ):
                rel_secs = [sc for sc in secs if not (sc.end_pdf_page < cur_s or sc.start_pdf_page > pno)]
                chunks.append((cur_s, pno, rel_secs))
                cur_s = pno + 1
                acc_c = 0
        if cur_s <= e_p:
            rel_secs = [sc for sc in secs if not (sc.end_pdf_page < cur_s or sc.start_pdf_page > e_p)]
            chunks.append((cur_s, e_p, rel_secs))
        return chunks

    if not ch.sections:
        return _split_page_range(ch.start_pdf_page, ch.end_pdf_page, [])

    # Build ordered non-overlapping section spans covering [ch.start_pdf_page, ch.end_pdf_page]
    sorted_secs = sorted(
        [
            ChapterSection(
                section_id=s.section_id,
                title=s.title,
                start_pdf_page=max(ch.start_pdf_page, min(ch.end_pdf_page, s.start_pdf_page)),
                end_pdf_page=max(ch.start_pdf_page, min(ch.end_pdf_page, s.end_pdf_page)),
            )
            for s in ch.sections
        ],
        key=lambda s: (s.start_pdf_page, s.end_pdf_page),
    )

    chunks: list[tuple[int, int, list[ChapterSection]]] = []
    cur_start = ch.start_pdf_page
    cur_end = ch.start_pdf_page - 1
    cur_secs: list[ChapterSection] = []

    for sec in sorted_secs:
        cand_start = cur_start if cur_secs else min(cur_start, sec.start_pdf_page)
        cand_end = max(cur_end, sec.end_pdf_page)
        cand_pages = cand_end - cand_start + 1
        cand_chars = _slice_chars(cand_start, cand_end)
        if cur_secs and (cand_chars > max_chars or cand_pages > max_pages):
            chunks.extend(_split_page_range(cur_start, cur_end, cur_secs))
            # Start next chunk strictly after cur_end unless section starts on cur_end
            cur_start = max(cur_end + 1, sec.start_pdf_page) if sec.end_pdf_page > cur_end else sec.start_pdf_page
            cur_end = max(cur_start, sec.end_pdf_page)
            cur_secs = [sec]
        else:
            cur_start = cand_start
            cur_end = cand_end
            cur_secs.append(sec)

    if cur_secs:
        final_end = max(cur_end, ch.end_pdf_page)
        chunks.extend(_split_page_range(cur_start, final_end, cur_secs))

    return chunks or [(ch.start_pdf_page, ch.end_pdf_page, list(ch.sections))]


def _section_group_key(kp: KnowledgePoint) -> str:
    sec = (kp.source.source_section or "").strip()
    if not sec:
        return ""
    m = re.match(r"^(\d+(?:\.\d+)?)", sec)
    return m.group(1) if m else sec[:16]


def _group_chapters_into_planning_batches(
    chapter_kps: list[ChapterKnowledge],
    *,
    target_kps: int = 40,
) -> list[tuple[str, list[str], list[KnowledgePoint]]]:
    """Group chapters (and split mega-chapters along section boundaries) into ~25-55 KP planning batches.

    Returns list of (batch_label, chapter_ids, kps).
    """
    max_single_batch = max(target_kps, int(target_kps * 1.35))
    batches: list[tuple[str, list[str], list[KnowledgePoint]]] = []

    buf_ch_ids: list[str] = []
    buf_titles: list[str] = []
    buf_kps: list[KnowledgePoint] = []

    def _flush() -> None:
        nonlocal buf_ch_ids, buf_titles, buf_kps
        if buf_kps:
            label = " + ".join(buf_titles[:3]) + ("..." if len(buf_titles) > 3 else "")
            batches.append((label, list(buf_ch_ids), list(buf_kps)))
            buf_ch_ids, buf_titles, buf_kps = [], [], []

    for ck in chapter_kps:
        kps = list(ck.knowledge_points)
        if not kps:
            continue
        if len(kps) > max_single_batch:
            _flush()
            # Split oversized chapter cleanly along source_section groups
            sec_groups: list[list[KnowledgePoint]] = []
            cur_key: str | None = None
            cur_grp: list[KnowledgePoint] = []
            for kp in kps:
                sk = _section_group_key(kp)
                if cur_grp and sk and cur_key and sk != cur_key:
                    sec_groups.append(cur_grp)
                    cur_grp = [kp]
                    cur_key = sk
                else:
                    cur_grp.append(kp)
                    if sk:
                        cur_key = sk
            if cur_grp:
                sec_groups.append(cur_grp)

            sub_buf: list[KnowledgePoint] = []
            part_no = 1
            for grp in sec_groups:
                if sub_buf and len(sub_buf) + len(grp) > target_kps:
                    batches.append((f"{ck.chapter_id} {ck.chapter_title} (Part {part_no})", [ck.chapter_id], sub_buf))
                    part_no += 1
                    sub_buf = list(grp)
                else:
                    sub_buf.extend(grp)
            if sub_buf:
                # If still oversized (e.g. missing section labels), split evenly
                if len(sub_buf) > max_single_batch:
                    n_splits = math.ceil(len(sub_buf) / float(target_kps))
                    chunk_sz = math.ceil(len(sub_buf) / float(n_splits))
                    for i in range(0, len(sub_buf), chunk_sz):
                        batches.append(
                            (
                                f"{ck.chapter_id} {ck.chapter_title} (Part {part_no})",
                                [ck.chapter_id],
                                sub_buf[i : i + chunk_sz],
                            )
                        )
                        part_no += 1
                else:
                    batches.append((f"{ck.chapter_id} {ck.chapter_title} (Part {part_no})", [ck.chapter_id], sub_buf))
            continue

        if buf_kps and len(buf_kps) + len(kps) > max_single_batch:
            _flush()
        buf_ch_ids.append(ck.chapter_id)
        buf_titles.append(f"{ck.chapter_id} {ck.chapter_title}")
        buf_kps.extend(kps)

    _flush()
    return batches


def _next_lesson_number(plan: CurriculumPlan) -> int:
    max_num = 0
    for _, _, les in plan.iter_lessons():
        m = _LESSON_NUM_RE.search(les.lesson_id or "")
        if m:
            max_num = max(max_num, int(m.group(1)))
    return max_num + 1


def _renumber_modules_and_lessons(
    modules: list[CurriculumModule],
    *,
    start_mod_num: int = 1,
    start_lesson_num: int = 1,
) -> tuple[list[CurriculumModule], dict[str, str]]:
    """Assign clean sequential Mxx / Lxxx IDs to newly planned modules and return old->new lesson ID map."""
    lid_map: dict[str, str] = {}
    mod_idx = start_mod_num
    les_idx = start_lesson_num
    out_mods: list[CurriculumModule] = []

    for mod in modules:
        m_copy = mod.model_copy(deep=True)
        m_copy.module_id = f"M{mod_idx:02d}"
        mod_idx += 1
        for ch in m_copy.chapters:
            for les in ch.lessons:
                old_id = les.lesson_id
                new_id = f"L{les_idx:03d}"
                les_idx += 1
                lid_map[old_id] = new_id
                les.lesson_id = new_id
        out_mods.append(m_copy)

    for mod in out_mods:
        for ch in mod.chapters:
            for les in ch.lessons:
                les.prerequisites = [lid_map.get(p, p) for p in les.prerequisites]

    return out_mods, lid_map


_PART_TAG_RE = re.compile(r"[（(]\s*Part\s*\d+(?:\s*/\s*\d+)?\s*[）)]", re.IGNORECASE)


def _deduplicate_plan_chapter_metadata(plan: CurriculumPlan) -> None:
    """Ensure split chapters across modules have unique chapter_ids and consistent Part numbering."""
    groups: dict[str, list[CurriculumChapter]] = {}
    for mod in plan.modules:
        for ch in mod.chapters:
            cid = (ch.chapter_id or "").strip()
            if cid:
                groups.setdefault(cid, []).append(ch)
    for cid, chs in groups.items():
        if len(chs) <= 1:
            continue
        total = len(chs)
        for idx, ch in enumerate(chs, start=1):
            ch.chapter_id = f"{cid}-P{idx}"
            if ch.chapter_title and _PART_TAG_RE.search(ch.chapter_title):
                ch.chapter_title = _PART_TAG_RE.sub(f"(Part {idx}/{total})", ch.chapter_title, count=1)


def _merge_dependency_graphs(
    graphs: list[KnowledgeDependencyGraph],
    valid_kp_ids: set[str],
) -> KnowledgeDependencyGraph:
    seen: set[tuple[str, str]] = set()
    edges: list[KnowledgeDependencyEdge] = []
    for g in graphs:
        for e in g.edges:
            if e.from_kp_id == e.to_kp_id:
                continue
            if e.from_kp_id not in valid_kp_ids or e.to_kp_id not in valid_kp_ids:
                continue
            key = (e.from_kp_id, e.to_kp_id)
            if key not in seen:
                seen.add(key)
                edges.append(e)
    return KnowledgeDependencyGraph(edges=edges)


def _build_baseline_kp_dependency_graph(
    all_kps: list[KnowledgePoint],
    valid_kp_ids: set[str],
) -> KnowledgeDependencyGraph:
    """Deterministically seed cycle-free baseline DAG edges from A2-extracted `kp.prerequisites`.

    Forward chronological edges (earlier KP -> later KP) are inserted before backward edges so a noisy
    backward prerequisite never displaces valid sequential dependencies.
    """
    kp_order = {kp.knowledge_id: idx for idx, kp in enumerate(all_kps)}
    adj: dict[str, set[str]] = {}
    edges: list[KnowledgeDependencyEdge] = []
    seen: set[tuple[str, str]] = set()

    def _can_reach(src: str, target: str) -> bool:
        stack = [src]
        visited: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur == target:
                return True
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(adj.get(cur, ()))
        return False

    forward_pairs: list[tuple[str, str]] = []
    backward_pairs: list[tuple[str, str]] = []
    for kp in all_kps:
        to_id = kp.knowledge_id
        if to_id not in valid_kp_ids:
            continue
        to_pos = kp_order.get(to_id, 0)
        for raw_pre in kp.prerequisites:
            from_id = str(raw_pre or "").strip()
            if not from_id or from_id == to_id or from_id not in valid_kp_ids:
                continue
            if kp_order.get(from_id, 0) < to_pos:
                forward_pairs.append((from_id, to_id))
            else:
                backward_pairs.append((from_id, to_id))

    for from_id, to_id in (*forward_pairs, *backward_pairs):
        key = (from_id, to_id)
        if key in seen:
            continue
        if _can_reach(to_id, from_id):
            continue
        seen.add(key)
        adj.setdefault(from_id, set()).add(to_id)
        edges.append(KnowledgeDependencyEdge(from_kp_id=from_id, to_kp_id=to_id, relation="prerequisite"))
    return KnowledgeDependencyGraph(edges=edges)


def _split_kps_along_section_boundary(kps: list[KnowledgePoint]) -> tuple[list[KnowledgePoint], list[KnowledgePoint]]:
    """Split a KP list into two balanced halves, preferring chapter or source_section boundaries near midpoint."""
    n = len(kps)
    mid = n // 2
    lo = max(2, int(n * 0.28))
    hi = min(n - 2, int(n * 0.72))
    if lo > hi:
        return kps[:mid], kps[mid:]

    best_chapter_split: int | None = None
    best_chapter_dist = n
    best_section_split: int | None = None
    best_section_dist = n

    for idx in range(lo, hi + 1):
        prev_kp = kps[idx - 1]
        cur_kp = kps[idx]
        dist = abs(idx - mid)
        if prev_kp.chapter_id != cur_kp.chapter_id and dist < best_chapter_dist:
            best_chapter_split = idx
            best_chapter_dist = dist
        else:
            prev_sec = _section_group_key(prev_kp)
            cur_sec = _section_group_key(cur_kp)
            if prev_sec and cur_sec and prev_sec != cur_sec and dist < best_section_dist:
                best_section_split = idx
                best_section_dist = dist

    split_at = best_chapter_split if best_chapter_split is not None else (
        best_section_split if best_section_split is not None else mid
    )
    return kps[:split_at], kps[split_at:]


def _is_splittable_a3_error(exc: BaseException) -> bool:
    """Return True if an A3 LLM failure is caused by oversized JSON/context/truncation and can be bisected."""
    if isinstance(exc, (FatalLLMAuthError, QuotaWaitExhaustedError, asyncio.CancelledError, GateError)):
        return False
    if isinstance(exc, (StructuredOutputError, APITimeoutError, httpx.TimeoutException)):
        return True
    if is_provider_invalid_json_error(exc):
        return True
    msg_low = str(exc).lower()
    if isinstance(exc, APIStatusError) and exc.status_code in (400, 413, 422):
        return any(
            tok in msg_low
            for tok in (
                "context length",
                "maximum context",
                "too long",
                "too large",
                "token limit",
                "max_tokens",
                "payload",
                "input length",
                "prompt is too long",
            )
        )
    if isinstance(exc, APIError) and any(
        tok in msg_low
        for tok in (
            "valid json",
            "invalid json",
            "expecting ',' delimiter",
            "unterminated string",
            "context length",
            "too long",
            "too large",
            "max_tokens",
            "token limit",
        )
    ):
        return True
    if isinstance(exc, RuntimeError) and (
        "structured output failed" in msg_low or "finish_reason=length" in msg_low or "json" in msg_low
    ):
        return True
    return False


def _is_output_capacity_bisect_error(exc: BaseException) -> bool:
    """Return True when bisection was triggered by JSON/output/context capacity rather than a transient timeout."""
    if isinstance(exc, (APITimeoutError, httpx.TimeoutException)):
        return False
    if isinstance(exc, StructuredOutputError) or is_provider_invalid_json_error(exc):
        return True
    msg_low = str(exc).lower()
    return any(
        tok in msg_low
        for tok in (
            "json",
            "finish_reason=length",
            "delimiter",
            "unterminated",
            "context length",
            "max_tokens",
            "token limit",
        )
    )


def _a3_batch_cache_sig(
    b_kps: list[KnowledgePoint],
    *,
    prior_lessons_tail: list[str],
    repair_feedback: str,
) -> str:
    payload = {
        "kps": [
            (
                kp.knowledge_id,
                kp.chapter_id,
                kp.source.source_section,
                kp.name,
                kp.importance.value if hasattr(kp.importance, "value") else str(kp.importance),
                kp.difficulty.value if hasattr(kp.difficulty, "value") else str(kp.difficulty),
                kp.description[:160],
                kp.prerequisites,
            )
            for kp in b_kps
        ],
        "prior_lessons": prior_lessons_tail,
        "feedback": repair_feedback,
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()[:20]


def _format_lesson_outline_lines(plan: CurriculumPlan) -> list[str]:
    lines: list[str] = []
    for mod_id, _, les in plan.iter_lessons():
        kps_brief = ",".join(les.knowledge_points[:5])
        if len(les.knowledge_points) > 5:
            kps_brief += f"...({len(les.knowledge_points)})"
        lines.append(f"{mod_id}/{les.lesson_id} 《{les.lesson_title}》 ({les.duration_minutes}m | {kps_brief})")
    return lines


def _merge_audit_reports(project_id: str, round_idx: int, reports: list[AuditReport]) -> AuditReport:
    if len(reports) == 1:
        rep = reports[0].model_copy(deep=True)
        rep.stage = "stage1_curriculum"
        rep.target_id = project_id
        rep.round_index = round_idx
        return rep

    combined_issues: list[AuditIssue] = []
    summaries: list[str] = []
    idx = 1
    for r in reports:
        if r.summary:
            summaries.append(r.summary)
        for iss in r.issues:
            c = iss.model_copy(deep=True)
            c.issue_id = f"AUDIT-{round_idx}-{idx}"
            idx += 1
            combined_issues.append(c)

    merged = AuditReport(
        stage="stage1_curriculum",
        target_id=project_id,
        round_index=round_idx,
        verdict=AuditVerdict.PASS,
        summary=" | ".join(summaries)[:600] or "分模块联合审计完成。",
        issues=combined_issues,
    )
    if merged.blocking_issues:
        merged.verdict = AuditVerdict.NEEDS_REVISION
    return merged


async def run_stage1_curriculum_audit(
    *,
    project_id: str,
    llm: OpenAICompatClient,
    master: KnowledgeMaster,
    plan: CurriculumPlan,
    coverage: CoverageReport,
    round_idx: int,
    kp_payload_text: str | None = None,
    reaudit_note: str = "",
    partition_threshold: int = 50,
    max_lessons_per_group: int = 35,
) -> AuditReport:
    """Run independent A4 curriculum audit, auto-partitioning large plans by module group."""
    all_lessons_flat = plan.iter_lessons()
    if len(all_lessons_flat) <= partition_threshold:
        kp_text = (
            kp_payload_text
            if kp_payload_text is not None
            else (
                _format_compact_kp_digest(master)
                if master.total_count > 30
                else json.dumps(master.model_dump(), ensure_ascii=False, separators=(",", ":"))
            )
        )
        audit_prompt = build_curriculum_audit_prompt(
            master=master,
            kp_payload_text=kp_text,
            plan=plan,
            coverage=coverage,
            round_idx=round_idx,
            reaudit_note=reaudit_note,
        )
        audit = await llm.complete_structured(
            role="curriculum_auditor",
            system_prompt=CURRICULUM_AUDITOR_SYSTEM,
            user_prompt=audit_prompt,
            response_model=AuditReport,
        )
        audit.stage = "stage1_curriculum"
        audit.target_id = project_id
        audit.round_index = round_idx
        return audit

    mod_groups: list[list[CurriculumModule]] = []
    cur_grp: list[CurriculumModule] = []
    cur_cnt = 0
    for mod in plan.modules:
        m_cnt = sum(len(c.lessons) for c in mod.chapters)
        if cur_grp and cur_cnt + m_cnt > max_lessons_per_group:
            mod_groups.append(cur_grp)
            cur_grp = [mod]
            cur_cnt = m_cnt
        else:
            cur_grp.append(mod)
            cur_cnt += m_cnt
    if cur_grp:
        mod_groups.append(cur_grp)

    kp_by_id = {kp.knowledge_id: kp for kp in master.knowledge_points}
    all_plan_cids = {
        ch.chapter_id for mod in plan.modules for ch in mod.chapters if ch.chapter_id
    } | {
        kp_by_id[kid].chapter_id
        for _, _, les in all_lessons_flat
        for kid in les.knowledge_points
        if kid in kp_by_id
    }

    global_mod_lines: list[str] = []
    for mod in plan.modules:
        mod_lids = [les.lesson_id for ch in mod.chapters for les in ch.lessons]
        mod_cids = list(dict.fromkeys(ch.chapter_id for ch in mod.chapters if ch.chapter_id))
        span = f"{mod_lids[0]}~{mod_lids[-1]}" if mod_lids else "空"
        global_mod_lines.append(f"- {mod.module_id}《{mod.module_title}》({','.join(mod_cids)} | {span}, {len(mod_lids)}课)")
    global_outline_header = (
        "全书完整模块目录总览（仅供参考，避免跨分片误判缺失；本次仅需审查下方待审分片内的模块）：\n"
        + "\n".join(global_mod_lines)
    )

    def _scope_coverage_for_group(g_idx: int, g_cids: set[str]) -> CoverageReport:
        scoped = coverage.model_copy(deep=True)

        def _keep(kid: str) -> bool:
            kp = kp_by_id.get(kid)
            cid = kp.chapter_id if kp else ""
            if cid in g_cids:
                return True
            return g_idx == 0 and (not cid or cid not in all_plan_cids)

        for tier in (scoped.core, scoped.important, scoped.supplementary, scoped.overall):
            tier.unmapped_ids = [kid for kid in tier.unmapped_ids if _keep(kid)]
        return scoped

    async def _audit_group(g_idx: int, grp_mods: list[CurriculumModule]) -> AuditReport:
        sub_plan = CurriculumPlan(
            course_id=plan.course_id,
            course_title=plan.course_title,
            source_book=plan.source_book,
            modules=grp_mods,
        )
        sub_kp_ids = {
            kid for _, _, les in sub_plan.iter_lessons() for kid in les.knowledge_points
        }
        sub_kps = [kp_by_id[kid] for kid in sorted(sub_kp_ids) if kid in kp_by_id]
        g_cids = {ch.chapter_id for m in grp_mods for ch in m.chapters if ch.chapter_id} | {
            kp.chapter_id for kp in sub_kps
        }
        sub_master = KnowledgeMaster(
            project_id=project_id,
            total_count=len(sub_kps),
            knowledge_points=sub_kps,
        )
        grp_mod_ids = ", ".join(m.module_id for m in grp_mods)
        sub_prompt = build_curriculum_audit_prompt(
            master=sub_master,
            kp_payload_text=_format_compact_kp_digest(sub_master),
            plan=sub_plan,
            coverage=_scope_coverage_for_group(g_idx, g_cids),
            round_idx=round_idx,
            reaudit_note=reaudit_note,
            global_outline_note=(
                f"{global_outline_header}\n"
                f"当前分片范围：第 {g_idx + 1}/{len(mod_groups)} 组（仅审 {grp_mod_ids}）"
            ),
        )
        return await llm.complete_structured(
            role="curriculum_auditor",
            system_prompt=CURRICULUM_AUDITOR_SYSTEM,
            user_prompt=sub_prompt,
            response_model=AuditReport,
        )

    grp_audits = list(await asyncio.gather(*[_audit_group(idx, g) for idx, g in enumerate(mod_groups)]))
    return _merge_audit_reports(project_id, round_idx, grp_audits)


def _chapter_content_sig(parsed_book: ParsedBook, ch: ChapterInfo, extra_hint: str = "") -> str:
    """Stable content-addressed signature for A2 chapter knowledge caching."""
    raw_ch_text = format_pages_slice(parsed_book, ch.start_pdf_page, ch.end_pdf_page)
    return hashlib.sha256(
        json.dumps(
            {
                "chapter_id": ch.chapter_id,
                "title": ch.title,
                "sections": [s.model_dump() for s in ch.sections],
                "text_sha": hashlib.sha256(raw_ch_text.encode("utf-8")).hexdigest(),
                "hint": extra_hint,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def append_project_sources(
    project_dir: Path,
    input_specs: list[tuple[Path, int | None, int | None]],
) -> tuple[ParsedBook, list[str]]:
    """Incrementally append new PDF / plain-text source files to an existing project without resetting existing sources.

    Returns (updated_parsed_book, newly_added_relative_paths).
    """
    if not input_specs:
        raise ValueError("At least one source document is required.")

    status = ProjectStatus.load(project_dir)
    source_dir = project_dir / "source"
    source_dir.mkdir(parents=True, exist_ok=True)

    existing_rels = list(status.source_files) if status.source_files else ([status.source_pdf] if status.source_pdf else [])
    next_idx = len(existing_rels) + 1
    new_rels: list[str] = []

    for src_path, s_p, e_p in input_specs:
        ext = src_path.suffix.lower()
        if ext not in SUPPORTED_SOURCE_EXTS:
            raise ValueError(
                f"暂不支持的文件格式：{src_path.name}（支持 PDF 与纯文本 {', '.join(sorted(SUPPORTED_SOURCE_EXTS))}）"
            )
        safe_name = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._\-]", "_", src_path.name)
        dst_name = f"{next_idx:02d}_{safe_name}"
        dst_file = source_dir / dst_name
        while dst_file.exists():
            next_idx += 1
            dst_name = f"{next_idx:02d}_{safe_name}"
            dst_file = source_dir / dst_name
        if ext == ".pdf" and s_p is not None and e_p is not None:
            slice_pdf_book(src_path, dst_file, s_p, e_p)
        else:
            shutil.copy2(src_path, dst_file)
        new_rels.append(f"source/{dst_name}")
        next_idx += 1

    all_rels = existing_rels + new_rels
    status.source_files = all_rels
    if not status.source_pdf and all_rels:
        status.source_pdf = all_rels[0]

    all_paths = status.resolved_source_paths(project_dir)
    parsed = parse_source_documents(all_paths, cache_dir=source_dir / "parsed_docs")
    parsed_out = source_dir / "parsed_pages.json"
    parsed_out.write_text(parsed.model_dump_json(indent=2), encoding="utf-8")

    # Migrate legacy single-doc A1/A2 caches seamlessly so existing chapters never re-run on first append
    stage1_dir = project_dir / "stage1_curriculum"
    structure_path = stage1_dir / "book_structure.json"
    if structure_path.exists():
        try:
            old_struct = BookStructure.model_validate_json(structure_path.read_text(encoding="utf-8"))
            if len(existing_rels) == 1 and parsed.source_files:
                first_doc = parsed.source_files[0]
                if old_struct.chapters and all(
                    first_doc.start_page <= ch.start_pdf_page <= ch.end_pdf_page <= first_doc.end_page
                    for ch in old_struct.chapters
                ):
                    docs_dir = stage1_dir / "docs"
                    docs_dir.mkdir(parents=True, exist_ok=True)
                    doc_key = first_doc.sha256[:16] if first_doc.sha256 else f"doc01_{first_doc.page_count}p"
                    doc_cache = docs_dir / f"{doc_key}_structure.json"
                    if not doc_cache.exists():
                        boot = old_struct.model_copy(deep=True)
                        boot.total_pages = first_doc.page_count
                        for ch in boot.chapters:
                            ch.source_file = ch.source_file or first_doc.filename
                        doc_cache.write_text(boot.model_dump_json(indent=2), encoding="utf-8")
            chapters_dir = stage1_dir / "chapters"
            for ch in old_struct.chapters:
                if ch.end_pdf_page > parsed.total_pages:
                    continue
                step = status.steps.get(f"A2_extract_{ch.chapter_id}")
                ch_file = chapters_dir / f"{ch.chapter_id}_knowledge.json"
                if step and step.status == TaskStatus.SUCCESS and ch_file.exists():
                    step.input_hash = _chapter_content_sig(parsed, ch)
        except Exception:
            pass

    a0_hash = compute_inputs_hash(all_paths)
    status.steps["A0_parse_pdf"] = StepRecord(
        task_id="A0_parse_pdf",
        status=TaskStatus.SUCCESS,
        input_hash=a0_hash,
        input_files=[str(p) for p in all_paths],
        output_files=[str(parsed_out)],
        start_time=local_now_iso(),
        end_time=local_now_iso(),
    )
    status.save(project_dir)
    return parsed, new_rels


async def _identify_book_structure(
    parsed_book: ParsedBook,
    *,
    project_dir: Path,
    stage1_dir: Path,
    llm: LLMGatewayProtocol,
    force: bool,
    emit: Callable[[str], None],
) -> BookStructure:
    """Identify chapter/section structure across 1 or N documents without context truncation.

    For multi-document projects, runs per-document identification cached by source SHA256
    so adding new documents never re-analyzes existing books.
    """
    docs = parsed_book.source_files
    pages_by_no = {p.pdf_page: p for p in parsed_book.pages}

    # Single-document fast path (100% compatible with legacy single-PDF tests & runs)
    if len(docs) <= 1:
        toc_text = (
            "\n".join(f"{'  ' * (t.level - 1)}- {t.title} (PDF Page {t.pdf_page})" for t in parsed_book.toc[:220])
            or "（本书无内嵌 PDF 书签目录，请结合采样页面与全书标题扫描结果识别）"
        )
        front_pages = format_pages_slice(parsed_book, 1, min(15, parsed_book.total_pages), max_chars_per_page=2500)
        heading_samples = (
            _extract_document_heading_samples(parsed_book.pages, max_samples=160)
            if (not parsed_book.toc and parsed_book.total_pages > 15)
            else ""
        )
        prompt = (
            f"文件名：{parsed_book.source_filename}\n"
            f"总页数（total_pages）：{parsed_book.total_pages}\n"
            f"疑似扫描或异常页：{parsed_book.suspect_pages}\n\n"
            f"内嵌书签目录（TOC）：\n{toc_text}\n\n"
            f"前部页面原文：\n{front_pages}{heading_samples}"
        )
        book_structure = await llm.complete_structured(
            role="book_analyst",
            system_prompt=BOOK_STRUCTURE_SYSTEM,
            user_prompt=prompt,
            response_model=BookStructure,
        )
        book_structure.total_pages = parsed_book.total_pages
        src_name = docs[0].filename if docs else parsed_book.source_filename
        for ch in book_structure.chapters:
            if not ch.source_file:
                ch.source_file = src_name
        # Persist per-doc A1 cache so appending a 2nd document later never re-analyzes doc 1
        if docs:
            docs_dir = stage1_dir / "docs"
            docs_dir.mkdir(parents=True, exist_ok=True)
            doc0 = docs[0]
            doc_key = doc0.sha256[:16] if doc0.sha256 else f"doc01_{doc0.page_count}p"
            try:
                (docs_dir / f"{doc_key}_structure.json").write_text(
                    book_structure.model_dump_json(indent=2), encoding="utf-8"
                )
            except OSError:
                pass
        return book_structure

    # Multi-document path: analyze each document independently & cache by content hash
    docs_dir = stage1_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    merged_chapters: list[ChapterInfo] = []
    used_chapter_ids: set[str] = set()
    titles: list[str] = []
    threads: list[str] = []
    next_ch_num = 1

    for d_idx, doc in enumerate(docs, start=1):
        doc_key = (doc.sha256[:16] if doc.sha256 else f"doc{d_idx:02d}_{doc.page_count}p")
        doc_cache_path = docs_dir / f"{doc_key}_structure.json"
        doc_pages = [pages_by_no[p] for p in range(doc.start_page, doc.end_page + 1) if p in pages_by_no]
        internal_toc = _doc_internal_toc(parsed_book, doc)

        doc_struct: BookStructure | None = None
        if not force and doc_cache_path.exists():
            try:
                cached_s = BookStructure.model_validate_json(doc_cache_path.read_text(encoding="utf-8"))
                if cached_s.chapters:
                    doc_struct = cached_s
                    emit(f"[A1] 命中单文档结构缓存：{doc.filename}（{len(cached_s.chapters)} 章）")
            except Exception:
                doc_struct = None

        if doc_struct is None:
            emit(f"[A1] 正在识别资料 {d_idx}/{len(docs)}《{doc.filename}》(P{doc.start_page}~P{doc.end_page}，共 {doc.page_count} 页)...")
            toc_text = (
                "\n".join(f"{'  ' * max(0, t.level - 2)}- {t.title} (PDF Page {t.pdf_page})" for t in internal_toc[:160])
                or "（本份资料无内嵌书签目录，请结合前部页面与全篇标题扫描识别章节）"
            )
            front_end = min(doc.end_page, doc.start_page + 11)
            front_pages = format_pages_slice(parsed_book, doc.start_page, front_end, max_chars_per_page=2200)
            heading_samples = (
                _extract_document_heading_samples(doc_pages, max_samples=120)
                if (not internal_toc and doc.page_count > 12)
                else ""
            )
            prompt = (
                f"当前待分析资料（共 {len(docs)} 份资料中的第 {d_idx} 份）：{doc.filename}\n"
                f"本资料在合并文档中的全局页码范围：P{doc.start_page} ~ P{doc.end_page}（本资料共 {doc.page_count} 页）\n"
                f"请严格使用上述全局页码 [{doc.start_page}, {doc.end_page}] 填写 start_pdf_page 与 end_pdf_page。\n\n"
                f"本资料目录（TOC）：\n{toc_text}\n\n"
                f"本资料前部页面原文：\n{front_pages}{heading_samples}"
            )
            doc_struct = await llm.complete_structured(
                role="book_analyst",
                system_prompt=BOOK_STRUCTURE_SYSTEM,
                user_prompt=prompt,
                response_model=BookStructure,
            )
            # Rebase local 1-based pages automatically if LLM emitted local page numbers for doc_idx >= 2
            offset = doc.start_page - 1
            if offset > 0 and doc_struct.chapters:
                all_local = all(
                    1 <= ch.start_pdf_page <= ch.end_pdf_page <= doc.page_count for ch in doc_struct.chapters
                ) and any(ch.start_pdf_page < doc.start_page for ch in doc_struct.chapters)
                if all_local:
                    for ch in doc_struct.chapters:
                        ch.start_pdf_page += offset
                        ch.end_pdf_page += offset
                        for sec in ch.sections:
                            sec.start_pdf_page += offset
                            sec.end_pdf_page += offset

            # Clamp chapters safely inside [doc.start_page, doc.end_page]
            for ch in doc_struct.chapters:
                ch.start_pdf_page = max(doc.start_page, min(doc.end_page, ch.start_pdf_page))
                ch.end_pdf_page = max(ch.start_pdf_page, min(doc.end_page, ch.end_pdf_page))
                ch.source_file = doc.filename
                for sec in ch.sections:
                    sec.start_pdf_page = max(ch.start_pdf_page, min(ch.end_pdf_page, sec.start_pdf_page))
                    sec.end_pdf_page = max(sec.start_pdf_page, min(ch.end_pdf_page, sec.end_pdf_page))
            doc_struct.total_pages = doc.page_count
            try:
                doc_cache_path.write_text(doc_struct.model_dump_json(indent=2), encoding="utf-8")
            except OSError:
                pass

        if doc_struct.book_title:
            titles.append(doc_struct.book_title)
        if doc_struct.core_thread:
            threads.append(doc_struct.core_thread)

        # Preserve non-colliding chapter IDs from earlier/cached docs; allocate unique CH-xxx on collision
        local_ch_map: dict[str, str] = {}
        doc_remapped: list[ChapterInfo] = []
        for ch in doc_struct.chapters:
            cand = (ch.chapter_id or "").strip()
            if cand and cand not in used_chapter_ids:
                new_cid = cand
                m_num = re.search(r"(\d+)$", cand)
                if m_num:
                    next_ch_num = max(next_ch_num, int(m_num.group(1)) + 1)
            else:
                while f"CH-{next_ch_num:03d}" in used_chapter_ids:
                    next_ch_num += 1
                new_cid = f"CH-{next_ch_num:03d}"
                next_ch_num += 1
            used_chapter_ids.add(new_cid)
            local_ch_map[ch.chapter_id] = new_cid
            copied = ch.model_copy(deep=True)
            copied.chapter_id = new_cid
            copied.source_file = copied.source_file or doc.filename
            # Ensure global page range matches current offset if doc shifted
            copied.start_pdf_page = max(doc.start_page, min(doc.end_page, copied.start_pdf_page))
            copied.end_pdf_page = max(copied.start_pdf_page, min(doc.end_page, copied.end_pdf_page))
            doc_remapped.append(copied)
        for ch in doc_remapped:
            ch.depends_on_chapters = [local_ch_map[d] for d in ch.depends_on_chapters if d in local_ch_map]
        merged_chapters.extend(doc_remapped)

    return BookStructure(
        book_title=" / ".join(dict.fromkeys(titles))[:120] or parsed_book.source_filename,
        author="",
        core_thread="；".join(dict.fromkeys(threads))[:500],
        total_pages=parsed_book.total_pages,
        unreadable_pages=list(parsed_book.suspect_pages),
        chapters=merged_chapters,
    )


async def run_stage1_curriculum(
    project_dir: Path,
    config: AppConfig,
    llm: LLMGatewayProtocol,
    chapter_filter: set[str] | None = None,
    force: bool = False,
    incremental: bool = False,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[CurriculumPlan, CoverageReport, AuditReport]:
    def _emit(msg: str) -> None:
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    status = ProjectStatus.load(project_dir)
    status.current_stage = "stage1_running"
    status.save(project_dir)

    source_dir = project_dir / "source"
    source_paths = status.resolved_source_paths(project_dir)
    if not source_paths:
        raise FileNotFoundError(f"No source documents configured in {project_dir / 'project_status.json'}.")
    parsed_json_path = source_dir / "parsed_pages.json"

    stage1_dir = project_dir / "stage1_curriculum"
    chapters_dir = stage1_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    # -------------------------------------------------------------------------
    # A0: Parse source documents (single/multi PDF & plain text) with per-doc SHA256 cache
    # -------------------------------------------------------------------------
    a0_hash = compute_inputs_hash(source_paths)
    a0_step = status.steps.get("A0_parse_pdf")
    if not force and a0_step and a0_step.can_skip(a0_hash):
        parsed_book = ParsedBook.model_validate_json(parsed_json_path.read_text(encoding="utf-8"))
        _emit(f"[A0] 命中文档解析缓存：共 {parsed_book.total_pages} 页（{len(source_paths)} 份资料）")
    else:
        _emit(f"[A0] 正在解析 {len(source_paths)} 份源文档（支持按单文档 SHA256 增量复用）...")
        rec = mark_step_running(status.steps, "A0_parse_pdf", source_paths, a0_hash)
        status.save(project_dir)
        parsed_book = parse_source_documents(source_paths, cache_dir=source_dir / "parsed_docs")
        parsed_json_path.write_text(parsed_book.model_dump_json(indent=2), encoding="utf-8")
        mark_step_finished(
            rec,
            TaskStatus.SUCCESS,
            [parsed_json_path],
            fingerprint=local_engine_fingerprint(
                "local:pymupdf+text_parser",
                note=f"docs={len(source_paths)} | pages={parsed_book.total_pages}",
            ),
        )
        status.save(project_dir)
        _emit(f"[A0] 文档解析完成：共 {parsed_book.total_pages} 页")

    # -------------------------------------------------------------------------
    # A1: Book Structure Identification (per-document cached for multi-doc scalability)
    # -------------------------------------------------------------------------
    structure_path = stage1_dir / "book_structure.json"
    a1_hash = compute_inputs_hash([parsed_json_path])
    a1_step = status.steps.get("A1_book_structure")
    if not force and a1_step and a1_step.can_skip(a1_hash):
        book_structure = BookStructure.model_validate_json(structure_path.read_text(encoding="utf-8"))
        _emit(f"[A1] 命中全书结构缓存：共识别 {len(book_structure.chapters)} 个章节")
    else:
        _emit(f"[A1] 正在识别文档目录与章节结构（共 {len(source_paths)} 份资料 / {parsed_book.total_pages} 页）...")
        rec = mark_step_running(status.steps, "A1_book_structure", [parsed_json_path], a1_hash)
        status.save(project_dir)
        with audit_context(project_dir=project_dir, stage="stage1", step_id="A1_book_structure") as a1_audit:
            book_structure = await _identify_book_structure(
                parsed_book,
                project_dir=project_dir,
                stage1_dir=stage1_dir,
                llm=llm,
                force=force,
                emit=_emit,
            )
            a1_fp = a1_audit.to_fingerprint(note=f"chapters={len(book_structure.chapters)}")
        book_structure.total_pages = parsed_book.total_pages
        errs = validate_book_structure(book_structure, parsed_book.total_pages)
        if errs:
            mark_step_finished(rec, TaskStatus.FAILED, error_message="; ".join(errs), fingerprint=a1_fp)
            status.save(project_dir)
            raise GateError("A1_book_structure", errs)

        structure_path.write_text(book_structure.model_dump_json(indent=2), encoding="utf-8")
        mark_step_finished(rec, TaskStatus.SUCCESS, [structure_path], fingerprint=a1_fp)
        status.save(project_dir)
        _emit(f"[A1] 全书结构识别完成：《{book_structure.book_title}》，共 {len(book_structure.chapters)} 章")

    # -------------------------------------------------------------------------
    # A2: Per-Chapter Knowledge Extraction (content-hashed cache + auto sub-chapter chunking)
    # -------------------------------------------------------------------------
    target_chapters: list[ChapterInfo] = [
        ch for ch in book_structure.chapters
        if (not chapter_filter or ch.chapter_id in chapter_filter)
    ]
    if not target_chapters:
        available_chs = ", ".join(c.chapter_id for c in book_structure.chapters)
        raise ValueError(f"No chapters matched filter {chapter_filter} (available: {available_chs}).")

    sem = asyncio.Semaphore(max(1, config.pipeline.chapter_concurrency))
    total_ch_count = len(target_chapters)
    done_ch_count = 0
    chunk_max_chars, chunk_max_pages, eff_batch_target_kps, eff_hier_threshold = config.llm.stage1_effective_budgets(
        config.pipeline
    )
    _emit(f"[A2] 开始逐章提取知识点（共 {total_ch_count} 章，并发数 {max(1, config.pipeline.chapter_concurrency)}）...")

    async def _extract_one_chapter(ch: ChapterInfo, extra_hint: str = "") -> ChapterKnowledge:
        nonlocal done_ch_count
        ch_file = chapters_dir / f"{ch.chapter_id}_knowledge.json"
        task_key = f"A2_extract_{ch.chapter_id}"

        # Content-addressed chapter hash: adding new PDFs to the project does NOT invalidate existing chapters!
        raw_ch_text = format_pages_slice(parsed_book, ch.start_pdf_page, ch.end_pdf_page)
        content_sig = _chapter_content_sig(parsed_book, ch, extra_hint=extra_hint)
        legacy_hash = compute_inputs_hash(
            [parsed_json_path, structure_path],
            {"chapter_id": ch.chapter_id, "hint": extra_hint},
        )
        existing_step = status.steps.get(task_key)
        if (
            not force
            and not extra_hint
            and existing_step
            and (existing_step.can_skip(content_sig) or existing_step.can_skip(legacy_hash))
        ):
            ck = ChapterKnowledge.model_validate_json(ch_file.read_text(encoding="utf-8"))
            done_ch_count += 1
            _emit(f"[A2] ({done_ch_count}/{total_ch_count}) 命中缓存：{ch.chapter_id} 《{ch.title}》({len(ck.knowledge_points)} 个知识点)")
            return ck

        chunks = _split_chapter_into_extraction_chunks(
            parsed_book,
            ch,
            max_chars=chunk_max_chars,
            max_pages=chunk_max_pages,
        )

        async def _extract_chunk(
            c_idx: int,
            c_total: int,
            s_p: int,
            e_p: int,
            c_secs: list[ChapterSection],
        ) -> ChapterKnowledge:
            async with sem:
                pages_text = format_pages_slice(parsed_book, s_p, e_p)
                sec_lines = "\n".join(
                    f"- {s.section_id} {s.title} (P{s.start_pdf_page}~P{s.end_pdf_page})" for s in c_secs
                )
                sec_block = f"\n本片段小节目录（请准确填入每个 KP 的 source.source_section）：\n{sec_lines}\n" if sec_lines else ""
                part_note = (
                    f"（长章自动分段提取：第 {c_idx}/{c_total} 段，请聚焦本段页码 P{s_p}~P{e_p}，避免遗漏也避免编造段外内容）"
                    if c_total > 1
                    else ""
                )
                u_prompt = (
                    f"章节编号：{ch.chapter_id}\n"
                    f"章节标题：{ch.title}{part_note}\n"
                    f"PDF 页码范围：{s_p} ~ {e_p}"
                    f"{sec_block}"
                    f"{extra_hint}\n\n"
                    f"章节原文：\n{pages_text}"
                )
                return await llm.complete_structured(
                    role="book_analyst",
                    system_prompt=CHAPTER_KP_SYSTEM,
                    user_prompt=u_prompt,
                    response_model=ChapterKnowledge,
                )

        chunk_note = f"（长章自动切分为 {len(chunks)} 段提取）" if len(chunks) > 1 else ""
        _emit(f"[A2] 正在提取 {ch.chapter_id} 《{ch.title}》(P{ch.start_pdf_page}~P{ch.end_pdf_page}){chunk_note}...")
        rec = mark_step_running(status.steps, task_key, [parsed_json_path, structure_path], content_sig)
        status.save(project_dir)

        with audit_context(project_dir=project_dir, stage="stage1", step_id=task_key) as ch_audit:
            if len(chunks) == 1:
                ck = await _extract_chunk(1, 1, chunks[0][0], chunks[0][1], chunks[0][2])
            else:
                part_results = list(
                    await asyncio.gather(
                        *[
                            _extract_chunk(i, len(chunks), s_p, e_p, c_secs)
                            for i, (s_p, e_p, c_secs) in enumerate(chunks, start=1)
                        ]
                    )
                )
                merged_kps: list[KnowledgePoint] = []
                empty_reasons: list[str] = []
                for pr in part_results:
                    merged_kps.extend(pr.knowledge_points)
                    if pr.empty_reason:
                        empty_reasons.append(pr.empty_reason)
                ck = ChapterKnowledge(
                    chapter_id=ch.chapter_id,
                    chapter_title=ch.title,
                    start_pdf_page=ch.start_pdf_page,
                    end_pdf_page=ch.end_pdf_page,
                    empty_reason="; ".join(empty_reasons) if not merged_kps else "",
                    knowledge_points=merged_kps,
                )

            ck.chapter_id = ch.chapter_id
            ck.chapter_title = ck.chapter_title or ch.title
            ck.start_pdf_page = ch.start_pdf_page
            ck.end_pdf_page = ch.end_pdf_page
            dropped_dups, renamed_cnt = _normalize_chapter_knowledge(ck, ch)
            if dropped_dups or renamed_cnt:
                _emit(
                    f"[A2] {ch.chapter_id} 自动规整：去重 {dropped_dups} 项，顺延重排重复/越界编号 {renamed_cnt} 项"
                )

            errs = validate_chapter_knowledge(ck)
            if errs:
                _emit(f"[A2] {ch.chapter_id} 首次校验未通过（{errs[0]}），自动重试 1 次...")
                sec_lines = "\n".join(
                    f"- {s.section_id} {s.title} (P{s.start_pdf_page}~P{s.end_pdf_page})" for s in ch.sections
                )
                retry_prompt = (
                    f"章节编号：{ch.chapter_id}\n"
                    f"章节标题：{ch.title}\n"
                    f"PDF 页码范围：{ch.start_pdf_page} ~ {ch.end_pdf_page}\n"
                    + (f"小节目录：\n{sec_lines}\n" if sec_lines else "")
                    + f"{extra_hint}\n\n章节原文：\n{raw_ch_text[:chunk_max_chars]}\n\n"
                    + "【上一次输出校验失败，请务必修正】\n"
                    + "\n".join(errs)
                )
                async with sem:
                    ck = await llm.complete_structured(
                        role="book_analyst",
                        system_prompt=CHAPTER_KP_SYSTEM,
                        user_prompt=retry_prompt,
                        response_model=ChapterKnowledge,
                    )
                ck.chapter_id = ch.chapter_id
                ck.start_pdf_page = ch.start_pdf_page
                ck.end_pdf_page = ch.end_pdf_page
                _normalize_chapter_knowledge(ck, ch)
                errs = validate_chapter_knowledge(ck)
                if errs:
                    mark_step_finished(
                        rec,
                        TaskStatus.FAILED,
                        error_message="; ".join(errs),
                        fingerprint=ch_audit.to_fingerprint(note=f"chapter={ch.chapter_id}"),
                    )
                    status.save(project_dir)
                    raise GateError(task_key, errs)

            ch_fp = ch_audit.to_fingerprint(note=f"chapter={ch.chapter_id} | kps={len(ck.knowledge_points)} | chunks={len(chunks)}")

        ch_file.write_text(ck.model_dump_json(indent=2), encoding="utf-8")
        mark_step_finished(rec, TaskStatus.SUCCESS, [ch_file], fingerprint=ch_fp)
        status.save(project_dir)
        if not extra_hint:
            done_ch_count += 1
        _emit(f"[A2] ({done_ch_count}/{total_ch_count}) 完成 {ch.chapter_id} 《{ch.title}》：提取 {len(ck.knowledge_points)} 个知识点")
        return ck

    chapter_kps: list[ChapterKnowledge] = list(
        await asyncio.gather(*[_extract_one_chapter(ch) for ch in target_chapters])
    )

    # -------------------------------------------------------------------------
    # A3 + A4 + A5: Hierarchical / Single-Pass Curriculum Design + Hard Gate + Audit Repair Loop
    # -------------------------------------------------------------------------
    master_path = stage1_dir / "knowledge_master.json"
    dep_path = stage1_dir / "knowledge_dependency.json"
    plan_path = stage1_dir / "curriculum_plan.json"
    outline_path = stage1_dir / "curriculum_outline.md"
    coverage_path = stage1_dir / "coverage_report.json"
    audit_path = stage1_dir / "curriculum_audit.json"

    ch_files = [chapters_dir / f"{ch.chapter_id}_knowledge.json" for ch in target_chapters]
    a3_hash = compute_inputs_hash([structure_path, *ch_files], {"incremental": incremental})
    a3_step = status.steps.get("A3_curriculum_and_audit")
    if not force and a3_step and a3_step.can_skip(a3_hash):
        plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
        coverage = CoverageReport.model_validate_json(coverage_path.read_text(encoding="utf-8"))
        audit = AuditReport.model_validate_json(audit_path.read_text(encoding="utf-8"))
        return plan, coverage, audit

    # Snapshot any existing plan for incremental module preservation BEFORE overwriting
    preserved_modules: list[CurriculumModule] = []
    preserved_dep_edges: list[KnowledgeDependencyEdge] = []
    preserved_kp_ids: set[str] = set()
    preserved_course_meta: tuple[str, str, str, str] | None = None
    next_start_lesson_num = 1
    next_start_mod_num = 1

    if incremental and not force and plan_path.exists():
        try:
            existing_plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
            existing_dep = (
                KnowledgeDependencyGraph.model_validate_json(dep_path.read_text(encoding="utf-8"))
                if dep_path.exists()
                else KnowledgeDependencyGraph()
            )
            all_current_kp_ids = {kp.knowledge_id for ck in chapter_kps for kp in ck.knowledge_points}
            for mod in existing_plan.modules:
                mod_kps = {
                    kid
                    for ch in mod.chapters
                    for les in ch.lessons
                    for kid in les.knowledge_points
                }
                if mod_kps and mod_kps.issubset(all_current_kp_ids):
                    preserved_modules.append(mod)
                    preserved_kp_ids.update(mod_kps)
            if preserved_modules:
                preserved_dep_edges = [
                    e for e in existing_dep.edges if e.from_kp_id in preserved_kp_ids and e.to_kp_id in preserved_kp_ids
                ]
                preserved_course_meta = (
                    existing_plan.course_id,
                    existing_plan.course_title,
                    existing_plan.source_book,
                    existing_plan.design_rationale,
                )
                next_start_lesson_num = _next_lesson_number(
                    CurriculumPlan(course_id="tmp", course_title="tmp", source_book="tmp", modules=preserved_modules)
                )
                next_start_mod_num = len(preserved_modules) + 1
                _emit(
                    f"[A3] 增量模式：已保留原有 {len(preserved_modules)} 个模块（覆盖 {len(preserved_kp_ids)} 个已规划知识点），仅对新增章节排课..."
                )
        except Exception:
            preserved_modules = []
            preserved_kp_ids = set()

    rec_a3 = mark_step_running(status.steps, "A3_curriculum_and_audit", [structure_path, *ch_files], a3_hash)
    status.save(project_dir)

    repair_feedback = ""
    max_rounds = max(1, config.pipeline.max_stage1_repair_rounds)
    last_plan: CurriculumPlan | None = None
    last_coverage: CoverageReport | None = None
    last_audit: AuditReport | None = None

    # Cache per-batch hierarchical results across audit repair rounds so only flagged batches re-run
    batch_bundles: dict[int, _ArchitectBundle] = {}
    a3_batch_cache_dir = stage1_dir / "a3_batch_cache"
    # Adaptive safe KP ceiling learned during this A3 run when a weak model triggers JSON/truncation bisection
    learned_safe_slice_kps: int | None = None

    with audit_context(project_dir=project_dir, stage="stage1", step_id="A3_curriculum_and_audit") as a3_audit:
        for round_idx in range(1, max_rounds + 1):
            all_kps: list[KnowledgePoint] = []
            seen_kp_ids: set[str] = set()
            for ck in chapter_kps:
                errs = validate_chapter_knowledge(ck, seen_kp_ids)
                if errs:
                    raise GateError("A3_knowledge_merge", errs)
                for kp in ck.knowledge_points:
                    seen_kp_ids.add(kp.knowledge_id)
                    all_kps.append(kp)

            master = KnowledgeMaster(
                project_id=status.project_id,
                total_count=len(all_kps),
                knowledge_points=all_kps,
            )
            master_path.write_text(master.model_dump_json(indent=2), encoding="utf-8")
            kp_payload_text = _format_compact_kp_digest(master)
            baseline_dep_graph = _build_baseline_kp_dependency_graph(all_kps, seen_kp_ids)

            # Determine chapters still needing planning (excludes preserved incremental KPs)
            unplanned_chapter_kps: list[ChapterKnowledge] = []
            for ck in chapter_kps:
                rem = [kp for kp in ck.knowledge_points if kp.knowledge_id not in preserved_kp_ids]
                if rem:
                    unplanned_chapter_kps.append(
                        ChapterKnowledge(
                            chapter_id=ck.chapter_id,
                            chapter_title=ck.chapter_title,
                            start_pdf_page=ck.start_pdf_page,
                            end_pdf_page=ck.end_pdf_page,
                            knowledge_points=rem,
                        )
                    )

            async def _plan_kp_slice(
                slice_label: str,
                slice_cids: list[str],
                slice_kps: list[KnowledgePoint],
                *,
                start_mod_num: int,
                start_les_num: int,
                prior_kps: list[str],
                prior_lessons: list[str],
                batch_hint: str = "",
                depth: int = 0,
            ) -> _ArchitectBundle:
                nonlocal learned_safe_slice_kps

                async def _run_bisected(reason_prefix: str, *, tighten_ceiling: bool) -> _ArchitectBundle:
                    nonlocal learned_safe_slice_kps
                    left_kps, right_kps = _split_kps_along_section_boundary(slice_kps)
                    if tighten_ceiling:
                        child_max = max(len(left_kps), len(right_kps))
                        new_cap = max(4, child_max)
                        if learned_safe_slice_kps is None or new_cap < learned_safe_slice_kps:
                            learned_safe_slice_kps = new_cap
                    _emit(
                        f"[A3] {reason_prefix}沿小节边界自动拆分为 {len(left_kps)} + {len(right_kps)} KP..."
                    )
                    left_cids = list(dict.fromkeys(kp.chapter_id for kp in left_kps))
                    right_cids = list(dict.fromkeys(kp.chapter_id for kp in right_kps))
                    left_bundle = await _plan_kp_slice(
                        f"{slice_label} · 前半",
                        left_cids,
                        left_kps,
                        start_mod_num=start_mod_num,
                        start_les_num=start_les_num,
                        prior_kps=prior_kps,
                        prior_lessons=prior_lessons,
                        batch_hint=batch_hint,
                        depth=depth + 1,
                    )
                    left_mods, left_lid_map = _renumber_modules_and_lessons(
                        left_bundle.curriculum_plan.modules,
                        start_mod_num=start_mod_num,
                        start_lesson_num=start_les_num,
                    )
                    left_plan_renum = left_bundle.curriculum_plan.model_copy(update={"modules": left_mods})
                    next_prior_kps = list(prior_kps) + [f"{kp.knowledge_id} | {kp.chapter_id} | {kp.name}" for kp in left_kps]
                    next_prior_lessons = list(prior_lessons) + _format_lesson_outline_lines(left_plan_renum)
                    right_bundle = await _plan_kp_slice(
                        f"{slice_label} · 后半",
                        right_cids,
                        right_kps,
                        start_mod_num=start_mod_num + len(left_mods),
                        start_les_num=start_les_num + len(left_lid_map),
                        prior_kps=next_prior_kps,
                        prior_lessons=next_prior_lessons,
                        batch_hint=batch_hint,
                        depth=depth + 1,
                    )
                    right_mods, _ = _renumber_modules_and_lessons(
                        right_bundle.curriculum_plan.modules,
                        start_mod_num=start_mod_num + len(left_mods),
                        start_lesson_num=start_les_num + len(left_lid_map),
                    )
                    merged_plan = left_plan_renum.model_copy(update={"modules": [*left_mods, *right_mods]})
                    slice_valid_ids = {kp.knowledge_id for kp in slice_kps} | seen_kp_ids
                    merged_dep = _merge_dependency_graphs(
                        [left_bundle.dependency_graph, right_bundle.dependency_graph],
                        slice_valid_ids,
                    )
                    return _ArchitectBundle(dependency_graph=merged_dep, curriculum_plan=merged_plan)

                if (
                    learned_safe_slice_kps is not None
                    and len(slice_kps) > learned_safe_slice_kps
                    and len(slice_kps) >= 6
                    and depth < 3
                ):
                    return await _run_bisected(
                        f"根据前序稳定上限（≤{learned_safe_slice_kps} KP），预先将批次「{slice_label}」（{len(slice_kps)} KP）",
                        tighten_ceiling=False,
                    )

                prior_ctx = "\n".join(prior_kps[-160:]) if prior_kps else "（无前序知识点）"
                prior_les_ctx = "\n".join(prior_lessons[-60:]) if prior_lessons else "（无前序课程）"
                lesson_budget_hint = ""
                if len(slice_kps) >= 5:
                    max_slice_lessons = max_curriculum_lessons_for_kps(len(slice_kps))
                    rec_min_lessons = max(2, math.ceil(len(slice_kps) / 3.0))
                    rec_max_lessons = max(rec_min_lessons, min(max_slice_lessons, len(slice_kps) // 2))
                    rec_range = (
                        f"{rec_min_lessons}"
                        if rec_min_lessons == rec_max_lessons
                        else f"{rec_min_lessons}~{rec_max_lessons}"
                    )
                    lesson_budget_hint = (
                        f"本批总课时数**严格不得超过 {max_slice_lessons} 节**（建议 {rec_range} 节，平均 ≥ 2 个 KP/课；"
                        "若存在多个细分小节或相邻短小节，必须按上位小节/连续逻辑主线合并为 2~3 KP/课，严禁逐条小节一比一拆成单 KP 碎课）；"
                    )

                s_prompt = (
                    f"书籍/资料总名称：{book_structure.book_title}\n"
                    f"全书核心主线：{book_structure.core_thread}\n"
                    f"当前规划范围{batch_hint}：{slice_label}（涵盖章节：{', '.join(slice_cids)}）\n"
                    f"模块起始编号：M{start_mod_num:02d} | 课时起始编号：L{start_les_num:03d}\n\n"
                    f"前序已规划课程目录（请自然承接、避免重复主题）：\n{prior_les_ctx}\n\n"
                    f"前序已规划知识点索引（仅作前置依赖边 `from_kp_id` 引用参考，本批严禁重复排课）：\n{prior_ctx}\n\n"
                    f"本批待排课知识点详情（共 {len(slice_kps)} 项，必须 100% 覆盖全部 core 知识点，原则上覆盖全部 important）：\n"
                    f"{_format_rich_batch_kps(slice_kps)}\n\n"
                    "排课硬要求：\n"
                    f"1. {lesson_budget_hint}优先沿 `sec` 上位小节与核心主题边界聚合，一课聚焦 1 个清晰主题（常规 2~3 个紧密关联 KP，仅极少数硬核机制/实验可单设 1~2 个 KP；严禁跨无关主题硬拼 ≥ 5 个 KP 的拼盘课）；\n"
                    "2. `duration_minutes` 按难度与展开深度实事求是设定（6~16 分钟，严禁全部硬写 10 分钟）；\n"
                    "3. `lesson_title` 必须与本课实际 `knowledge_points` 严格一致；`source_mapping` 留空 `[]`；每课各列表字段保持 2~3 条精炼要点；\n"
                    "4. 系统已自动合并 A2 提取的 `pre` 基础依赖边，`dependency_graph.edges` 仅需补充重要的跨章/关键依赖边即可。"
                )
                if repair_feedback:
                    s_prompt += f"\n\n【定向修订反馈（请针对本范围问题修复）】\n{repair_feedback}"

                try:
                    bundle = await llm.complete_structured(
                        role="curriculum_architect",
                        system_prompt=CURRICULUM_ARCHITECT_SYSTEM,
                        user_prompt=s_prompt,
                        response_model=_ArchitectBundle,
                    )
                except Exception as exc:
                    if _is_splittable_a3_error(exc) and len(slice_kps) >= 6 and depth < 3:
                        return await _run_bisected(
                            f"批次「{slice_label}」（{len(slice_kps)} KP）触发输出截断/JSON或上下文异常，",
                            tighten_ceiling=_is_output_capacity_bisect_error(exc),
                        )
                    raise

                # Local per-slice gate check with verified local retries (up to 2)
                b_errs = _validate_slice_bundle(status.project_id, slice_kps, bundle)
                if b_errs:
                    best_bundle = bundle
                    best_errs = b_errs
                    max_local_retries = 2
                    for retry_no in range(1, max_local_retries + 1):
                        _emit(
                            f"[A3] 批次「{slice_label}」局部闸门未通过（{best_errs[0][:100]}），"
                            f"局部重试 {retry_no}/{max_local_retries}..."
                        )
                        retry_tail = "\n\n【本批次局部闸门错误，请立即修复】\n- " + "\n- ".join(best_errs)
                        if retry_no >= 2:
                            retry_tail += (
                                "\n（这是本批最后一次局部修复，请严格按上述硬上限合并相邻/同主题知识点为 2~3 KP/课，"
                                "并确保 100% 覆盖全部 core 知识点。）"
                            )
                        try:
                            cand = await llm.complete_structured(
                                role="curriculum_architect",
                                system_prompt=CURRICULUM_ARCHITECT_SYSTEM,
                                user_prompt=s_prompt + retry_tail,
                                response_model=_ArchitectBundle,
                            )
                        except Exception as exc:
                            if _is_splittable_a3_error(exc) and len(slice_kps) >= 6 and depth < 3:
                                return await _run_bisected(
                                    f"批次「{slice_label}」（{len(slice_kps)} KP）局部重试触发输出截断/JSON或上下文异常，",
                                    tighten_ceiling=_is_output_capacity_bisect_error(exc),
                                )
                            raise
                        cand_errs = _validate_slice_bundle(status.project_id, slice_kps, cand)
                        if not cand_errs:
                            best_bundle = cand
                            best_errs = []
                            _emit(
                                f"[A3] 批次「{slice_label}」局部重试 {retry_no}/{max_local_retries} 已通过局部闸门"
                                f"（共 {len(cand.curriculum_plan.iter_lessons())} 节课）"
                            )
                            break
                        if len(cand_errs) <= len(best_errs):
                            best_bundle = cand
                            best_errs = cand_errs
                    if best_errs:
                        _emit(
                            f"[A3] 批次「{slice_label}」经 {max_local_retries} 次局部重试仍未通过局部闸门"
                            f"（{best_errs[0][:100]}），将交由全局闸门统一复核..."
                        )
                    bundle = best_bundle
                return bundle

            use_hierarchical = (
                master.total_count > eff_hier_threshold
                or len(unplanned_chapter_kps) >= 3
                or bool(preserved_modules)
            )

            if not use_hierarchical:
                _emit(f"[A3] 第 {round_idx}/{max_rounds} 轮：已汇总 {master.total_count} 个知识点，正在规划课程大纲与依赖图...")
                single_cids = list(dict.fromkeys(kp.chapter_id for kp in all_kps))
                bundle = await _plan_kp_slice(
                    book_structure.book_title or status.project_id,
                    single_cids,
                    all_kps,
                    start_mod_num=1,
                    start_les_num=1,
                    prior_kps=[],
                    prior_lessons=[],
                )
                dep_graph = _merge_dependency_graphs([baseline_dep_graph, bundle.dependency_graph], seen_kp_ids)
                plan = bundle.curriculum_plan
            else:
                batches = _group_chapters_into_planning_batches(
                    unplanned_chapter_kps,
                    target_kps=max(4, eff_batch_target_kps),
                )
                _emit(
                    f"[A3] 第 {round_idx}/{max_rounds} 轮：启用分层分模块规划（共 {master.total_count} 个知识点 → {len(batches)} 个独立规划批次，兼顾全局连贯性与输出稳定性）..."
                )

                # Build prior KP & lesson lookup accumulated strictly in curriculum order
                prior_kp_lines: list[str] = []
                for kp in all_kps:
                    if kp.knowledge_id in preserved_kp_ids:
                        prior_kp_lines.append(f"{kp.knowledge_id} | {kp.chapter_id} | {kp.name}")
                prior_lesson_lines: list[str] = []
                if preserved_modules:
                    prior_lesson_lines.extend(
                        _format_lesson_outline_lines(
                            CurriculumPlan(course_id="tmp", course_title="tmp", source_book="tmp", modules=preserved_modules)
                        )
                    )

                running_les_num = next_start_lesson_num
                running_mod_num = next_start_mod_num
                batch_lid_ranges: dict[int, set[str]] = {}

                for b_idx, (b_label, b_cids, b_kps) in enumerate(batches):
                    if b_idx not in batch_bundles:
                        b_sig = _a3_batch_cache_sig(
                            b_kps,
                            prior_lessons_tail=prior_lesson_lines[-20:],
                            repair_feedback=repair_feedback,
                        )
                        cache_file = a3_batch_cache_dir / f"batch_{b_idx + 1:02d}_{b_sig}.json"
                        loaded_from_disk: _ArchitectBundle | None = None
                        if not force and not repair_feedback and cache_file.exists():
                            try:
                                cand_cached = _ArchitectBundle.model_validate_json(cache_file.read_text(encoding="utf-8"))
                                if not _validate_slice_bundle(status.project_id, b_kps, cand_cached):
                                    loaded_from_disk = cand_cached
                                    _emit(f"[A3] 复用批次 {b_idx + 1}/{len(batches)} 断点缓存：{b_label}（{len(b_kps)} KP）")
                                else:
                                    _emit(f"[A3] 批次 {b_idx + 1}/{len(batches)} 断点缓存未通过局部闸门，重新规划：{b_label}")
                            except Exception:
                                loaded_from_disk = None

                        if loaded_from_disk is not None:
                            batch_bundles[b_idx] = loaded_from_disk
                        else:
                            _emit(f"[A3] 正在规划批次 {b_idx + 1}/{len(batches)}：{b_label}（{len(b_kps)} 个知识点）...")
                            b_bundle = await _plan_kp_slice(
                                b_label,
                                b_cids,
                                b_kps,
                                start_mod_num=running_mod_num,
                                start_les_num=running_les_num,
                                prior_kps=prior_kp_lines,
                                prior_lessons=prior_lesson_lines,
                                batch_hint=f"（第 {b_idx + 1}/{len(batches)} 批）",
                            )
                            batch_bundles[b_idx] = b_bundle
                            if not _validate_slice_bundle(status.project_id, b_kps, b_bundle):
                                try:
                                    a3_batch_cache_dir.mkdir(parents=True, exist_ok=True)
                                    cache_file.write_text(b_bundle.model_dump_json(indent=2), encoding="utf-8")
                                except OSError:
                                    pass

                    cur_bundle = batch_bundles[b_idx]
                    preview_mods, preview_lids = _renumber_modules_and_lessons(
                        cur_bundle.curriculum_plan.modules,
                        start_mod_num=running_mod_num,
                        start_lesson_num=running_les_num,
                    )
                    preview_plan = cur_bundle.curriculum_plan.model_copy(update={"modules": preview_mods})
                    prior_lesson_lines.extend(_format_lesson_outline_lines(preview_plan))
                    running_les_num += len(preview_lids)
                    running_mod_num += max(1, len(preview_mods))
                    for kp in b_kps:
                        prior_kp_lines.append(f"{kp.knowledge_id} | {kp.chapter_id} | {kp.name}")

                # Deterministically assemble global plan & dependency graph
                all_modules: list[CurriculumModule] = [m.model_copy(deep=True) for m in preserved_modules]
                all_graphs: list[KnowledgeDependencyGraph] = [baseline_dep_graph]
                if preserved_dep_edges:
                    all_graphs.append(KnowledgeDependencyGraph(edges=preserved_dep_edges))
                cur_mod_no = next_start_mod_num
                cur_les_no = next_start_lesson_num
                for b_idx in range(len(batches)):
                    b_bundle = batch_bundles[b_idx]
                    renum_mods, lid_map = _renumber_modules_and_lessons(
                        b_bundle.curriculum_plan.modules,
                        start_mod_num=cur_mod_no,
                        start_lesson_num=cur_les_no,
                    )
                    batch_lid_ranges[b_idx] = set(lid_map.values())
                    all_modules.extend(renum_mods)
                    all_graphs.append(b_bundle.dependency_graph)
                    cur_mod_no += len(renum_mods)
                    cur_les_no += len(lid_map)

                if preserved_course_meta:
                    c_id, c_title, c_book, c_rat = preserved_course_meta
                elif batches and 0 in batch_bundles:
                    p0 = batch_bundles[0].curriculum_plan
                    c_id = p0.course_id or f"COURSE-{status.project_id[:12].upper()}"
                    c_title = book_structure.book_title or p0.course_title
                    c_book = book_structure.book_title or parsed_book.source_filename
                    c_rat = p0.design_rationale or book_structure.core_thread
                else:
                    c_id = f"COURSE-{status.project_id[:12].upper()}"
                    c_title = book_structure.book_title or status.project_id
                    c_book = book_structure.book_title or parsed_book.source_filename
                    c_rat = book_structure.core_thread

                plan = CurriculumPlan(
                    course_id=c_id,
                    course_title=c_title,
                    source_book=c_book,
                    design_rationale=c_rat,
                    modules=all_modules,
                )
                dep_graph = _merge_dependency_graphs(all_graphs, seen_kp_ids)

            _deduplicate_plan_chapter_metadata(plan)
            _backfill_plan_source_mapping(plan, master)
            _normalize_plan_prerequisites(plan, master)
            coverage, gate_errors = compute_and_validate_curriculum(master, dep_graph, plan)

            dep_path.write_text(dep_graph.model_dump_json(indent=2), encoding="utf-8")
            plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
            coverage_path.write_text(coverage.model_dump_json(indent=2), encoding="utf-8")
            outline_path.write_text(render_curriculum_outline_md(plan, coverage), encoding="utf-8")

            last_plan, last_coverage = plan, coverage

            if gate_errors:
                _emit(f"[A3] 第 {round_idx} 轮硬闸门未通过（{len(gate_errors)} 项），准备自动修复...")
                repair_feedback = "程序硬闸门未通过：\n- " + "\n- ".join(gate_errors)
                # Invalidate affected batches (or all batches if global issue like mechanical slicing)
                if use_hierarchical:
                    batch_bundles.clear()
                if round_idx == max_rounds:
                    mark_step_finished(
                        rec_a3,
                        TaskStatus.NEEDS_REVIEW,
                        error_message=repair_feedback,
                        fingerprint=a3_audit.to_fingerprint(note=f"rounds={round_idx}"),
                    )
                    status.unresolved_issues = gate_errors
                    status.current_stage = "stage1_needs_review"
                    status.save(project_dir)
                    raise GateError("A3_curriculum_gate", gate_errors)
                continue

            # Independent semantic audit (A4): automatically partitions large plans (>50 lessons) by module group
            all_lessons_flat = plan.iter_lessons()
            if config.pipeline.auto_repair_after_stage1_audit:
                _emit(
                    f"[A4] 第 {round_idx}/{max_rounds} 轮：大纲已通过硬闸门（共 {len(all_lessons_flat)} 节课），正在执行独立教学审计..."
                )
            else:
                _emit(
                    f"[A4] 大纲已通过硬闸门（共 {len(all_lessons_flat)} 节课），正在执行独立教学审计..."
                )
            audit = await run_stage1_curriculum_audit(
                project_id=status.project_id,
                llm=llm,
                master=master,
                plan=plan,
                coverage=coverage,
                round_idx=round_idx,
                kp_payload_text=kp_payload_text,
            )

            audit_path.write_text(audit.model_dump_json(indent=2), encoding="utf-8")
            last_audit = audit

            if audit.is_passed:
                _emit(f"[A4] 课程大纲通过独立审计（共 {len(plan.iter_lessons())} 节课），等待人工确认放行！")
                mark_step_finished(
                    rec_a3,
                    TaskStatus.SUCCESS,
                    [master_path, dep_path, plan_path, outline_path, coverage_path, audit_path],
                    fingerprint=a3_audit.to_fingerprint(note=f"rounds={round_idx} | lessons={len(plan.iter_lessons())}"),
                )
                status.unresolved_issues = []
                status.current_stage = "stage1_completed_awaiting_approval"
                status.save(project_dir)
                write_project_usage_summary(project_dir)
                return plan, coverage, audit

            blocking = audit.blocking_issues
            if not config.pipeline.auto_repair_after_stage1_audit:
                _emit(
                    f"[A4] 独立教学审计完成（共 {len(all_lessons_flat)} 节课，发现 {len(blocking)} 条阻断项 / {len(audit.issues)} 条建议），"
                    "已暂停等待你审阅决定（可直接放行，或按建议手动局部修订）。"
                )
                unresolved = [f"{i.issue_id} ({i.severity}): {i.description}" for i in blocking]
                mark_step_finished(
                    rec_a3,
                    TaskStatus.NEEDS_REVIEW,
                    [master_path, dep_path, plan_path, outline_path, coverage_path, audit_path],
                    error_message="",
                    fingerprint=a3_audit.to_fingerprint(
                        note=f"rounds={round_idx} | lessons={len(all_lessons_flat)} | needs_review"
                    ),
                )
                status.unresolved_issues = unresolved
                status.current_stage = "stage1_needs_review"
                status.save(project_dir)
                write_project_usage_summary(project_dir)
                return plan, coverage, audit

            if round_idx >= max_rounds:
                break

            # Route genuine A2 extraction misses back to Book Analyst (skip when referenced KPs already exist in master)
            _emit(f"[A4] 第 {round_idx} 轮审计提出 {len(blocking)} 条阻断项，正在触发定向自动修订...")

            def _needs_a2_reextract(issue: AuditIssue) -> bool:
                if issue.issue_type == "source_error":
                    return True
                if issue.issue_type != "missing_knowledge":
                    return False
                if issue.related_knowledge_ids and all(kid in seen_kp_ids for kid in issue.related_knowledge_ids):
                    return False
                return True

            flagged_chapters = {
                tid for issue in blocking
                if _needs_a2_reextract(issue)
                for tid in issue.target_ids if tid.startswith("CH-")
            }
            if flagged_chapters and round_idx < max_rounds:
                hint_msg = "\n".join(f"- {i.issue_id}: {i.description} ({i.recommended_action})" for i in blocking)
                updated_list: list[ChapterKnowledge] = []
                for ch, old_ck in zip(target_chapters, chapter_kps, strict=True):
                    if ch.chapter_id in flagged_chapters:
                        new_ck = await _extract_one_chapter(ch, extra_hint=f"【审核补提要求】\n{hint_msg}")
                        updated_list.append(new_ck)
                    else:
                        updated_list.append(old_ck)
                chapter_kps = updated_list

            # In hierarchical mode, only invalidate the batch(es) touched by blocking target_ids!
            if use_hierarchical:
                flagged_targets = {tid for iss in blocking for tid in iss.target_ids}
                invalidated_any = False
                for b_idx, (_, b_cids, _) in enumerate(batches):
                    b_lids = batch_lid_ranges.get(b_idx, set())
                    if (flagged_targets & b_lids) or (flagged_targets & set(b_cids)) or (flagged_chapters & set(b_cids)):
                        batch_bundles.pop(b_idx, None)
                        invalidated_any = True
                if not invalidated_any:
                    batch_bundles.clear()

            repair_feedback = "\n".join(
                f"- [{i.severity}] {i.issue_type} (targets={i.target_ids}): {i.description} -> 建议：{i.recommended_action}"
                for i in blocking
            )

        a3_fp = a3_audit.to_fingerprint(note=f"rounds={max_rounds} | needs_review")

    # Max repair rounds reached with open blocking issues -> pause for human review
    unresolved = [f"{i.issue_id} ({i.severity}): {i.description}" for i in (last_audit.blocking_issues if last_audit else [])]
    mark_step_finished(
        rec_a3,
        TaskStatus.NEEDS_REVIEW,
        [master_path, dep_path, plan_path, outline_path, coverage_path, audit_path],
        error_message=f"Reached max repair rounds ({max_rounds}) with {len(unresolved)} open blocking issue(s).",
        fingerprint=a3_fp,
    )
    status.unresolved_issues = unresolved
    status.current_stage = "stage1_needs_review"
    status.save(project_dir)
    write_project_usage_summary(project_dir)
    assert last_plan is not None and last_coverage is not None and last_audit is not None
    return last_plan, last_coverage, last_audit
