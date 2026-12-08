import React from 'react';
import { Easing, interpolate, useCurrentFrame, useVideoConfig } from 'remotion';
import {
  AccentTone,
  CameraKeyframe,
  CameraRig,
  CLAMP,
  FONTS,
  IconName,
  PALETTE,
  Point2D,
  SchematicIcon,
  TakeawayStrip,
  TimedStrip,
  WhiteboardStage,
  breathe,
  progSec,
  quadBezierAt,
  springAt,
  toneColor,
  toneTint,
  winWeight,
} from './core';

/**
 * Clean-room Doc2Lecture Parameterized Whiteboard Teaching Cards (`./d2l-kit/cards`).
 *
 * Each card locks its rhythm, spring physics, layout spacing, and Anti-Slideshow camera
 * choreography as FIXED engineering invariants, exposing only clean semantic props.
 */

/* ============================================================================
   Card 1: CycleFlowCard — Multi-step Process + Feedback Loop + Exit Branch
   ============================================================================ */

export interface CycleNodePill {
  text: string;
  tone: AccentTone;
  startSec: number;
  endSec?: number;
}

export interface CycleNodeSpec {
  title: string;
  desc: string;
  icon: IconName;
  tone: AccentTone;
  enterSec?: number;
  /** Highlight spotlight window [startSec, endSec]. */
  highlight: [number, number];
  /** Optional scan-beam highlight sweep across card while active. */
  scanSweep?: boolean;
  pills?: CycleNodePill[];
}

export interface CycleFeedbackSpec {
  fromIndex: number;
  toIndex: number;
  label: string;
  tone?: AccentTone;
  startSec: number;
  pulseStartSec?: number;
}

export interface CycleExitSpec {
  fromIndex: number;
  title: string;
  subtitle?: string;
  tone?: AccentTone;
  startSec: number;
}

export interface CycleConclusionSpec {
  text: string;
  tone?: AccentTone;
  startSec: number;
}

export interface CycleFlowCardProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  strips?: TimedStrip[];
  nodes: CycleNodeSpec[];
  /** Optional start seconds for forward edges between nodes[i] -> nodes[i+1]. */
  forwardEdgeStarts?: number[];
  feedback?: CycleFeedbackSpec;
  exitBranch?: CycleExitSpec;
  /** Time (s) when all nodes illuminate together to emphasize the unified loop. */
  loopHighlightSec?: number;
  conclusion?: CycleConclusionSpec;
  /** Override auto-generated Anti-Slideshow camera choreography if needed. */
  cameraKeyframes?: CameraKeyframe[];
}

export const CycleFlowCard: React.FC<CycleFlowCardProps> = ({
  title,
  subtitle,
  kpBadge,
  strips,
  nodes,
  forwardEdgeStarts,
  feedback,
  exitBranch,
  loopHighlightSec,
  conclusion,
  cameraKeyframes,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const t = frame / fps;
  const totalSec = durationInFrames / fps;

  const count = Math.max(2, Math.min(4, nodes.length));
  const stageW = 1784;
  const cardW = count === 2 ? 540 : count === 3 ? 420 : 340;
  const cardH = 210;
  const gap = count === 2 ? 180 : count === 3 ? 130 : 88;
  const totalRowW = count * cardW + (count - 1) * gap;
  const startX = (stageW - totalRowW) / 2;
  const cardY = strips && strips.length ? 140 : 112;
  const cardX = (i: number) => startX + i * (cardW + gap);
  const midY = cardY + cardH / 2;
  const cardBottom = cardY + cardH;

  // Auto-generate Anti-Slideshow CameraRig keyframes from node highlight windows
  const autoCam: CameraKeyframe[] = React.useMemo(() => {
    if (cameraKeyframes && cameraKeyframes.length) return cameraKeyframes;
    const kfs: CameraKeyframe[] = [{ t: 0, x: 0, y: 6, scale: 0.99 }];
    nodes.forEach((n, i) => {
      const cx = cardX(i) + cardW / 2;
      const dx = (stageW / 2 - cx) * 0.085;
      const dur = Math.max(0.5, n.highlight[1] - n.highlight[0]);
      kfs.push({
        t: Math.max(0.6, n.highlight[0] - 0.15),
        x: dx,
        y: 12,
        scale: 1.038,
        hold: Math.max(0.4, dur - 0.8),
      });
    });
    if (feedback) {
      kfs.push({
        t: Math.max(1, feedback.startSec - 0.1),
        x: -14,
        y: -14,
        scale: 1.03,
        hold: 2.2,
      });
    }
    if (exitBranch) {
      kfs.push({
        t: Math.max(1, exitBranch.startSec - 0.1),
        x: -22,
        y: -16,
        scale: 1.032,
        hold: 2.0,
      });
    }
    const pullBackAt = loopHighlightSec ?? Math.max(totalSec - 6, totalSec * 0.72);
    kfs.push({ t: pullBackAt, x: 0, y: 0, scale: 1.0, hold: 3.0 });
    return kfs;
  }, [cameraKeyframes, nodes, feedback, exitBranch, loopHighlightSec, totalSec, count]);

  const loopAll =
    loopHighlightSec != null
      ? interpolate(t, [loopHighlightSec, loopHighlightSec + 0.9], [0, 0.65], {
          ...CLAMP,
          easing: Easing.out(Easing.cubic),
        })
      : 0;

  const nodeStrengths = nodes.slice(0, count).map((n) => {
    const w = winWeight(frame, fps, n.highlight[0], n.highlight[1], 0.45);
    return Math.max(w, loopAll);
  });
  const anyNodeFocused = nodeStrengths.some((s) => s > 0.25) && loopAll < 0.3;

  // Feedback Bezier coordinates (inside 1784x752 main stage)
  const fbFromIdx = Math.min(count - 1, Math.max(0, feedback?.fromIndex ?? count - 1));
  const fbToIdx = Math.min(count - 1, Math.max(0, feedback?.toIndex ?? Math.max(0, count - 2)));
  const fbStartX = cardX(fbFromIdx) + cardW * 0.36;
  const fbEndX = cardX(fbToIdx) + cardW * 0.54;
  const fbMidX = (fbStartX + fbEndX) / 2;
  const fbCurveY = cardBottom + 144;
  const fbColor = toneColor(feedback?.tone ?? 'red');
  const fbProg = feedback ? progSec(frame, fps, feedback.startSec, 0.85) : 0;
  const fbPulseStart = feedback?.pulseStartSec ?? (feedback ? feedback.startSec + 0.7 : 9999);
  const fbPulseActive = Boolean(feedback && t >= fbPulseStart);
  const fbPhase = fbPulseActive ? (((t - fbPulseStart) / 2.6) % 1 + 1) % 1 : 0;
  const fbDot: Point2D =
    fbPhase < 0.5
      ? quadBezierAt([fbStartX, cardBottom + 4], [fbStartX, fbCurveY], [fbMidX, fbCurveY], fbPhase * 2)
      : quadBezierAt([fbMidX, fbCurveY], [fbEndX, fbCurveY], [fbEndX, cardBottom + 4], (fbPhase - 0.5) * 2);

  // Exit branch geometry
  const exIdx = Math.min(count - 1, Math.max(0, exitBranch?.fromIndex ?? count - 1));
  const exX = cardX(exIdx) + cardW * 0.78;
  const exColor = toneColor(exitBranch?.tone ?? 'green');
  const exProg = exitBranch ? progSec(frame, fps, exitBranch.startSec, 0.8) : 0;
  const exCardSp = exitBranch ? springAt(frame, fps, exitBranch.startSec + 0.45) : 0;

  // Conclusion badge
  const concSp = conclusion ? springAt(frame, fps, conclusion.startSec) : 0;
  const concColor = toneColor(conclusion?.tone ?? 'blue');

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      <CameraRig keyframes={autoCam}>
        {strips && strips.length ? <TakeawayStrip strips={strips} top={14} width={1140} /> : null}

        {/* Vector Edges Layer */}
        <svg
          style={{ position: 'absolute', inset: 0, width: stageW, height: 752, zIndex: 1 }}
          viewBox={`0 0 ${stageW} 752`}
        >
          <defs>
            <marker id="d2lArwSlate" markerWidth={14} markerHeight={14} refX={10} refY={5} orient="auto" markerUnits="userSpaceOnUse">
              <path d="M0,0 L10,5 L0,10 Z" fill={PALETTE.slateLine} />
            </marker>
            <marker id="d2lArwFb" markerWidth={16} markerHeight={16} refX={11} refY={5.5} orient="auto" markerUnits="userSpaceOnUse">
              <path d="M0,0 L11,5.5 L0,11 Z" fill={fbColor} />
            </marker>
            <marker id="d2lArwEx" markerWidth={16} markerHeight={16} refX={11} refY={5.5} orient="auto" markerUnits="userSpaceOnUse">
              <path d="M0,0 L11,5.5 L0,11 Z" fill={exColor} />
            </marker>
          </defs>

          {/* Forward edges between consecutive nodes */}
          {Array.from({ length: count - 1 }).map((_, idx) => {
            const x1 = cardX(idx) + cardW + 8;
            const x2 = cardX(idx + 1) - 16;
            const edgeStart = forwardEdgeStarts?.[idx] ?? (1.3 + idx * 0.55);
            const p = progSec(frame, fps, edgeStart, 0.75);
            const pulseOn = p >= 0.99;
            const pu = pulseOn ? (((t - edgeStart - 0.75) / 2.2 + idx * 0.35) % 1 + 1) % 1 : 0;
            const px = x1 + (x2 - x1) * pu;
            return (
              <g key={idx}>
                <path
                  d={`M ${x1} ${midY} L ${x2} ${midY}`}
                  fill="none"
                  stroke={PALETTE.slateLine}
                  strokeWidth={3}
                  strokeLinecap="round"
                  pathLength={100}
                  strokeDasharray={p >= 0.99 ? '8 7' : `${p * 100} 100`}
                  strokeDashoffset={p >= 0.99 ? -frame * 1.35 : 0}
                  markerEnd={p > 0.85 ? 'url(#d2lArwSlate)' : undefined}
                  opacity={Math.min(1, p * 20)}
                />
                {pulseOn ? (
                  <circle
                    cx={px}
                    cy={midY}
                    r={4.5}
                    fill={PALETTE.blue}
                    opacity={Math.min(1, Math.min(pu / 0.15, (1 - pu) / 0.15)) * 0.75}
                  />
                ) : null}
              </g>
            );
          })}

          {/* Bottom Feedback Loop Edge */}
          {feedback ? (
            <g>
              <path
                d={`M ${fbStartX} ${cardBottom + 4} Q ${fbStartX} ${fbCurveY} ${fbMidX} ${fbCurveY} Q ${fbEndX} ${fbCurveY} ${fbEndX} ${cardBottom + 14}`}
                fill="none"
                stroke={fbColor}
                strokeWidth={3.5}
                strokeLinecap="round"
                pathLength={100}
                strokeDasharray={fbProg >= 0.99 ? '9 7' : `${fbProg * 100} 100`}
                strokeDashoffset={fbProg >= 0.99 ? -frame * 1.45 : 0}
                markerEnd={fbProg > 0.88 ? 'url(#d2lArwFb)' : undefined}
                opacity={Math.min(1, fbProg * 20)}
              />
              {fbPulseActive ? (
                <circle
                  cx={fbDot[0]}
                  cy={fbDot[1]}
                  r={7}
                  fill={fbColor}
                  stroke="#FFFFFF"
                  strokeWidth={2.5}
                  opacity={progSec(frame, fps, fbPulseStart, 0.45)}
                />
              ) : null}
            </g>
          ) : null}

          {/* Exit / Pass Branch Edge */}
          {exitBranch ? (
            <path
              d={`M ${exX} ${cardBottom + 4} L ${exX} ${cardBottom + 206}`}
              fill="none"
              stroke={exColor}
              strokeWidth={3.5}
              strokeLinecap="round"
              pathLength={100}
              strokeDasharray={exProg >= 0.99 ? '9 7' : `${exProg * 100} 100`}
              strokeDashoffset={exProg >= 0.99 ? -frame * 1.4 : 0}
              markerEnd={exProg > 0.88 ? 'url(#d2lArwEx)' : undefined}
              opacity={Math.min(1, exProg * 20)}
            />
          ) : null}
        </svg>

        {/* Step Nodes */}
        {nodes.slice(0, count).map((n, i) => {
          const sp = springAt(frame, fps, n.enterSec ?? (0.1 + i * 0.25));
          const st = nodeStrengths[i];
          const dimFactor = anyNodeFocused ? 0.80 + 0.20 * st : 1;
          const accent = toneColor(n.tone);
          const idleY = breathe(t, 2.2, 4.4, i * 1.4) * (0.35 + 0.65 * st);
          const scanProg = n.scanSweep
            ? interpolate(t, [n.highlight[0] + 0.2, n.highlight[0] + 2.8], [0, 1], CLAMP)
            : 0;
          const scanOp = n.scanSweep
            ? interpolate(scanProg, [0, 0.18, 0.82, 1], [0, 1, 1, 0], CLAMP)
            : 0;

          return (
            <div
              key={i}
              style={{
                position: 'absolute',
                left: cardX(i),
                top: cardY,
                width: cardW,
                height: cardH,
                borderRadius: 20,
                boxShadow:
                  st > 0.05
                    ? `0 ${(10 + 10 * st).toFixed(1)}px ${(24 + 14 * st).toFixed(1)}px rgba(37, 99, 235, ${(0.06 + 0.13 * st).toFixed(3)})`
                    : '0 8px 22px rgba(15, 23, 42, 0.06)',
                opacity: interpolate(sp, [0, 1], [0.2, 1], CLAMP) * dimFactor,
                transform: `translate3d(0, ${((1 - sp) * 26 - 5 * st + idleY).toFixed(2)}px, 0) scale(${(0.95 + 0.05 * sp + 0.022 * st).toFixed(4)})`,
                transformOrigin: 'center',
                zIndex: 3,
              }}
            >
              {/* Base & Highlight surface */}
              <div style={{ position: 'absolute', inset: 0, borderRadius: 20, overflow: 'hidden' }}>
                <div
                  style={{
                    position: 'absolute',
                    inset: 0,
                    backgroundColor: PALETTE.card,
                    border: `2px solid ${PALETTE.border}`,
                    borderRadius: 20,
                  }}
                />
                <div
                  style={{
                    position: 'absolute',
                    inset: 0,
                    backgroundColor: PALETTE.highlight,
                    border: `2px solid ${PALETTE.blue}`,
                    borderRadius: 20,
                    opacity: st,
                  }}
                />
                {n.scanSweep ? (
                  <div
                    style={{
                      position: 'absolute',
                      top: 0,
                      left: 0,
                      width: 130,
                      height: '100%',
                      background:
                        'linear-gradient(100deg, rgba(37,99,235,0) 0%, rgba(37,99,235,0.18) 50%, rgba(37,99,235,0) 100%)',
                      transform: `translateX(${interpolate(scanProg, [0, 1], [-150, cardW + 80], CLAMP).toFixed(1)}px)`,
                      opacity: scanOp,
                    }}
                  />
                ) : null}
              </div>

              {/* Card Body */}
              <div
                style={{
                  position: 'absolute',
                  inset: 0,
                  padding: '22px 24px',
                  display: 'flex',
                  flexDirection: 'column',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
                  <div
                    style={{
                      width: 46,
                      height: 46,
                      borderRadius: 13,
                      backgroundColor: toneTint(n.tone),
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      flexShrink: 0,
                    }}
                  >
                    <SchematicIcon name={n.icon} color={accent} size={26} />
                  </div>
                  <div style={{ fontSize: 28, fontWeight: 700, color: PALETTE.text, lineHeight: 1.2 }}>
                    {n.title}
                  </div>
                </div>
                <div style={{ marginTop: 14, fontSize: 21, color: PALETTE.text2, lineHeight: 1.48 }}>
                  {n.desc}
                </div>
                {n.pills && n.pills.length ? (
                  <div style={{ position: 'relative', height: 32, marginTop: 'auto' }}>
                    {n.pills.map((pill, pi) => {
                      const pEnd = pill.endSec ?? totalSec + 5;
                      const pop =
                        pill.startSec <= 0.05
                          ? interpolate(t, [pEnd - 0.3, pEnd], [1, 0], CLAMP)
                          : winWeight(frame, fps, pill.startSec, pEnd, 0.35);
                      const pc = toneColor(pill.tone);
                      return (
                        <div
                          key={pi}
                          style={{
                            position: 'absolute',
                            left: 0,
                            top: 0,
                            height: 30,
                            padding: '0 14px',
                            borderRadius: 9,
                            display: 'flex',
                            alignItems: 'center',
                            backgroundColor: toneTint(pill.tone),
                            color: pc,
                            border: `1px solid ${pc}44`,
                            fontSize: 17,
                            fontWeight: 700,
                            whiteSpace: 'nowrap',
                            opacity: pop,
                          }}
                        >
                          {pill.text}
                        </div>
                      );
                    })}
                  </div>
                ) : null}
              </div>
            </div>
          );
        })}

        {/* Feedback Opaque Label Pill (strictly below curve apex so arrow never pierces text) */}
        {feedback ? (
          <div
            style={{
              position: 'absolute',
              left: fbMidX - 196,
              top: fbCurveY + 14,
              width: 392,
              height: 52,
              borderRadius: 13,
              backgroundColor: PALETTE.card,
              border: `2px solid ${fbColor}44`,
              boxShadow: '0 8px 22px rgba(15, 23, 42, 0.06)',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              fontSize: 20,
              fontWeight: 700,
              color: fbColor,
              whiteSpace: 'nowrap',
              opacity: progSec(frame, fps, feedback.startSec + 0.45, 0.55),
              transform: `translateY(${((1 - progSec(frame, fps, feedback.startSec + 0.45, 0.55)) * 10).toFixed(1)}px)`,
              zIndex: 4,
            }}
          >
            {feedback.label}
          </div>
        ) : null}

        {/* Exit / Pass Card */}
        {exitBranch ? (
          <div
            style={{
              position: 'absolute',
              left: Math.min(stageW - 390, exX - 180),
              top: cardBottom + 216,
              width: 360,
              height: 76,
              borderRadius: 16,
              backgroundColor: 'rgba(5,150,105,0.08)',
              border: `2px solid ${exColor}`,
              boxShadow: '0 8px 22px rgba(5,150,105,0.08)',
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              justifyContent: 'center',
              opacity: interpolate(exCardSp, [0, 1], [0, 1], CLAMP),
              transform: `scale(${(0.92 + 0.08 * exCardSp).toFixed(4)})`,
              zIndex: 4,
            }}
          >
            <div style={{ fontSize: 22, fontWeight: 700, color: exColor, whiteSpace: 'nowrap' }}>
              {exitBranch.title}
            </div>
            {exitBranch.subtitle ? (
              <div style={{ marginTop: 2, fontSize: 17, color: PALETTE.text2, whiteSpace: 'nowrap' }}>
                {exitBranch.subtitle}
              </div>
            ) : null}
          </div>
        ) : null}

        {/* Bottom Takeaway Convergence Badge */}
        {conclusion ? (
          <div
            style={{
              position: 'absolute',
              left: (stageW - 420) / 2,
              top: cardBottom + 220,
              width: 420,
              height: 72,
              borderRadius: 18,
              backgroundColor: PALETTE.highlight,
              border: `2px solid ${concColor}`,
              boxShadow: '0 10px 28px rgba(37, 99, 235, 0.14)',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              gap: 14,
              opacity: interpolate(concSp, [0, 1], [0, 1], CLAMP),
              transform: `scale(${(0.9 + 0.1 * concSp).toFixed(4)})`,
              zIndex: 4,
            }}
          >
            <svg width={32} height={32} viewBox="0 0 34 34" style={{ transform: `rotate(${(t * 28).toFixed(1)}deg)` }}>
              <circle
                cx={17}
                cy={17}
                r={12}
                fill="none"
                stroke={concColor}
                strokeWidth={2.6}
                strokeLinecap="round"
                strokeDasharray="54 22"
              />
            </svg>
            <div style={{ fontSize: 28, fontWeight: 700, color: concColor, letterSpacing: 0.8 }}>
              {conclusion.text}
            </div>
          </div>
        ) : null}
      </CameraRig>
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 2: TriadArchitectureCard — 2~4 Pillar System Breakdown
   ============================================================================ */

export interface PillarItemSpec {
  label: string;
  detail?: string;
  startSec: number;
  highlight?: [number, number];
  tone?: AccentTone;
}

export interface PillarSpec {
  title: string;
  subtitle: string;
  icon: IconName;
  tone: AccentTone;
  enterSec: number;
  highlight: [number, number];
  columns?: 1 | 2;
  items: PillarItemSpec[];
}

export interface TriadArchitectureCardProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  pillars: PillarSpec[];
  cameraKeyframes?: CameraKeyframe[];
}

export const TriadArchitectureCard: React.FC<TriadArchitectureCardProps> = ({
  title,
  subtitle,
  kpBadge,
  pillars,
  cameraKeyframes,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const t = frame / fps;
  const count = Math.max(2, Math.min(4, pillars.length));

  const autoCam: CameraKeyframe[] = React.useMemo(() => {
    if (cameraKeyframes && cameraKeyframes.length) return cameraKeyframes;
    const kfs: CameraKeyframe[] = [{ t: 0, x: 0, y: 0, scale: 0.99 }];
    pillars.slice(0, count).forEach((p, idx) => {
      const offsetFrac = count > 1 ? idx / (count - 1) - 0.5 : 0;
      kfs.push({
        t: Math.max(0.4, p.highlight[0]),
        x: -offsetFrac * 56,
        y: 6,
        scale: 1.036,
        hold: Math.max(0.5, p.highlight[1] - p.highlight[0] - 0.8),
      });
    });
    return kfs;
  }, [cameraKeyframes, pillars, count]);

  const activeWeights = pillars.slice(0, count).map((p) => winWeight(frame, fps, p.highlight[0], p.highlight[1], 0.4));
  const anyActive = activeWeights.some((w) => w > 0.25);

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      <CameraRig keyframes={autoCam}>
        <div
          style={{
            position: 'absolute',
            inset: '36px 24px',
            display: 'grid',
            gridTemplateColumns: `repeat(${count}, minmax(0, 1fr))`,
            gap: 28,
            alignItems: 'center',
          }}
        >
          {pillars.slice(0, count).map((p, idx) => {
            const sp = springAt(frame, fps, p.enterSec);
            const w = activeWeights[idx];
            const accent = toneColor(p.tone);
            const dim = anyActive ? 0.8 + 0.2 * w : 1;
            const idleY = breathe(t, 2, 4.5, idx * 1.6) * (0.3 + 0.7 * w);
            return (
              <div
                key={idx}
                style={{
                  backgroundColor: w > 0.5 ? PALETTE.highlight : PALETTE.card,
                  border: `2px solid ${w > 0.5 ? accent : PALETTE.border}`,
                  borderRadius: 22,
                  padding: 26,
                  boxShadow:
                    w > 0.05
                      ? `0 ${(10 + 10 * w).toFixed(1)}px ${(24 + 14 * w).toFixed(1)}px rgba(37,99,235,${(0.06 + 0.12 * w).toFixed(3)})`
                      : '0 8px 22px rgba(15,23,42,0.06)',
                  opacity: interpolate(sp, [0, 1], [0, 1], CLAMP) * dim,
                  transform: `translate3d(0, ${((1 - sp) * 26 - 4 * w + idleY).toFixed(2)}px, 0) scale(${(0.95 + 0.05 * sp + 0.018 * w).toFixed(4)})`,
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: 20 }}>
                  <div
                    style={{
                      width: 52,
                      height: 52,
                      borderRadius: 14,
                      backgroundColor: toneTint(p.tone),
                      border: `1.5px solid ${accent}44`,
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      flexShrink: 0,
                    }}
                  >
                    <SchematicIcon name={p.icon} color={accent} size={28} />
                  </div>
                  <div>
                    <div style={{ fontSize: 28, fontWeight: 800, color: PALETTE.text }}>{p.title}</div>
                    <div style={{ fontSize: 18, color: PALETTE.muted, marginTop: 2 }}>{p.subtitle}</div>
                  </div>
                </div>
                <div
                  style={{
                    display: 'grid',
                    gridTemplateColumns: p.columns === 2 ? '1fr 1fr' : '1fr',
                    gap: 12,
                  }}
                >
                  {p.items.map((item, ii) => {
                    const isp = springAt(frame, fps, item.startSec);
                    const iw = item.highlight ? winWeight(frame, fps, item.highlight[0], item.highlight[1], 0.3) : 0;
                    const ic = toneColor(item.tone ?? p.tone);
                    return (
                      <div
                        key={ii}
                        style={{
                          padding: '12px 14px',
                          borderRadius: 12,
                          backgroundColor: iw > 0.4 ? PALETTE.highlight : PALETTE.subtle,
                          border: `1.5px solid ${iw > 0.4 ? ic : PALETTE.border}`,
                          borderLeft: `4px solid ${ic}`,
                          opacity: interpolate(isp, [0, 1], [0, 1], CLAMP),
                          transform: `translateY(${((1 - isp) * 14).toFixed(1)}px)`,
                        }}
                      >
                        <div style={{ fontSize: 21, fontWeight: 700, color: PALETTE.text }}>{item.label}</div>
                        {item.detail ? (
                          <div style={{ fontSize: 16, color: PALETTE.muted, marginTop: 4 }}>{item.detail}</div>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>
      </CameraRig>
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 3: CompareSliderCard — Before/After or Paradigm-A vs Paradigm-B
   ============================================================================ */

export interface CompareSideSpec {
  badge: string;
  title: string;
  icon: IconName;
  tone: AccentTone;
  points: Array<{ text: string; startSec: number }>;
}

export interface CompareSliderCardProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  left: CompareSideSpec;
  right: CompareSideSpec;
  /** Time (s) when focus shifts smoothly from left side to right side. */
  shiftSec: number;
  verdict?: { text: string; startSec: number; tone?: AccentTone };
}

export const CompareSliderCard: React.FC<CompareSliderCardProps> = ({
  title,
  subtitle,
  kpBadge,
  left,
  right,
  shiftSec,
  verdict,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const t = frame / fps;

  const shift = progSec(frame, fps, shiftSec, 0.85);
  const leftSp = springAt(frame, fps, 0.1);
  const rightSp = springAt(frame, fps, Math.max(0.4, shiftSec - 0.3));
  const vSp = verdict ? springAt(frame, fps, verdict.startSec) : 0;

  const camKfs: CameraKeyframe[] = [
    { t: 0, x: 24, y: 4, scale: 1.025, hold: Math.max(0.5, shiftSec - 0.6) },
    { t: shiftSec, x: -24, y: 4, scale: 1.032, hold: 3.5 },
    { t: shiftSec + 4.5, x: 0, y: 0, scale: 1.0 },
  ];

  const renderSide = (side: CompareSideSpec, sp: number, activeW: number) => {
    const c = toneColor(side.tone);
    return (
      <div
        style={{
          backgroundColor: activeW > 0.5 ? PALETTE.highlight : PALETTE.card,
          border: `2px solid ${activeW > 0.5 ? c : PALETTE.border}`,
          borderRadius: 22,
          padding: 30,
          boxShadow: `0 ${(8 + 10 * activeW).toFixed(1)}px ${(20 + 12 * activeW).toFixed(1)}px rgba(15,23,42,${(0.05 + 0.08 * activeW).toFixed(3)})`,
          opacity: interpolate(sp, [0, 1], [0.15, 1], CLAMP) * (0.82 + 0.18 * activeW),
          transform: `translateY(${((1 - sp) * 24 - 4 * activeW).toFixed(1)}px) scale(${(0.97 + 0.03 * sp + 0.016 * activeW).toFixed(4)})`,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: 22 }}>
          <div
            style={{
              width: 50,
              height: 50,
              borderRadius: 14,
              backgroundColor: toneTint(side.tone),
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
            }}
          >
            <SchematicIcon name={side.icon} color={c} size={26} />
          </div>
          <div>
            <div style={{ fontSize: 16, fontWeight: 700, color: c, letterSpacing: 0.6 }}>{side.badge}</div>
            <div style={{ fontSize: 30, fontWeight: 800, color: PALETTE.text }}>{side.title}</div>
          </div>
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          {side.points.map((pt, idx) => {
            const psp = springAt(frame, fps, pt.startSec);
            return (
              <div
                key={idx}
                style={{
                  padding: '14px 18px',
                  borderRadius: 13,
                  backgroundColor: PALETTE.subtle,
                  border: `1.5px solid ${PALETTE.border}`,
                  borderLeft: `5px solid ${c}`,
                  fontSize: 22,
                  fontWeight: 600,
                  color: PALETTE.text,
                  opacity: interpolate(psp, [0, 1], [0, 1], CLAMP),
                  transform: `translateX(${((1 - psp) * -14).toFixed(1)}px)`,
                }}
              >
                {pt.text}
              </div>
            );
          })}
        </div>
      </div>
    );
  };

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      <CameraRig keyframes={camKfs}>
        <div
          style={{
            position: 'absolute',
            left: 36,
            right: 36,
            top: 44,
            display: 'grid',
            gridTemplateColumns: '1fr 84px 1fr',
            gap: 20,
            alignItems: 'center',
          }}
        >
          {renderSide(left, leftSp, 1 - shift)}
          <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 10 }}>
            <div
              style={{
                width: 64,
                height: 64,
                borderRadius: 999,
                backgroundColor: PALETTE.highlight,
                border: `2px solid ${PALETTE.blue}`,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                fontFamily: FONTS.mono,
                fontSize: 22,
                fontWeight: 800,
                color: PALETTE.blue,
                transform: `scale(${(1 + 0.05 * Math.sin(t * 2.2)).toFixed(3)})`,
              }}
            >
              VS
            </div>
          </div>
          {renderSide(right, rightSp, shift)}
        </div>
        {verdict ? (
          <div
            style={{
              position: 'absolute',
              left: 342,
              bottom: 36,
              width: 1100,
              height: 66,
              borderRadius: 16,
              backgroundColor: PALETTE.highlight,
              border: `2px solid ${toneColor(verdict.tone ?? 'blue')}`,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              fontSize: 24,
              fontWeight: 700,
              color: toneColor(verdict.tone ?? 'blue'),
              opacity: interpolate(vSp, [0, 1], [0, 1], CLAMP),
              transform: `translateY(${((1 - vSp) * 16).toFixed(1)}px)`,
            }}
          >
            {verdict.text}
          </div>
        ) : null}
      </CameraRig>
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 4: CascadeTreeCard — Root -> Animated Bezier Branches -> Child Nodes
   ============================================================================ */

export interface CascadeChildSpec {
  title: string;
  desc: string;
  icon: IconName;
  tone: AccentTone;
  enterSec: number;
  highlight?: [number, number];
}

export interface CascadeTreeCardProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  root: { title: string; desc: string; icon: IconName; tone?: AccentTone };
  branches: CascadeChildSpec[];
}

export const CascadeTreeCard: React.FC<CascadeTreeCardProps> = ({
  title,
  subtitle,
  kpBadge,
  root,
  branches,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const t = frame / fps;
  const count = Math.max(2, Math.min(4, branches.length));
  const stageW = 1784;
  const rootW = 460;
  const rootH = 128;
  const rootX = (stageW - rootW) / 2;
  const rootY = 36;
  const rootSp = springAt(frame, fps, 0.08);
  const rootColor = toneColor(root.tone ?? 'blue');

  const childW = count === 2 ? 520 : count === 3 ? 440 : 370;
  const childH = 220;
  const gap = count === 2 ? 120 : count === 3 ? 64 : 44;
  const rowW = count * childW + (count - 1) * gap;
  const startX = (stageW - rowW) / 2;
  const childY = 340;
  const childX = (i: number) => startX + i * (childW + gap);

  const camKfs: CameraKeyframe[] = [
    { t: 0, x: 0, y: 18, scale: 1.03, hold: 1.5 },
    ...branches.slice(0, count).map((b, i) => ({
      t: Math.max(1.2, b.highlight?.[0] ?? b.enterSec),
      x: (stageW / 2 - (childX(i) + childW / 2)) * 0.075,
      y: -12,
      scale: 1.032,
      hold: 2.0,
    })),
  ];

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      <CameraRig keyframes={camKfs}>
        <svg style={{ position: 'absolute', inset: 0, width: stageW, height: 752, zIndex: 1 }} viewBox={`0 0 ${stageW} 752`}>
          {branches.slice(0, count).map((b, i) => {
            const x1 = stageW / 2;
            const y1 = rootY + rootH;
            const x2 = childX(i) + childW / 2;
            const y2 = childY;
            const midY = (y1 + y2) / 2;
            const ep = progSec(frame, fps, Math.max(0.2, b.enterSec - 0.35), 0.65);
            const c = toneColor(b.tone);
            return (
              <path
                key={i}
                d={`M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`}
                fill="none"
                stroke={c}
                strokeWidth={3}
                strokeLinecap="round"
                pathLength={100}
                strokeDasharray={ep >= 0.99 ? '8 7' : `${ep * 100} 100`}
                strokeDashoffset={ep >= 0.99 ? -frame * 1.25 : 0}
                opacity={Math.min(0.85, ep * 12)}
              />
            );
          })}
        </svg>

        {/* Root Card */}
        <div
          style={{
            position: 'absolute',
            left: rootX,
            top: rootY,
            width: rootW,
            height: rootH,
            borderRadius: 20,
            backgroundColor: PALETTE.highlight,
            border: `2px solid ${rootColor}`,
            boxShadow: '0 10px 26px rgba(37,99,235,0.12)',
            padding: '20px 26px',
            display: 'flex',
            alignItems: 'center',
            gap: 16,
            opacity: interpolate(rootSp, [0, 1], [0.2, 1], CLAMP),
            transform: `translateY(${((1 - rootSp) * 18).toFixed(1)}px)`,
            zIndex: 3,
          }}
        >
          <div
            style={{
              width: 52,
              height: 52,
              borderRadius: 14,
              backgroundColor: toneTint(root.tone ?? 'blue'),
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              flexShrink: 0,
            }}
          >
            <SchematicIcon name={root.icon} color={rootColor} size={28} />
          </div>
          <div>
            <div style={{ fontSize: 28, fontWeight: 800, color: PALETTE.text }}>{root.title}</div>
            <div style={{ fontSize: 19, color: PALETTE.text2, marginTop: 4 }}>{root.desc}</div>
          </div>
        </div>

        {/* Child Cards */}
        {branches.slice(0, count).map((b, i) => {
          const sp = springAt(frame, fps, b.enterSec);
          const w = b.highlight ? winWeight(frame, fps, b.highlight[0], b.highlight[1], 0.35) : 0;
          const c = toneColor(b.tone);
          const idleY = breathe(t, 2, 4.4, i * 1.3);
          return (
            <div
              key={i}
              style={{
                position: 'absolute',
                left: childX(i),
                top: childY,
                width: childW,
                height: childH,
                borderRadius: 20,
                backgroundColor: w > 0.45 ? PALETTE.highlight : PALETTE.card,
                border: `2px solid ${w > 0.45 ? c : PALETTE.border}`,
                boxShadow: '0 8px 24px rgba(15,23,42,0.06)',
                padding: '24px 26px',
                opacity: interpolate(sp, [0, 1], [0, 1], CLAMP),
                transform: `translate3d(0, ${((1 - sp) * 28 - 4 * w + idleY).toFixed(1)}px, 0) scale(${(0.94 + 0.06 * sp + 0.018 * w).toFixed(4)})`,
                zIndex: 3,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: 14 }}>
                <div
                  style={{
                    width: 44,
                    height: 44,
                    borderRadius: 12,
                    backgroundColor: toneTint(b.tone),
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                  }}
                >
                  <SchematicIcon name={b.icon} color={c} size={24} />
                </div>
                <div style={{ fontSize: 26, fontWeight: 700, color: PALETTE.text }}>{b.title}</div>
              </div>
              <div style={{ fontSize: 21, color: PALETTE.text2, lineHeight: 1.5 }}>{b.desc}</div>
            </div>
          );
        })}
      </CameraRig>
    </WhiteboardStage>
  );
};
