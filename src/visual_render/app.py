"""FastAPI Visual Render Service (port 8023).

Renders local SVG / HTML / deterministic window.renderAt(seconds) animations
into crisp 1080p PNGs or PNG frame sequences using headless Chrome via Playwright.
Strictly blocks & audits external network requests (must be 0) and sandboxes output paths.

Endpoints:
  GET  /render/health
  POST /render/svg
  POST /render/html
  POST /render/frames
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from media_common.env import (
    find_chrome,
    find_fonts_dir,
    get_services_data_root,
    load_theme_background,
    safe_resolve_under,
)

DEFAULT_PORT = int(os.environ.get("VISUAL_RENDER_PORT", "8023"))
DEFAULT_HOST = os.environ.get("VISUAL_RENDER_HOST", "127.0.0.1")


def _visual_render_root() -> Path:
    env_dir = os.environ.get("VISUAL_RENDER_ROOT")
    root = Path(env_dir).resolve() if env_dir else (get_services_data_root() / "visual-render")
    (root / "assets").mkdir(parents=True, exist_ok=True)
    (root / "output").mkdir(parents=True, exist_ok=True)
    return root


class _BrowserPool:
    """Manages a persistent headless Chrome instance with per-render isolated contexts."""

    def __init__(self) -> None:
        self._playwright: Any = None
        self._browser: Any = None
        self._browser_path: str | None = None
        self._init_lock = asyncio.Lock()

    async def get_browser(self) -> Any:
        if self._browser is not None and self._browser.is_connected():
            return self._browser
        async with self._init_lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            from playwright.async_api import async_playwright

            if self._playwright is None:
                self._playwright = await async_playwright().start()

            chrome_path = find_chrome()
            self._browser_path = chrome_path
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": [
                    "--disable-gpu-sandbox",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--font-render-hinting=none",
                    "--allow-file-access-from-files",
                ],
            }
            if chrome_path:
                launch_kwargs["executable_path"] = chrome_path
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
            return self._browser

    async def shutdown(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None


pool = _BrowserPool()
app = FastAPI(title="Doc2Lecture Visual Render Service (8023)", version="1.0.0")


class RenderSvgRequest(BaseModel):
    svg_path: str = Field(..., min_length=1)
    output_path: str = Field(..., min_length=1)
    width: int = Field(default=1920, ge=64, le=3840)
    height: int = Field(default=1080, ge=64, le=2160)
    background: str = Field(default_factory=lambda: load_theme_background("#FAF8F5"))
    check_layout: bool = True


class RenderHtmlRequest(BaseModel):
    html_path: str = Field(..., min_length=1)
    output_path: str = Field(..., min_length=1)
    width: int = Field(default=1920, ge=64, le=3840)
    height: int = Field(default=1080, ge=64, le=2160)
    at_seconds: float | None = None
    check_layout: bool = True


class RenderFramesRequest(BaseModel):
    html_path: str = Field(..., min_length=1)
    output_dir: str = Field(..., min_length=1)
    duration_ms: int = Field(..., gt=0, le=600_000)
    fps: int = Field(default=30, ge=1, le=60)
    width: int = Field(default=1920, ge=64, le=3840)
    height: int = Field(default=1080, ge=64, le=2160)
    check_layout: bool = True


def _build_local_font_css() -> str:
    """Build offline @font-face CSS pointing to bundled open-source fonts (Noto Sans SC / Inter / JetBrains Mono)."""
    fonts_dir = find_fonts_dir()
    if fonts_dir is None:
        return ""

    rules: list[str] = []
    font_specs = [
        ("Noto Sans SC", ["NotoSansSC-VF.ttf", "NotoSansSC-Regular.ttf", "NotoSansSC-Medium.otf"]),
        ("Noto Serif SC", ["NotoSerifSC-VF.ttf", "NotoSerifSC-Regular.ttf"]),
        ("Inter", ["Google-Inter-opsz-wght-.ttf", "Inter-Regular.ttf"]),
        ("JetBrains Mono", ["Google-JetBrainsMono-wght-.ttf", "JetBrainsMono-Regular.ttf"]),
    ]
    for family, candidates in font_specs:
        for fname in candidates:
            fp = fonts_dir / fname
            if fp.exists():
                fmt = "opentype" if fp.suffix.lower() == ".otf" else "truetype"
                rules.append(
                    f"@font-face{{font-family:'{family}';src:url('{fp.as_uri()}') format('{fmt}');"
                    "font-weight:100 900;font-style:normal;font-display:block;}"
                )
                break
    return "\n".join(rules)


_LAYOUT_AUDIT_JS = """
(cfg) => {
  const { width, height } = cfg;
  const subtitleSafeTop = Math.round(height * (935 / 1080));

  function effectiveOpacity(el) {
    let op = 1.0;
    let cur = el;
    while (cur && cur !== document.documentElement) {
      const st = window.getComputedStyle(cur);
      if (st.display === 'none' || st.visibility === 'hidden') return 0;
      const v = parseFloat(st.opacity);
      if (!Number.isNaN(v)) op *= v;
      if (op < 0.05) return 0;
      cur = cur.parentElement;
    }
    return op;
  }

  function ownerLabel(el) {
    let cur = el;
    let idPart = '';
    while (cur && cur !== document.body) {
      if (cur.id) { idPart = '#' + cur.id; break; }
      cur = cur.parentElement;
    }
    const cls = (typeof el.className === 'string' && el.className.trim())
      ? '.' + el.className.trim().split(/\\s+/)[0]
      : '';
    return `${el.tagName.toLowerCase()}${idPart}${cls}`;
  }

  function parseRgba(cssColor) {
    if (!cssColor || cssColor === 'transparent' || cssColor === 'none') return null;
    const m = cssColor.match(/rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)(?:\\s*,\\s*([\\d.]+))?\\s*\\)/i);
    if (!m) return null;
    return {
      r: parseInt(m[1], 10),
      g: parseInt(m[2], 10),
      b: parseInt(m[3], 10),
      a: m[4] !== undefined ? parseFloat(m[4]) : 1.0,
    };
  }

  function relLum(c) {
    const f = (v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
  }

  function contrastRatio(c1, c2) {
    const l1 = relLum(c1), l2 = relLum(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  }

  function nearestOpaqueBg(el) {
    let cur = el;
    while (cur && cur !== document.documentElement) {
      const st = window.getComputedStyle(cur);
      const bg = parseRgba(st.backgroundColor);
      if (bg && bg.a >= 0.75) return bg;
      cur = cur.parentElement;
    }
    return null;
  }

  function hasVisualBox(el, st) {
    const bw = (parseFloat(st.borderTopWidth) || 0) + (parseFloat(st.borderBottomWidth) || 0)
      + (parseFloat(st.borderLeftWidth) || 0) + (parseFloat(st.borderRightWidth) || 0);
    const bg = parseRgba(st.backgroundColor);
    const hasBg = Boolean(bg && bg.a >= 0.15);
    const hasBorder = bw >= 1 && st.borderStyle !== 'none';
    return hasBg || hasBorder;
  }

  if (!document.body) return null;

  // 1. Collect all visible text bounding boxes (including low-opacity watermarks >= 0.18)
  const textBoxes = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const txt = (node.nodeValue || '').replace(/\\s+/g, ' ').trim();
    if (!txt) continue;
    const parent = node.parentElement;
    if (!parent) continue;
    const tag = parent.tagName.toLowerCase();
    if (['script', 'style', 'title', 'desc', 'defs'].includes(tag)) continue;
    if (parent.closest && parent.closest('defs')) continue;
    const op = effectiveOpacity(parent);
    if (op < 0.18) continue;
    const range = document.createRange();
    range.selectNodeContents(node);
    const r = range.getBoundingClientRect();
    if (r.width < 6 || r.height < 8) continue;

    // 1a. Off-screen viewport overflow check
    if (r.right > width - 4 || r.left < 4 || r.bottom > height - 4 || r.top < 4) {
      return `Off-screen visible text "${txt.slice(0, 24)}" (${ownerLabel(parent)}) at rect(x=${Math.round(r.left)}, y=${Math.round(r.top)}, w=${Math.round(r.width)}, h=${Math.round(r.height)}) exceeds safe ${width}x${height} viewport.`;
    }

    // 1b. Subtitle safe-zone intrusion (y > 935 on 1080p)
    if (r.bottom > subtitleSafeTop) {
      return `Subtitle safe-zone intrusion: visible text "${txt.slice(0, 24)}" (${ownerLabel(parent)}) reaches y=${Math.round(r.bottom)} > ${subtitleSafeTop}px. Keep all text above y=${subtitleSafeTop}.`;
    }

    // 1c. Low-contrast / unreadable text against its solid background (HTML elements)
    const isSvgText = parent.namespaceURI === 'http://www.w3.org/2000/svg';
    if (!isSvgText && op >= 0.65) {
      const fg = parseRgba(window.getComputedStyle(parent).color);
      const bg = nearestOpaqueBg(parent);
      if (fg && bg) {
        const cr = contrastRatio(fg, bg);
        if (cr < 2.1) {
          return `Low-contrast unreadable text "${txt.slice(0, 24)}" (${ownerLabel(parent)}): contrast ratio ${cr.toFixed(2)} < 2.1 between text and its container background. Ensure dark text on light fills or white text on dark fills.`;
        }
      }
    }

    // 1d. Text overflowing its own visible HTML container card/pill
    if (!isSvgText && op >= 0.5) {
      let boxEl = parent;
      while (boxEl && boxEl !== document.body && boxEl !== document.documentElement) {
        const st = window.getComputedStyle(boxEl);
        if (hasVisualBox(boxEl, st)) {
          const br = boxEl.getBoundingClientRect();
          if (br.width < width * 0.85 && br.height < height * 0.85 && br.width > 20 && br.height > 16) {
            if (r.left < br.left - 8 || r.right > br.right + 8 || r.top < br.top - 8 || r.bottom > br.bottom + 8) {
              return `Text "${txt.slice(0, 24)}" overflows its container ${ownerLabel(boxEl)} (text rect x=${Math.round(r.left)}..${Math.round(r.right)}, y=${Math.round(r.top)}..${Math.round(r.bottom)} vs box x=${Math.round(br.left)}..${Math.round(br.right)}, y=${Math.round(br.top)}..${Math.round(br.bottom)}). Increase card width/padding or shorten copy.`;
            }
          }
          break;
        }
        boxEl = boxEl.parentElement;
      }
    }

    textBoxes.push({ parent, txt: txt.slice(0, 24), r, area: r.width * r.height, op, isSvgText });
  }

  // 2. Text-vs-Text collision (including watermark vs foreground text)
  for (let i = 0; i < textBoxes.length; i++) {
    for (let j = i + 1; j < textBoxes.length; j++) {
      const a = textBoxes[i], b = textBoxes[j];
      if (a.parent === b.parent || a.parent.contains(b.parent) || b.parent.contains(a.parent)) continue;
      const ix = Math.max(0, Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left));
      const iy = Math.max(0, Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top));
      if (ix <= 4 || iy <= 4) continue;
      const inter = ix * iy;
      const minArea = Math.min(a.area, b.area);
      if (inter / minArea >= 0.18) {
        return `Visible text collision (${Math.round((inter / minArea) * 100)}% overlap) between "${a.txt}" (${ownerLabel(a.parent)}) and "${b.txt}" (${ownerLabel(b.parent)}) at (x=${Math.round(a.r.left)}, y=${Math.round(a.r.top)}). Avoid overlapping watermarks/cards and use Flexbox gap.`;
      }
    }
  }

  // 3. Sibling HTML Card / Pill / Badge Box collision
  const htmlBoxes = [];
  const allEls = document.body.querySelectorAll('div, section, article, span, p, aside, header, li');
  for (const el of allEls) {
    if (el.namespaceURI === 'http://www.w3.org/2000/svg') continue;
    const op = effectiveOpacity(el);
    if (op < 0.45) continue;
    const st = window.getComputedStyle(el);
    if (!hasVisualBox(el, st)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 36 || r.height < 20) continue;
    if (r.width > width * 0.78 || r.height > height * 0.72) continue;
    // Skip thin progress bars / dividers
    if (r.height <= 12 || r.width <= 12) continue;
    if (!(el.textContent || '').trim()) continue;
    htmlBoxes.push({ el, r, area: r.width * r.height });
  }
  for (let i = 0; i < htmlBoxes.length; i++) {
    for (let j = i + 1; j < htmlBoxes.length; j++) {
      const a = htmlBoxes[i], b = htmlBoxes[j];
      if (a.el === b.el || a.el.contains(b.el) || b.el.contains(a.el)) continue;
      const ix = Math.max(0, Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left));
      const iy = Math.max(0, Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top));
      if (ix <= 10 || iy <= 10) continue;
      const inter = ix * iy;
      const minArea = Math.min(a.area, b.area);
      if (inter / minArea >= 0.12) {
        return `Card/badge box collision (${Math.round((inter / minArea) * 100)}% overlap) between ${ownerLabel(a.el)} (x=${Math.round(a.r.left)}, y=${Math.round(a.r.top)}, w=${Math.round(a.r.width)}, h=${Math.round(a.r.height)}) and ${ownerLabel(b.el)} (x=${Math.round(b.r.left)}, y=${Math.round(b.r.top)}). Separate header badges and cards with explicit vertical/horizontal spacing.`;
      }
    }
  }

  // 4. SVG stroked path / line / circle / ellipse piercing through visible text
  const svgShapes = document.body.querySelectorAll('svg path, svg line, svg circle, svg ellipse');
  for (const shape of svgShapes) {
    if (shape.closest && shape.closest('defs, marker')) continue;
    const op = effectiveOpacity(shape);
    if (op < 0.25) continue;
    const st = window.getComputedStyle(shape);
    if (!st.stroke || st.stroke === 'none' || st.stroke === 'transparent') continue;
    const sw = parseFloat(st.strokeWidth) || 0;
    if (sw < 1.2) continue;
    // Only check connector lines / rings (non-filled or near-transparent fill)
    const fill = parseRgba(st.fill);
    if (fill && fill.a > 0.35) continue;
    if (typeof shape.getTotalLength !== 'function' || typeof shape.getPointAtLength !== 'function') continue;
    let totalLen = 0;
    try { totalLen = shape.getTotalLength(); } catch { continue; }
    if (!Number.isFinite(totalLen) || totalLen < 50) continue;
    const ctm = shape.getScreenCTM ? shape.getScreenCTM() : null;
    if (!ctm) continue;

    const samples = 44;
    for (let s = 1; s < samples; s++) {
      let pt;
      try { pt = shape.getPointAtLength((totalLen * s) / samples); } catch { break; }
      const vx = pt.x * ctm.a + pt.y * ctm.c + ctm.e;
      const vy = pt.x * ctm.b + pt.y * ctm.d + ctm.f;
      for (const tb of textBoxes) {
        if (tb.op < 0.45) continue;
        // Shrink text rect slightly so borders/edges touching a label don't false-trigger
        const padX = Math.min(6, tb.r.width * 0.15);
        const padY = Math.min(4, tb.r.height * 0.2);
        if (
          vx > tb.r.left + padX && vx < tb.r.right - padX &&
          vy > tb.r.top + padY && vy < tb.r.bottom - padY
        ) {
          return `SVG connector/ring (${ownerLabel(shape)}) pierces directly through visible text "${tb.txt}" (${ownerLabel(tb.parent)}) at (x=${Math.round(vx)}, y=${Math.round(vy)}). Route connectors outside text boxes and keep rings below the header band.`;
        }
      }
    }
  }

  return null;
}
"""


def _resolve_input_file(rel_or_abs: str) -> Path:
    root = _visual_render_root()
    p = Path(rel_or_abs)
    if p.is_absolute():
        if not p.exists():
            raise HTTPException(status_code=422, detail=f"Input file not found: {p}")
        return p.resolve()
    try:
        resolved = safe_resolve_under(root, rel_or_abs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not resolved.exists():
        raise HTTPException(status_code=422, detail=f"Input file not found under {root}: {rel_or_abs}")
    return resolved


def _resolve_output_path(rel_path: str) -> Path:
    output_root = _visual_render_root() / "output"
    try:
        return safe_resolve_under(output_root, rel_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Output path must stay under output/: {exc}") from exc


async def _attach_offline_guard(page: Any) -> list[str]:
    blocked_urls: list[str] = []

    async def _route_handler(route: Any) -> None:
        url: str = route.request.url
        if url.startswith(("file://", "data:", "blob:", "about:")):
            await route.continue_()
        else:
            blocked_urls.append(url)
            await route.abort("blockedbyclient")

    await page.route("**/*", _route_handler)
    return blocked_urls


@app.on_event("shutdown")
async def _shutdown() -> None:
    await pool.shutdown()


@app.get("/render/health")
async def render_health() -> dict[str, Any]:
    root = _visual_render_root()
    chrome = find_chrome()
    return {
        "status": "ok",
        "service": "visual-render",
        "visual_render_root": str(root),
        "output_root": str(root / "output"),
        "browser_path": chrome,
        "browser_connected": bool(pool._browser and pool._browser.is_connected()),
    }


@app.post("/render/svg")
async def render_svg(req: RenderSvgRequest) -> dict[str, Any]:
    t0 = time.perf_counter()
    svg_file = _resolve_input_file(req.svg_path)
    out_png = _resolve_output_path(req.output_path)
    out_png.parent.mkdir(parents=True, exist_ok=True)

    svg_text = svg_file.read_text(encoding="utf-8")
    font_css = _build_local_font_css()
    html_doc = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><style>"
        f"{font_css}"
        f"html,body{{margin:0;padding:0;width:{req.width}px;height:{req.height}px;"
        f"overflow:hidden;background:{req.background};font-family:'Noto Sans SC','Inter',sans-serif;}}"
        f"svg{{display:block;width:{req.width}px;height:{req.height}px;}}"
        "</style></head><body>"
        f"{svg_text}"
        "</body></html>"
    )

    browser = await pool.get_browser()
    context = await browser.new_context(
        viewport={"width": req.width, "height": req.height},
        device_scale_factor=1,
    )
    try:
        page = await context.new_page()
        external_reqs = await _attach_offline_guard(page)
        await page.set_content(html_doc, wait_until="load")
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")

        if external_reqs:
            raise HTTPException(
                status_code=422,
                detail=f"SVG attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}",
            )

        if req.check_layout:
            collision_err = await page.evaluate(
                _LAYOUT_AUDIT_JS,
                {"width": req.width, "height": req.height},
            )
            if collision_err:
                raise HTTPException(status_code=422, detail=f"SVG layout check failed: {collision_err}")

        await page.screenshot(path=str(out_png), type="png", full_page=False)
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_path": str(out_png),
        "width": req.width,
        "height": req.height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


@app.post("/render/html")
async def render_html(req: RenderHtmlRequest) -> dict[str, Any]:
    t0 = time.perf_counter()
    html_file = _resolve_input_file(req.html_path)
    out_png = _resolve_output_path(req.output_path)
    out_png.parent.mkdir(parents=True, exist_ok=True)

    browser = await pool.get_browser()
    context = await browser.new_context(
        viewport={"width": req.width, "height": req.height},
        device_scale_factor=1,
    )
    try:
        page = await context.new_page()
        external_reqs = await _attach_offline_guard(page)
        await page.goto(html_file.as_uri(), wait_until="load")
        font_css = _build_local_font_css()
        if font_css:
            await page.add_style_tag(content=font_css)
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")

        if req.at_seconds is not None:
            has_fn = await page.evaluate("() => typeof window.renderAt === 'function'")
            if not has_fn:
                raise HTTPException(
                    status_code=422,
                    detail="at_seconds was specified, but HTML page does not define window.renderAt(seconds).",
                )
            await page.evaluate("(t) => window.renderAt(t)", float(req.at_seconds))

        if external_reqs:
            raise HTTPException(
                status_code=422,
                detail=f"HTML attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}",
            )

        if req.check_layout:
            collision_err = await page.evaluate(
                _LAYOUT_AUDIT_JS,
                {"width": req.width, "height": req.height},
            )
            if collision_err:
                raise HTTPException(status_code=422, detail=f"HTML layout check failed: {collision_err}")

        await page.screenshot(path=str(out_png), type="png", full_page=False)
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_path": str(out_png),
        "width": req.width,
        "height": req.height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


@app.post("/render/frames")
async def render_frames(req: RenderFramesRequest) -> dict[str, Any]:
    t0 = time.perf_counter()
    html_file = _resolve_input_file(req.html_path)
    out_dir = _resolve_output_path(req.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    total_frames = max(1, round((req.duration_ms / 1000.0) * req.fps))
    browser = await pool.get_browser()
    context = await browser.new_context(
        viewport={"width": req.width, "height": req.height},
        device_scale_factor=1,
    )
    try:
        page = await context.new_page()
        external_reqs = await _attach_offline_guard(page)
        await page.goto(html_file.as_uri(), wait_until="load")
        font_css = _build_local_font_css()
        if font_css:
            await page.add_style_tag(content=font_css)
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")

        has_render_at = await page.evaluate("() => typeof window.renderAt === 'function'")
        if not has_render_at:
            raise HTTPException(
                status_code=422,
                detail="HTML animation MUST implement window.renderAt(seconds) for deterministic frame rendering.",
            )

        if req.check_layout:
            dur_sec = req.duration_ms / 1000.0
            sample_fracs = (0.15, 0.35, 0.55, 0.75, 0.92)
            for frac in sample_fracs:
                t_probe = round(dur_sec * frac, 3)
                await page.evaluate(
                    "async (t) => { await window.renderAt(t); await new Promise(r => requestAnimationFrame(() => r())); }",
                    t_probe,
                )
                collision_err = await page.evaluate(
                    _LAYOUT_AUDIT_JS,
                    {"width": req.width, "height": req.height},
                )
                if collision_err:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Layout collision check failed at t={t_probe}s: {collision_err}",
                    )

        for idx in range(total_frames):
            t_sec = idx / float(req.fps)
            await page.evaluate(
                "async (t) => { await window.renderAt(t); await new Promise(r => requestAnimationFrame(() => r())); }",
                t_sec,
            )
            frame_file = out_dir / f"frame_{idx + 1:05d}.png"
            await page.screenshot(path=str(frame_file), type="png", full_page=False)

        if external_reqs:
            raise HTTPException(
                status_code=422,
                detail=f"HTML animation attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}",
            )
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_dir": str(out_dir),
        "frame_pattern": str(out_dir / "frame_%05d.png"),
        "frame_count": total_frames,
        "fps": req.fps,
        "width": req.width,
        "height": req.height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


def main() -> None:
    uvicorn.run(app, host=DEFAULT_HOST, port=DEFAULT_PORT, log_level="info")


if __name__ == "__main__":
    main()
