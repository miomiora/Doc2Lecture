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
  function easeOutBack(x, s){ var c = clamp01(x) - 1; var k = s == null ? 1.25 : s; return 1 + (k + 1)*c*c*c + k*c*c; }
  function prog(t, start, dur){ return clamp01((t - (start || 0)) / Math.max(0.001, dur == null ? 0.35 : dur)); }
  function spring(t, start, opts){
    var dt = (t || 0) - (start || 0);
    if (dt <= 0) return 0;
    var dur = typeof opts === 'number' ? opts : (opts && opts.duration != null ? opts.duration : 0.52);
    var zeta = (opts && typeof opts === 'object' && opts.zeta != null) ? opts.zeta : 0.68;
    dur = Math.max(0.08, dur);
    if (dt >= dur * 2.4) return 1;
    var wn = 8.5 / dur;
    if (zeta >= 1) {
      var v = 1 - Math.exp(-wn * dt) * (1 + wn * dt);
      return v > 0.999 ? 1 : v;
    }
    var wd = wn * Math.sqrt(1 - zeta * zeta);
    var val = 1 - Math.exp(-zeta * wn * dt) * (Math.cos(wd * dt) + (zeta * wn / wd) * Math.sin(wd * dt));
    return Math.abs(1 - val) < 0.001 && dt > dur ? 1 : val;
  }
  function breathe(t, amp, period, phase){
    // Disabled globally: sinusoidal micro-motion on 1x rasterized text causes subpixel shimmer/jitter.
    return 0;
  }
  function win(t, start, end, ramp){
    var r = Math.max(0.04, ramp == null ? 0.32 : ramp);
    var a = easeOut(clamp01(((t || 0) - (start || 0)) / r));
    var b = easeOut(clamp01(((end == null ? 1e9 : end) - (t || 0)) / r));
    return Math.min(a, b);
  }
  function fade(el, t, start, dur){
    if (!el) return 0;
    var p = easeOut(prog(t, start, dur));
    el.style.opacity = p.toFixed(4);
    el.__d2lRevealT = t;
    el.__d2lRevealOp = p;
    return p;
  }
  function reveal(el, t, start, dy, dur){
    if (!el) return 0;
    var p = easeOut(prog(t, start, dur));
    var shift = dy == null ? 16 : dy;
    var ty = (1 - p) * shift;
    el.style.opacity = p.toFixed(4);
    el.__d2lRevealT = t;
    el.__d2lRevealOp = p;
    el.style.transform = Math.abs(ty) < 0.01 ? 'none' : ('translateY(' + ty.toFixed(2) + 'px)');
    return p;
  }
  function revealSpring(el, t, start, opts){
    if (!el) return 0;
    var o = opts || {};
    var s = spring(t, start, o);
    var op = easeOut(prog(t, start, o.fadeDur == null ? 0.24 : o.fadeDur));
    var dy = o.dy == null ? 22 : o.dy;
    var dx = o.dx == null ? 0 : o.dx;
    var sc0 = o.scaleFrom == null ? 0.94 : o.scaleFrom;
    var tx = (1 - s) * dx;
    var ty = (1 - s) * dy;
    var sc = sc0 + (1 - sc0) * s;
    el.style.opacity = op.toFixed(4);
    el.__d2lRevealT = t;
    el.__d2lRevealOp = op;
    if (Math.abs(tx) < 0.01 && Math.abs(ty) < 0.01 && Math.abs(sc - 1) < 0.0005) {
      el.style.transform = 'none';
    } else {
      el.style.transform = 'translate3d(' + tx.toFixed(2) + 'px,' + ty.toFixed(2) + 'px,0) scale(' + sc.toFixed(4) + ')';
    }
    return s;
  }
  function focus(el, active){
    if (!el) return;
    if (active) el.classList.add('d2l-active');
    else el.classList.remove('d2l-active');
  }
  function spotlight(el, t, start, end, opts){
    if (!el) return 0;
    var o = opts || {};
    var w = win(t, start, end, o.ramp == null ? 0.34 : o.ramp);
    if (w >= 0.45) el.classList.add('d2l-active');
    else el.classList.remove('d2l-active');
    var baseOp = o.baseOpacity != null
      ? o.baseOpacity
      : (el.__d2lRevealT === t && typeof el.__d2lRevealOp === 'number' ? el.__d2lRevealOp : 1);
    if (o.anyActive) {
      var dimOp = o.dimOpacity == null ? 0.82 : o.dimOpacity;
      el.style.opacity = clamp01(baseOp * (dimOp + (1 - dimOp) * w)).toFixed(4);
    } else if (o.baseOpacity != null) {
      el.style.opacity = clamp01(baseOp).toFixed(4);
    }
    if (w > 0.01) {
      el.style.boxShadow = '0 ' + (8 + 10 * w).toFixed(1) + 'px ' + (20 + 14 * w).toFixed(1) + 'px rgba(37,99,235,' + (0.06 + 0.14 * w).toFixed(3) + ')';
    } else {
      el.style.boxShadow = '';
    }
    return w;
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
  function drawPath(pathEl, t, start, dur, opts){
    if (!pathEl || typeof pathEl.getTotalLength !== 'function') return 0;
    var o = opts || {};
    var len = pathEl.__d2lLen;
    if (!len || len <= 0) {
      try { len = pathEl.getTotalLength(); } catch (e) { len = 100; }
      pathEl.__d2lLen = len || 100;
    }
    var p = easeInOut(prog(t, start, dur == null ? 0.65 : dur));
    if (p <= 0.001) {
      pathEl.setAttribute('opacity', '0');
      if (o.markerEnd) pathEl.removeAttribute('marker-end');
      return 0;
    }
    var maxOp = o.opacity == null ? 0.95 : o.opacity;
    pathEl.setAttribute('opacity', (Math.min(1, p * 4) * maxOp).toFixed(3));
    if (o.markerEnd) {
      if (p >= 0.82) pathEl.setAttribute('marker-end', o.markerEnd);
      else pathEl.removeAttribute('marker-end');
    }
    if (p >= 0.999 && o.flowDash) {
      pathEl.setAttribute('stroke-dasharray', String(o.flowDash));
      var spd = o.flowSpeed == null ? 32 : o.flowSpeed;
      pathEl.setAttribute('stroke-dashoffset', (-(t || 0) * spd).toFixed(2));
    } else {
      pathEl.setAttribute('stroke-dasharray', len.toFixed(1) + ' ' + len.toFixed(1));
      pathEl.setAttribute('stroke-dashoffset', ((1 - p) * len).toFixed(2));
    }
    return p;
  }
  function pulseAlong(dotEl, pathEl, t, start, period, opts){
    if (!dotEl || !pathEl || typeof pathEl.getTotalLength !== 'function') return 0;
    var dt = (t || 0) - (start || 0);
    if (dt < 0) {
      dotEl.setAttribute('opacity', '0');
      return 0;
    }
    var o = opts || {};
    var len = pathEl.__d2lLen;
    if (!len || len <= 0) {
      try { len = pathEl.getTotalLength(); } catch (e) { len = 100; }
      pathEl.__d2lLen = len || 100;
    }
    var per = Math.max(0.4, period == null ? 2.6 : period);
    var ph = o.phase == null ? 0 : o.phase;
    var u = (((dt / per) + ph) % 1 + 1) % 1;
    var pt = pathEl.getPointAtLength(u * len);
    dotEl.setAttribute('cx', pt.x.toFixed(2));
    dotEl.setAttribute('cy', pt.y.toFixed(2));
    var edgeFade = Math.min(clamp01(u / 0.12), clamp01((1 - u) / 0.12));
    var enterFade = clamp01(dt / 0.35);
    var maxOp = o.opacity == null ? 0.95 : o.opacity;
    dotEl.setAttribute('opacity', (edgeFade * enterFade * maxOp).toFixed(3));
    return u;
  }
  function countUp(el, t, start, dur, fromVal, toVal, opts){
    if (!el) return fromVal;
    var p = easeOut(prog(t, start, dur == null ? 0.8 : dur));
    var val = fromVal + (toVal - fromVal) * p;
    if (typeof opts === 'function') {
      el.textContent = opts(val);
    } else {
      var o = opts || {};
      var dec = o.decimals == null ? 0 : o.decimals;
      el.textContent = (o.prefix || '') + val.toFixed(dec) + (o.suffix || '');
    }
    return val;
  }
  function backdrop(dotsEl, t, opts){
    // Keep background dot matrix and ambient layer completely steady (zero subpixel crawling or breathing glow).
  }
  function camera(camEl, t, keyframes, opts){
    // Locked whiteboard camera: never pan or zoom the stage so dense text stays 100% razor-sharp and jitter-free.
    if (camEl) {
      camEl.style.transform = 'none';
    }
    return { tx: 0, ty: 0, scale: 1 };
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
  window.D2L = {
    clamp01: clamp01, easeOut: easeOut, easeInOut: easeInOut, easeOutBack: easeOutBack,
    prog: prog, spring: spring, breathe: breathe, win: win,
    fade: fade, reveal: reveal, revealSpring: revealSpring,
    focus: focus, spotlight: spotlight, bar: bar, dash: dash,
    drawPath: drawPath, pulseAlong: pulseAlong, countUp: countUp,
    backdrop: backdrop, camera: camera, mix: mix
  };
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
        ".d2l-ambient{position:absolute;inset:0;pointer-events:none;z-index:0;}\n"
        ".d2l-bar{position:absolute;top:0;left:0;height:5px;width:0;background:linear-gradient(90deg,var(--d2l-accent),var(--d2l-accent-2));z-index:20;}\n"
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
        ".d2l-cam{position:relative;width:100%;height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:22px;min-height:0;}\n"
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
    r"\bD2L\b|d2l-(?:stage|header|main|footer|card|bar|dots|ambient|cam|h1|kp|pill|active|canvas|svg-layer|split|cols-2|cols-3|flow|grid-2|banner)",
    re.IGNORECASE,
)


_RUNTIME_JS_BLOCK_RE = re.compile(
    r'(<script\s+id="d2l-stage-runtime-js"[^>]*>)(.*?)(</script>)',
    re.IGNORECASE | re.DOTALL,
)
_LEGACY_CAM_WILL_CHANGE_RE = re.compile(
    r"(\.d2l-cam\{[^}]*?)(?:transform-origin:center center;)?(?:will-change:transform;)?(\})",
    re.IGNORECASE,
)


def is_stage_runtime_outdated(html_code: str) -> bool:
    """Return True when standalone HTML contains an older inlined `d2l-stage-runtime-js` block."""
    if not html_code:
        return False
    m = _RUNTIME_JS_BLOCK_RE.search(html_code)
    if not m:
        return False
    return m.group(2).strip() != STAGE_RUNTIME_JS.strip()


def inject_d2l_stage_runtime(html_code: str, style_guide: dict[str, Any] | None = None) -> str:
    """Inline or hot-upgrade shared whiteboard CSS + `window.D2L` in standalone HTML."""
    if not html_code:
        return html_code
    if _RUNTIME_JS_BLOCK_RE.search(html_code):
        upgraded = _RUNTIME_JS_BLOCK_RE.sub(
            lambda m: f"{m.group(1)}\n{STAGE_RUNTIME_JS}\n{m.group(3)}",
            html_code,
            count=1,
        )
        upgraded = _LEGACY_CAM_WILL_CHANGE_RE.sub(r"\1\2", upgraded, count=1)
        return upgraded
    if "d2l-stage-runtime-js" in html_code:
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
