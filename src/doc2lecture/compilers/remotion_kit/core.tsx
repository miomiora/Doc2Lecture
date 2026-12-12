import React from 'react';
import {
  AbsoluteFill,
  Easing,
  interpolate,
  spring,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import { evolvePath, getLength, getPointAtLength } from '@remotion/paths';

/**
 * Clean-room Doc2Lecture Whiteboard Remotion Core (`./d2l-kit/core`).
 *
 * Design discipline:
 * - 100% deterministic, zero-jitter whiteboard framing (settled elements clear transform to 'none')
 * - Smooth RGB color interpolation (`mixColor`) for focus transitions (zero 1-frame snap)
 * - True pixel-accurate SVG path growth & constant-speed px/s dashes via `@remotion/paths`
 * - 100% offline open-source fonts (`Noto Sans SC`, `Inter`, `JetBrains Mono`)
 * - Strict 3-zone layout with guaranteed subtitle safe zone (`y >= 930` completely clear)
 */

export const PALETTE = {
  bg: '#FAF8F5',
  card: '#FFFFFF',
  subtle: '#F8FAFC',
  highlight: '#EFF6FF',
  border: '#E2E8F0',
  borderStrong: '#CBD5E1',
  blue: '#2563EB',
  indigo: '#4F46E5',
  green: '#059669',
  amber: '#D97706',
  red: '#DC2626',
  text: '#1E293B',
  text2: '#475569',
  muted: '#64748B',
  slateLine: '#94A3B8',
} as const;

export const FONTS = {
  sans: "'Noto Sans SC', 'Inter', sans-serif",
  mono: "'JetBrains Mono', monospace",
} as const;

export type AccentTone = 'blue' | 'indigo' | 'green' | 'amber' | 'red' | 'slate';

export function toneColor(tone?: AccentTone): string {
  switch (tone) {
    case 'indigo':
      return PALETTE.indigo;
    case 'green':
      return PALETTE.green;
    case 'amber':
      return PALETTE.amber;
    case 'red':
      return PALETTE.red;
    case 'slate':
      return PALETTE.muted;
    case 'blue':
    default:
      return PALETTE.blue;
  }
}

export function toneTint(tone?: AccentTone): string {
  switch (tone) {
    case 'indigo':
      return 'rgba(79,70,229,0.10)';
    case 'green':
      return 'rgba(5,150,105,0.10)';
    case 'amber':
      return 'rgba(217,119,6,0.12)';
    case 'red':
      return 'rgba(220,38,38,0.09)';
    case 'slate':
      return 'rgba(100,116,139,0.10)';
    case 'blue':
    default:
      return 'rgba(37,99,235,0.10)';
  }
}

export function toneSoftBg(tone?: AccentTone): string {
  switch (tone) {
    case 'indigo':
      return '#EEF2FF';
    case 'green':
      return '#ECFDF5';
    case 'amber':
      return '#FFFBEB';
    case 'red':
      return '#FEF2F2';
    case 'slate':
      return '#F1F5F9';
    case 'blue':
    default:
      return PALETTE.highlight;
  }
}

function parseHexRgb(hex: string): [number, number, number] {
  const s = (hex || '#2563EB').replace('#', '').trim();
  const full = s.length === 3 ? s[0] + s[0] + s[1] + s[1] + s[2] + s[2] : s;
  const r = parseInt(full.slice(0, 2), 16);
  const g = parseInt(full.slice(2, 4), 16);
  const b = parseInt(full.slice(4, 6), 16);
  return [Number.isFinite(r) ? r : 37, Number.isFinite(g) ? g : 99, Number.isFinite(b) ? b : 235];
}

/** Smooth deterministic RGB interpolation between two hex colors for w in [0, 1]. */
export function mixColor(hexA: string, hexB: string, w: number): string {
  const k = Math.max(0, Math.min(1, w));
  if (k <= 0.001) return hexA;
  if (k >= 0.999) return hexB;
  const [ar, ag, ab] = parseHexRgb(hexA);
  const [br, bg, bb] = parseHexRgb(hexB);
  return `rgb(${Math.round(ar + (br - ar) * k)}, ${Math.round(ag + (bg - ag) * k)}, ${Math.round(ab + (bb - ab) * k)})`;
}

export const CLAMP = {
  extrapolateLeft: 'clamp',
  extrapolateRight: 'clamp',
} as const;

/** FIXED spring tuning: crisp ~5% overshoot, alive without looking cartoonish. */
export const FIXED_SPRING = {
  damping: 17,
  stiffness: 105,
  mass: 0.85,
} as const;

export const SNAPPY_SPRING = {
  damping: 19,
  stiffness: 150,
  mass: 0.75,
} as const;

export const secToFrame = (sec: number, fps: number): number => Math.round(sec * fps);

export function progSec(
  frame: number,
  fps: number,
  startSec: number,
  durSec = 0.5
): number {
  const a = startSec * fps;
  const b = a + Math.max(0.05, durSec) * fps;
  return interpolate(frame, [a, b], [0, 1], {
    ...CLAMP,
    easing: Easing.out(Easing.cubic),
  });
}

export function easeInOutSec(
  frame: number,
  fps: number,
  startSec: number,
  durSec = 0.55
): number {
  const a = startSec * fps;
  const b = a + Math.max(0.05, durSec) * fps;
  return interpolate(frame, [a, b], [0, 1], {
    ...CLAMP,
    easing: Easing.inOut(Easing.cubic),
  });
}

export function springAt(
  frame: number,
  fps: number,
  startSec: number,
  config: { damping?: number; stiffness?: number; mass?: number } = FIXED_SPRING
): number {
  const local = frame - startSec * fps;
  if (local <= 0) return 0;
  const val = spring({
    frame: local,
    fps,
    config: {
      damping: config.damping ?? FIXED_SPRING.damping,
      stiffness: config.stiffness ?? FIXED_SPRING.stiffness,
      mass: config.mass ?? FIXED_SPRING.mass,
    },
  });
  return local > fps * 1.4 && Math.abs(1 - val) < 0.002 ? 1 : val;
}

/** Smooth trapezoidal spotlight weight in [0, 1] over [startSec, endSec]. */
export function winWeight(
  frame: number,
  fps: number,
  startSec: number,
  endSec: number,
  rampSec = 0.35
): number {
  if (endSec <= startSec) return 0;
  const t = frame / fps;
  const span = endSec - startSec;
  const r = Math.min(Math.max(0.05, rampSec), span * 0.45);
  const enter =
    startSec <= 0.02
      ? 1
      : interpolate(t, [startSec, startSec + r], [0, 1], {
          ...CLAMP,
          easing: Easing.out(Easing.cubic),
        });
  const exit = interpolate(t, [endSec - r, endSec], [1, 0], {
    ...CLAMP,
    easing: Easing.in(Easing.cubic),
  });
  return Math.min(enter, exit);
}

/** Deterministic count-up interpolation between `fromVal` and `toVal`. */
export function countUpVal(
  frame: number,
  fps: number,
  startSec: number,
  durSec: number,
  fromVal: number,
  toVal: number
): number {
  const p = progSec(frame, fps, startSec, durSec);
  return fromVal + (toVal - fromVal) * p;
}

/** Clear transform once settled so Chromium renders 1:1 pixel-crisp text without compositor blur. */
export function settledTransform(settled: boolean, activeTransform: string): string {
  return settled ? 'none' : activeTransform;
}

/** Deterministic visual-unit text width estimator (CJK = 1.0em, ASCII = 0.56em). */
export function textVisualUnits(text: string): number {
  let units = 0;
  for (const ch of text || '') {
    const code = ch.codePointAt(0) ?? 0;
    if (code <= 0x7f) {
      units += ch === ' ' ? 0.32 : 0.56;
    } else {
      units += 1.0;
    }
  }
  return units;
}

/** Adaptive single-line font size that guarantees text fits inside `maxWidthPx`. */
export function fitFontSize(
  text: string,
  maxWidthPx: number,
  maxPx: number,
  minPx: number,
  isMono = false
): number {
  const units = Math.max(1, textVisualUnits(text) * (isMono ? 1.08 : 1.0));
  const raw = maxWidthPx / units;
  return Math.max(minPx, Math.min(maxPx, Math.floor(raw)));
}

/* ============================================================================
   True Pixel-Accurate SVG Connector via `@remotion/paths`
   ============================================================================ */

export interface AnimatedConnectorProps {
  d: string;
  color: string;
  strokeWidth?: number;
  startSec: number;
  drawDurSec?: number;
  markerEndId?: string;
  flowDash?: boolean;
  /** Constant flow speed in real SVG pixels per second (default 34px/s). */
  dashSpeedPx?: number;
  pulse?: {
    startSec?: number;
    periodSec?: number;
    color?: string;
    radius?: number;
    phase?: number;
  };
  opacity?: number;
}

export const AnimatedConnector: React.FC<AnimatedConnectorProps> = ({
  d,
  color,
  strokeWidth = 3,
  startSec,
  drawDurSec = 0.65,
  markerEndId,
  flowDash = true,
  dashSpeedPx = 34,
  pulse,
  opacity = 1,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const t = frame / fps;

  const p = easeInOutSec(frame, fps, startSec, drawDurSec);
  if (p <= 0.002) return null;

  let len = 100;
  let evolved = { strokeDasharray: '100 100', strokeDashoffset: (1 - p) * 100 };
  try {
    len = Math.max(1, getLength(d));
    evolved = evolvePath(p, d);
  } catch {
    len = 100;
  }

  const flowFade = flowDash ? progSec(frame, fps, startSec + drawDurSec * 0.92, 0.35) : 0;
  const dashOffset = -(t * dashSpeedPx);

  const pulseStart = pulse?.startSec ?? startSec + drawDurSec;
  const pulseActive = Boolean(pulse && t >= pulseStart);
  let dotPos: { x: number; y: number } | null = null;
  let dotOp = 0;
  if (pulseActive && pulse) {
    const per = Math.max(0.6, pulse.periodSec ?? 2.4);
    const ph = pulse.phase ?? 0;
    const u = ((((t - pulseStart) / per + ph) % 1) + 1) % 1;
    try {
      dotPos = getPointAtLength(d, u * len);
    } catch {
      dotPos = null;
    }
    const edgeFade = Math.min(1, Math.min(u / 0.12, (1 - u) / 0.12));
    const enterFade = progSec(frame, fps, pulseStart, 0.35);
    dotOp = edgeFade * enterFade * opacity;
  }

  return (
    <g opacity={opacity}>
      {/* Base smooth-growing vector path (zero pop when growth completes) */}
      <path
        d={d}
        fill="none"
        stroke={color}
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeLinejoin="round"
        strokeDasharray={evolved.strokeDasharray}
        strokeDashoffset={evolved.strokeDashoffset}
        markerEnd={markerEndId && p >= 0.85 ? `url(#${markerEndId})` : undefined}
        opacity={Math.min(1, p * 6) * (flowFade > 0 ? 1 - flowFade * 0.55 : 1)}
      />
      {/* Gentle constant-px/s flowing dash overlay once drawn */}
      {flowDash && flowFade > 0.01 ? (
        <path
          d={d}
          fill="none"
          stroke={color}
          strokeWidth={strokeWidth}
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeDasharray="10 10"
          strokeDashoffset={dashOffset}
          opacity={flowFade * 0.85}
        />
      ) : null}
      {/* Optional traveling data packet dot */}
      {dotPos && dotOp > 0.01 ? (
        <circle
          cx={dotPos.x}
          cy={dotPos.y}
          r={pulse?.radius ?? 5.5}
          fill={pulse?.color ?? color}
          stroke="#FFFFFF"
          strokeWidth={2}
          opacity={dotOp}
        />
      ) : null}
    </g>
  );
};

/* ============================================================================
   Schematic Icons (clean-room 22-icon parametric line-art SVG set)
   ============================================================================ */

export type IconName =
  | 'search'
  | 'edit'
  | 'play'
  | 'brain'
  | 'eye'
  | 'wrench'
  | 'cpu'
  | 'database'
  | 'code'
  | 'check'
  | 'alert'
  | 'loop'
  | 'layers'
  | 'branch'
  | 'doc'
  | 'spark'
  | 'user'
  | 'server'
  | 'message'
  | 'shield'
  | 'chart'
  | 'terminal';

export const SchematicIcon: React.FC<{
  name: IconName;
  color: string;
  size?: number;
}> = ({ name, color, size = 26 }) => {
  const common = {
    width: size,
    height: size,
    viewBox: '0 0 26 26',
    fill: 'none',
  };
  switch (name) {
    case 'search':
      return (
        <svg {...common}>
          <circle cx={11} cy={11} r={7} stroke={color} strokeWidth={2.3} />
          <path d="M16.3 16.3 L21.8 21.8" stroke={color} strokeWidth={2.3} strokeLinecap="round" />
        </svg>
      );
    case 'edit':
      return (
        <svg {...common}>
          <path
            d="M5 21 L6.7 16.1 L16.8 6 L20 9.2 L9.9 19.3 Z"
            stroke={color}
            strokeWidth={2}
            strokeLinejoin="round"
          />
          <path d="M15 7.8 L18.2 11" stroke={color} strokeWidth={2} strokeLinecap="round" />
        </svg>
      );
    case 'play':
      return (
        <svg {...common}>
          <circle cx={13} cy={13} r={9.2} stroke={color} strokeWidth={2.1} />
          <path d="M10.7 9.2 L17.3 13 L10.7 16.8 Z" fill={color} />
        </svg>
      );
    case 'brain':
      return (
        <svg {...common}>
          <path d="M13 4v18" stroke={color} strokeWidth={2} strokeLinecap="round" />
          <path
            d="M13 6.8a3.4 3.4 0 0 0-3.4 3.4 3.6 3.6 0 0 0-2.6 5.8 3.5 3.5 0 0 0 6 2.5"
            stroke={color}
            strokeWidth={2}
            strokeLinecap="round"
          />
          <path
            d="M13 6.8a3.4 3.4 0 0 1 3.4 3.4 3.6 3.6 0 0 1 2.6 5.8 3.5 3.5 0 0 1-6 2.5"
            stroke={color}
            strokeWidth={2}
            strokeLinecap="round"
          />
        </svg>
      );
    case 'eye':
      return (
        <svg {...common}>
          <path
            d="M2.6 13s4-6.8 10.4-6.8S23.4 13 23.4 13s-4 6.8-10.4 6.8S2.6 13 2.6 13Z"
            stroke={color}
            strokeWidth={2}
            strokeLinejoin="round"
          />
          <circle cx={13} cy={13} r={3.3} stroke={color} strokeWidth={2} />
        </svg>
      );
    case 'wrench':
      return (
        <svg {...common}>
          <path
            d="M16.5 4.2a5.1 5.1 0 0 0-4.4 7.7L4.5 19.5a1.9 1.9 0 0 0 2.7 2.7l7.6-7.6a5.1 5.1 0 0 0 6.2-6.9l-3 3-3-.7-.7-3 3-3a5 5 0 0 0-.8-.2Z"
            stroke={color}
            strokeWidth={1.9}
            strokeLinejoin="round"
          />
        </svg>
      );
    case 'cpu':
      return (
        <svg {...common}>
          <rect x={7} y={7} width={12} height={12} rx={2.5} stroke={color} strokeWidth={2} />
          <rect x={10.5} y={10.5} width={5} height={5} rx={1} fill={color} />
          <path
            d="M10 3v4M16 3v4M10 19v4M16 19v4M3 10h4M3 16h4M19 10h4M19 16h4"
            stroke={color}
            strokeWidth={2}
            strokeLinecap="round"
          />
        </svg>
      );
    case 'database':
      return (
        <svg {...common}>
          <ellipse cx={13} cy={6.5} rx={7.5} ry={3} stroke={color} strokeWidth={2} />
          <path d="M5.5 6.5v13c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3v-13" stroke={color} strokeWidth={2} />
          <path d="M5.5 13c0 1.7 3.4 3 7.5 3s7.5-1.3 7.5-3" stroke={color} strokeWidth={2} />
        </svg>
      );
    case 'code':
      return (
        <svg {...common}>
          <path
            d="M9 8L4 13l5 5M17 8l5 5-5 5M14.5 6l-3 14"
            stroke={color}
            strokeWidth={2.1}
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case 'check':
      return (
        <svg {...common}>
          <circle cx={13} cy={13} r={9} stroke={color} strokeWidth={2} />
          <path
            d="M8.8 13.3l2.9 2.9 5.8-6.1"
            stroke={color}
            strokeWidth={2.2}
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case 'alert':
      return (
        <svg {...common}>
          <path d="M13 4.2L22 20.5H4L13 4.2Z" stroke={color} strokeWidth={2} strokeLinejoin="round" />
          <path d="M13 10.5v4.5M13 17.5v.6" stroke={color} strokeWidth={2.2} strokeLinecap="round" />
        </svg>
      );
    case 'loop':
      return (
        <svg {...common}>
          <path d="M19.5 10.5A7 7 0 0 0 7.2 8.2" stroke={color} strokeWidth={2.2} strokeLinecap="round" />
          <path d="M6.5 15.5a7 7 0 0 0 12.3 2.3" stroke={color} strokeWidth={2.2} strokeLinecap="round" />
          <path
            d="M19.5 6v4.8H14.8M6.5 20v-4.8h4.7"
            stroke={color}
            strokeWidth={2}
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case 'layers':
      return (
        <svg {...common}>
          <path d="M13 4.5L22 9l-9 4.5L4 9l9-4.5Z" stroke={color} strokeWidth={2} strokeLinejoin="round" />
          <path
            d="M4 13.5L13 18l9-4.5M4 17.8L13 22l9-4.2"
            stroke={color}
            strokeWidth={2}
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case 'branch':
      return (
        <svg {...common}>
          <circle cx={7} cy={6.5} r={2.5} stroke={color} strokeWidth={2} />
          <circle cx={19} cy={6.5} r={2.5} stroke={color} strokeWidth={2} />
          <circle cx={7} cy={19.5} r={2.5} stroke={color} strokeWidth={2} />
          <path d="M7 9v8M19 9c0 4.5-12 3.5-12 8" stroke={color} strokeWidth={2} strokeLinecap="round" />
        </svg>
      );
    case 'doc':
      return (
        <svg {...common}>
          <path d="M7 4h8l4 4v14H7V4Z" stroke={color} strokeWidth={2} strokeLinejoin="round" />
          <path d="M10 12h6M10 16h6" stroke={color} strokeWidth={2} strokeLinecap="round" />
        </svg>
      );
    case 'user':
      return (
        <svg {...common}>
          <circle cx={13} cy={8.5} r={4} stroke={color} strokeWidth={2.1} />
          <path d="M5.5 21.5c0-3.8 3.4-6.2 7.5-6.2s7.5 2.4 7.5 6.2" stroke={color} strokeWidth={2.1} strokeLinecap="round" />
        </svg>
      );
    case 'server':
      return (
        <svg {...common}>
          <rect x={4.5} y={4.5} width={17} height={7} rx={2} stroke={color} strokeWidth={2} />
          <rect x={4.5} y={14.5} width={17} height={7} rx={2} stroke={color} strokeWidth={2} />
          <circle cx={8.5} cy={8} r={1.2} fill={color} />
          <circle cx={8.5} cy={18} r={1.2} fill={color} />
        </svg>
      );
    case 'message':
      return (
        <svg {...common}>
          <path
            d="M4.5 6.5h17v11h-9l-4.5 3.5v-3.5h-3.5v-11Z"
            stroke={color}
            strokeWidth={2}
            strokeLinejoin="round"
          />
          <path d="M8.5 10.5h9M8.5 14h6" stroke={color} strokeWidth={1.9} strokeLinecap="round" />
        </svg>
      );
    case 'shield':
      return (
        <svg {...common}>
          <path
            d="M13 3.5L20.5 6.5v5.8c0 4.8-3.2 8.4-7.5 10.2-4.3-1.8-7.5-5.4-7.5-10.2V6.5L13 3.5Z"
            stroke={color}
            strokeWidth={2}
            strokeLinejoin="round"
          />
          <path d="M9.8 13l2.2 2.2 4.4-4.6" stroke={color} strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      );
    case 'chart':
      return (
        <svg {...common}>
          <path d="M4.5 20.5h17M4.5 5.5v15" stroke={color} strokeWidth={2} strokeLinecap="round" />
          <path
            d="M7.5 16l4-4.5 3.5 2.5 5-6"
            stroke={color}
            strokeWidth={2.2}
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case 'terminal':
      return (
        <svg {...common}>
          <rect x={3.5} y={5} width={19} height={16} rx={2.5} stroke={color} strokeWidth={2} />
          <path
            d="M8 10.5l3.2 2.7L8 16M13.5 16h4.5"
            stroke={color}
            strokeWidth={2}
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case 'spark':
    default:
      return (
        <svg {...common}>
          <path
            d="M13 3.5l2.2 6.8L22 12.5l-6.8 2.2L13 21.5l-2.2-6.8L4 12.5l6.8-2.2L13 3.5Z"
            stroke={color}
            strokeWidth={2}
            strokeLinejoin="round"
          />
        </svg>
      );
  }
};

/* ============================================================================
   WhiteboardStage — Crisp 3-Zone Light Whiteboard Frame
   ============================================================================ */

export interface WhiteboardStageProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  children: React.ReactNode;
}

export const WhiteboardStage: React.FC<WhiteboardStageProps> = ({
  title,
  subtitle,
  kpBadge,
  children,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const progress = frame / Math.max(1, durationInFrames - 1);

  const headSp = springAt(frame, fps, 0, SNAPPY_SPRING);
  const headSettled = headSp >= 0.998;
  const headY = (1 - headSp) * 12;
  const headOp = interpolate(frame, [0, 6], [0.55, 1], CLAMP);

  const maxTitleWidth = kpBadge ? 1460 : 1720;
  const titleFontSize = fitFontSize(title, maxTitleWidth, 46, 34);
  const subFontSize = subtitle ? fitFontSize(subtitle, maxTitleWidth, 23, 18) : 23;

  return (
    <AbsoluteFill
      style={{
        backgroundColor: PALETTE.bg,
        fontFamily: FONTS.sans,
        color: PALETTE.text,
        overflow: 'hidden',
      }}
    >
      {/* Crisp static whiteboard dot matrix (zero subpixel crawling, zero heavy SVG filter) */}
      <div
        style={{
          position: 'absolute',
          inset: 0,
          backgroundImage: `radial-gradient(${PALETTE.border} 1.3px, transparent 1.3px)`,
          backgroundSize: '32px 32px',
          opacity: 0.56,
          pointerEvents: 'none',
        }}
      />

      {/* Top progress track */}
      <div
        style={{
          position: 'absolute',
          left: 88,
          top: 28,
          width: 1744,
          height: 4,
          borderRadius: 999,
          backgroundColor: 'rgba(203,213,225,0.45)',
          overflow: 'hidden',
          zIndex: 10,
        }}
      >
        <div
          style={{
            height: '100%',
            width: `${(progress * 100).toFixed(2)}%`,
            borderRadius: 999,
            background: `linear-gradient(90deg, ${PALETTE.blue}, ${PALETTE.indigo})`,
          }}
        />
      </div>

      {/* Top Header Zone: y = 44 ~ 160 */}
      <div
        style={{
          position: 'absolute',
          left: 88,
          top: 44,
          width: 1744,
          height: 116,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 24,
          opacity: headOp,
          transform: settledTransform(headSettled, `translateY(${headY.toFixed(2)}px)`),
          zIndex: 8,
        }}
      >
        <div style={{ minWidth: 0, flex: 1 }}>
          <div
            style={{
              fontSize: titleFontSize,
              fontWeight: 700,
              color: PALETTE.text,
              lineHeight: 1.18,
              letterSpacing: 0.3,
              whiteSpace: 'nowrap',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
            }}
          >
            {title}
          </div>
          {subtitle ? (
            <div
              style={{
                marginTop: 6,
                fontSize: subFontSize,
                color: PALETTE.muted,
                lineHeight: 1.3,
                whiteSpace: 'nowrap',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
              }}
            >
              {subtitle}
            </div>
          ) : null}
        </div>
        {kpBadge ? (
          <div
            style={{
              height: 42,
              padding: '0 20px',
              borderRadius: 999,
              display: 'flex',
              alignItems: 'center',
              backgroundColor: PALETTE.highlight,
              border: '1.5px solid #BFDBFE',
              fontFamily: FONTS.mono,
              fontSize: 18,
              fontWeight: 600,
              color: PALETTE.blue,
              letterSpacing: 0.7,
              whiteSpace: 'nowrap',
              flexShrink: 0,
            }}
          >
            {kpBadge}
          </div>
        ) : null}
      </div>

      {/* Main Content Zone: y = 172 ~ 920 (strictly above y=930 subtitle safe zone) */}
      <div
        style={{
          position: 'absolute',
          left: 68,
          top: 172,
          width: 1784,
          height: 748,
          overflow: 'hidden',
          zIndex: 2,
        }}
      >
        {children}
      </div>
    </AbsoluteFill>
  );
};

/* ============================================================================
   Shared Living Primitive: TakeawayStrip (zero flash, zero overlap, auto-fit)
   ============================================================================ */

export interface TimedStrip {
  text: string;
  startSec: number;
  endSec?: number;
  tone?: AccentTone;
}

export const TakeawayStrip: React.FC<{
  strips: TimedStrip[];
  top?: number;
  width?: number;
  inline?: boolean;
}> = ({ strips, top = 12, width = 1200, inline = false }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const t = frame / fps;
  const enter = springAt(frame, fps, 0.05, SNAPPY_SPRING);
  const enterSettled = enter >= 0.998;

  if (!strips || !strips.length) return null;

  // Deterministic winner selection: prevents two strips from ever overlapping text
  const sorted = [...strips].sort((a, b) => a.startSec - b.startSec);
  let activeIdx = 0;
  for (let i = 0; i < sorted.length; i++) {
    if (t >= sorted[i].startSec) activeIdx = i;
  }
  const active = sorted[activeIdx];
  const localT = Math.max(0, t - active.startSec);
  const swapSp = activeIdx === 0 && active.startSec <= 0.05 ? 1 : springAt(frame, fps, active.startSec, SNAPPY_SPRING);
  const swapSettled = swapSp >= 0.998 || localT > 1.2;
  const dotColor = toneColor(active.tone ?? 'blue');
  const fontSize = fitFontSize(active.text, width - 84, 22, 17);

  const containerStyle: React.CSSProperties = inline
    ? {
        position: 'relative',
        width,
        maxWidth: '100%',
        height: 54,
        borderRadius: 14,
        backgroundColor: PALETTE.card,
        border: `1.5px solid ${PALETTE.border}`,
        boxShadow: '0 6px 18px rgba(15, 23, 42, 0.05)',
        overflow: 'hidden',
        opacity: interpolate(enter, [0, 1], [0.25, 1], CLAMP),
        transform: settledTransform(enterSettled, `translateY(${((1 - enter) * 10).toFixed(2)}px)`),
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '0 24px',
        flexShrink: 0,
      }
    : {
        position: 'absolute',
        left: (1784 - width) / 2,
        top,
        width,
        height: 54,
        borderRadius: 14,
        backgroundColor: PALETTE.card,
        border: `1.5px solid ${PALETTE.border}`,
        boxShadow: '0 6px 18px rgba(15, 23, 42, 0.05)',
        overflow: 'hidden',
        opacity: interpolate(enter, [0, 1], [0.25, 1], CLAMP),
        transform: settledTransform(enterSettled, `translateY(${((1 - enter) * 10).toFixed(2)}px)`),
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '0 24px',
        zIndex: 5,
      };

  return (
    <div style={containerStyle}>
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          gap: 12,
          fontSize,
          fontWeight: 600,
          color: PALETTE.text2,
          whiteSpace: 'nowrap',
          opacity: interpolate(swapSp, [0, 1], [0.35, 1], CLAMP),
          transform: settledTransform(swapSettled, `translateY(${((1 - swapSp) * 8).toFixed(2)}px)`),
        }}
      >
        <span
          style={{
            width: 9,
            height: 9,
            borderRadius: 999,
            backgroundColor: dotColor,
            flexShrink: 0,
          }}
        />
        <span>{active.text}</span>
      </div>
    </div>
  );
};

export type Point2D = [number, number];

export function quadBezierAt(p0: Point2D, p1: Point2D, p2: Point2D, u: number): Point2D {
  const m = 1 - u;
  return [
    m * m * p0[0] + 2 * m * u * p1[0] + u * u * p2[0],
    m * m * p0[1] + 2 * m * u * p1[1] + u * u * p2[1],
  ];
}
