"""In-process Visual Render Engine (headless Chrome via Playwright, zero HTTP server).

Renders local SVG / HTML / deterministic window.renderAt(seconds) animations
into crisp 1080p PNGs or PNG frame sequences with bundled offline open-source fonts,
zero external network requests, and deterministic DOM layout collision auditing.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from media_common.env import find_chrome, find_fonts_dir, load_theme_background
from visual_render.stage_runtime import STAGE_RUNTIME_JS


class _BrowserPool:
    """Manages a reusable headless Chrome instance with per-render isolated contexts."""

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
        async with self._init_lock:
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

  function blendOver(fg, bg) {
    const a = fg.a + bg.a * (1 - fg.a);
    if (a <= 0) return { r: 255, g: 255, b: 255, a: 0 };
    return {
      r: Math.round((fg.r * fg.a + bg.r * bg.a * (1 - fg.a)) / a),
      g: Math.round((fg.g * fg.a + bg.g * bg.a * (1 - fg.a)) / a),
      b: Math.round((fg.b * fg.a + bg.b * bg.a * (1 - fg.a)) / a),
      a,
    };
  }

  function nearestOpaqueBg(el) {
    const layers = [];
    let cur = el;
    let base = null;
    while (cur && cur !== document.documentElement) {
      const st = window.getComputedStyle(cur);
      const bg = parseRgba(st.backgroundColor);
      const hasOpaqueBg = Boolean(bg && bg.a >= 0.75);
      // Skip contrast audit when a non-body container uses CSS gradient/image fill without opaque background-color
      if (!hasOpaqueBg && cur !== document.body && st.backgroundImage && st.backgroundImage !== 'none') {
        return null;
      }
      if (hasOpaqueBg) {
        base = bg;
        break;
      }
      if (bg && bg.a > 0.02) {
        layers.push(bg);
      }
      cur = cur.parentElement;
    }
    if (!base) return null;
    let effective = base;
    for (let i = layers.length - 1; i >= 0; i--) {
      effective = blendOver(layers[i], effective);
    }
    return effective;
  }

  function hasVisualBox(el, st) {
    const bw = (parseFloat(st.borderTopWidth) || 0) + (parseFloat(st.borderBottomWidth) || 0)
      + (parseFloat(st.borderLeftWidth) || 0) + (parseFloat(st.borderRightWidth) || 0);
    const bg = parseRgba(st.backgroundColor);
    const hasBg = Boolean(bg && bg.a >= 0.15);
    const hasBorder = bw >= 1 && st.borderStyle !== 'none';
    return hasBg || hasBorder;
  }

  function getDomChain(el) {
    const chain = [];
    let cur = el;
    while (cur && cur !== document.documentElement) {
      chain.push(cur);
      cur = cur.parentElement;
    }
    chain.reverse();
    return chain;
  }

  function elementPaintLayer(el) {
    const st = window.getComputedStyle(el);
    const pos = st.position || 'static';
    const isPositioned = pos !== 'static';
    const rawZ = st.zIndex;
    const hasIntZ = Boolean(rawZ && rawZ !== 'auto' && !Number.isNaN(parseInt(rawZ, 10)));
    const zVal = hasIntZ ? parseInt(rawZ, 10) : 0;
    let flexOrGridZ = false;
    if (!isPositioned && hasIntZ && el.parentElement) {
      const pDisp = window.getComputedStyle(el.parentElement).display || '';
      if (pDisp.includes('flex') || pDisp.includes('grid')) {
        flexOrGridZ = true;
      }
    }
    const createsSC =
      ((isPositioned || flexOrGridZ) && hasIntZ) ||
      parseFloat(st.opacity) < 1 ||
      (st.transform && st.transform !== 'none') ||
      (st.filter && st.filter !== 'none') ||
      st.isolation === 'isolate' ||
      pos === 'fixed' ||
      pos === 'sticky';
    if ((isPositioned || flexOrGridZ) && hasIntZ) {
      if (zVal < 0) return { rank: 1, z: zVal, sc: true };
      if (zVal > 0) return { rank: 4, z: zVal, sc: true };
      return { rank: 3, z: 0, sc: true };
    }
    if (isPositioned || createsSC) {
      return { rank: 3, z: 0, sc: createsSC };
    }
    return { rank: 2, z: 0, sc: false };
  }

  function isPaintedAbove(a, b) {
    if (!a || !b || a === b) return false;
    if (b.contains(a)) return true;
    if (a.contains(b)) return false;

    const chainA = getDomChain(a);
    const chainB = getDomChain(b);
    let lcaIdx = 0;
    const minLen = Math.min(chainA.length, chainB.length);
    for (let i = 0; i < minLen; i++) {
      if (chainA[i] === chainB[i]) {
        lcaIdx = i;
      } else {
        break;
      }
    }
    let scIdx = 0;
    for (let i = lcaIdx; i >= 0; i--) {
      if (i === 0 || elementPaintLayer(chainA[i]).sc) {
        scIdx = i;
        break;
      }
    }
    function findRep(chain) {
      for (let i = scIdx + 1; i < chain.length; i++) {
        const info = elementPaintLayer(chain[i]);
        if (info.sc || info.rank !== 2) {
          return { el: chain[i], info };
        }
      }
      const fallback = chain[Math.min(lcaIdx + 1, chain.length - 1)];
      return { el: fallback, info: elementPaintLayer(fallback) };
    }
    const repA = findRep(chainA);
    const repB = findRep(chainB);
    if (repA.info.rank !== repB.info.rank) {
      return repA.info.rank > repB.info.rank;
    }
    if (repA.info.z !== repB.info.z) {
      return repA.info.z > repB.info.z;
    }
    return Boolean(b.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING);
  }

  function isCoveredByIntraCardOpaqueMask(lowerEl, lowerRect, upperEl) {
    let cur = upperEl;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const host = cur.parentElement;
      if (host && host !== document.body && host !== document.documentElement && host.contains(lowerEl) && !cur.contains(lowerEl)) {
        const st = window.getComputedStyle(cur);
        const bg = parseRgba(st.backgroundColor);
        const isOpaque = Boolean(bg && bg.a >= 0.85) || Boolean(st.backgroundImage && st.backgroundImage !== 'none');
        if (st.position === 'absolute' && isOpaque && effectiveOpacity(cur) >= 0.85 && isPaintedAbove(cur, lowerEl)) {
          const hr = host.getBoundingClientRect();
          if (hr.width < width * 0.72 && hr.height < height * 0.72) {
            const mr = cur.getBoundingClientRect();
            const coversLower =
              mr.left <= lowerRect.left + 2 &&
              mr.right >= lowerRect.right - 2 &&
              mr.top <= lowerRect.top + 2 &&
              mr.bottom >= lowerRect.bottom - 2;
            if (coversLower) return true;
          }
        }
      }
      cur = cur.parentElement;
    }
    return false;
  }

  function clippedVisibleRect(el, rect) {
    let left = rect.left, right = rect.right, top = rect.top, bottom = rect.bottom;
    let cur = el.parentElement;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const st = window.getComputedStyle(cur);
      const ovX = st.overflowX || st.overflow || '';
      const ovY = st.overflowY || st.overflow || '';
      if (ovX === 'hidden' || ovX === 'clip' || ovY === 'hidden' || ovY === 'clip') {
        const cr = cur.getBoundingClientRect();
        if (cr.width < width * 0.92 || cr.height < height * 0.92) {
          if (ovX === 'hidden' || ovX === 'clip') {
            left = Math.max(left, cr.left);
            right = Math.min(right, cr.right);
          }
          if (ovY === 'hidden' || ovY === 'clip') {
            top = Math.max(top, cr.top);
            bottom = Math.min(bottom, cr.bottom);
          }
        }
      }
      cur = cur.parentElement;
    }
    return { left, right, top, bottom, width: Math.max(0, right - left), height: Math.max(0, bottom - top) };
  }

  function describeCollisionRootCause(aEl, bEl, aRect, bRect) {
    const chainA = getDomChain(aEl);
    const chainB = getDomChain(bEl);
    let lca = document.body;
    const minLen = Math.min(chainA.length, chainB.length);
    for (let i = 0; i < minLen; i++) {
      if (chainA[i] === chainB[i]) lca = chainA[i];
      else break;
    }
    const hints = [];
    function findAbsHolder(chain) {
      for (let i = chain.length - 1; i >= 0; i--) {
        if (chain[i] === lca || chain[i] === document.body) break;
        const pos = window.getComputedStyle(chain[i]).position;
        if (pos === 'absolute' || pos === 'fixed') return chain[i];
      }
      return null;
    }
    const absA = findAbsHolder(chainA);
    const absB = findAbsHolder(chainB);
    if (absA) hints.push(`${ownerLabel(absA)} uses position:${window.getComputedStyle(absA).position}`);
    if (absB && absB !== absA) hints.push(`${ownerLabel(absB)} uses position:${window.getComputedStyle(absB).position}`);

    if (lca && lca !== document.body && lca !== document.documentElement) {
      const lcaSt = window.getComputedStyle(lca);
      const disp = lcaSt.display || '';
      if (disp.includes('flex') || disp.includes('grid')) {
        const colGap = parseFloat(lcaSt.columnGap) || 0;
        const rowGap = parseFloat(lcaSt.rowGap) || 0;
        if (colGap < 16 && rowGap < 16) {
          hints.push(`container ${ownerLabel(lca)} has display:${disp} with gap=${Math.round(Math.max(colGap, rowGap))}px`);
        }
      }
    }
    const nearHeader = Math.min(aRect.top, bRect.top) < 185 && Math.max(aRect.bottom, bRect.bottom) > 175;
    if (hints.length > 0) {
      return `Root cause: ${hints.join('; ')}. Remove position:absolute overlays on cards, place middle labels/banners in dedicated Flex/Grid tracks (e.g. .d2l-split + .d2l-split-mid or .d2l-banner), and use gap >= 24px.`;
    }
    if (nearHeader) {
      return 'Separate header badges from main content cards with explicit vertical spacing (keep cards inside .d2l-main below y=185).';
    }
    return 'Separate sibling cards/badges into non-overlapping Flex/Grid tracks with explicit gap >= 24px and avoid overlapping transforms or negative margins.';
  }

  if (!document.body) return null;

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

    if (r.right > width - 4 || r.left < 4 || r.bottom > height - 4 || r.top < 4) {
      return `Off-screen visible text "${txt.slice(0, 24)}" (${ownerLabel(parent)}) at rect(x=${Math.round(r.left)}, y=${Math.round(r.top)}, w=${Math.round(r.width)}, h=${Math.round(r.height)}) exceeds safe ${width}x${height} viewport.`;
    }

    if (r.bottom > subtitleSafeTop) {
      return `Subtitle safe-zone intrusion: visible text "${txt.slice(0, 24)}" (${ownerLabel(parent)}) reaches y=${Math.round(r.bottom)} > ${subtitleSafeTop}px. Keep all text above y=${subtitleSafeTop}.`;
    }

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

    if (!isSvgText && op >= 0.5) {
      const fsOv = parseFloat(window.getComputedStyle(parent).fontSize) || 16;
      const vTol = Math.max(8, Math.round(fsOv * 0.7));
      let boxEl = parent;
      while (boxEl && boxEl !== document.body && boxEl !== document.documentElement) {
        const st = window.getComputedStyle(boxEl);
        if (hasVisualBox(boxEl, st)) {
          const br = boxEl.getBoundingClientRect();
          if (br.width < width * 0.85 && br.height < height * 0.85 && br.width > 20 && br.height > 16) {
            if (r.left < br.left - 8 || r.right > br.right + 8 || r.top < br.top - vTol || r.bottom > br.bottom + vTol) {
              return `Text "${txt.slice(0, 24)}" overflows its container ${ownerLabel(boxEl)} (text rect x=${Math.round(r.left)}..${Math.round(r.right)}, y=${Math.round(r.top)}..${Math.round(r.bottom)} vs box x=${Math.round(br.left)}..${Math.round(br.right)}, y=${Math.round(br.top)}..${Math.round(br.bottom)}). Increase card width/padding or shorten copy.`;
            }
          }
          break;
        }
        boxEl = boxEl.parentElement;
      }
    }

    const stParent = window.getComputedStyle(parent);
    const fontSize = parseFloat(stParent.fontSize) || 16;
    const rawLh = parseFloat(stParent.lineHeight);
    const lineHeight = Number.isFinite(rawLh) ? rawLh : fontSize * 1.25;
    let blockEl = parent;
    if (!isSvgText) {
      while (blockEl && blockEl !== document.body && window.getComputedStyle(blockEl).display === 'inline') {
        blockEl = blockEl.parentElement || blockEl;
      }
    }
    const blockRect = blockEl.getBoundingClientRect();
    const withinLeading =
      !isSvgText &&
      r.left >= blockRect.left - 4 &&
      r.right <= blockRect.right + 4 &&
      r.top >= blockRect.top - fontSize * 0.4 &&
      r.bottom <= blockRect.bottom + fontSize * 0.4;
    const svgTextEl = isSvgText && parent.closest ? parent.closest('text') : null;
    const visR = isSvgText ? r : clippedVisibleRect(parent, r);
    textBoxes.push({
      parent,
      blockEl,
      blockRect,
      withinLeading,
      svgTextEl,
      txt: txt.slice(0, 24),
      r,
      visR,
      visArea: visR.width * visR.height,
      fontSize,
      lineHeight,
      area: r.width * r.height,
      op,
      isSvgText,
    });
  }

  for (let i = 0; i < textBoxes.length; i++) {
    for (let j = i + 1; j < textBoxes.length; j++) {
      const a = textBoxes[i], b = textBoxes[j];
      if (a.parent === b.parent || a.parent.contains(b.parent) || b.parent.contains(a.parent)) continue;
      if (a.visR.width < 4 || a.visR.height < 4 || b.visR.width < 4 || b.visR.height < 4) continue;
      // Multi-line SVG <tspan> siblings inside the same <text> with normal vertical line spacing
      // have overlapping Range boxes under Noto Sans SC (~1.45em ascent+descent) even when glyphs are clean.
      if (a.isSvgText && b.isSvgText && a.svgTextEl && a.svgTextEl === b.svgTextEl) {
        const aCy = (a.r.top + a.r.bottom) / 2;
        const bCy = (b.r.top + b.r.bottom) / 2;
        const minFs = Math.min(a.fontSize, b.fontSize);
        if (Math.abs(aCy - bCy) >= minFs * 0.9) continue;
      }
      // Noto Sans SC Range metrics (~1.45em ascent+descent) extend 3-4px outside a tight line-height box.
      // When two HTML text nodes live in distinct, strictly non-overlapping block boxes, stay within normal
      // font-leading bounds, and have healthy line-height >= 0.98em, their visible glyphs do not collide.
      if (
        !a.isSvgText &&
        !b.isSvgText &&
        a.withinLeading &&
        b.withinLeading &&
        a.blockEl !== b.blockEl &&
        !a.blockEl.contains(b.blockEl) &&
        !b.blockEl.contains(a.blockEl)
      ) {
        const boxesDisjoint =
          a.blockRect.bottom <= b.blockRect.top + 1 ||
          b.blockRect.bottom <= a.blockRect.top + 1 ||
          a.blockRect.right <= b.blockRect.left + 1 ||
          b.blockRect.right <= a.blockRect.left + 1;
        const healthyLineHeights =
          a.lineHeight >= a.fontSize * 0.98 && b.lineHeight >= b.fontSize * 0.98;
        if (boxesDisjoint && healthyLineHeights) continue;
      }
      const ix = Math.max(0, Math.min(a.visR.right, b.visR.right) - Math.max(a.visR.left, b.visR.left));
      const iy = Math.max(0, Math.min(a.visR.bottom, b.visR.bottom) - Math.max(a.visR.top, b.visR.top));
      if (ix <= 4 || iy <= 4) continue;
      const inter = ix * iy;
      const minArea = Math.min(a.visArea, b.visArea);
      if (inter / minArea >= 0.18) {
        if (
          (!a.isSvgText && !b.isSvgText) &&
          (isCoveredByIntraCardOpaqueMask(a.parent, a.visR, b.parent) ||
            isCoveredByIntraCardOpaqueMask(b.parent, b.visR, a.parent))
        ) {
          continue;
        }
        const textHint = (!a.isSvgText && !b.isSvgText)
          ? describeCollisionRootCause(a.parent, b.parent, a.r, b.r)
          : 'Avoid overlapping watermarks/cards/SVG labels and keep explicit spacing.';
        return `Visible text collision (${Math.round((inter / minArea) * 100)}% overlap) between "${a.txt}" (${ownerLabel(a.parent)}) and "${b.txt}" (${ownerLabel(b.parent)}) at (x=${Math.round(a.r.left)}, y=${Math.round(a.r.top)}). ${textHint}`;
      }
    }
  }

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
        if (
          isCoveredByIntraCardOpaqueMask(a.el, a.r, b.el) ||
          isCoveredByIntraCardOpaqueMask(b.el, b.r, a.el)
        ) {
          continue;
        }
        const boxHint = describeCollisionRootCause(a.el, b.el, a.r, b.r);
        return `Card/badge box collision (${Math.round((inter / minArea) * 100)}% overlap) between ${ownerLabel(a.el)} (x=${Math.round(a.r.left)}, y=${Math.round(a.r.top)}, w=${Math.round(a.r.width)}, h=${Math.round(a.r.height)}) and ${ownerLabel(b.el)} (x=${Math.round(b.r.left)}, y=${Math.round(b.r.top)}, w=${Math.round(b.r.width)}, h=${Math.round(b.r.height)}). ${boxHint}`;
      }
    }
  }

  const opaqueSvgShields = [];
  const shieldCandidates = document.body.querySelectorAll('svg rect, svg circle, svg ellipse, svg polygon');
  for (const el of shieldCandidates) {
    if (el.closest && el.closest('defs, marker')) continue;
    const op = effectiveOpacity(el);
    if (op < 0.85) continue;
    const st = window.getComputedStyle(el);
    const rawFill = (st.fill || '').trim();
    if (!rawFill || rawFill === 'none' || rawFill === 'transparent') continue;
    let fillOpaque = false;
    if (rawFill.startsWith('url(')) {
      fillOpaque = true;
    } else {
      const parsedFill = parseRgba(rawFill);
      fillOpaque = Boolean(parsedFill && parsedFill.a >= 0.85);
    }
    if (!fillOpaque) continue;
    const sr = el.getBoundingClientRect();
    if (sr.width < 12 || sr.height < 12) continue;
    if (sr.width >= width * 0.92 && sr.height >= height * 0.92) continue;
    opaqueSvgShields.push({ el, r: sr });
  }

  function isConnectorOccludedByOpaqueShield(shape, tb, vx, vy) {
    // 1. HTML text inside an opaque card/pill painted strictly above the SVG connector layer
    if (!tb.isSvgText) {
      let cur = tb.parent;
      while (cur && cur !== document.body && cur !== document.documentElement) {
        const st = window.getComputedStyle(cur);
        const bg = parseRgba(st.backgroundColor);
        const hasOpaqueBg =
          Boolean(bg && bg.a >= 0.85) ||
          Boolean(st.backgroundImage && st.backgroundImage !== 'none');
        if (hasOpaqueBg && effectiveOpacity(cur) >= 0.85) {
          const br = cur.getBoundingClientRect();
          if (
            !(br.width >= width * 0.92 && br.height >= height * 0.92) &&
            vx >= br.left && vx <= br.right &&
            vy >= br.top && vy <= br.bottom &&
            isPaintedAbove(cur, shape)
          ) {
            return true;
          }
        }
        cur = cur.parentElement;
      }
    }
    // 2. Opaque SVG pill/card painted strictly after the connector and strictly before the text
    for (const sh of opaqueSvgShields) {
      if (sh.el === shape) continue;
      if (
        vx >= sh.r.left && vx <= sh.r.right &&
        vy >= sh.r.top && vy <= sh.r.bottom &&
        isPaintedAbove(sh.el, shape) &&
        isPaintedAbove(tb.parent, sh.el)
      ) {
        return true;
      }
    }
    return false;
  }

  const svgShapes = document.body.querySelectorAll('svg path, svg line, svg circle, svg ellipse');
  for (const shape of svgShapes) {
    if (shape.closest && shape.closest('defs, marker')) continue;
    const op = effectiveOpacity(shape);
    if (op < 0.25) continue;
    const st = window.getComputedStyle(shape);
    if (!st.stroke || st.stroke === 'none' || st.stroke === 'transparent') continue;
    const sw = parseFloat(st.strokeWidth) || 0;
    if (sw < 1.2) continue;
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
        const padX = Math.min(6, tb.r.width * 0.15);
        const padY = Math.min(4, tb.r.height * 0.2);
        if (
          vx > tb.r.left + padX && vx < tb.r.right - padX &&
          vy > tb.r.top + padY && vy < tb.r.bottom - padY
        ) {
          if (isConnectorOccludedByOpaqueShield(shape, tb, vx, vy)) {
            continue;
          }
          return `SVG connector/ring (${ownerLabel(shape)}) pierces directly through visible text "${tb.txt}" (${ownerLabel(tb.parent)}) at (x=${Math.round(vx)}, y=${Math.round(vy)}). Route connectors outside text boxes, place connector <svg> behind opaque cards (z-index: 1 vs card z-index: 5), and keep rings below the header band.`;
        }
      }
    }
  }

  return null;
}
"""


_MOTION_PROGRESSION_JS = """
() => {
  const root = document.querySelector('.d2l-main, main') || document.body;
  const ignoreSel = '.d2l-bar, #bar, .d2l-header, header, .d2l-dots, .d2l-footer, footer, script, style, defs';
  const els = Array.from(root.querySelectorAll('*'));
  let visibleContentCount = 0;
  const sigParts = [];

  for (const el of els) {
    if (el.closest && el.closest(ignoreSel)) continue;
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'svg' || tag === 'g' || tag === 'defs' || tag === 'marker') continue;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    const op = parseFloat(st.opacity);
    const effOp = Number.isFinite(op) ? op : 1;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;

    // Count visible non-header content items (cards, text blocks, SVG shapes)
    const hasText = Boolean((el.textContent || '').trim());
    if (effOp >= 0.35 && r.top >= 155 && r.bottom <= 960 && (hasText || tag === 'rect' || tag === 'circle' || tag === 'path')) {
      visibleContentCount += 1;
    }

    // Track meaningful animated properties (exclude continuously spinning stroke-dashoffset / background dots)
    const isTracked =
      Boolean(el.id) ||
      (el.classList && (el.classList.contains('d2l-card') || el.classList.contains('d2l-active') || el.classList.contains('active') || el.classList.contains('d2l-banner'))) ||
      tag === 'path' || tag === 'rect' || tag === 'circle';
    if (!isTracked) continue;

    const cls = el.classList ? Array.from(el.classList).sort().join('.') : '';
    const part = [
      tag,
      el.id || '',
      cls,
      Math.round(effOp * 10),
      Math.round(r.width / 8),
      Math.round(r.height / 8),
      st.backgroundColor || '',
      st.borderColor || '',
      (el.textContent || '').trim().slice(0, 18),
    ].join('|');
    sigParts.push(part);
    if (sigParts.length >= 80) break;
  }

  return {
    visibleContentCount,
    signature: sigParts.join(';'),
  };
}
"""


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


async def render_svg_to_png(
    svg_path: Path,
    output_path: Path,
    width: int = 1920,
    height: int = 1080,
    background: str | None = None,
    check_layout: bool = True,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    if not svg_path.exists():
        raise FileNotFoundError(f"SVG file not found: {svg_path}")
    bg = background or load_theme_background("#FAF8F5")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    svg_text = svg_path.read_text(encoding="utf-8")
    font_css = _build_local_font_css()
    html_doc = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><style>"
        f"{font_css}"
        f"html,body{{margin:0;padding:0;width:{width}px;height:{height}px;"
        f"overflow:hidden;background:{bg};font-family:'Noto Sans SC','Inter',sans-serif;}}"
        f"svg{{display:block;width:{width}px;height:{height}px;}}"
        "</style></head><body>"
        f"{svg_text}"
        "</body></html>"
    )

    browser = await pool.get_browser()
    context = await browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=1)
    try:
        page = await context.new_page()
        external_reqs = await _attach_offline_guard(page)
        await page.set_content(html_doc, wait_until="load")
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")

        if external_reqs:
            raise ValueError(f"SVG attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}")

        if check_layout:
            collision_err = await page.evaluate(_LAYOUT_AUDIT_JS, {"width": width, "height": height})
            if collision_err:
                raise ValueError(f"SVG layout check failed: {collision_err}")

        await page.screenshot(path=str(output_path), type="png", full_page=False)
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_path": str(output_path),
        "width": width,
        "height": height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


async def render_html_to_png(
    html_path: Path,
    output_path: Path,
    width: int = 1920,
    height: int = 1080,
    at_seconds: float | None = None,
    check_layout: bool = True,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    if not html_path.exists():
        raise FileNotFoundError(f"HTML file not found: {html_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    browser = await pool.get_browser()
    context = await browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=1)
    try:
        page = await context.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        await page.add_init_script(STAGE_RUNTIME_JS)
        external_reqs = await _attach_offline_guard(page)
        await page.goto(html_path.as_uri(), wait_until="load")
        font_css = _build_local_font_css()
        if font_css:
            await page.add_style_tag(content=font_css)
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
        await page.evaluate(
            "() => { document.querySelectorAll('.d2l-cam').forEach(el => { delete el.__d2lCamMeta; delete el.__d2lCamMetaFontsLoaded; }); }"
        )

        if at_seconds is not None:
            has_fn = await page.evaluate("() => typeof window.renderAt === 'function'")
            if not has_fn:
                if page_errors:
                    raise ValueError(
                        f"HTML script threw error during load before defining window.renderAt(seconds): {page_errors[0]}"
                    )
                raise ValueError("at_seconds was specified, but HTML page does not define window.renderAt(seconds).")
            await page.evaluate("(t) => window.renderAt(t)", float(at_seconds))

        if external_reqs:
            raise ValueError(f"HTML attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}")

        if check_layout:
            collision_err = await page.evaluate(_LAYOUT_AUDIT_JS, {"width": width, "height": height})
            if collision_err:
                raise ValueError(f"HTML layout check failed: {collision_err}")

        await page.screenshot(path=str(output_path), type="png", full_page=False)
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_path": str(output_path),
        "width": width,
        "height": height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


async def render_html_to_frames(
    html_path: Path,
    output_dir: Path,
    duration_ms: int,
    fps: int = 30,
    width: int = 1920,
    height: int = 1080,
    check_layout: bool = True,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    if not html_path.exists():
        raise FileNotFoundError(f"HTML file not found: {html_path}")
    output_dir.mkdir(parents=True, exist_ok=True)

    total_frames = max(1, round((duration_ms / 1000.0) * fps))
    browser = await pool.get_browser()
    context = await browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=1)
    try:
        page = await context.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        await page.add_init_script(STAGE_RUNTIME_JS)
        external_reqs = await _attach_offline_guard(page)
        await page.goto(html_path.as_uri(), wait_until="load")
        font_css = _build_local_font_css()
        if font_css:
            await page.add_style_tag(content=font_css)
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
        await page.evaluate(
            "() => { document.querySelectorAll('.d2l-cam').forEach(el => { delete el.__d2lCamMeta; delete el.__d2lCamMetaFontsLoaded; }); }"
        )

        has_render_at = await page.evaluate("() => typeof window.renderAt === 'function'")
        if not has_render_at:
            if page_errors:
                raise ValueError(
                    f"HTML script threw error during load before defining window.renderAt(seconds): {page_errors[0]}"
                )
            raise ValueError("HTML animation MUST implement window.renderAt(seconds) for deterministic frame rendering.")

        if check_layout:
            dur_sec = duration_ms / 1000.0
            # First-frame non-blank guard: after the 0.35s opening transition, main content must be visible
            early_probe = round(min(0.45, max(0.05, dur_sec * 0.12)), 3)
            await page.evaluate(
                "async (t) => { await window.renderAt(t); await new Promise(r => requestAnimationFrame(() => r())); }",
                early_probe,
            )
            early_snap = await page.evaluate(_MOTION_PROGRESSION_JS)
            if isinstance(early_snap, dict) and early_snap.get("visibleContentCount", 0) == 0:
                raise ValueError(
                    f"Opening frame check failed at t={early_probe}s: main content area is completely blank/invisible. "
                    "Reveal the primary framework immediately at t=0.0s (within <=0.35s) instead of leaving an empty shell."
                )

            probe_sigs: dict[float, str] = {}
            for frac in (0.15, 0.35, 0.55, 0.75, 0.92):
                t_probe = round(dur_sec * frac, 3)
                await page.evaluate(
                    "async (t) => { await window.renderAt(t); await new Promise(r => requestAnimationFrame(() => r())); }",
                    t_probe,
                )
                collision_err = await page.evaluate(_LAYOUT_AUDIT_JS, {"width": width, "height": height})
                if collision_err:
                    raise ValueError(f"Layout collision check failed at t={t_probe}s: {collision_err}")
                if duration_ms >= 12000 and frac in (0.15, 0.55, 0.92):
                    snap = await page.evaluate(_MOTION_PROGRESSION_JS)
                    if isinstance(snap, dict) and snap.get("signature"):
                        probe_sigs[frac] = str(snap["signature"])

            if (
                duration_ms >= 12000
                and len(probe_sigs) == 3
                and probe_sigs[0.15] == probe_sigs[0.55] == probe_sigs[0.92]
            ):
                raise ValueError(
                    f"Animation progression check failed: main content remained completely static from t={dur_sec * 0.15:.1f}s to t={dur_sec * 0.92:.1f}s "
                    f"in a {dur_sec:.1f}s scene. Drive staged card reveals and `.d2l-active` focus switches across the speech timing_cues."
                )

        for idx in range(total_frames):
            t_sec = idx / float(fps)
            await page.evaluate(
                "async (t) => { await window.renderAt(t); await new Promise(r => requestAnimationFrame(() => r())); }",
                t_sec,
            )
            frame_file = output_dir / f"frame_{idx + 1:05d}.png"
            await page.screenshot(path=str(frame_file), type="png", full_page=False)

        if external_reqs:
            raise ValueError(f"HTML animation attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}")
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_dir": str(output_dir),
        "frame_pattern": str(output_dir / "frame_%05d.png"),
        "frame_count": total_frames,
        "fps": fps,
        "width": width,
        "height": height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


async def shutdown_browser_pool() -> None:
    await pool.shutdown()
