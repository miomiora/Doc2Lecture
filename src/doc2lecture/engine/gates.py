"""Hard programmatic gate validators (existence, schema invariants, DAG acyclicity, coverage, SVG safety)."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from collections import defaultdict, deque

from doc2lecture.schemas.common import Difficulty, Importance
from doc2lecture.schemas.stage1 import (
    BookStructure,
    ChapterKnowledge,
    CoverageReport,
    CoverageTierStat,
    CurriculumPlan,
    KnowledgeDependencyGraph,
    KnowledgeMaster,
)
from doc2lecture.schemas.stage2 import LessonScript, LessonSpec
from doc2lecture.schemas.stage3 import AssetManifest, Storyboard


class GateError(RuntimeError):
    """Raised when a deterministic stage gate fails."""

    def __init__(self, gate_name: str, errors: list[str]) -> None:
        self.gate_name = gate_name
        self.errors = errors
        joined = "; ".join(errors)
        super().__init__(f"[{gate_name}] Gate failed ({len(errors)} error(s)): {joined}")


def validate_book_structure(structure: BookStructure, total_pdf_pages: int) -> list[str]:
    errors: list[str] = []
    if not structure.chapters:
        errors.append("book_structure.chapters must not be empty.")
    seen_ids: set[str] = set()
    for ch in structure.chapters:
        if ch.chapter_id in seen_ids:
            errors.append(f"Duplicate chapter_id: {ch.chapter_id}")
        seen_ids.add(ch.chapter_id)
        if ch.start_pdf_page < 1 or ch.end_pdf_page < ch.start_pdf_page or ch.end_pdf_page > total_pdf_pages:
            errors.append(
                f"Invalid page range for {ch.chapter_id}: [{ch.start_pdf_page}, {ch.end_pdf_page}] (PDF has {total_pdf_pages} pages)."
            )
    return errors


def validate_chapter_knowledge(
    chapter_kp: ChapterKnowledge,
    existing_kp_ids: set[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not chapter_kp.knowledge_points and not chapter_kp.empty_reason.strip():
        errors.append(f"Chapter {chapter_kp.chapter_id} has 0 knowledge points without empty_reason.")
    local_ids: set[str] = set()
    for kp in chapter_kp.knowledge_points:
        if kp.knowledge_id in local_ids:
            errors.append(f"Duplicate KP ID inside {chapter_kp.chapter_id}: {kp.knowledge_id}")
        if existing_kp_ids and kp.knowledge_id in existing_kp_ids:
            errors.append(f"Globally duplicate KP ID: {kp.knowledge_id}")
        local_ids.add(kp.knowledge_id)
        if kp.importance in (Importance.CORE, Importance.IMPORTANT) and not kp.source.pdf_pages:
            errors.append(f"{kp.knowledge_id} ({kp.importance}) is missing source.pdf_pages.")
    return errors


def detect_dag_cycles(dep_graph: KnowledgeDependencyGraph) -> list[str]:
    adj: dict[str, set[str]] = defaultdict(set)
    in_deg: dict[str, int] = defaultdict(int)
    nodes: set[str] = set()
    for edge in dep_graph.edges:
        if edge.from_kp_id == edge.to_kp_id:
            return [edge.from_kp_id]
        nodes.add(edge.from_kp_id)
        nodes.add(edge.to_kp_id)
        if edge.to_kp_id not in adj[edge.from_kp_id]:
            adj[edge.from_kp_id].add(edge.to_kp_id)
            in_deg[edge.to_kp_id] += 1
            in_deg.setdefault(edge.from_kp_id, 0)

    queue = deque([n for n in nodes if in_deg[n] == 0])
    visited = 0
    while queue:
        curr = queue.popleft()
        visited += 1
        for nxt in adj[curr]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                queue.append(nxt)

    if visited == len(nodes):
        return []
    return sorted([n for n in nodes if in_deg[n] > 0])


def max_curriculum_lessons_for_kps(total_kps: int) -> int:
    """Maximum allowed lesson count before the anti-fragmentation hard gate triggers."""
    if total_kps <= 0:
        return 0
    return max(3, math.ceil(total_kps / 1.8))


def compute_and_validate_curriculum(
    master: KnowledgeMaster,
    dep_graph: KnowledgeDependencyGraph,
    plan: CurriculumPlan,
) -> tuple[CoverageReport, list[str]]:
    errors: list[str] = []
    kp_map = {kp.knowledge_id: kp for kp in master.knowledge_points}
    if len(kp_map) != len(master.knowledge_points):
        errors.append("Duplicate knowledge_id detected in knowledge_master.json.")

    cycle_nodes = detect_dag_cycles(dep_graph)
    if cycle_nodes:
        errors.append(f"Knowledge dependency graph contains cycle(s) involving: {', '.join(cycle_nodes[:8])}")

    mapped_kps: set[str] = set()
    seen_lesson_ids: set[str] = set()
    lessons = plan.iter_lessons()
    if not lessons:
        errors.append("CurriculumPlan contains 0 lessons.")

    for _, _, lesson in lessons:
        if lesson.lesson_id in seen_lesson_ids:
            errors.append(f"Duplicate lesson_id: {lesson.lesson_id}")
        seen_lesson_ids.add(lesson.lesson_id)
        if lesson.duration_minutes <= 0:
            errors.append(f"Lesson {lesson.lesson_id} has non-positive duration_minutes={lesson.duration_minutes}.")
        if not lesson.knowledge_points:
            errors.append(f"Lesson {lesson.lesson_id} has 0 knowledge_points.")
        for kp_id in lesson.knowledge_points:
            if kp_id not in kp_map:
                errors.append(f"Lesson {lesson.lesson_id} references unknown KP {kp_id}.")
            else:
                mapped_kps.add(kp_id)

    def _stat_for(tier: Importance | None) -> CoverageTierStat:
        pool = [
            kp.knowledge_id
            for kp in master.knowledge_points
            if (tier is None or kp.importance == tier)
        ]
        if not pool:
            return CoverageTierStat(total=0, mapped=0, unmapped_ids=[], coverage_rate=1.0)
        unmapped = [kid for kid in pool if kid not in mapped_kps]
        mapped_cnt = len(pool) - len(unmapped)
        return CoverageTierStat(
            total=len(pool),
            mapped=mapped_cnt,
            unmapped_ids=unmapped,
            coverage_rate=round(mapped_cnt / len(pool), 4),
        )

    report = CoverageReport(
        core=_stat_for(Importance.CORE),
        important=_stat_for(Importance.IMPORTANT),
        supplementary=_stat_for(Importance.SUPPLEMENTARY),
        overall=_stat_for(None),
        dag_is_acyclic=(len(cycle_nodes) == 0),
        cycle_nodes=cycle_nodes,
    )

    if report.core.unmapped_ids:
        errors.append(
            f"Core knowledge coverage is {report.core.coverage_rate * 100:.1f}% (<100%); unmapped: {', '.join(report.core.unmapped_ids)}"
        )

    total_kps = len(master.knowledge_points)
    if len(lessons) >= 5 and total_kps > 0:
        max_reasonable_lessons = max_curriculum_lessons_for_kps(total_kps)
        if len(lessons) > max_reasonable_lessons:
            errors.append(
                f"Curriculum over-fragmented: planned {len(lessons)} lessons for {total_kps} knowledge points "
                f"(max allowed: {max_reasonable_lessons}, target >= 2 KPs per lesson). "
                "Merge closely related knowledge points into cohesive 6-15 min lessons."
            )

    # Anti-cramming & curriculum coherence gates
    overloaded_lessons: list[str] = []
    mechanical_5_count = 0
    uniform_10_count = 0
    for _, _, lesson in lessons:
        n_kps = len(lesson.knowledge_points)
        hard_kps = sum(
            1
            for kid in lesson.knowledge_points
            if kid in kp_map and kp_map[kid].difficulty == Difficulty.HARD
        )
        if n_kps >= 6 or (hard_kps >= 4 and lesson.duration_minutes <= 12):
            overloaded_lessons.append(
                f"{lesson.lesson_id}({n_kps} KPs, {hard_kps} hard, {lesson.duration_minutes}m)"
            )
        if lesson.duration_minutes == 10:
            uniform_10_count += 1
        if n_kps == 5:
            try:
                nums = [int(kid.split("-")[-1]) for kid in lesson.knowledge_points]
                if nums == list(range(nums[0], nums[0] + 5)) and (nums[0] - 1) % 5 == 0:
                    mechanical_5_count += 1
            except (ValueError, IndexError):
                pass
        for pre_id in lesson.prerequisites:
            if pre_id not in seen_lesson_ids:
                errors.append(
                    f"Lesson {lesson.lesson_id} prerequisite '{pre_id}' is not a valid lesson_id."
                )

    if overloaded_lessons:
        errors.append(
            "Lesson overload detected (too many KPs/hard concepts crammed into one short lesson): "
            + ", ".join(overloaded_lessons[:6])
            + ". Split heavy lessons into focused 2~3 KP units or allocate 14~18 minutes."
        )

    if len(lessons) >= 8:
        mech_ratio = mechanical_5_count / float(len(lessons))
        unif_ratio = uniform_10_count / float(len(lessons))
        if mech_ratio >= 0.70 and unif_ratio >= 0.85:
            errors.append(
                f"Mechanical 5-KP / uniform 10-min slicing detected ({mechanical_5_count}/{len(lessons)} lessons are sequential 5-KP blocks, "
                f"{uniform_10_count}/{len(lessons)} are hardcoded 10m). Regroup lessons by thematic & source_section boundaries (2~3 cohesive KPs per lesson) with realistic durations."
            )

    return report, errors


def validate_lesson_script(spec: LessonSpec, script: LessonScript) -> list[str]:
    errors: list[str] = []
    if not script.paragraphs:
        errors.append("Script has 0 paragraphs.")
        return errors

    seen_pids: set[str] = set()
    covered_kps: set[str] = set()
    allowed_kps = set(spec.knowledge_points) | set(spec.prerequisites)

    for idx, p in enumerate(script.paragraphs, start=1):
        expected_pid = f"P-{idx:03d}"
        if p.paragraph_id in seen_pids:
            errors.append(f"Duplicate paragraph_id: {p.paragraph_id}")
        seen_pids.add(p.paragraph_id)
        if not re.match(r"^P-\d{3}$", p.paragraph_id):
            errors.append(f"Invalid paragraph_id format '{p.paragraph_id}' (expected e.g. '{expected_pid}').")
        if not p.narration.strip():
            errors.append(f"Paragraph {p.paragraph_id} has empty narration.")
        for kid in p.related_knowledge_ids:
            if kid not in allowed_kps:
                errors.append(f"Paragraph {p.paragraph_id} references unexpected KP '{kid}'.")
            covered_kps.add(kid)

    missing_target_kps = [kid for kid in spec.knowledge_points if kid not in covered_kps]
    if missing_target_kps:
        errors.append(f"Script failed to cover required lesson KPs: {', '.join(missing_target_kps)}")

    return errors


def validate_storyboard_and_assets(
    script: LessonScript,
    storyboard: Storyboard,
    manifest: AssetManifest,
) -> list[str]:
    errors: list[str] = []
    if not storyboard.scenes:
        errors.append("Storyboard contains 0 scenes.")
        return errors

    seen_sids: set[str] = set()
    covered_pids: list[str] = []
    referenced_assets: set[str] = set()

    for idx, sc in enumerate(storyboard.scenes, start=1):
        if sc.scene_id in seen_sids:
            errors.append(f"Duplicate scene_id: {sc.scene_id}")
        seen_sids.add(sc.scene_id)
        if sc.sequence != idx:
            errors.append(f"Scene {sc.scene_id} sequence={sc.sequence} is not contiguous (expected {idx}).")
        if sc.audio_end_ms <= sc.audio_start_ms:
            errors.append(
                f"Scene {sc.scene_id} has invalid audio span [{sc.audio_start_ms}, {sc.audio_end_ms}]."
            )
        if idx == 1 and sc.audio_start_ms != 0:
            errors.append(f"First scene {sc.scene_id} must start at audio_start_ms=0 (got {sc.audio_start_ms}).")
        if idx > 1:
            prev_end = storyboard.scenes[idx - 2].audio_end_ms
            if sc.audio_start_ms != prev_end:
                errors.append(
                    f"Audio gap/overlap between scenes #{idx - 1} (end={prev_end}) and #{idx} (start={sc.audio_start_ms})."
                )
        if not sc.asset_ids:
            errors.append(f"Scene {sc.scene_id} has no asset_ids.")
        referenced_assets.update(sc.asset_ids)
        covered_pids.extend(sc.paragraph_ids)

    expected_pids = {p.paragraph_id for p in script.paragraphs}
    missing_pids = expected_pids - set(covered_pids)
    if missing_pids:
        errors.append(f"Storyboard missed script paragraphs: {', '.join(sorted(missing_pids))}")

    defined_assets = {a.asset_id: a for a in manifest.assets}
    if len(defined_assets) != len(manifest.assets):
        errors.append("Duplicate asset_id in asset_manifest.json.")

    undefined = referenced_assets - set(defined_assets.keys())
    if undefined:
        errors.append(f"Storyboard references undefined assets: {', '.join(sorted(undefined))}")

    orphan = set(defined_assets.keys()) - referenced_assets
    if orphan:
        errors.append(f"AssetManifest contains orphan assets unused by any scene: {', '.join(sorted(orphan))}")

    for asset in manifest.assets:
        if asset.asset_type == "remotion_motion" and asset.duration_ms > 60_000:
            errors.append(
                f"Asset {asset.asset_id} (remotion_motion) duration {asset.duration_ms}ms exceeds Remotion 60s hard limit."
            )

    return errors


_W3C_NS_RE = re.compile(r"https?://www\.w3\.org/\d{4}/[a-zA-Z0-9/_-]+", re.IGNORECASE)
_EXTERNAL_URL_RE = re.compile(r"(https?://|//cdn\.|@import\s+url\()", re.IGNORECASE)
_PROPRIETARY_FONT_RE = re.compile(
    r"(microsoft\s*yahei|微软雅黑|pingfang\s*sc|苹方|hiragino\s*sans|simhei|simsun|consolas)",
    re.IGNORECASE,
)


def _check_proprietary_fonts(code_text: str) -> list[str]:
    match = _PROPRIETARY_FONT_RE.search(code_text)
    if match:
        return [
            f"Forbidden proprietary font '{match.group(0)}' detected. "
            "Use open-source fonts only: 'Noto Sans SC', 'Inter', sans-serif and 'JetBrains Mono', monospace."
        ]
    return []


def validate_svg_code(svg_text: str, expected_width: int = 1920, expected_height: int = 1080) -> list[str]:
    """Static validation before sending SVG to local Playwright visual renderer."""
    errors: list[str] = []
    cleaned = svg_text.strip()
    if not cleaned:
        return ["SVG content is empty."]

    # Allow standard W3C XML/SVG namespace URIs while blocking external URLs
    scrubbed = _W3C_NS_RE.sub("", cleaned)
    if _EXTERNAL_URL_RE.search(scrubbed):
        errors.append("SVG contains forbidden external URL/resource reference (must be 100% self-contained offline).")

    errors.extend(_check_proprietary_fonts(cleaned))

    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError as exc:
        return [f"Malformed SVG XML: {exc}"]

    tag = root.tag.split("}")[-1].lower()
    if tag != "svg":
        errors.append(f"Root XML element must be <svg>, got <{tag}>.")

    view_box = root.attrib.get("viewBox", "").strip()
    expected_vb = f"0 0 {expected_width} {expected_height}"
    if view_box != expected_vb:
        errors.append(f"SVG viewBox must be '{expected_vb}', got '{view_box or 'MISSING'}'.")

    return errors


def validate_html_anim_code(html_text: str) -> list[str]:
    """Static validation before sending deterministic HTML animation to local Playwright visual renderer."""
    errors: list[str] = []
    cleaned = html_text.strip()
    if not cleaned:
        return ["HTML animation content is empty."]

    scrubbed = _W3C_NS_RE.sub("", cleaned)
    if _EXTERNAL_URL_RE.search(scrubbed):
        errors.append("HTML contains forbidden external URL/resource reference (must be 100% self-contained offline).")

    errors.extend(_check_proprietary_fonts(cleaned))

    lower = cleaned.lower()
    if "<html" not in lower or "<body" not in lower:
        errors.append("HTML animation must be a complete document containing <html> and <body>.")

    if not re.search(
        r"(?:window|globalThis|self)\s*(?:\.\s*renderAt|\[\s*['\"]renderAt['\"]\s*\])\s*=|Object\.defineProperty\(\s*(?:window|globalThis)\s*,\s*['\"]renderAt['\"]",
        cleaned,
    ):
        errors.append("HTML animation must define deterministic `window.renderAt = function(seconds) { ... }`.")

    if "math.random(" in lower:
        errors.append("HTML animation must not call Math.random() (frame rendering must be 100% deterministic).")

    return errors


_REMOTION_ALLOWED_IMPORTS = frozenset(
    {"react", "remotion", "@remotion/paths", "@remotion/layout-utils", "./d2l-kit"}
)
_TSX_IMPORT_FROM_RE = re.compile(r"""(?:from\s+|import\s*\(\s*)['"]([^'"]+)['"]""")
_TSX_CSS_TRANSITION_RE = re.compile(r"""\b(?:transition|transitionProperty|animation)\s*:\s*['"`]""", re.IGNORECASE)
_TSX_BREATHE_JITTER_RE = re.compile(
    r"""(?:scale\s*\([^)]*Math\.(?:sin|cos)|translate[XY3d]*\s*\([^)]*Math\.(?:sin|cos)|breathe\w*\s*=\s*[^;\n]*Math\.(?:sin|cos))""",
    re.IGNORECASE,
)


def validate_remotion_tsx_code(tsx_text: str) -> list[str]:
    """Static validation before staging a Remotion scene.tsx to the native motion_render engine."""
    errors: list[str] = []
    cleaned = tsx_text.strip()
    if not cleaned:
        return ["Remotion TSX content is empty."]

    scrubbed = _W3C_NS_RE.sub("", cleaned)
    if _EXTERNAL_URL_RE.search(scrubbed):
        errors.append("Remotion TSX contains forbidden external URL/resource reference (must be self-contained offline).")

    errors.extend(_check_proprietary_fonts(cleaned))

    if "export default" not in cleaned:
        errors.append("Remotion scene must contain `export default function Scene...`.")

    disallowed_imports: list[str] = []
    for mod in _TSX_IMPORT_FROM_RE.findall(cleaned):
        if mod in _REMOTION_ALLOWED_IMPORTS or mod.startswith("./d2l-kit/"):
            continue
        disallowed_imports.append(mod)
    if disallowed_imports:
        uniq = sorted(set(disallowed_imports))
        errors.append(
            f"Remotion TSX imports disallowed module(s): {', '.join(uniq)}. "
            "Only 'react', 'remotion', '@remotion/paths', '@remotion/layout-utils', and './d2l-kit' are permitted."
        )

    uses_d2l_kit = bool(re.search(r"""from\s+['"]\.\/d2l-kit(?:\/[^'"]+)?['"]""", cleaned))
    if not uses_d2l_kit:
        if "from 'remotion'" not in cleaned and 'from "remotion"' not in cleaned:
            errors.append("Remotion scene must import primitives from 'remotion' (or './d2l-kit').")

        if "useCurrentFrame" not in cleaned:
            errors.append("Remotion scene must call `useCurrentFrame()` for frame-driven motion (or use './d2l-kit' cards).")

    if "Math.random(" in cleaned:
        errors.append("Remotion scene must not call Math.random() (parallel frame rendering must be deterministic).")

    if _TSX_CSS_TRANSITION_RE.search(cleaned) or "@keyframes" in cleaned.lower():
        errors.append(
            "Remotion scene must not use CSS `transition`, `animation`, or `@keyframes` "
            "(causes non-deterministic frame flicker under multi-tab rendering); drive all motion from `useCurrentFrame()`."
        )

    if _TSX_BREATHE_JITTER_RE.search(cleaned):
        errors.append(
            "Remotion scene applies Math.sin/Math.cos breathing/floating jitter to scale/translate; "
            "remove sinusoidal card motion so text remains 1:1 pixel-sharp."
        )

    return errors


_HTML_D_DECL_RE = re.compile(r"\b(?:var|let|const)\s+D\s*=\s*(\d+(?:\.\d+)?)\s*[;,\n]")
_CUE_TRIGGER_RE = re.compile(r"t=(\d+(?:\.\d+)?)s")
_SCRIPT_TAG_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_HTML_TIME_TRIGGER_PATTERNS = (
    re.compile(
        r"D2L\.(?:reveal|revealSpring|fade|prog|spring|win|spotlight|drawPath|pulseAlong|countUp)\s*\([^,]+,\s*[a-zA-Z_$][\w$]*\s*,\s*(\d+(?:\.\d+)?)"
    ),
    re.compile(r"\b(?:t|sec)\s*>=?\s*(\d+(?:\.\d+)?)"),
)
_TSX_TIME_TRIGGER_PATTERNS = (
    re.compile(r"\bt\s*>=?\s*(\d+(?:\.\d+)?)"),
    re.compile(r"\b(?:startSec|enterSec|loopHighlightSec|shiftSec|pulseStartSec)\s*:\s*(\d+(?:\.\d+)?)"),
    re.compile(r"\bhighlight\s*:\s*\[\s*(\d+(?:\.\d+)?)"),
    re.compile(r"\b(\d+(?:\.\d+)?)\s*\*\s*fps\b"),
)
_ARRAY_TIMES_RE = re.compile(
    r"\b(?:HIGHLIGHT_TIMES|BEAT_TIMES|STARTS)\s*=\s*\[([0-9.,\s]+)\]"
)


def _extract_user_script_body(code: str, lang: str) -> str:
    if lang != "html":
        return code
    parts: list[str] = []
    for attrs, body in _SCRIPT_TAG_RE.findall(code or ""):
        if "d2l-stage-runtime-js" in attrs:
            continue
        parts.append(body)
    return "\n".join(parts)


_CUSTOM_LATE_KEY_RE = re.compile(
    r"(?:\b(?:t|start|startSec|endSec|hl|hs|s|at|begin|trigger|enter|time)\s*:\s*|\bprog\s*\(\s*t\s*,\s*)(\d+(?:\.\d+)?)"
)
_HTML_DATA_TIME_ATTR_RE = re.compile(r"""\bdata-(?:s|t|start|at|time)\s*=\s*["'](\d+(?:\.\d+)?)["']""", re.IGNORECASE)
_JS_NUM_ARRAY_RE = re.compile(r"[:=]\s*(\[[\s\[\]0-9.,]+\])")
_JS_SCALAR_TIME_VAR_RE = re.compile(r"\b([A-Za-z_$][\w$]*)\s*=\s*(\d+\.\d+)\b")
_NON_TRIGGER_VAR_NAMES = frozenset({"d", "dur", "duration", "fps", "width", "height", "w", "h", "pi"})


def _has_late_custom_schedule(
    code: str,
    body: str,
    *,
    lang: str,
    min_expected: float,
    duration_s: float,
) -> bool:
    """Detect valid late-timeline schedules stored in D2L.camera keyframes, JS arrays/vars, or data-* attrs."""
    upper = duration_s + 2.0
    body_no_d = _HTML_D_DECL_RE.sub("", body)

    # 1. Object-literal timing keys (e.g. D2L.camera `{t: 22.70}`, `{start: 16.81}`) or `prog(t, 14.57, ...)`
    for m in _CUSTOM_LATE_KEY_RE.findall(body_no_d):
        val = float(m)
        if min_expected <= val <= upper:
            return True

    # 2. HTML data-s / data-t / data-start timing attributes
    if lang == "html":
        for m in _HTML_DATA_TIME_ATTR_RE.findall(code or ""):
            val = float(m)
            if min_expected <= val <= upper:
                return True

    # 3. Numeric timestamp arrays/tuples (e.g. `var HI=[2.57,4.89,12.09]`, `var wins=[[0,4.81],[17.13,22.57]]`)
    for arr_raw in _JS_NUM_ARRAY_RE.findall(body_no_d):
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", arr_raw)]
        if len(nums) >= 2 and all(0.0 <= n <= upper for n in nums):
            has_increasing = any(nums[i] < nums[i + 1] for i in range(len(nums) - 1))
            if has_increasing and max(nums) >= min_expected:
                return True

    # 4. Named float timestamp constants referenced inside renderAt (e.g. `var S1=5.05, S2=10.57, S3=16.65;`)
    render_split = re.split(r"\brenderAt\s*=", body_no_d, maxsplit=1)
    if len(render_split) == 2:
        preamble, render_body = render_split
        for var_name, raw_val in _JS_SCALAR_TIME_VAR_RE.findall(preamble):
            if var_name.lower() in _NON_TRIGGER_VAR_NAMES:
                continue
            val = float(raw_val)
            if min_expected <= val <= upper and re.search(rf"\b{re.escape(var_name)}\b", render_body):
                return True

    return False


def validate_animation_timing_sync(
    code: str,
    *,
    lang: str,
    duration_s: float,
    timing_cues: str = "",
) -> list[str]:
    """Static timing sanity check ensuring Stage 4 animation triggers stay synced with scene duration & cues."""
    if duration_s < 3.0 or not timing_cues.strip():
        return []

    errors: list[str] = []
    body = _extract_user_script_body(code, lang)
    if not body.strip():
        return []

    if lang == "html":
        m_d = _HTML_D_DECL_RE.search(body)
        if m_d:
            declared_d = float(m_d.group(1))
            tol = max(2.0, duration_s * 0.15)
            if abs(declared_d - duration_s) > tol:
                errors.append(
                    f"HTML animation declared total duration D={declared_d:.2f}s, which diverges from scene duration {duration_s:.2f}s "
                    f"(allowed ±{tol:.1f}s). Set `var D = {duration_s:.2f};` so progress & beat triggers match audio."
                )

    patterns = _HTML_TIME_TRIGGER_PATTERNS if lang == "html" else _TSX_TIME_TRIGGER_PATTERNS
    triggers: list[float] = []
    for pat in patterns:
        for val in pat.findall(body):
            try:
                fval = float(val)
                if 0.0 <= fval <= 180.0:
                    triggers.append(fval)
            except ValueError:
                continue
    # Only interpret HIGHLIGHT_TIMES / STARTS as seconds when code is HTML or compares `t >=` (not frame indices)
    if lang == "html" or re.search(r"\bt\s*>=?\s*(?:HIGHLIGHT_TIMES|BEAT_TIMES|STARTS)", body):
        for arr_txt in _ARRAY_TIMES_RE.findall(body):
            for tok in arr_txt.split(","):
                tok = tok.strip()
                if not tok:
                    continue
                try:
                    fval = float(tok)
                    if 0.0 <= fval <= 180.0:
                        triggers.append(fval)
                except ValueError:
                    continue

    if not triggers:
        return errors

    # Check 1: triggers strictly beyond scene end (never fire on screen!)
    out_of_range = sorted({round(v, 2) for v in triggers if v > duration_s + 2.5})
    if out_of_range:
        errors.append(
            f"Animation trigger timestamp(s) {out_of_range[:4]} exceed scene duration {duration_s:.2f}s and will never appear. "
            "Align all trigger times to relative seconds inside [0, D] from speech timing_cues."
        )

    # Check 2: for >= 15s scenes with late speech cues, catch scenes whose triggers all finish in the first few seconds
    # (Skip if code also uses custom helper arrays/functions with numeric literals >= min_expected, to avoid false positives.)
    cue_ts = [float(x) for x in _CUE_TRIGGER_RE.findall(timing_cues)]
    has_late_cues = bool(cue_ts and max(cue_ts) >= duration_s * 0.5)
    uses_normalized_progress = bool(
        re.search(r"\bprogress\s*>=?|\bt\s*/\s*D\b|frame\s*/\s*durationInFrames", body)
    )
    if duration_s >= 15.0 and has_late_cues and not uses_normalized_progress:
        max_trig = max(triggers)
        min_expected = max(3.5, duration_s * 0.25)
        if max_trig < min_expected:
            if not _has_late_custom_schedule(code, body, lang=lang, min_expected=min_expected, duration_s=duration_s):
                errors.append(
                    f"Animation triggers finish too early (max trigger t={max_trig:.2f}s for a {duration_s:.1f}s scene with speech cues up to {max(cue_ts):.1f}s). "
                    "Distribute card reveals and focus highlights across the full speech timing_cues timeline."
                )

    return errors
