import React from 'react';
import {
  AbsoluteFill,
  Easing,
  interpolate,
  spring,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';

/**
 * Clean-room Doc2Lecture Whiteboard Remotion Core (`./d2l-kit/core`).
 *
 * Design discipline:
 * - FIXED rhythm constants (spring physics, camera damping, safe margins, ambient life)
 * - OPEN declarative props (titles, cards, edges, beat timestamps in seconds)
 * - 100% offline open-source fonts (`Noto Sans SC`, `Inter`, `JetBrains Mono`)
 * - 100% eye-care light whiteboard palette (`#FAF8F5`) with guaranteed subtitle safe zone (y >= 930)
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

export function springAt(
  frame: number,
  fps: number,
  startSec: number,
  config: { damping?: number; stiffness?: number; mass?: number } = FIXED_SPRING
): number {
  const local = frame - startSec * fps;
  if (local <= 0) return 0;
  return spring({
    frame: local,
    fps,
    config: {
      damping: config.damping ?? FIXED_SPRING.damping,
      stiffness: config.stiffness ?? FIXED_SPRING.stiffness,
      mass: config.mass ?? FIXED_SPRING.mass,
    },
  });
}

/** Smooth trapezoidal spotlight weight in [0, 1] over [startSec, endSec]. */
export function winWeight(
  frame: number,
  fps: number,
  startSec: number,
  endSec: number,
  rampSec = 0.35
): number {
  const t = frame / fps;
  const r = Math.max(0.05, rampSec);
  const enter = interpolate(t, [startSec, startSec + r], [0, 1], {
    ...CLAMP,
    easing: Easing.out(Easing.cubic),
  });
  const exit = interpolate(t, [endSec - r, endSec], [1, 0], {
    ...CLAMP,
    easing: Easing.in(Easing.cubic),
  });
  return Math.min(enter, exit);
}

/** Deterministic sinusoidal micro-motion (zero frame-order state, zero Math.random). */
export function breathe(
  t: number,
  amp = 1,
  periodSec = 4.6,
  phase = 0
): number {
  return amp * Math.sin((2 * Math.PI * t) / Math.max(0.2, periodSec) + phase);
}

/* ============================================================================
   Schematic Icons (clean-room parametric line-art SVG set)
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
  | 'spark';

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
          <path d="M9 8L4 13l5 5M17 8l5 5-5 5M14.5 6l-3 14" stroke={color} strokeWidth={2.1} strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      );
    case 'check':
      return (
        <svg {...common}>
          <circle cx={13} cy={13} r={9} stroke={color} strokeWidth={2} />
          <path d="M8.8 13.3l2.9 2.9 5.8-6.1" stroke={color} strokeWidth={2.2} strokeLinecap="round" strokeLinejoin="round" />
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
          <path d="M19.5 6v4.8H14.8M6.5 20v-4.8h4.7" stroke={color} strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      );
    case 'layers':
      return (
        <svg {...common}>
          <path d="M13 4.5L22 9l-9 4.5L4 9l9-4.5Z" stroke={color} strokeWidth={2} strokeLinejoin="round" />
          <path d="M4 13.5L13 18l9-4.5M4 17.8L13 22l9-4.2" stroke={color} strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" />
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
   Anti-Slideshow WhiteboardStage + CameraRig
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
  const t = frame / fps;
  const progress = frame / Math.max(1, durationInFrames - 1);

  // Living deterministic backdrop: slow dot-grid parallax + deterministic micro-paper grain.
  // Eliminates freeze frames AND prevents 8-bit radial-gradient banding while keeping all 4 safety margins bright.
  const dotX = (t * 4.5).toFixed(2);
  const dotY = (t * 2.8).toFixed(2);

  const headSp = springAt(frame, fps, 0);
  const headY = (1 - headSp) * 14;
  const headOp = interpolate(frame, [0, 8], [0.45, 1], CLAMP);

  return (
    <AbsoluteFill
      style={{
        backgroundColor: PALETTE.bg,
        fontFamily: FONTS.sans,
        color: PALETTE.text,
        overflow: 'hidden',
      }}
    >
      {/* Subtle drifting whiteboard dot matrix */}
      <div
        style={{
          position: 'absolute',
          inset: 0,
          backgroundImage: `radial-gradient(${PALETTE.border} 1.3px, transparent 1.3px)`,
          backgroundSize: '32px 32px',
          backgroundPosition: `${dotX}px ${dotY}px`,
          opacity: 0.58,
          pointerEvents: 'none',
        }}
      />

      {/* Deterministic subtle paper grain to break 8-bit quantization banding */}
      <svg
        style={{
          position: 'absolute',
          inset: 0,
          width: '100%',
          height: '100%',
          opacity: 0.028,
          mixBlendMode: 'multiply',
          pointerEvents: 'none',
        }}
      >
        <filter id="d2lPaperGrain">
          <feTurbulence type="fractalNoise" baseFrequency="0.85" numOctaves={2} seed={7} />
          <feColorMatrix type="saturate" values="0" />
        </filter>
        <rect width="100%" height="100%" filter="url(#d2lPaperGrain)" />
      </svg>

      {/* Top progress track positioned below wb qa 3.5% margin band (y=40 > 38px) */}
      <div
        style={{
          position: 'absolute',
          left: 88,
          top: 40,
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

      {/* Top Header Zone: y = 56 ~ 162 */}
      <div
        style={{
          position: 'absolute',
          left: 88,
          top: 56,
          width: 1744,
          height: 106,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          opacity: headOp,
          transform: `translateY(${headY.toFixed(2)}px)`,
          zIndex: 8,
        }}
      >
        <div style={{ minWidth: 0 }}>
          <div
            style={{
              fontSize: 48,
              fontWeight: 700,
              color: PALETTE.text,
              lineHeight: 1.18,
              letterSpacing: 0.4,
            }}
          >
            {title}
          </div>
          {subtitle ? (
            <div style={{ marginTop: 6, fontSize: 23, color: PALETTE.muted, lineHeight: 1.3 }}>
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
              border: `1.5px solid #BFDBFE`,
              fontFamily: FONTS.mono,
              fontSize: 18,
              fontWeight: 600,
              color: PALETTE.blue,
              letterSpacing: 0.8,
              whiteSpace: 'nowrap',
              flexShrink: 0,
            }}
          >
            {kpBadge}
          </div>
        ) : null}
      </div>

      {/* Main Content Zone: y = 172 ~ 924 (strictly above y=930 subtitle safe zone) */}
      <div
        style={{
          position: 'absolute',
          left: 68,
          top: 172,
          width: 1784,
          height: 752,
          overflow: 'hidden',
          zIndex: 2,
        }}
      >
        {children}
      </div>
    </AbsoluteFill>
  );
};

export interface CameraKeyframe {
  t: number;
  /** Target offset in stage-main pixels (0 = centered). */
  x?: number;
  y?: number;
  /** Gentle zoom scale (clamped to [0.96, 1.07] for readability + safe-zone protection). */
  scale?: number;
  /** Optional hold duration in seconds before gliding to the next keyframe. */
  hold?: number;
}

export const CameraRig: React.FC<{
  keyframes?: CameraKeyframe[];
  ambientPush?: number;
  ambientDriftX?: number;
  ambientDriftY?: number;
  children: React.ReactNode;
}> = ({ keyframes, ambientPush = 0, ambientDriftX = 0, ambientDriftY = 0, children }) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const t = frame / fps;
  const totalDur = Math.max(1, durationInFrames / fps);

  const raw = keyframes && keyframes.length > 0 ? keyframes : [{ t: 0, x: 0, y: 0, scale: 1 }];
  const base = raw
    .map((k, idx) => ({
      t: k.t,
      x: k.x ?? 0,
      y: k.y ?? 0,
      scale: Math.max(0.96, Math.min(1.07, k.scale ?? 1)),
      hold: k.hold && k.hold > 0 ? k.hold : 0,
      idx,
    }))
    .sort((a, b) => (a.t !== b.t ? a.t - b.t : a.idx - b.idx));

  const pts: Array<{ t: number; x: number; y: number; scale: number }> = [];
  for (let i = 0; i < base.length; i++) {
    const cur = base[i];
    pts.push({ t: cur.t, x: cur.x, y: cur.y, scale: cur.scale });
    if (cur.hold > 0) {
      let holdEnd = cur.t + cur.hold;
      if (i + 1 < base.length) {
        const nxt = base[i + 1];
        const gap = nxt.t - cur.t;
        if (gap <= 0.05) {
          holdEnd = cur.t;
        } else {
          const maxHoldEnd = nxt.t - Math.min(0.45, gap * 0.25);
          if (holdEnd > maxHoldEnd) holdEnd = maxHoldEnd;
        }
      }
      if (holdEnd > cur.t + 0.01) {
        pts.push({ t: holdEnd, x: cur.x, y: cur.y, scale: cur.scale });
      }
    }
  }

  let tx = pts[0].x;
  let ty = pts[0].y;
  let sc = pts[0].scale;
  if (t >= pts[pts.length - 1].t) {
    const last = pts[pts.length - 1];
    tx = last.x;
    ty = last.y;
    sc = last.scale;
  } else {
    for (let i = 0; i < pts.length - 1; i++) {
      const a = pts[i];
      const b = pts[i + 1];
      if (t >= a.t && t <= b.t) {
        const span = b.t - a.t;
        const u =
          span > 0.001
            ? interpolate(t, [a.t, b.t], [0, 1], { ...CLAMP, easing: Easing.inOut(Easing.cubic) })
            : 1;
        tx = a.x + (b.x - a.x) * u;
        ty = a.y + (b.y - a.y) * u;
        sc = a.scale + (b.scale - a.scale) * u;
        break;
      }
    }
  }

  // Optional gentle breathing push / micro drift (disabled by default to keep whiteboard text razor-sharp)
  if (ambientPush) sc += ambientPush * Math.sin(Math.PI * Math.min(1, t / totalDur));
  if (ambientDriftX) tx += breathe(t, ambientDriftX, 9.2, 0);
  if (ambientDriftY) ty += breathe(t, ambientDriftY, 7.4, 1.1);

  // Hard safe-envelope clamp so edges stay strictly inside the 1784x752 main stage
  tx = Math.max(-52, Math.min(52, tx));
  ty = Math.max(-22, Math.min(22, ty));
  sc = Math.max(0.96, Math.min(1.07, sc));

  const isIdentity = Math.abs(tx) < 0.01 && Math.abs(ty) < 0.01 && Math.abs(sc - 1) < 0.00005;

  return (
    <div
      style={{
        position: 'relative',
        width: '100%',
        height: '100%',
        transformOrigin: 'center center',
        transform: isIdentity
          ? 'none'
          : `translate3d(${tx.toFixed(3)}px, ${ty.toFixed(3)}px, 0) scale(${sc.toFixed(6)})`,
      }}
    >
      {children}
    </div>
  );
};

/* ============================================================================
   Shared Living Primitives: TakeawayStrip & AnimatedEdge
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
}> = ({ strips, top = 20, width = 1120 }) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const totalSec = durationInFrames / fps;
  const enter = springAt(frame, fps, 0.08);

  return (
    <div
      style={{
        position: 'absolute',
        left: (1784 - width) / 2,
        top,
        width,
        height: 58,
        borderRadius: 15,
        backgroundColor: PALETTE.card,
        border: `1.5px solid ${PALETTE.border}`,
        boxShadow: '0 8px 22px rgba(15, 23, 42, 0.05)',
        overflow: 'hidden',
        opacity: interpolate(enter, [0, 1], [0.2, 1], CLAMP),
        transform: `translateY(${((1 - enter) * 12).toFixed(2)}px)`,
        zIndex: 5,
      }}
    >
      {strips.map((s, idx) => {
        const end = s.endSec ?? (strips[idx + 1]?.startSec ?? totalSec + 2);
        const op =
          idx === 0 && s.startSec <= 0.05
            ? interpolate(frame / fps, [end - 0.35, end], [1, 0], CLAMP)
            : winWeight(frame, fps, s.startSec, end, 0.38);
        const yOff = (1 - op) * 8;
        const dotColor = toneColor(s.tone ?? 'blue');
        return (
          <div
            key={idx}
            style={{
              position: 'absolute',
              inset: 0,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              gap: 12,
              fontSize: 23,
              fontWeight: 600,
              color: PALETTE.text2,
              whiteSpace: 'nowrap',
              opacity: op,
              transform: `translateY(${yOff.toFixed(2)}px)`,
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
            <span>{s.text}</span>
          </div>
        );
      })}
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
