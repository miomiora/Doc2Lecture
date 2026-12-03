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


def is_deterministic_card_eligible(asset: AssetSpec) -> bool:
    """Return True when an asset can be rendered deterministically without spending LLM tokens."""
    return asset.visual_type in ("title_card", "summary_card")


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


def _extract_beat_starts(timing_cues: str, item_count: int, dur_s: float) -> list[float]:
    """Derive evenly paced or speech-anchored trigger timestamps (seconds) for card reveals."""
    if item_count <= 0:
        return []
    parsed = [float(m) for m in _CUE_TIME_RE.findall(timing_cues or "")]
    parsed = [t for t in sorted(set(parsed)) if 0.0 <= t <= max(0.5, dur_s - 0.5)]
    if len(parsed) >= item_count:
        step = len(parsed) / float(item_count)
        return [round(parsed[min(len(parsed) - 1, int(i * step))], 2) for i in range(item_count)]
    # Start first card promptly at t=0.25s so frame 0 / early frames never feel empty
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
    starts = _extract_beat_starts(timing_cues, len(items), dur_s)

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
