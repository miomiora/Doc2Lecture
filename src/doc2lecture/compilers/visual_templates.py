"""Zero-token deterministic whiteboard templates for `title_card` and `summary_card` scenes.

Renders crisp, balanced, collision-free 1920x1080 HTML (`window.renderAt(t)`) and static SVG cards
respecting the active `course_style_guide.json` palette, 100% open-source fonts, and the 145px
bottom subtitle safe zone—saving 2-3 high-token LLM calls (often 30k-45k tokens each) per lesson.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

from doc2lecture.schemas.stage3 import AssetSpec
from visual_render.stage_runtime import STAGE_RUNTIME_JS, build_stage_runtime_css, resolve_palette

_CUE_TIME_RE = re.compile(r"t=(\d+(?:\.\d+)?)s")
_CUE_LINE_RE = re.compile(r"t=(\d+(?:\.\d+)?)s\)：\s*「([^」]+)」")
_WORD_OR_CJK_RE = re.compile(r"[a-z0-9]{2,}|[\u4e00-\u9fff]+", re.IGNORECASE)


def is_deterministic_card_eligible(
    asset: AssetSpec,
    *,
    scene_index: int | None = None,
    total_scenes: int | None = None,
    trailing_summary_start: int | None = None,
) -> bool:
    """Return True when an asset can be rendered deterministically without spending LLM tokens.

    When scene position is known in a multi-scene lesson, restricts `title_card` to the opening
    scene and `summary_card` to the closing summary block (including multi-part closing summaries
    such as 1/2 + 2/2) so mid-lesson scenes or rich narrative diagrams are never flattened into
    generic bullet cards.
    """
    if asset.visual_type not in ("title_card", "summary_card"):
        return False
    if scene_index is not None and total_scenes is not None and total_scenes >= 3:
        if asset.visual_type == "title_card" and scene_index > 0:
            return False
        if asset.visual_type == "summary_card":
            summary_floor = (
                trailing_summary_start
                if trailing_summary_start is not None
                else total_scenes - 1
            )
            if scene_index < summary_floor:
                return False
    return True


def _clean_text(raw: str, max_len: int) -> str:
    txt = re.sub(r"\s+", " ", str(raw or "")).strip()
    if len(txt) <= max_len:
        return txt
    return txt[: max(1, max_len - 1)].rstrip("，。；、,.; ") + "…"


def _extract_card_items(
    asset: AssetSpec,
    kp_lookup: dict[str, Any] | None = None,
    *,
    max_items: int = 4,
    max_chars: int = 28,
) -> list[str]:
    """Collect deduplicated concise card bullet labels from asset metadata."""
    candidates: list[str] = []
    title_norm = re.sub(r"\s+", "", asset.title or "").lower()
    for src in (asset.on_screen_text, asset.required_elements):
        for raw in src or []:
            cleaned = _clean_text(raw, max_chars)
            if not cleaned:
                continue
            norm = re.sub(r"\s+", "", cleaned).lower()
            if norm == title_norm:
                continue
            if cleaned not in candidates:
                candidates.append(cleaned)
    if len(candidates) < 2 and kp_lookup:
        for kid in asset.knowledge_ids or []:
            kp = kp_lookup.get(kid)
            if isinstance(kp, dict) and kp.get("name"):
                cleaned = _clean_text(str(kp["name"]), max_chars)
                if cleaned and cleaned not in candidates:
                    candidates.append(cleaned)
    if not candidates:
        candidates = [_clean_text(asset.title or "核心内容概览", max_chars)]
    return candidates[:max_items]


def _extract_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for tok in _WORD_OR_CJK_RE.findall((text or "").lower()):
        if tok.isascii():
            terms.add(tok)
        else:
            if len(tok) <= 2:
                terms.add(tok)
            else:
                for i in range(len(tok) - 1):
                    terms.add(tok[i : i + 2])
    return terms


def _extract_beat_starts(
    timing_cues: str,
    item_count: int,
    dur_s: float,
    items: list[str] | None = None,
) -> list[float]:
    """Derive speech-anchored trigger timestamps (seconds) aligned to when each card item is spoken."""
    if item_count <= 0:
        return []
    max_t = max(0.5, dur_s - 0.5)

    # Prefer lexical cue matching so each card highlights right as its topic is actually spoken
    cue_pairs = [
        (float(t_s), txt)
        for t_s, txt in _CUE_LINE_RE.findall(timing_cues or "")
        if 0.0 <= float(t_s) <= max_t
    ]
    if items and len(items) == item_count and cue_pairs:
        cue_terms = [_extract_terms(txt) for _, txt in cue_pairs]
        matched_ts: list[float | None] = [None] * item_count
        min_cue_idx = 0
        for idx, item in enumerate(items):
            it_terms = _extract_terms(item)
            if not it_terms:
                continue
            best_score = 0
            best_cidx = -1
            for cidx in range(min_cue_idx, len(cue_pairs)):
                overlap = len(it_terms & cue_terms[cidx])
                if overlap > best_score:
                    best_score = overlap
                    best_cidx = cidx
            if best_score > 0 and best_cidx >= 0:
                matched_ts[idx] = round(cue_pairs[best_cidx][0], 2)
                min_cue_idx = min(len(cue_pairs) - 1, best_cidx + 1)

        if any(v is not None for v in matched_ts):
            span = max(0.8, min(dur_s * 0.78, dur_s - 1.0))
            resolved: list[float] = []
            for idx in range(item_count):
                if matched_ts[idx] is not None:
                    resolved.append(float(matched_ts[idx]))  # type: ignore[arg-type]
                    continue
                # Interpolate smoothly between nearest matched left/right neighbors
                left_idx = next((j for j in range(idx - 1, -1, -1) if matched_ts[j] is not None), -1)
                right_idx = next((j for j in range(idx + 1, item_count) if matched_ts[j] is not None), -1)
                left_t = float(matched_ts[left_idx]) if left_idx >= 0 else 0.2  # type: ignore[arg-type]
                right_t = float(matched_ts[right_idx]) if right_idx >= 0 else span  # type: ignore[arg-type]
                steps_span = (right_idx if right_idx >= 0 else item_count) - (left_idx if left_idx >= 0 else -1)
                pos_in_span = idx - (left_idx if left_idx >= 0 else -1)
                interp = left_t + (right_t - left_t) * (pos_in_span / max(steps_span, 1))
                resolved.append(round(max(0.0, min(max_t, interp)), 2))
            # Enforce strict monotonic non-decreasing order
            for i in range(1, len(resolved)):
                if resolved[i] < resolved[i - 1]:
                    resolved[i] = round(min(max_t, resolved[i - 1] + 0.35), 2)
            return resolved

    parsed = [float(m) for m in _CUE_TIME_RE.findall(timing_cues or "")]
    parsed = [t for t in sorted(set(parsed)) if 0.0 <= t <= max_t]
    if len(parsed) >= item_count:
        step = len(parsed) / float(item_count)
        return [round(parsed[min(len(parsed) - 1, int(i * step))], 2) for i in range(item_count)]
    # Start first card promptly at t=0.2s so frame 0 / early frames never feel empty
    span = max(0.8, min(dur_s * 0.72, dur_s - 1.2))
    if item_count == 1:
        return [0.2]
    return [round(0.2 + (span * i) / float(item_count), 2) for i in range(item_count)]


def render_deterministic_card_html(
    lesson_id: str,
    asset: AssetSpec,
    *,
    timing_cues: str = "",
    kp_lookup: dict[str, Any] | None = None,
    style_guide: dict[str, Any] | None = None,
    duration_ms: int | None = None,
) -> str:
    """Render a deterministic 1920x1080 `window.renderAt(t)` HTML animation for title_card / summary_card."""
    pal = resolve_palette(style_guide)
    dur_s = round(max(1.0, (duration_ms or asset.duration_ms or 8000) / 1000.0), 2)
    is_summary = asset.visual_type == "summary_card"

    title_txt = _clean_text(asset.title or lesson_id, 34)
    # Use description first line (without motion_plan tag) as concise subtitle
    raw_desc = (asset.description or "").split("[动效节拍]")[0].strip()
    subtitle_txt = _clean_text(raw_desc, 72)
    kps = [str(k) for k in (asset.knowledge_ids or [])[:4]]
    max_items = 6 if is_summary else 4
    items = _extract_card_items(asset, kp_lookup, max_items=max_items, max_chars=26 if not is_summary else 32)
    starts = _extract_beat_starts(timing_cues, len(items), dur_s, items=items)

    base_css = build_stage_runtime_css(style_guide)
    accent_colors = [
        pal["accent_primary"],
        pal["accent_secondary"],
        pal["accent_success"],
        pal["accent_warning"],
    ]

    badge_label = f"{lesson_id} · 本课总结" if is_summary else f"{lesson_id} · 课程导览"
    kp_pills_html = "".join(f'<span class="d2l-kp">{html.escape(k)}</span>' for k in kps)

    if not is_summary:
        cols = min(len(items), 2 if len(items) == 4 else len(items))
        cards_html = "\n".join(
            f"""<div class="d2l-card t-card" id="card-{idx}">
  <div class="t-card-top">
    <span class="t-idx" style="color:{accent_colors[idx % len(accent_colors)]};border-color:{accent_colors[idx % len(accent_colors)]}33;background:{accent_colors[idx % len(accent_colors)]}14;">0{idx + 1}</span>
    <span class="t-dot" style="background:{accent_colors[idx % len(accent_colors)]};"></span>
  </div>
  <div class="t-card-title">{html.escape(item)}</div>
</div>"""
            for idx, item in enumerate(items)
        )
        body_inner = f"""<div class="d2l-stage">
  <div class="d2l-dots"></div>
  <div class="d2l-bar" id="bar"></div>
  <header class="t-top">
    <span class="d2l-pill">{html.escape(badge_label)}</span>
    <div class="t-kps">{kp_pills_html}</div>
  </header>
  <main class="t-main">
    <section class="d2l-card t-hero" id="hero">
      <div class="t-hero-stripe"></div>
      <div class="t-hero-body">
        <h1 class="t-title">{html.escape(title_txt)}</h1>
        <p class="t-sub">{html.escape(subtitle_txt)}</p>
      </div>
    </section>
    <section class="t-grid" style="grid-template-columns:repeat({max(1, cols)}, minmax(0, 1fr));">
      {cards_html}
    </section>
  </main>
  <footer class="d2l-footer"></footer>
</div>"""
        extra_css = f"""
.t-top{{flex:none;height:112px;padding:44px 88px 0;display:flex;align-items:center;justify-content:space-between;gap:20px;z-index:2;}}
.t-kps{{display:flex;align-items:center;gap:10px;flex-wrap:nowrap;}}
.t-main{{flex:1;max-height:770px;padding:18px 88px 24px;display:flex;flex-direction:column;justify-content:center;gap:30px;z-index:1;min-height:0;}}
.t-hero{{display:flex;align-items:stretch;padding:0;overflow:hidden;border-radius:22px;}}
.t-hero-stripe{{width:10px;flex:none;background:{pal['accent_primary']};}}
.t-hero-body{{flex:1;padding:34px 42px;display:flex;flex-direction:column;gap:14px;min-width:0;}}
.t-title{{margin:0;font-size:48px;font-weight:700;line-height:1.25;color:{pal['text_primary']};}}
.t-sub{{margin:0;font-size:24px;line-height:1.45;color:{pal['text_secondary']};}}
.t-grid{{display:grid;gap:24px;width:100%;}}
.t-card{{display:flex;flex-direction:column;gap:14px;padding:24px 28px;min-height:142px;justify-content:center;}}
.t-card-top{{display:flex;align-items:center;justify-content:space-between;}}
.t-idx{{font-family:'JetBrains Mono',monospace;font-size:18px;font-weight:700;line-height:24px;padding:3px 12px;border-radius:8px;border:1.5px solid;}}
.t-dot{{width:10px;height:10px;border-radius:50%;}}
.t-card-title{{font-size:26px;font-weight:700;line-height:1.35;color:{pal['text_primary']};}}
"""
    else:
        cols = 2 if len(items) >= 4 else 1
        cards_html = "\n".join(
            f"""<div class="d2l-card s-card" id="card-{idx}">
  <div class="s-check">✓</div>
  <div class="s-text">{html.escape(item)}</div>
</div>"""
            for idx, item in enumerate(items)
        )
        body_inner = f"""<div class="d2l-stage">
  <div class="d2l-dots"></div>
  <div class="d2l-bar" id="bar"></div>
  <header class="d2l-header">
    <div class="d2l-subline">
      <span class="d2l-pill" style="background:#ECFDF5;color:{pal['accent_success']};border-color:#A7F3D0;">{html.escape(badge_label)}</span>
      {kp_pills_html}
    </div>
    <h1 class="d2l-h1">{html.escape(title_txt)}</h1>
  </header>
  <main class="s-main">
    <section class="s-grid" style="grid-template-columns:repeat({cols}, minmax(0, 1fr));">
      {cards_html}
    </section>
    <div class="s-takeaway" id="hero">
      <span class="s-takeaway-tag">核心要点</span>
      <span class="s-takeaway-txt">{html.escape(subtitle_txt)}</span>
    </div>
  </main>
  <footer class="d2l-footer"></footer>
</div>"""
        extra_css = f"""
.s-main{{flex:1;max-height:730px;padding:18px 88px 20px;display:flex;flex-direction:column;justify-content:center;gap:24px;z-index:1;min-height:0;}}
.s-grid{{display:grid;gap:20px;width:100%;}}
.s-card{{display:flex;align-items:center;gap:18px;padding:22px 26px;min-height:92px;}}
.s-check{{width:40px;height:40px;flex:none;border-radius:12px;background:#ECFDF5;border:1.5px solid #A7F3D0;color:{pal['accent_success']};font-size:22px;font-weight:700;display:flex;align-items:center;justify-content:center;}}
.s-text{{font-size:24px;font-weight:700;line-height:1.35;color:{pal['text_primary']};min-width:0;}}
.s-takeaway{{display:flex;align-items:center;gap:16px;padding:18px 26px;border-radius:16px;background:{pal['background_highlight']};border:1.5px solid #BFDBFE;}}
.s-takeaway-tag{{flex:none;font-size:18px;font-weight:700;line-height:24px;padding:4px 14px;border-radius:999px;background:{pal['accent_primary']};color:#FFFFFF;white-space:nowrap;}}
.s-takeaway-txt{{font-size:22px;line-height:1.4;color:{pal['text_primary']};min-width:0;}}
"""

    starts_json = json.dumps(starts)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{html.escape(title_txt)}</title>
<style id="d2l-stage-runtime-css">
{base_css}
{extra_css}
</style>
<script id="d2l-stage-runtime-js">
{STAGE_RUNTIME_JS}
</script>
</head>
<body>
{body_inner}
<script>
(function(){{
  var D = {dur_s};
  var STARTS = {starts_json};
  var barEl = document.getElementById('bar');
  var heroEl = document.getElementById('hero');
  var cards = STARTS.map(function(_, i){{ return document.getElementById('card-' + i); }});
  window.renderAt = function(t){{
    var sec = Math.max(0, Number(t) || 0);
    window.D2L.bar(barEl, sec, D);
    window.D2L.reveal(heroEl, sec, 0.0, 12, 0.30);
    var activeIdx = -1;
    for (var i = 0; i < STARTS.length; i++){{
      if (sec >= STARTS[i]) activeIdx = i;
    }}
    for (var j = 0; j < cards.length; j++){{
      window.D2L.reveal(cards[j], sec, STARTS[j], 16, 0.32);
      window.D2L.focus(cards[j], j === activeIdx);
    }}
  }};
  window.renderAt(0);
}})();
</script>
</body>
</html>"""


def _char_visual_units(ch: str) -> float:
    """Estimate horizontal em-width units for CJK vs ASCII characters to prevent SVG text overflow."""
    code = ord(ch)
    if code <= 0x7F:
        return 0.58 if ch.isupper() or ch in "MW@#%&" else 0.52
    return 1.02


def _truncate_visual_units(raw: str, max_units: float) -> str:
    txt = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not txt:
        return ""
    units = 0.0
    out: list[str] = []
    for ch in txt:
        u = _char_visual_units(ch)
        if units + u > max_units:
            while out and units > max(1.0, max_units - 1.1):
                units -= _char_visual_units(out.pop())
            return "".join(out).rstrip("，。；、,.;:- ") + "…"
        out.append(ch)
        units += u
    return "".join(out)


def _wrap_visual_lines(raw: str, max_units_per_line: float, max_lines: int) -> list[str]:
    """Deterministically wrap CJK/mixed text into <= max_lines lines within a safe em-width budget."""
    txt = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not txt or max_lines <= 0:
        return []
    lines: list[str] = []
    cur: list[str] = []
    cur_u = 0.0
    idx = 0
    n = len(txt)
    while idx < n and len(lines) < max_lines:
        ch = txt[idx]
        u = _char_visual_units(ch)
        if cur and cur_u + u > max_units_per_line:
            if len(lines) == max_lines - 1:
                rem = "".join(cur) + txt[idx:]
                lines.append(_truncate_visual_units(rem, max_units_per_line))
                return lines
            line_str = "".join(cur).strip()
            if line_str:
                lines.append(line_str)
            cur = []
            cur_u = 0.0
            if ch == " ":
                idx += 1
                continue
        cur.append(ch)
        cur_u += u
        idx += 1
    if cur and len(lines) < max_lines:
        tail = "".join(cur).strip()
        if idx < n:
            tail = _truncate_visual_units(tail + txt[idx:], max_units_per_line)
        if tail:
            lines.append(tail)
    return lines


_VISUAL_TYPE_LABELS: dict[str, str] = {
    "title_card": "课程导览",
    "summary_card": "本课总结",
    "flowchart": "流程步骤",
    "sequence": "时序流程",
    "architecture": "架构图解",
    "comparison": "对比分析",
    "concept_diagram": "概念图解",
    "code_walkthrough": "代码要点",
    "motion_clip": "核心机制",
}


def render_deterministic_fallback_svg(
    lesson_id: str,
    asset: AssetSpec,
    *,
    kp_lookup: dict[str, Any] | None = None,
    style_guide: dict[str, Any] | None = None,
) -> str:
    """Universal Level-3 zero-token deterministic whiteboard SVG fallback for ANY visual_type.

    Guarantees 100% XML validity, zero layout collisions, strict 145px bottom subtitle safe zone,
    and open-source fonts whenever LLM dynamic + static SVG generation cannot converge.
    """
    if asset.visual_type in ("title_card", "summary_card"):
        return render_deterministic_card_svg(
            lesson_id=lesson_id,
            asset=asset,
            kp_lookup=kp_lookup,
            style_guide=style_guide,
        )

    pal = resolve_palette(style_guide)
    accent_colors = [
        pal["accent_primary"],
        pal["accent_secondary"],
        pal["accent_success"],
        pal["accent_warning"],
    ]

    type_label = _VISUAL_TYPE_LABELS.get(asset.visual_type, "核心图解")
    badge_label = f"{lesson_id} · {type_label}"
    title_txt = _truncate_visual_units(asset.title or lesson_id, 32.0)

    raw_desc = (asset.description or "").split("[动效节拍]")[0].split("【用户人工修改要求")[0].strip()
    if not raw_desc and kp_lookup:
        for kid in asset.knowledge_ids or []:
            kp = kp_lookup.get(kid)
            if isinstance(kp, dict) and kp.get("description"):
                raw_desc = str(kp["description"])
                break
    desc_lines = _wrap_visual_lines(raw_desc or title_txt, 58.0, 2)

    items = _extract_card_items(asset, kp_lookup, max_items=6, max_chars=46)
    n = max(1, len(items))
    is_flow = asset.visual_type in ("flowchart", "sequence") and 2 <= n <= 4
    is_compare = asset.visual_type == "comparison" and n >= 2

    kp_pill_svg = ""
    if asset.knowledge_ids:
        kp_label = _truncate_visual_units(str(asset.knowledge_ids[0]), 16.0)
        kp_pill_svg = (
            f'  <rect x="364" y="46" width="236" height="38" rx="19" fill="{pal["background_subtle"]}" stroke="{pal["border_subtle"]}" stroke-width="1.5"/>\n'
            f'  <text x="482" y="71" text-anchor="middle" font-family="\'JetBrains Mono\', monospace" font-size="17" font-weight="600" fill="{pal["text_secondary"]}">{html.escape(kp_label)}</text>\n'
        )

    if len(desc_lines) == 1:
        desc_text_svg = (
            f'  <text x="136" y="255" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" '
            f'font-size="23" font-weight="500" fill="{pal["text_secondary"]}">{html.escape(desc_lines[0])}</text>'
        )
    else:
        desc_text_svg = (
            f'  <text x="136" y="236" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" '
            f'font-size="22" font-weight="500" fill="{pal["text_secondary"]}">'
            f'<tspan x="136">{html.escape(desc_lines[0])}</tspan>'
            f'<tspan x="136" dy="38">{html.escape(desc_lines[1])}</tspan></text>'
        )

    cards_svg: list[str] = []
    avail_w = 1728

    if is_flow:
        gap_x = 64
        card_w = (avail_w - gap_x * (n - 1)) // n
        card_h = 380
        start_y = 400
        text_fs = 23 if n == 4 else 26
        max_units = max(8.0, (card_w - 64) / float(text_fs + 2))
        for idx, item in enumerate(items):
            x = 96 + idx * (card_w + gap_x)
            y = start_y
            ac = accent_colors[idx % len(accent_colors)]
            lines = _wrap_visual_lines(item, max_units, 3)
            tspans = "".join(
                f'<tspan x="{x + 28}"' + ("" if li == 0 else f' dy="{text_fs + 14}"') + f'>{html.escape(ln)}</tspan>'
                for li, ln in enumerate(lines)
            )
            cards_svg.append(
                f'  <rect x="{x}" y="{y}" width="{card_w}" height="{card_h}" rx="20" '
                f'fill="{pal["background_card"]}" stroke="{pal["border_subtle"]}" stroke-width="2"/>\n'
                f'  <rect x="{x}" y="{y}" width="{card_w}" height="8" rx="4" fill="{ac}"/>\n'
                f'  <rect x="{x + 28}" y="{y + 34}" width="64" height="38" rx="10" fill="{pal["background_highlight"]}" stroke="{ac}" stroke-width="1.5"/>\n'
                f'  <text x="{x + 60}" y="{y + 60}" text-anchor="middle" font-family="\'JetBrains Mono\', monospace" font-size="20" font-weight="700" fill="{ac}">0{idx + 1}</text>\n'
                f'  <text x="{x + 28}" y="{y + 132}" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" font-size="{text_fs}" font-weight="700" fill="{pal["text_primary"]}">{tspans}</text>'
            )
            if idx < n - 1:
                ax1 = x + card_w + 12
                ax2 = x + card_w + gap_x - 20
                ay = y + card_h // 2
                cards_svg.append(
                    f'  <line x1="{ax1}" y1="{ay}" x2="{ax2}" y2="{ay}" stroke="{pal["border_strong"]}" stroke-width="3" stroke-linecap="round"/>\n'
                    f'  <polygon points="{ax2},{ay - 8} {ax2 + 12},{ay} {ax2},{ay + 8}" fill="{pal["accent_primary"]}"/>'
                )
    else:
        if is_compare:
            cols = 2
            rows = (n + 1) // 2
            gap_x = 56
            gap_y = 24 if rows >= 3 else 32
            card_h = 158 if rows >= 3 else (244 if rows == 2 else 400)
            start_y = 344 if rows >= 3 else (352 if rows == 2 else 390)
        elif n == 1:
            cols, rows, gap_x, gap_y, card_h, start_y = 1, 1, 0, 0, 360, 400
        elif n == 2:
            cols, rows, gap_x, gap_y, card_h, start_y = 2, 1, 48, 0, 380, 390
        elif n == 3:
            cols, rows, gap_x, gap_y, card_h, start_y = 3, 1, 36, 0, 380, 390
        elif n == 4:
            cols, rows, gap_x, gap_y, card_h, start_y = 2, 2, 40, 32, 244, 352
        else:
            cols, rows, gap_x, gap_y, card_h, start_y = 3, 2, 32, 32, 244, 352

        card_w = (avail_w - gap_x * (cols - 1)) // cols
        text_fs = 22 if (rows >= 3 or cols >= 3) else 26
        max_lines = 2 if card_h <= 180 else 3
        max_units = max(9.0, (card_w - 64) / float(text_fs + 2))
        text_y_offset = 104 if card_h <= 180 else 118

        for idx, item in enumerate(items):
            r = idx // cols
            c = idx % cols
            x = 96 + c * (card_w + gap_x)
            y = start_y + r * (card_h + gap_y)
            ac = (pal["accent_primary"] if c == 0 else pal["accent_secondary"]) if is_compare else accent_colors[idx % len(accent_colors)]
            tag_txt = ("A" if c == 0 else "B") + str(r + 1) if is_compare else f"0{idx + 1}"
            lines = _wrap_visual_lines(item, max_units, max_lines)
            tspans = "".join(
                f'<tspan x="{x + 28}"' + ("" if li == 0 else f' dy="{text_fs + 14}"') + f'>{html.escape(ln)}</tspan>'
                for li, ln in enumerate(lines)
            )
            cards_svg.append(
                f'  <rect x="{x}" y="{y}" width="{card_w}" height="{card_h}" rx="18" '
                f'fill="{pal["background_card"]}" stroke="{pal["border_subtle"]}" stroke-width="2"/>\n'
                f'  <rect x="{x + 28}" y="{y + 24}" width="60" height="36" rx="10" fill="{pal["background_highlight"]}" stroke="{ac}" stroke-width="1.5"/>\n'
                f'  <text x="{x + 58}" y="{y + 49}" text-anchor="middle" font-family="\'JetBrains Mono\', monospace" font-size="19" font-weight="700" fill="{ac}">{html.escape(tag_txt)}</text>\n'
                f'  <text x="{x + 28}" y="{y + text_y_offset}" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" font-size="{text_fs}" font-weight="700" fill="{pal["text_primary"]}">{tspans}</text>'
            )

    cards_block = "\n".join(cards_svg)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">\n'
        f'  <rect x="0" y="0" width="1920" height="1080" fill="{pal["background_primary"]}"/>\n'
        f'  <rect x="0" y="0" width="1920" height="6" fill="{pal["accent_primary"]}"/>\n'
        f'  <rect x="96" y="46" width="252" height="38" rx="19" fill="{pal["background_highlight"]}" stroke="#BFDBFE" stroke-width="1.5"/>\n'
        f'  <text x="222" y="71" text-anchor="middle" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" font-size="18" font-weight="700" fill="{pal["accent_primary"]}">{html.escape(badge_label)}</text>\n'
        f'{kp_pill_svg}'
        f'  <text x="96" y="144" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" font-size="44" font-weight="700" fill="{pal["text_primary"]}">{html.escape(title_txt)}</text>\n'
        f'  <rect x="96" y="186" width="1728" height="122" rx="18" fill="{pal["background_card"]}" stroke="{pal["border_subtle"]}" stroke-width="2"/>\n'
        f'  <rect x="96" y="186" width="10" height="122" rx="5" fill="{pal["accent_primary"]}"/>\n'
        f'{desc_text_svg}\n'
        f'{cards_block}\n'
        '</svg>'
    )


def render_deterministic_card_svg(
    lesson_id: str,
    asset: AssetSpec,
    *,
    kp_lookup: dict[str, Any] | None = None,
    style_guide: dict[str, Any] | None = None,
) -> str:
    """Render a deterministic 1920x1080 static SVG for Fast mode `title_card` / `summary_card`."""
    pal = resolve_palette(style_guide)
    is_summary = asset.visual_type == "summary_card"
    title_txt = _clean_text(asset.title or lesson_id, 30)
    raw_desc = (asset.description or "").split("[动效节拍]")[0].strip()
    subtitle_txt = _clean_text(raw_desc, 54)
    badge_label = f"{lesson_id} · 本课总结" if is_summary else f"{lesson_id} · 课程导览"
    items = _extract_card_items(asset, kp_lookup, max_items=4, max_chars=24)

    accent_colors = [
        pal["accent_primary"],
        pal["accent_secondary"],
        pal["accent_success"],
        pal["accent_warning"],
    ]

    # Build 2x2 or 1xN cards neatly within main band y=440..880, x=96..1824 (leaves y=940..1080 empty)
    n = max(1, len(items))
    cols = 2 if n >= 3 else n
    rows = (n + cols - 1) // cols
    gap_x = 32
    gap_y = 28
    avail_w = 1728
    card_w = (avail_w - gap_x * (cols - 1)) // cols
    card_h = 160 if rows == 2 else 210
    start_y = 470 if rows == 2 else 520

    cards_svg: list[str] = []
    for idx, item in enumerate(items):
        r = idx // cols
        c = idx % cols
        x = 96 + c * (card_w + gap_x)
        y = start_y + r * (card_h + gap_y)
        ac = pal["accent_success"] if is_summary else accent_colors[idx % len(accent_colors)]
        tag_txt = "✓" if is_summary else f"0{idx + 1}"
        cards_svg.append(
            f'  <rect x="{x}" y="{y}" width="{card_w}" height="{card_h}" rx="18" '
            f'fill="{pal["background_card"]}" stroke="{pal["border_subtle"]}" stroke-width="2"/>\n'
            f'  <rect x="{x + 28}" y="{y + 28}" width="54" height="36" rx="10" fill="{pal["background_highlight"]}" stroke="{ac}" stroke-width="1.5"/>\n'
            f'  <text x="{x + 55}" y="{y + 53}" text-anchor="middle" font-family="\'JetBrains Mono\', monospace" font-size="20" font-weight="700" fill="{ac}">{html.escape(tag_txt)}</text>\n'
            f'  <text x="{x + 28}" y="{y + card_h - 44}" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" font-size="28" font-weight="700" fill="{pal["text_primary"]}">{html.escape(item)}</text>'
        )

    cards_block = "\n".join(cards_svg)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080" width="1920" height="1080">\n'
        f'  <rect x="0" y="0" width="1920" height="1080" fill="{pal["background_primary"]}"/>\n'
        f'  <rect x="0" y="0" width="1920" height="6" fill="{pal["accent_primary"]}"/>\n'
        f'  <rect x="96" y="64" width="260" height="44" rx="22" fill="{pal["background_highlight"]}" stroke="#BFDBFE" stroke-width="1.5"/>\n'
        f'  <text x="226" y="93" text-anchor="middle" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" font-size="20" font-weight="700" fill="{pal["accent_primary"]}">{html.escape(badge_label)}</text>\n'
        f'  <rect x="96" y="160" width="1728" height="240" rx="22" fill="{pal["background_card"]}" stroke="{pal["border_subtle"]}" stroke-width="2"/>\n'
        f'  <rect x="96" y="160" width="12" height="240" rx="6" fill="{pal["accent_primary"]}"/>\n'
        f'  <text x="148" y="256" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" font-size="50" font-weight="700" fill="{pal["text_primary"]}">{html.escape(title_txt)}</text>\n'
        f'  <text x="148" y="330" font-family="\'Noto Sans SC\', \'Inter\', sans-serif" font-size="26" fill="{pal["text_secondary"]}">{html.escape(subtitle_txt)}</text>\n'
        f'{cards_block}\n'
        '</svg>'
    )
