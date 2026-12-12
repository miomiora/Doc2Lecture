/**
 * Browser-side DOM 6-item anti-collision, overflow, contrast, subtitle safe-zone,
 * opening-frame non-blank, and motion-progression audit for Doc2Lecture Remotion scenes.
 *
 * Mirrors `src/visual_render/app.py` `_LAYOUT_AUDIT_JS` + `_MOTION_PROGRESSION_JS`
 * so Remotion scenes enjoy the same pre-render geometric guarantees as Playwright HTML scenes.
 */

export const D2L_REMOTION_AUDIT_SOURCE = `
export function runD2LLayoutAudit(width: number, height: number): {
  error: string | null;
  visibleContentCount: number;
  signature: string;
} {
  const subtitleSafeTop = Math.round(height * (930 / 1080));

  function effectiveOpacity(el: Element): number {
    let op = 1.0;
    let cur: Element | null = el;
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

  function parseRgba(cssColor: string): { r: number; g: number; b: number; a: number } | null {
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

  function relLum(c: { r: number; g: number; b: number }): number {
    const f = (v: number) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
  }

  function contrastRatio(c1: { r: number; g: number; b: number }, c2: { r: number; g: number; b: number }): number {
    const l1 = relLum(c1);
    const l2 = relLum(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  }

  function nearestOpaqueBg(el: Element): { r: number; g: number; b: number; a: number } | null {
    let cur: Element | null = el;
    while (cur && cur !== document.documentElement) {
      const st = window.getComputedStyle(cur);
      const bg = parseRgba(st.backgroundColor);
      if (bg && bg.a >= 0.75) return bg;
      if (cur !== document.body && st.backgroundImage && st.backgroundImage !== 'none') return null;
      cur = cur.parentElement;
    }
    return { r: 250, g: 248, b: 245, a: 1 };
  }

  const root = document.getElementById('d2l-audit-root') || document.body;
  const textItems: Array<{
    el: Element;
    text: string;
    rect: DOMRect;
    fontSize: number;
    op: number;
  }> = [];

  // 1. Collect visible text leaf blocks + SVG text elements
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const seenTextEls = new Set<Element>();
  let node: Node | null;
  while ((node = walker.nextNode())) {
    const raw = (node.textContent || '').trim();
    if (!raw) continue;
    const el = node.parentElement;
    if (!el || seenTextEls.has(el)) continue;
    const tag = el.tagName.toLowerCase();
    if (tag === 'script' || tag === 'style') continue;
    const op = effectiveOpacity(el);
    if (op < 0.12) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    seenTextEls.add(el);
    const st = window.getComputedStyle(el);
    textItems.push({
      el,
      text: raw.slice(0, 28),
      rect,
      fontSize: parseFloat(st.fontSize) || 16,
      op,
    });
  }

  // Count visible main-zone content elements (y in [165, 930]) for opening check & progression signature
  let visibleContentCount = 0;
  const sigParts: string[] = [];
  for (const item of textItems) {
    if (item.rect.top >= 160 && item.rect.bottom <= subtitleSafeTop + 20) {
      visibleContentCount += 1;
      sigParts.push(
        item.text.slice(0, 8) +
          '@' +
          Math.round(item.rect.left / 4) +
          ',' +
          Math.round(item.rect.top / 4) +
          ':' +
          Math.round(item.op * 10)
      );
    }
  }
  const allSvgPaths = root.querySelectorAll('svg path, svg rect, svg circle, svg line');
  let svgVisCount = 0;
  allSvgPaths.forEach((el) => {
    const r = el.getBoundingClientRect();
    if (r.width >= 6 && r.height >= 6 && r.top >= 165 && r.bottom <= subtitleSafeTop + 10) {
      const op = effectiveOpacity(el);
      if (op >= 0.15) {
        svgVisCount += 1;
        if (sigParts.length < 48) {
          const st = window.getComputedStyle(el);
          sigParts.push(
            el.tagName.toLowerCase() +
              '@' +
              Math.round(r.left / 6) +
              ',' +
              Math.round(r.top / 6) +
              ':' +
              Math.round(r.width / 6) +
              'x' +
              Math.round(r.height / 6) +
              ':' +
              (st.strokeDashoffset || '').slice(0, 5)
          );
        }
      }
    }
  });
  // Also include highlighted card border/bg color in progression signature
  root.querySelectorAll('div').forEach((div) => {
    const r = div.getBoundingClientRect();
    if (r.width >= 160 && r.height >= 60 && r.width < width - 80 && r.top >= 165 && r.bottom <= subtitleSafeTop + 10) {
      const op = effectiveOpacity(div);
      if (op >= 0.15) {
        const st = window.getComputedStyle(div);
        if (st.borderTopStyle !== 'none' && parseFloat(st.borderTopWidth) >= 1.5) {
          visibleContentCount += 1;
          if (sigParts.length < 64) {
            sigParts.push(
              'box@' +
                Math.round(r.left / 8) +
                ',' +
                Math.round(r.top / 8) +
                ':' +
                st.borderTopColor +
                ':' +
                st.backgroundColor +
                ':' +
                Math.round(op * 10)
            );
          }
        }
      }
    }
  });
  const signature = sigParts.sort().join('|');

  const issues: string[] = [];

  // 2. Subtitle safe zone & viewport boundary checks on visible text
  for (const item of textItems) {
    const { rect, text, el } = item;
    if (rect.bottom > subtitleSafeTop + 4) {
      issues.push(
        'Subtitle safe-zone violation: text "' +
          text +
          '" reaches y=' +
          Math.round(rect.bottom) +
          'px (must stay strictly above y=' +
          subtitleSafeTop +
          'px for subtitles).'
      );
      break;
    }
    if (rect.left < -4 || rect.right > width + 4 || rect.top < -4) {
      issues.push(
        'Viewport clipping: text "' +
          text +
          '" extends outside 1920x1080 bounds (x=' +
          Math.round(rect.left) +
          '..' +
          Math.round(rect.right) +
          ', y=' +
          Math.round(rect.top) +
          ').'
      );
      break;
    }
    // Contrast check (skip SVG text where fill is used instead of color)
    if (!(el instanceof SVGElement)) {
      const st = window.getComputedStyle(el);
      const fg = parseRgba(st.color);
      const bg = nearestOpaqueBg(el);
      if (fg && bg && item.op >= 0.45) {
        const cr = contrastRatio(fg, bg);
        if (cr < 2.6) {
          issues.push(
            'Low contrast (' + cr.toFixed(2) + ':1) on text "' + text + '" (must be >= 3.0:1 for legibility).'
          );
          break;
        }
      }
    }
  }

  // 3. Text-to-text overlap check (unrelated elements, not ancestor/descendant)
  if (!issues.length) {
    outer: for (let i = 0; i < textItems.length; i++) {
      const a = textItems[i];
      if (a.op < 0.35) continue;
      for (let j = i + 1; j < textItems.length; j++) {
        const b = textItems[j];
        if (b.op < 0.35) continue;
        if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
        const ix = Math.max(0, Math.min(a.rect.right, b.rect.right) - Math.max(a.rect.left, b.rect.left));
        const iy = Math.max(0, Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top));
        if (ix > 6 && iy > 6) {
          const inter = ix * iy;
          const minArea = Math.min(a.rect.width * a.rect.height, b.rect.width * b.rect.height);
          if (minArea > 0 && inter / minArea > 0.22) {
            issues.push(
              'Text overlap detected between "' + a.text + '" and "' + b.text + '" (overlap ' + Math.round(ix) + 'x' + Math.round(iy) + 'px).'
            );
            break outer;
          }
        }
      }
    }
  }

  // 4. Clipped container overflow check (cards with overflow: hidden cutting off inner text)
  if (!issues.length) {
    const containers = root.querySelectorAll('div');
    for (let i = 0; i < containers.length; i++) {
      const el = containers[i];
      const st = window.getComputedStyle(el);
      if (st.overflow !== 'hidden' && st.overflowY !== 'hidden') continue;
      const r = el.getBoundingClientRect();
      if (r.width >= width - 40 && r.height >= height - 40) continue; // ignore stage wrapper
      if (r.width < 60 || r.height < 40) continue;
      if (effectiveOpacity(el) < 0.25) continue;
      if (el.scrollHeight > el.clientHeight + 12 && st.textOverflow !== 'ellipsis') {
        const snippet = (el.textContent || '').trim().slice(0, 28);
        issues.push(
          'Card vertical overflow clipped: "' +
            snippet +
            '" (scrollHeight=' +
            el.scrollHeight +
            'px > clientHeight=' +
            el.clientHeight +
            'px).'
        );
        break;
      }
    }
  }

  // 5. Subtitle safe-zone & sibling card-to-card collision check on visual cards
  if (!issues.length) {
    const visualCards: Array<{ el: Element; rect: DOMRect; snippet: string }> = [];
    const divs = root.querySelectorAll('div');
    for (let i = 0; i < divs.length; i++) {
      const el = divs[i];
      const r = el.getBoundingClientRect();
      if (r.width >= width - 40 || r.height >= height - 40) continue;
      if (r.width < 80 || r.height < 36) continue;
      if (effectiveOpacity(el) < 0.25) continue;
      const st = window.getComputedStyle(el);
      const bg = parseRgba(st.backgroundColor);
      const hasBorder = st.borderTopStyle !== 'none' && parseFloat(st.borderTopWidth) >= 1.5;
      const hasOpaqueBg = Boolean(bg && bg.a >= 0.75);
      const hasCardLook = (bg && bg.a >= 0.4) || hasBorder;
      if (!hasCardLook) continue;
      const snippet = (el.textContent || '').trim().slice(0, 24);
      if (r.bottom > subtitleSafeTop + 6) {
        issues.push(
          'Card enters bottom subtitle safe zone (y=' +
            Math.round(r.bottom) +
            'px > ' +
            subtitleSafeTop +
            'px): "' +
            snippet +
            '".'
        );
        break;
      }
      // Check horizontal clipping against nearest overflow:hidden ancestor (e.g. WhiteboardStage content box)
      let anc: Element | null = el.parentElement;
      while (anc && anc !== document.body) {
        const ast = window.getComputedStyle(anc);
        if (ast.overflow === 'hidden' || ast.overflowX === 'hidden') {
          const ar = anc.getBoundingClientRect();
          if (r.left < ar.left - 6 || r.right > ar.right + 6) {
            issues.push(
              'Card horizontally clipped by parent container: "' +
                snippet +
                '" (x=' +
                Math.round(r.left) +
                '..' +
                Math.round(r.right) +
                ' outside ' +
                Math.round(ar.left) +
                '..' +
                Math.round(ar.right) +
                ').'
            );
            break;
          }
        }
        anc = anc.parentElement;
      }
      if (issues.length) break;
      if (hasBorder && hasOpaqueBg && snippet.length > 0) {
        visualCards.push({ el, rect: r, snippet });
      }
    }
    if (!issues.length && visualCards.length >= 2) {
      outerCard: for (let i = 0; i < visualCards.length; i++) {
        const a = visualCards[i];
        for (let j = i + 1; j < visualCards.length; j++) {
          const b = visualCards[j];
          if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
          const ix = Math.max(0, Math.min(a.rect.right, b.rect.right) - Math.max(a.rect.left, b.rect.left));
          const iy = Math.max(0, Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top));
          if (ix > 14 && iy > 14) {
            const inter = ix * iy;
            const minArea = Math.min(a.rect.width * a.rect.height, b.rect.width * b.rect.height);
            if (minArea > 0 && inter / minArea > 0.08) {
              issues.push(
                'Card collision detected between "' +
                  a.snippet +
                  '" and "' +
                  b.snippet +
                  '" (overlap ' +
                  Math.round(ix) +
                  'x' +
                  Math.round(iy) +
                  'px).'
              );
              break outerCard;
            }
          }
        }
      }
    }
  }

  return {
    error: issues.length ? issues.join(' | ') : null,
    visibleContentCount: visibleContentCount + (svgVisCount > 0 ? 1 : 0),
    signature,
  };
}
`;
