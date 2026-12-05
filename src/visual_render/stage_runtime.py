"""Shared deterministic whiteboard CSS layout & animation helper runtime (`window.D2L`).

Eliminates repeated 80-120 lines of boilerplate CSS reset, 3-band safe-zone styling, and easing
helpers from LLM-generated HTML animations while keeping every saved `.html` file 100% standalone.
"""

from __future__ import annotations

import re
from typing import Any

_DEFAULT_PALETTE: dict[str, str] = {
    "background_primary": "#FAF8F5",
    "background_card": "#FFFFFF",
    "background_subtle": "#F1F5F9",
    "background_highlight": "#EFF6FF",
    "border_subtle": "#E2E8F0",
    "border_strong": "#CBD5E1",
    "accent_primary": "#2563EB",
    "accent_secondary": "#4F46E5",
    "accent_success": "#059669",
    "accent_warning": "#D97706",
    "accent_danger": "#DC2626",
    "text_primary": "#1E293B",
    "text_secondary": "#475569",
    "text_muted": "#64748B",
}

STAGE_RUNTIME_JS = """(function(){
  if (window.D2L) return;
  function clamp01(x){ return x < 0 ? 0 : (x > 1 ? 1 : x); }
  function easeOut(x){ var c = clamp01(x); return 1 - Math.pow(1 - c, 3); }
  function easeInOut(x){ var c = clamp01(x); return c < 0.5 ? 4*c*c*c : 1 - Math.pow(-2*c + 2, 3) / 2; }
  function prog(t, start, dur){ return clamp01((t - (start || 0)) / Math.max(0.001, dur == null ? 0.35 : dur)); }
  function fade(el, t, start, dur){
    if (!el) return 0;
    var p = easeOut(prog(t, start, dur));
    el.style.opacity = p.toFixed(4);
    return p;
  }
  function reveal(el, t, start, dy, dur){
    if (!el) return 0;
    var p = easeOut(prog(t, start, dur));
    var shift = dy == null ? 16 : dy;
    el.style.opacity = p.toFixed(4);
    el.style.transform = 'translateY(' + ((1 - p) * shift).toFixed(2) + 'px)';
    return p;
  }
  function focus(el, active){
    if (!el) return;
    if (active) el.classList.add('d2l-active');
    else el.classList.remove('d2l-active');
  }
  function bar(el, t, totalDur){
    if (!el) return;
    var p = clamp01((t || 0) / Math.max(0.1, totalDur || 1));
    el.style.width = (p * 100).toFixed(2) + '%';
  }
  function dash(el, t, speed){
    if (!el) return;
    var spd = speed == null ? 36 : speed;
    el.style.strokeDashoffset = (-(t || 0) * spd).toFixed(2);
  }
  function h2r(hex){
    var s = String(hex || '#2563EB').replace('#', '');
    if (s.length === 3) s = s[0]+s[0]+s[1]+s[1]+s[2]+s[2];
    return [parseInt(s.slice(0,2),16)||0, parseInt(s.slice(2,4),16)||0, parseInt(s.slice(4,6),16)||0];
  }
  function mix(hexA, hexB, w){
    var p = clamp01(w);
    var A = h2r(hexA), B = h2r(hexB);
    return 'rgb(' + Math.round(A[0]+(B[0]-A[0])*p) + ',' + Math.round(A[1]+(B[1]-A[1])*p) + ',' + Math.round(A[2]+(B[2]-A[2])*p) + ')';
  }
  window.D2L = { clamp01: clamp01, easeOut: easeOut, easeInOut: easeInOut, prog: prog, fade: fade, reveal: reveal, focus: focus, bar: bar, dash: dash, mix: mix };
})();"""


def resolve_palette(style_guide: dict[str, Any] | None = None) -> dict[str, str]:
    pal = dict(_DEFAULT_PALETTE)
    raw = (style_guide or {}).get("palette")
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, str) and v.strip():
                pal[k] = v.strip()
    return pal


def build_stage_runtime_css(style_guide: dict[str, Any] | None = None) -> str:
    pal = resolve_palette(style_guide)
    return (
        ":root{"
        f"--d2l-bg:{pal['background_primary']};"
        f"--d2l-card:{pal['background_card']};"
        f"--d2l-subtle:{pal['background_subtle']};"
        f"--d2l-hi-bg:{pal['background_highlight']};"
        f"--d2l-border:{pal['border_subtle']};"
        f"--d2l-border-strong:{pal['border_strong']};"
        f"--d2l-accent:{pal['accent_primary']};"
        f"--d2l-accent-2:{pal['accent_secondary']};"
        f"--d2l-success:{pal['accent_success']};"
        f"--d2l-warn:{pal['accent_warning']};"
        f"--d2l-danger:{pal['accent_danger']};"
        f"--d2l-text:{pal['text_primary']};"
        f"--d2l-text-2:{pal['text_secondary']};"
        f"--d2l-muted:{pal['text_muted']};"
        "}\n"
        "*{box-sizing:border-box;}\n"
        "html,body{margin:0;padding:0;width:1920px;height:1080px;overflow:hidden;"
        "background:var(--d2l-bg);color:var(--d2l-text);"
        "font-family:'Noto Sans SC','Inter',sans-serif;-webkit-font-smoothing:antialiased;}\n"
        ".d2l-stage{position:relative;width:1920px;height:1080px;display:flex;flex-direction:column;overflow:hidden;background:var(--d2l-bg);}\n"
        ".d2l-dots{position:absolute;inset:0;background-image:radial-gradient(var(--d2l-border) 1.2px,transparent 1.2px);background-size:32px 32px;opacity:.55;pointer-events:none;z-index:0;}\n"
        ".d2l-bar{position:absolute;top:0;left:0;height:5px;width:0;background:var(--d2l-accent);z-index:20;}\n"
        ".d2l-header{position:relative;flex:none;height:165px;padding:42px 88px 8px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;z-index:3;}\n"
        ".d2l-h1{margin:0;font-size:48px;font-weight:700;line-height:1.2;color:var(--d2l-text);text-align:center;}\n"
        ".d2l-subline{display:flex;align-items:center;justify-content:center;gap:14px;flex-wrap:wrap;}\n"
        ".d2l-sub{font-size:24px;line-height:1.3;color:var(--d2l-text-2);}\n"
        ".d2l-kp{font-family:'JetBrains Mono',monospace;font-size:17px;line-height:22px;color:var(--d2l-accent);"
        "background:var(--d2l-hi-bg);border:1.5px solid #BFDBFE;padding:3px 13px;border-radius:999px;white-space:nowrap;}\n"
        ".d2l-main{position:relative;flex:1;max-height:730px;padding:18px 88px;display:flex;align-items:center;justify-content:center;gap:28px;z-index:2;min-height:0;}\n"
        ".d2l-footer{flex:none;height:145px;margin-top:auto;}\n"
        ".d2l-card{position:relative;z-index:5;background:var(--d2l-card);border:1.5px solid var(--d2l-border);border-radius:18px;"
        "box-shadow:0 6px 20px rgba(15,23,42,.06);padding:22px 26px;}\n"
        ".d2l-card.d2l-active{border-color:var(--d2l-accent);background:var(--d2l-hi-bg);box-shadow:0 10px 26px rgba(37,99,235,.12);}\n"
        ".d2l-pill{display:inline-flex;align-items:center;gap:8px;padding:5px 14px;border-radius:999px;"
        "font-size:18px;font-weight:600;line-height:24px;white-space:nowrap;background:var(--d2l-hi-bg);color:var(--d2l-accent);border:1.5px solid #BFDBFE;}\n"
        ".d2l-mono{font-family:'JetBrains Mono',monospace;}\n"
        ".d2l-canvas{position:relative;width:100%;height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:22px;min-height:0;}\n"
        ".d2l-svg-layer{position:absolute;inset:0;width:100%;height:100%;z-index:1;pointer-events:none;}\n"
        ".d2l-split{position:relative;width:100%;display:grid;grid-template-columns:minmax(0,1fr) minmax(180px,240px) minmax(0,1fr);align-items:center;gap:28px;z-index:5;}\n"
        ".d2l-split-mid{position:relative;z-index:5;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;text-align:center;min-width:0;}\n"
        ".d2l-cols-2{position:relative;width:100%;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));align-items:stretch;gap:48px;z-index:5;}\n"
        ".d2l-cols-3{position:relative;width:100%;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));align-items:stretch;gap:28px;z-index:5;}\n"
        ".d2l-flow{position:relative;width:100%;display:flex;align-items:stretch;justify-content:center;gap:24px;z-index:5;}\n"
        ".d2l-flow>.d2l-card{flex:1;min-width:0;}\n"
        ".d2l-grid-2{position:relative;width:100%;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px;z-index:5;}\n"
        ".d2l-banner{position:relative;z-index:5;display:inline-flex;align-items:center;justify-content:center;gap:10px;padding:12px 26px;border-radius:14px;"
        "font-size:22px;font-weight:700;line-height:1.3;background:var(--d2l-hi-bg);border:1.5px solid #BFDBFE;color:var(--d2l-accent);}\n"
    )


_USES_RUNTIME_RE = re.compile(
    r"\bD2L\b|d2l-(?:stage|header|main|footer|card|bar|dots|h1|kp|pill|active|canvas|svg-layer|split|cols-2|cols-3|flow|grid-2|banner)",
    re.IGNORECASE,
)


def inject_d2l_stage_runtime(html_code: str, style_guide: dict[str, Any] | None = None) -> str:
    """Inline shared whiteboard CSS + `window.D2L` into standalone HTML when referenced and not yet present."""
    if not html_code or "d2l-stage-runtime-js" in html_code:
        return html_code
    if not _USES_RUNTIME_RE.search(html_code):
        return html_code

    runtime_block = (
        f'<style id="d2l-stage-runtime-css">\n{build_stage_runtime_css(style_guide)}</style>\n'
        f'<script id="d2l-stage-runtime-js">\n{STAGE_RUNTIME_JS}\n</script>\n'
    )
    head_match = re.search(r"<head[^>]*>", html_code, re.IGNORECASE)
    if head_match:
        pos = head_match.end()
        return html_code[:pos] + "\n" + runtime_block + html_code[pos:]
    html_match = re.search(r"<html[^>]*>", html_code, re.IGNORECASE)
    if html_match:
        pos = html_match.end()
        return html_code[:pos] + "\n<head>" + runtime_block + "</head>\n" + html_code[pos:]
    return runtime_block + html_code
