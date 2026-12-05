"""Stage 2: Deterministic Material Assembly -> Script Writer -> Parallel Dual Audit -> Surgical Repair."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from typing import Any, Callable

from doc2lecture.compilers.material_builder import (
    build_material_pack,
    derive_lesson_spec,
    derive_related_knowledge,
)
from doc2lecture.config import AppConfig
from doc2lecture.engine.gates import GateError, validate_lesson_script
from doc2lecture.engine.observability import audit_context, local_engine_fingerprint, write_lesson_usage_report
from doc2lecture.engine.state import (
    LessonStatus,
    ProjectStatus,
    TaskStatus,
    compute_inputs_hash,
    mark_step_finished,
    mark_step_running,
)
from doc2lecture.gateways.llm_client import LLMGatewayProtocol
from doc2lecture.prompts import (
    PEDAGOGY_SCRIPT_AUDITOR_SYSTEM,
    SCRIPT_REVISER_SYSTEM,
    SCRIPT_WRITER_SYSTEM,
    TECH_SCRIPT_AUDITOR_SYSTEM,
    UNIFIED_SCRIPT_AUDITOR_SYSTEM,
)
from doc2lecture.schemas.common import AuditIssue, AuditReport, AuditVerdict
from doc2lecture.schemas.stage1 import CurriculumPlan, KnowledgeMaster, ParsedBook
from doc2lecture.schemas.stage2 import (
    LessonScript,
    LessonSpec,
    MaterialPack,
    RevisionLog,
    RevisionRecord,
)


def _compact_json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def normalize_lesson_script(
    script: LessonScript,
    spec: LessonSpec,
    lesson_id: str,
    version: int,
) -> None:
    """Renumber P-xxx IDs and deterministically backfill `related_knowledge_ids` from `source_mapping`.

    Prevents spurious full-script LLM rewrites when `script_writer` populates `source_mapping[].knowledge_id`
    while leaving `related_knowledge_ids` empty.
    """
    script.lesson_id = lesson_id
    script.version = version
    allowed_kps = set(spec.knowledge_points) | set(spec.prerequisites)
    for i, p in enumerate(script.paragraphs, start=1):
        p.paragraph_id = f"P-{i:03d}"
        merged_kps: list[str] = []
        for kid in p.related_knowledge_ids:
            if kid in allowed_kps and kid not in merged_kps:
                merged_kps.append(kid)
        for sm in p.source_mapping:
            if sm.knowledge_id in allowed_kps and sm.knowledge_id not in merged_kps:
                merged_kps.append(sm.knowledge_id)
        p.related_knowledge_ids = merged_kps


def _format_lesson_context_prefix(
    spec: LessonSpec,
    material: MaterialPack,
    *,
    include_excerpts: bool = True,
) -> str:
    """Stable, deduplicated lesson context prefix (omits nested material.lesson_spec) for high KV cache reuse."""
    exclude_fields: set[str] = {"lesson_spec"}
    if not include_excerpts:
        exclude_fields.add("source_page_excerpts")
    spec_json = _compact_json(spec.model_dump())
    mat_json = _compact_json(material.model_dump(exclude=exclude_fields))
    label = "完整教学资料包（含知识点要求与原书页原文）" if include_excerpts else "教学资料包知识点要求"
    return f"当前课程规格（lesson_spec）：\n{spec_json}\n\n{label}：\n{mat_json}"


def _truncate_text(text: str, limit: int = 240) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _format_prior_audit_history(
    prior_audits: list[AuditReport],
    round_idx: int,
    *,
    is_arbitration: bool = False,
) -> str:
    """Append concise prior-round audit memory at the prompt tail (preserves KV prefix cache)."""
    if not prior_audits:
        return ""
    lines: list[str] = []
    for rep in prior_audits:
        blocking = rep.blocking_issues
        non_blocking = [
            iss for iss in rep.issues if iss.status == "open" and iss not in blocking
        ]
        lines.append(f"- 第 {rep.round_index} 轮审核（verdict={rep.verdict}）：")
        for iss in blocking:
            desc = _truncate_text(iss.description, 220)
            act = _truncate_text(iss.recommended_action, 220)
            lines.append(
                f"  * [阻断 {iss.issue_id} | {iss.severity} | 段落={iss.target_ids}] {desc}"
                + (f" -> 修改要求：{act}" if act else "")
            )
        for iss in non_blocking[:6]:
            desc = _truncate_text(iss.description, 140)
            lines.append(
                f"  * [非阻断 {iss.issue_id} | {iss.severity} | 段落={iss.target_ids}] {desc}（已判定非阻断，禁止升级为阻断）"
            )

    body = "\n".join(lines)
    if is_arbitration:
        return (
            f"\n\n【前序审核与修订记录（终审仲裁模式，共 {len(prior_audits)} 轮）】\n"
            f"辅助审核模型连续 {len(prior_audits)} 轮仍未放行，以下为全部前序轮次（含刚结束一轮的辅助模型异议）：\n"
            f"{body}\n\n"
            "【终审仲裁要求】\n"
            "1. 请以原书原文（source_page_excerpts）与本课 lesson_spec 为唯一最高准绳，独立复核上述最新异议是否确属明确硬伤；\n"
            "2. 特别警惕辅助模型在多轮复审中自相矛盾、来回拉锯，或对背景段元数据、措辞偏好、原书未细分的边界解读过度挑刺；\n"
            "3. 若讲稿已忠实覆盖全部目标知识点、与原书事实一致且无严重口播污染，请直接判定 PASS（可附带 minor/suggestion 建议）；仅当仍存在确凿硬伤时维持 NEEDS_REVISION。"
        )

    return (
        f"\n\n【前序审核与修订记录（第 {round_idx} 轮复审防抖约束）】\n"
        f"以下为前序轮次已提出且已交由讲稿专家修订的记录：\n"
        f"{body}\n\n"
        "【复审硬纪律】\n"
        "1. 本轮重点核验上一轮阻断项是否已按要求落实，以及修订是否引入新的明确硬伤；\n"
        "2. 严禁自相矛盾来回拉锯：若讲稿已忠实落实上一轮修改要求且与原书原文不冲突，不得推翻上一轮要求并将其再次判为 major/critical；\n"
        "3. 严禁范围蔓延：不得将上一轮已放行段落或已标为 minor/suggestion 的细微偏好在本轮临时升级为 major/critical 阻断。"
    )


def _resolve_auditor_arbitration_model(llm: Any, config: AppConfig) -> tuple[str | None, str]:
    """Return (primary_writer_model, auditor_model) when auxiliary auditor can escalate on final round."""
    try:
        params = inspect.signature(llm.complete_structured).parameters
        supports_override = "model_override" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        supports_override = False
    if not supports_override:
        return None, ""

    live_cfg = None
    loader = getattr(llm, "_config_loader", None)
    if callable(loader):
        try:
            live_cfg = loader()
        except Exception:
            live_cfg = None
    eff_llm_cfg = live_cfg or getattr(llm, "config", None) or config.llm

    # Respect explicit user pinning of script_auditor in role_models
    if (eff_llm_cfg.role_models.get("script_auditor") or "").strip():
        return None, ""

    auditor_model = eff_llm_cfg.model_for_role("script_auditor")
    writer_model = eff_llm_cfg.model_for_role("script_writer")
    if not writer_model or auditor_model == writer_model:
        return None, auditor_model
    if eff_llm_cfg.resolve_base_url_for_role("script_auditor") != eff_llm_cfg.resolve_base_url_for_role("script_writer"):
        return None, auditor_model
    return writer_model, auditor_model


def merge_dual_script_audits(
    lesson_id: str,
    round_idx: int,
    tech_audit: AuditReport,
    ped_audit: AuditReport,
) -> AuditReport:
    """Deterministically aggregate Technical + Pedagogical audits into a single gate verdict (closes gap #5)."""
    combined_issues: list[AuditIssue] = []
    for idx, item in enumerate(tech_audit.issues, start=1):
        copied = item.model_copy(deep=True)
        copied.issue_id = f"TECH-R{round_idx}-{idx:02d}"
        combined_issues.append(copied)
    for idx, item in enumerate(ped_audit.issues, start=1):
        copied = item.model_copy(deep=True)
        copied.issue_id = f"PED-R{round_idx}-{idx:02d}"
        combined_issues.append(copied)

    report = AuditReport(
        stage="stage2_script",
        target_id=lesson_id,
        round_index=round_idx,
        verdict=AuditVerdict.PASS,
        summary=f"[技术审核] {tech_audit.summary} | [教学评审] {ped_audit.summary}",
        issues=combined_issues,
    )
    if len(report.blocking_issues) > 0 or tech_audit.verdict != AuditVerdict.PASS or ped_audit.verdict != AuditVerdict.PASS:
        if len(report.blocking_issues) > 0:
            report.verdict = AuditVerdict.NEEDS_REVISION
    return report


async def run_stage2_script(
    project_dir: Path,
    lesson_id: str,
    config: AppConfig,
    llm: LLMGatewayProtocol,
    force: bool = False,
    on_progress: Callable[[str, int | None], None] | None = None,
) -> tuple[LessonSpec, LessonScript, AuditReport]:
    def _emit(msg: str, pct: int | None = None) -> None:
        if on_progress:
            try:
                on_progress(msg, pct)
            except Exception:
                pass

    proj_status = ProjectStatus.load(project_dir)
    if not proj_status.curriculum_approved:
        raise RuntimeError(
            f"Project '{proj_status.project_id}' curriculum is not yet approved. "
            f"Run `d2l approve {proj_status.project_id}` after inspecting curriculum_outline.md."
        )
    if proj_status.approved_lessons and lesson_id not in proj_status.approved_lessons:
        raise RuntimeError(
            f"Lesson '{lesson_id}' is not in approved_lessons ({proj_status.approved_lessons})."
        )

    stage1_dir = project_dir / "stage1_curriculum"
    plan_path = stage1_dir / "curriculum_plan.json"
    master_path = stage1_dir / "knowledge_master.json"
    parsed_path = project_dir / "source" / "parsed_pages.json"

    lesson_dir = project_dir / "lessons" / lesson_id
    s2_dir = lesson_dir / "stage2_script"
    s2_dir.mkdir(parents=True, exist_ok=True)
    l_status = LessonStatus.load_or_create(proj_status.project_id, lesson_id, lesson_dir)

    spec_path = s2_dir / "lesson_spec.json"
    rel_kp_path = s2_dir / "related_knowledge.json"
    mat_path = s2_dir / "material_pack.json"
    final_json_path = s2_dir / "script_final.json"
    final_md_path = s2_dir / "script_final.md"
    rev_log_path = s2_dir / "revision_log.json"

    # -------------------------------------------------------------------------
    # B0 + B1: Deterministic derivation of lesson_spec, related_knowledge & material_pack
    # -------------------------------------------------------------------------
    b1_hash = compute_inputs_hash([plan_path, master_path, parsed_path], {"lesson_id": lesson_id})
    b1_step = l_status.steps.get("B1_material_pack")
    if not force and b1_step and b1_step.can_skip(b1_hash):
        spec = LessonSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
        material = MaterialPack.model_validate_json(mat_path.read_text(encoding="utf-8"))
        _emit(f"[B1] 命中教学资料包缓存（{len(material.target_knowledge)} 个知识点 / {len(material.source_page_excerpts)} 页原文）", 15)
    else:
        _emit("[B1] 正在拼装本课知识点与原书页原文资料包...", 10)
        rec_b1 = mark_step_running(l_status.steps, "B1_material_pack", [plan_path, master_path, parsed_path], b1_hash)
        l_status.current_stage = "stage2_material"
        l_status.save(lesson_dir)

        plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
        master = KnowledgeMaster.model_validate_json(master_path.read_text(encoding="utf-8"))
        parsed_book = ParsedBook.model_validate_json(parsed_path.read_text(encoding="utf-8"))

        spec = derive_lesson_spec(plan, lesson_id, master=master, project_dir=project_dir)
        related = derive_related_knowledge(spec, master)
        material = build_material_pack(spec, master, parsed_book)

        if material.missing_knowledge_ids:
            err = f"Missing KPs in knowledge_master.json: {material.missing_knowledge_ids}"
            mark_step_finished(rec_b1, TaskStatus.FAILED, error_message=err)
            l_status.save(lesson_dir)
            raise GateError("B1_material_pack", [err])

        spec_path.write_text(spec.model_dump_json(indent=2), encoding="utf-8")
        rel_kp_path.write_text(related.model_dump_json(indent=2), encoding="utf-8")
        mat_path.write_text(material.model_dump_json(indent=2), encoding="utf-8")
        mark_step_finished(
            rec_b1,
            TaskStatus.SUCCESS,
            [spec_path, rel_kp_path, mat_path],
            fingerprint=local_engine_fingerprint(
                "local:material_builder",
                note=f"kps={len(material.target_knowledge)} | pages={len(material.source_page_excerpts)}",
            ),
        )
        l_status.save(lesson_dir)
        _emit(f"[B1] 资料包拼装完成（{len(material.target_knowledge)} 个目标知识点，{len(material.source_page_excerpts)} 页原书摘录）", 20)

    # -------------------------------------------------------------------------
    # B2 + B3 + B4 + B5: Script Generation + Dual Parallel Audit + Surgical Revision Loop
    # -------------------------------------------------------------------------
    b2_hash = compute_inputs_hash([spec_path, mat_path])
    b2_step = l_status.steps.get("B2_script_and_audit")
    latest_audit_path = s2_dir / "script_audit_final.json"
    if not force and b2_step and b2_step.can_skip(b2_hash):
        script = LessonScript.model_validate_json(final_json_path.read_text(encoding="utf-8"))
        audit = AuditReport.model_validate_json(latest_audit_path.read_text(encoding="utf-8"))
        _emit(f"[B2] 命中讲稿与双审缓存（v{script.version}，共 {len(script.paragraphs)} 段）", 100)
        return spec, script, audit

    rec_b2 = mark_step_running(l_status.steps, "B2_script_and_audit", [spec_path, mat_path], b2_hash)
    l_status.current_stage = "stage2_writing"
    l_status.save(lesson_dir)
    _emit(f"[B2] 正在调用讲稿专家撰写《{spec.lesson_title}》口播逐字稿初稿...", 30)

    lesson_ctx_prefix = _format_lesson_context_prefix(spec, material, include_excerpts=True)
    write_prompt = lesson_ctx_prefix
    with audit_context(
        project_dir=project_dir,
        stage="stage2",
        step_id="B2_script_and_audit",
        lesson_id=lesson_id,
    ) as b2_audit:
        script = await llm.complete_structured(
            role="script_writer",
            system_prompt=SCRIPT_WRITER_SYSTEM,
            user_prompt=write_prompt,
            response_model=LessonScript,
        )
        normalize_lesson_script(script, spec, lesson_id, version=1)

        rev_log = RevisionLog(lesson_id=lesson_id)
        max_rounds = max(1, config.pipeline.max_stage2_repair_rounds)
        prior_audits: list[AuditReport] = []
        last_audit: AuditReport | None = None

        for round_idx in range(1, max_rounds + 1):
            draft_path = s2_dir / f"script_draft_v{round_idx}.json"
            draft_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")

            # Hard programmatic gate before spending audit tokens
            gate_errs = validate_lesson_script(spec, script)
            if gate_errs:
                if round_idx == max_rounds:
                    mark_step_finished(
                        rec_b2,
                        TaskStatus.FAILED,
                        error_message="; ".join(gate_errs),
                        fingerprint=b2_audit.to_fingerprint(note=f"rounds={round_idx}"),
                    )
                    l_status.save(lesson_dir)
                    write_lesson_usage_report(project_dir, lesson_id)
                    raise GateError("B2_script_gate", gate_errs)
                rev_prompt = (
                    f"{lesson_ctx_prefix}\n\n"
                    f"当前讲稿 JSON：\n{_compact_json(script.model_dump())}\n\n"
                    "程序闸门检测到结构/覆盖率问题，请立即修复：\n- " + "\n- ".join(gate_errs)
                )
                script = await llm.complete_structured(
                    role="script_writer",
                    system_prompt=SCRIPT_REVISER_SYSTEM,
                    user_prompt=rev_prompt,
                    response_model=LessonScript,
                )
                normalize_lesson_script(script, spec, lesson_id, version=round_idx + 1)
                continue

            # Technical + Pedagogical Audit (B3): unified single-call by default (cuts audit tokens ~50%+)
            script_compact = _compact_json(script.model_dump())
            history_block = _format_prior_audit_history(prior_audits, round_idx)
            audit_input = f"{lesson_ctx_prefix}\n\n待审核讲稿（v{script.version}）：\n{script_compact}{history_block}"
            if config.pipeline.unified_script_audit:
                _emit(
                    f"[B3] 第 {round_idx}/{max_rounds} 轮：正在执行技术与教学联合审核（v{script.version}，共 {len(script.paragraphs)} 段）...",
                    min(85, 50 + round_idx * 12),
                )
                merged_audit = await llm.complete_structured(
                    role="script_auditor",
                    system_prompt=UNIFIED_SCRIPT_AUDITOR_SYSTEM,
                    user_prompt=audit_input,
                    response_model=AuditReport,
                )
                merged_audit.stage = "stage2_script"
                merged_audit.target_id = lesson_id
                merged_audit.round_index = round_idx
                if len(merged_audit.blocking_issues) > 0:
                    merged_audit.verdict = AuditVerdict.NEEDS_REVISION
                else:
                    merged_audit.verdict = AuditVerdict.PASS
            else:
                _emit(
                    f"[B3] 第 {round_idx}/{max_rounds} 轮：正在并行执行技术审核与教学评审（v{script.version}，共 {len(script.paragraphs)} 段）...",
                    min(85, 50 + round_idx * 12),
                )
                ped_ctx = _format_lesson_context_prefix(spec, material, include_excerpts=False)
                ped_input = f"{ped_ctx}\n\n待审核讲稿（v{script.version}）：\n{script_compact}{history_block}"
                tech_audit, ped_audit = await asyncio.gather(
                    llm.complete_structured(
                        role="script_auditor",
                        system_prompt=TECH_SCRIPT_AUDITOR_SYSTEM,
                        user_prompt=audit_input,
                        response_model=AuditReport,
                    ),
                    llm.complete_structured(
                        role="script_auditor",
                        system_prompt=PEDAGOGY_SCRIPT_AUDITOR_SYSTEM,
                        user_prompt=ped_input,
                        response_model=AuditReport,
                    ),
                )
                merged_audit = merge_dual_script_audits(lesson_id, round_idx, tech_audit, ped_audit)
            round_audit_path = s2_dir / f"script_audit_round{round_idx}.json"
            round_audit_path.write_text(merged_audit.model_dump_json(indent=2), encoding="utf-8")
            last_audit = merged_audit
            prior_audits.append(merged_audit)

            # On final round, if a lighter auxiliary auditor still failed to converge, run one arbitration
            # check with the primary writing model before halting the whole lesson in NEEDS_REVIEW.
            if not merged_audit.is_passed and round_idx == max_rounds:
                arb_model, aux_model = _resolve_auditor_arbitration_model(llm, config)
                if arb_model:
                    _emit(
                        f"⚖ [B3] 辅助审核模型（{aux_model}）连续 {max_rounds} 轮仍未放行，"
                        f"升级主模型（{arb_model}）对照原书原文与前序记录执行终审仲裁...",
                        92,
                    )
                    arb_history = _format_prior_audit_history(prior_audits, round_idx + 1, is_arbitration=True)
                    arb_input = f"{lesson_ctx_prefix}\n\n待审核讲稿（v{script.version}）：\n{script_compact}{arb_history}"
                    arb_audit = await llm.complete_structured(
                        role="script_auditor",
                        system_prompt=UNIFIED_SCRIPT_AUDITOR_SYSTEM,
                        user_prompt=arb_input,
                        response_model=AuditReport,
                        model_override=arb_model,
                    )
                    arb_audit.stage = "stage2_script"
                    arb_audit.target_id = lesson_id
                    arb_audit.round_index = round_idx
                    if len(arb_audit.blocking_issues) > 0:
                        arb_audit.verdict = AuditVerdict.NEEDS_REVISION
                    else:
                        arb_audit.verdict = AuditVerdict.PASS
                    (s2_dir / "script_audit_arbitration.json").write_text(
                        arb_audit.model_dump_json(indent=2), encoding="utf-8"
                    )
                    merged_audit = arb_audit
                    last_audit = arb_audit

            if merged_audit.is_passed:
                _emit(f"[B3] 讲稿 v{script.version} 通过技术与教学双审！", 98)
                final_json_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
                final_md_path.write_text(script.to_markdown(), encoding="utf-8")
                latest_audit_path.write_text(merged_audit.model_dump_json(indent=2), encoding="utf-8")
                rev_log_path.write_text(rev_log.model_dump_json(indent=2), encoding="utf-8")
                mark_step_finished(
                    rec_b2,
                    TaskStatus.SUCCESS,
                    [final_json_path, final_md_path, latest_audit_path, rev_log_path],
                    fingerprint=b2_audit.to_fingerprint(note=f"v{script.version} | paragraphs={len(script.paragraphs)}"),
                )
                l_status.unresolved_issues = []
                l_status.current_stage = "stage2_completed"
                l_status.save(lesson_dir)
                write_lesson_usage_report(project_dir, lesson_id)
                return spec, script, merged_audit

            if round_idx < max_rounds:
                blocking = merged_audit.blocking_issues
                target_pids = sorted({tid for iss in blocking for tid in iss.target_ids if tid.startswith("P-")})
                pids_label = ", ".join(target_pids) if target_pids else "全文"
                _emit(
                    f"⚠ [B3] 第 {round_idx}/{max_rounds} 轮发现 {len(blocking)} 项阻断问题（段落：{pids_label}），"
                    "正在对照原书原文进行局部修订...",
                    min(90, 56 + round_idx * 12),
                )
                issues_txt = "\n".join(
                    f"- [{iss.issue_id} | {iss.severity} | 段落={iss.target_ids}] {iss.description}"
                    + (f"（原书依据：{iss.evidence}）" if iss.evidence else "")
                    + f" -> 修改要求：{iss.recommended_action}"
                    for iss in blocking
                )
                prev_rev_note = ""
                if rev_log.records:
                    prev_lines = [
                        f"- 第 {rec.round_index} 轮已修订段落={rec.modified_paragraph_ids}（{rec.summary}）"
                        for rec in rev_log.records
                    ]
                    prev_rev_note = (
                        "\n\n【前序修订提醒（请保留前序合理修正，避免来回改写）】\n"
                        + "\n".join(prev_lines)
                    )
                rev_prompt = (
                    f"{lesson_ctx_prefix}\n\n"
                    f"当前讲稿（v{script.version}）：\n{script_compact}\n\n"
                    f"【审核阻断性问题清单（请对照上方原书原文重点局部修订问题段落）】\n{issues_txt}"
                    f"{prev_rev_note}"
                )
                script = await llm.complete_structured(
                    role="script_writer",
                    system_prompt=SCRIPT_REVISER_SYSTEM,
                    user_prompt=rev_prompt,
                    response_model=LessonScript,
                )
                normalize_lesson_script(script, spec, lesson_id, version=round_idx + 1)
                rev_log.records.append(
                    RevisionRecord(
                        round_index=round_idx,
                        modified_paragraph_ids=target_pids,
                        addressed_issue_ids=[iss.issue_id for iss in blocking],
                        summary=f"Addressed {len(blocking)} blocking issue(s) from round {round_idx}.",
                    )
                )

        b2_fp = b2_audit.to_fingerprint(note=f"v{script.version} | needs_review")

    # Exceeded max revision rounds -> persist latest draft & halt in NEEDS_REVIEW
    assert last_audit is not None
    final_json_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
    final_md_path.write_text(script.to_markdown(), encoding="utf-8")
    latest_audit_path.write_text(last_audit.model_dump_json(indent=2), encoding="utf-8")
    rev_log_path.write_text(rev_log.model_dump_json(indent=2), encoding="utf-8")

    unresolved = [f"{i.issue_id}: {i.description}" for i in last_audit.blocking_issues]
    mark_step_finished(
        rec_b2,
        TaskStatus.NEEDS_REVIEW,
        [final_json_path, final_md_path, latest_audit_path, rev_log_path],
        error_message=f"Script reached max revision rounds ({max_rounds}) with {len(unresolved)} open blocking issue(s).",
        fingerprint=b2_fp,
    )
    l_status.unresolved_issues = unresolved
    l_status.current_stage = "stage2_needs_review"
    l_status.save(lesson_dir)
    write_lesson_usage_report(project_dir, lesson_id)
    raise GateError("B4_script_revision_limit", unresolved)
