import React from 'react';
import { Easing, interpolate, useCurrentFrame, useVideoConfig } from 'remotion';
import {
  AccentTone,
  AnimatedConnector,
  CLAMP,
  FONTS,
  IconName,
  PALETTE,
  SNAPPY_SPRING,
  SchematicIcon,
  TakeawayStrip,
  TimedStrip,
  WhiteboardStage,
  fitFontSize,
  mixColor,
  progSec,
  settledTransform,
  springAt,
  toneColor,
  toneSoftBg,
  toneTint,
  winWeight,
} from './core';

/**
 * Clean-room Doc2Lecture Parameterized Whiteboard Teaching Cards (`./d2l-kit/cards`).
 *
 * Foundational 4 cards (upgraded):
 * - CycleFlowCard: 2..5 step process + pixel-accurate feedback loop + collision-free exit & conclusion
 * - TriadArchitectureCard: 2..4 pillar system breakdown with smooth RGB spotlight & overflow protection
 * - CompareSliderCard: Flex-isolated Paradigm-A vs Paradigm-B + animated VS medallion + safe verdict bar
 * - CascadeTreeCard: Root -> animated Bezier branches with arrowheads & pulses -> 2..5 child nodes
 */

/* ============================================================================
   Card 1: CycleFlowCard — 2..5 Step Process + Feedback Loop + Exit Branch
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
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const t = frame / fps;

  const count = Math.max(2, Math.min(5, nodes.length));
  const stageW = 1784;
  const stageH = 748;
  const hasStrips = Boolean(strips && strips.length);
  const hasBottomMeta = Boolean(feedback || exitBranch || conclusion);

  // Adaptive horizontal sizing for 2..5 cards (strictly inside 1784px with breathing room)
  const cardW = count === 2 ? 520 : count === 3 ? 420 : count === 4 ? 356 : 292;
  const gap = count === 2 ? 180 : count === 3 ? 116 : count === 4 ? 76 : 56;
  const cardH = hasBottomMeta ? 218 : 254;
  const totalRowW = count * cardW + (count - 1) * gap;
  const startX = (stageW - totalRowW) / 2;
  const cardY = hasStrips ? (hasBottomMeta ? 114 : 210) : hasBottomMeta ? 64 : 210;
  const cardX = (i: number) => startX + i * (cardW + gap);
  const midY = cardY + cardH / 2;
  const cardBottom = cardY + cardH;

  const loopAll =
    loopHighlightSec != null
      ? interpolate(t, [loopHighlightSec, loopHighlightSec + 0.85], [0, 0.72], {
          ...CLAMP,
          easing: Easing.out(Easing.cubic),
        })
      : 0;

  const nodeStrengths = nodes.slice(0, count).map((n) => {
    const w = winWeight(frame, fps, n.highlight[0], n.highlight[1], 0.42);
    return Math.max(w, loopAll);
  });
  const anyNodeFocused = nodeStrengths.some((s) => s > 0.25) && loopAll < 0.3;

  // Feedback Bezier coordinates
  const fbFromIdx = Math.min(count - 1, Math.max(0, feedback?.fromIndex ?? count - 1));
  const fbToIdx = Math.min(count - 1, Math.max(0, feedback?.toIndex ?? Math.max(0, count - 2)));
  const fbStartX = cardX(fbFromIdx) + cardW * 0.34;
  const fbEndX = cardX(fbToIdx) + cardW * 0.56;
  const fbMidX = (fbStartX + fbEndX) / 2;
  const fbCurveY = cardBottom + 132;
  const fbColor = toneColor(feedback?.tone ?? 'red');
  const fbD = `M ${fbStartX} ${cardBottom + 6} Q ${fbStartX} ${fbCurveY} ${fbMidX} ${fbCurveY} Q ${fbEndX} ${fbCurveY} ${fbEndX} ${cardBottom + 16}`;
  const fbLabelSp = feedback ? progSec(frame, fps, feedback.startSec + 0.4, 0.48) : 0;
  const fbLabelSettled = fbLabelSp >= 0.998;
  const fbPillW = feedback ? Math.max(260, Math.min(540, Math.ceil(feedback.label.length * 22 + 56))) : 360;

  // Exit branch geometry (routed safely so it never overlaps centered conclusion)
  const exIdx = Math.min(count - 1, Math.max(0, exitBranch?.fromIndex ?? count - 1));
  const exX = cardX(exIdx) + cardW * 0.76;
  const exColor = toneColor(exitBranch?.tone ?? 'green');
  const exTop = cardBottom + 210;
  const exD = `M ${exX} ${cardBottom + 6} L ${exX} ${exTop - 12}`;
  const exCardSp = exitBranch ? springAt(frame, fps, exitBranch.startSec + 0.4, SNAPPY_SPRING) : 0;
  const exCardSettled = exCardSp >= 0.998;
  const exCardW = 356;
  const exCardLeft = Math.max(24, Math.min(stageW - exCardW - 24, exX - exCardW / 2));

  // Conclusion badge: automatically shift left when exitBranch occupies right/center lane
  const concSp = conclusion ? springAt(frame, fps, conclusion.startSec, SNAPPY_SPRING) : 0;
  const concSettled = concSp >= 0.998;
  const concColor = toneColor(conclusion?.tone ?? 'blue');
  const concW = conclusion ? Math.max(360, Math.min(580, Math.ceil(conclusion.text.length * 28 + 116))) : 420;
  let concLeft = (stageW - concW) / 2;
  if (exitBranch && conclusion) {
    const overlapsExit = concLeft + concW + 24 > exCardLeft && concLeft < exCardLeft + exCardW + 24;
    if (overlapsExit) {
      concLeft = exCardLeft > stageW / 2 ? Math.max(24, exCardLeft - concW - 44) : Math.min(stageW - concW - 24, exCardLeft + exCardW + 44);
    }
  }
  const concTop = Math.min(stageH - 84, cardBottom + 212);

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      {hasStrips ? <TakeawayStrip strips={strips!} top={12} width={1200} /> : null}

      {/* Vector Edges Layer */}
      <svg
        style={{ position: 'absolute', inset: 0, width: stageW, height: stageH, zIndex: 1, pointerEvents: 'none' }}
        viewBox={`0 0 ${stageW} ${stageH}`}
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
          const x2 = cardX(idx + 1) - 14;
          const edgeStart = forwardEdgeStarts?.[idx] ?? 0.9 + idx * 0.45;
          return (
            <AnimatedConnector
              key={idx}
              d={`M ${x1} ${midY} L ${x2} ${midY}`}
              color={PALETTE.slateLine}
              strokeWidth={3}
              startSec={edgeStart}
              drawDurSec={0.6}
              markerEndId="d2lArwSlate"
              flowDash
              dashSpeedPx={28}
              pulse={{ startSec: edgeStart + 0.6, periodSec: 2.2, color: PALETTE.blue, radius: 4.5, phase: idx * 0.28 }}
            />
          );
        })}

        {/* Bottom Feedback Loop Edge */}
        {feedback ? (
          <AnimatedConnector
            d={fbD}
            color={fbColor}
            strokeWidth={3.5}
            startSec={feedback.startSec}
            drawDurSec={0.85}
            markerEndId="d2lArwFb"
            flowDash
            dashSpeedPx={36}
            pulse={{
              startSec: feedback.pulseStartSec ?? feedback.startSec + 0.75,
              periodSec: 2.8,
              color: fbColor,
              radius: 6.5,
            }}
          />
        ) : null}

        {/* Exit / Pass Branch Edge */}
        {exitBranch ? (
          <AnimatedConnector
            d={exD}
            color={exColor}
            strokeWidth={3.5}
            startSec={exitBranch.startSec}
            drawDurSec={0.65}
            markerEndId="d2lArwEx"
            flowDash
            dashSpeedPx={30}
            pulse={{ startSec: exitBranch.startSec + 0.65, periodSec: 2.4, color: exColor, radius: 5.5 }}
          />
        ) : null}
      </svg>

      {/* Step Nodes */}
      {nodes.slice(0, count).map((n, i) => {
        const sp = springAt(frame, fps, n.enterSec ?? 0.08 + i * 0.18);
        const st = nodeStrengths[i];
        const dimFactor = anyNodeFocused ? 0.82 + 0.18 * st : 1;
        const accent = toneColor(n.tone);
        const enterSettled = sp >= 0.998;
        const scanProg = n.scanSweep
          ? interpolate(t, [n.highlight[0] + 0.15, n.highlight[0] + 2.4], [0, 1], CLAMP)
          : 0;
        const scanOp = n.scanSweep
          ? interpolate(scanProg, [0, 0.18, 0.82, 1], [0, 1, 1, 0], CLAMP)
          : 0;

        const titlePx = fitFontSize(n.title, cardW - 102, count >= 5 ? 23 : 27, 19);
        const descPx = count >= 5 ? 17 : count === 4 ? 19 : 21;

        // Deterministic active pill winner (never overlap two pills in the same slot)
        const pills = n.pills || [];
        let activePillIdx = -1;
        for (let pi = 0; pi < pills.length; pi++) {
          const pEnd = pills[pi].endSec ?? 99999;
          if (t >= pills[pi].startSec && t < pEnd) activePillIdx = pi;
        }
        const activePill = activePillIdx >= 0 ? pills[activePillIdx] : null;
        const pillSp = activePill
          ? activePill.startSec <= 0.05
            ? 1
            : springAt(frame, fps, activePill.startSec, SNAPPY_SPRING)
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
              backgroundColor: mixColor(PALETTE.card, toneSoftBg(n.tone), st),
              border: `2px solid ${mixColor(PALETTE.border, accent, st)}`,
              boxShadow:
                st > 0.05
                  ? `0 ${(10 + 8 * st).toFixed(1)}px ${(22 + 14 * st).toFixed(1)}px rgba(37, 99, 235, ${(0.06 + 0.12 * st).toFixed(3)})`
                  : '0 8px 22px rgba(15, 23, 42, 0.06)',
              opacity: interpolate(sp, [0, 1], [0.2, 1], CLAMP) * dimFactor,
              transform: settledTransform(
                enterSettled,
                `translate3d(0, ${((1 - sp) * 24).toFixed(2)}px, 0) scale(${(0.95 + 0.05 * sp).toFixed(4)})`
              ),
              transformOrigin: 'center',
              overflow: 'hidden',
              zIndex: 3,
            }}
          >
            {n.scanSweep && scanOp > 0.01 ? (
              <div
                style={{
                  position: 'absolute',
                  top: 0,
                  left: 0,
                  width: 120,
                  height: '100%',
                  background:
                    'linear-gradient(100deg, rgba(37,99,235,0) 0%, rgba(37,99,235,0.16) 50%, rgba(37,99,235,0) 100%)',
                  transform: `translateX(${interpolate(scanProg, [0, 1], [-140, cardW + 80], CLAMP).toFixed(1)}px)`,
                  opacity: scanOp,
                  pointerEvents: 'none',
                }}
              />
            ) : null}

            <div
              style={{
                position: 'relative',
                width: '100%',
                height: '100%',
                padding: count >= 5 ? '18px 18px' : '20px 22px',
                display: 'flex',
                flexDirection: 'column',
                boxSizing: 'border-box',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <div
                  style={{
                    width: count >= 5 ? 40 : 46,
                    height: count >= 5 ? 40 : 46,
                    borderRadius: 12,
                    backgroundColor: toneTint(n.tone),
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    flexShrink: 0,
                  }}
                >
                  <SchematicIcon name={n.icon} color={accent} size={count >= 5 ? 22 : 25} />
                </div>
                <div
                  style={{
                    fontSize: titlePx,
                    fontWeight: 700,
                    color: PALETTE.text,
                    lineHeight: 1.2,
                    whiteSpace: 'nowrap',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                  }}
                >
                  {n.title}
                </div>
              </div>
              <div
                style={{
                  marginTop: 12,
                  fontSize: descPx,
                  color: PALETTE.text2,
                  lineHeight: 1.44,
                  overflow: 'hidden',
                }}
              >
                {n.desc}
              </div>
              {activePill ? (
                <div style={{ marginTop: 'auto', paddingTop: 8, display: 'flex' }}>
                  <div
                    style={{
                      height: 30,
                      padding: '0 12px',
                      borderRadius: 9,
                      display: 'inline-flex',
                      alignItems: 'center',
                      backgroundColor: toneTint(activePill.tone),
                      color: toneColor(activePill.tone),
                      border: `1px solid ${toneColor(activePill.tone)}44`,
                      fontSize: count >= 5 ? 15 : 16,
                      fontWeight: 700,
                      whiteSpace: 'nowrap',
                      opacity: interpolate(pillSp, [0, 1], [0.2, 1], CLAMP),
                    }}
                  >
                    {activePill.text}
                  </div>
                </div>
              ) : null}
            </div>
          </div>
        );
      })}

      {/* Feedback Opaque Label Pill (strictly below curve apex) */}
      {feedback ? (
        <div
          style={{
            position: 'absolute',
            left: Math.max(24, Math.min(stageW - fbPillW - 24, fbMidX - fbPillW / 2)),
            top: fbCurveY + 12,
            width: fbPillW,
            height: 48,
            padding: '0 20px',
            borderRadius: 12,
            backgroundColor: PALETTE.card,
            border: `2px solid ${fbColor}44`,
            boxShadow: '0 8px 20px rgba(15, 23, 42, 0.06)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            fontSize: fitFontSize(feedback.label, fbPillW - 44, 20, 16),
            fontWeight: 700,
            color: fbColor,
            whiteSpace: 'nowrap',
            opacity: fbLabelSp,
            transform: settledTransform(fbLabelSettled, `translateY(${((1 - fbLabelSp) * 10).toFixed(1)}px)`),
            zIndex: 4,
            boxSizing: 'border-box',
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
            left: exCardLeft,
            top: Math.min(stageH - 86, exTop),
            width: exCardW,
            height: 76,
            padding: '0 20px',
            borderRadius: 16,
            backgroundColor: toneSoftBg(exitBranch.tone ?? 'green'),
            border: `2px solid ${exColor}`,
            boxShadow: '0 8px 22px rgba(5,150,105,0.08)',
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            justifyContent: 'center',
            opacity: interpolate(exCardSp, [0, 1], [0, 1], CLAMP),
            transform: settledTransform(exCardSettled, `scale(${(0.93 + 0.07 * exCardSp).toFixed(4)})`),
            zIndex: 4,
            boxSizing: 'border-box',
          }}
        >
          <div style={{ fontSize: fitFontSize(exitBranch.title, exCardW - 40, 22, 17), fontWeight: 700, color: exColor, whiteSpace: 'nowrap' }}>
            {exitBranch.title}
          </div>
          {exitBranch.subtitle ? (
            <div style={{ marginTop: 2, fontSize: 16, color: PALETTE.text2, whiteSpace: 'nowrap' }}>
              {exitBranch.subtitle}
            </div>
          ) : null}
        </div>
      ) : null}

      {/* Bottom Takeaway Convergence Badge (crisp icon, no loading spinner) */}
      {conclusion ? (
        <div
          style={{
            position: 'absolute',
            left: concLeft,
            top: concTop,
            width: concW,
            height: 70,
            padding: '0 24px',
            borderRadius: 18,
            backgroundColor: toneSoftBg(conclusion.tone ?? 'blue'),
            border: `2px solid ${concColor}`,
            boxShadow: '0 10px 26px rgba(37, 99, 235, 0.12)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 12,
            opacity: interpolate(concSp, [0, 1], [0, 1], CLAMP),
            transform: settledTransform(concSettled, `scale(${(0.92 + 0.08 * concSp).toFixed(4)})`),
            zIndex: 4,
            boxSizing: 'border-box',
          }}
        >
          <SchematicIcon name={feedback ? 'loop' : 'check'} color={concColor} size={26} />
          <div style={{ fontSize: fitFontSize(conclusion.text, concW - 96, 26, 19), fontWeight: 700, color: concColor, letterSpacing: 0.4, whiteSpace: 'nowrap' }}>
            {conclusion.text}
          </div>
        </div>
      ) : null}
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 2: TriadArchitectureCard — 2..4 Pillar System Breakdown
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
  strips?: TimedStrip[];
}

export const TriadArchitectureCard: React.FC<TriadArchitectureCardProps> = ({
  title,
  subtitle,
  kpBadge,
  pillars,
  strips,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const count = Math.max(2, Math.min(4, pillars.length));
  const maxItems = Math.max(1, ...pillars.slice(0, count).map((p) => p.items.length));
  const compact = maxItems >= 5;

  const activeWeights = pillars.slice(0, count).map((p) => winWeight(frame, fps, p.highlight[0], p.highlight[1], 0.4));
  const anyActive = activeWeights.some((w) => w > 0.25);

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      <div
        style={{
          width: '100%',
          height: '100%',
          padding: '16px 20px 20px',
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          gap: 20,
          boxSizing: 'border-box',
        }}
      >
        {strips && strips.length ? <TakeawayStrip strips={strips} inline width={1200} /> : null}
        <div
          style={{
            width: '100%',
            flex: 1,
            minHeight: 0,
            display: 'grid',
            gridTemplateColumns: `repeat(${count}, minmax(0, 1fr))`,
            gap: count === 4 ? 22 : 28,
            alignItems: 'center',
          }}
        >
          {pillars.slice(0, count).map((p, idx) => {
            const sp = springAt(frame, fps, p.enterSec);
            const w = activeWeights[idx];
            const accent = toneColor(p.tone);
            const dim = anyActive ? 0.82 + 0.18 * w : 1;
            const enterSettled = sp >= 0.998;
            return (
              <div
                key={idx}
                style={{
                  backgroundColor: mixColor(PALETTE.card, toneSoftBg(p.tone), w),
                  border: `2px solid ${mixColor(PALETTE.border, accent, w)}`,
                  borderRadius: 22,
                  padding: compact ? 20 : 26,
                  maxHeight: '100%',
                  overflow: 'hidden',
                  boxShadow:
                    w > 0.05
                      ? `0 ${(10 + 8 * w).toFixed(1)}px ${(22 + 12 * w).toFixed(1)}px rgba(37,99,235,${(0.06 + 0.12 * w).toFixed(3)})`
                      : '0 8px 22px rgba(15,23,42,0.06)',
                  opacity: interpolate(sp, [0, 1], [0, 1], CLAMP) * dim,
                  transform: settledTransform(
                    enterSettled,
                    `translate3d(0, ${((1 - sp) * 24).toFixed(2)}px, 0) scale(${(0.95 + 0.05 * sp).toFixed(4)})`
                  ),
                  boxSizing: 'border-box',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: compact ? 14 : 20 }}>
                  <div
                    style={{
                      width: compact ? 44 : 50,
                      height: compact ? 44 : 50,
                      borderRadius: 13,
                      backgroundColor: toneTint(p.tone),
                      border: `1.5px solid ${accent}44`,
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      flexShrink: 0,
                    }}
                  >
                    <SchematicIcon name={p.icon} color={accent} size={compact ? 24 : 26} />
                  </div>
                  <div style={{ minWidth: 0 }}>
                    <div style={{ fontSize: count === 4 ? 24 : 27, fontWeight: 800, color: PALETTE.text, lineHeight: 1.2 }}>
                      {p.title}
                    </div>
                    <div style={{ fontSize: 17, color: PALETTE.muted, marginTop: 3 }}>{p.subtitle}</div>
                  </div>
                </div>
                <div
                  style={{
                    display: 'grid',
                    gridTemplateColumns: p.columns === 2 ? '1fr 1fr' : '1fr',
                    gap: compact ? 9 : 12,
                  }}
                >
                  {p.items.map((item, ii) => {
                    const isp = springAt(frame, fps, item.startSec, SNAPPY_SPRING);
                    const isSettled = isp >= 0.998;
                    const iw = item.highlight ? winWeight(frame, fps, item.highlight[0], item.highlight[1], 0.3) : 0;
                    const ic = toneColor(item.tone ?? p.tone);
                    return (
                      <div
                        key={ii}
                        style={{
                          padding: compact ? '9px 12px' : '12px 14px',
                          borderRadius: 12,
                          backgroundColor: mixColor(PALETTE.subtle, toneSoftBg(item.tone ?? p.tone), iw),
                          border: `1.5px solid ${mixColor(PALETTE.border, ic, iw)}`,
                          borderLeft: `4px solid ${ic}`,
                          opacity: interpolate(isp, [0, 1], [0, 1], CLAMP),
                          transform: settledTransform(isSettled, `translateY(${((1 - isp) * 12).toFixed(1)}px)`),
                        }}
                      >
                        <div style={{ fontSize: compact ? 18 : 20, fontWeight: 700, color: PALETTE.text, lineHeight: 1.28 }}>
                          {item.label}
                        </div>
                        {item.detail ? (
                          <div style={{ fontSize: compact ? 15 : 16, color: PALETTE.muted, marginTop: 3, lineHeight: 1.35 }}>
                            {item.detail}
                          </div>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 3: CompareSliderCard — Paradigm-A vs Paradigm-B (Flex Collision-Safe)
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

  const shift = progSec(frame, fps, shiftSec, 0.8);
  const leftSp = springAt(frame, fps, 0.08);
  const rightSp = springAt(frame, fps, Math.max(0.32, Math.min(shiftSec - 0.25, 1.2)));
  const vSp = verdict ? springAt(frame, fps, verdict.startSec, SNAPPY_SPRING) : 0;
  const vSettled = vSp >= 0.998;
  const maxPts = Math.max(left.points.length, right.points.length);
  const compact = maxPts >= 5;

  const renderSide = (side: CompareSideSpec, sp: number, activeW: number) => {
    const c = toneColor(side.tone);
    const enterSettled = sp >= 0.998;
    return (
      <div
        style={{
          backgroundColor: mixColor(PALETTE.card, toneSoftBg(side.tone), activeW),
          border: `2px solid ${mixColor(PALETTE.border, c, activeW)}`,
          borderRadius: 22,
          padding: compact ? 22 : 28,
          boxShadow: `0 ${(8 + 10 * activeW).toFixed(1)}px ${(20 + 12 * activeW).toFixed(1)}px rgba(15,23,42,${(0.05 + 0.08 * activeW).toFixed(3)})`,
          opacity: interpolate(sp, [0, 1], [0.15, 1], CLAMP) * (0.82 + 0.18 * activeW),
          transform: settledTransform(
            enterSettled,
            `translateY(${((1 - sp) * 22).toFixed(1)}px) scale(${(0.97 + 0.03 * sp).toFixed(4)})`
          ),
          overflow: 'hidden',
          boxSizing: 'border-box',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: compact ? 14 : 20 }}>
          <div
            style={{
              width: 48,
              height: 48,
              borderRadius: 14,
              backgroundColor: toneTint(side.tone),
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              flexShrink: 0,
            }}
          >
            <SchematicIcon name={side.icon} color={c} size={25} />
          </div>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: 16, fontWeight: 700, color: c, letterSpacing: 0.6 }}>{side.badge}</div>
            <div style={{ fontSize: 28, fontWeight: 800, color: PALETTE.text, lineHeight: 1.2 }}>{side.title}</div>
          </div>
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: compact ? 10 : 13 }}>
          {side.points.map((pt, idx) => {
            const psp = springAt(frame, fps, pt.startSec, SNAPPY_SPRING);
            const ptSettled = psp >= 0.998;
            return (
              <div
                key={idx}
                style={{
                  padding: compact ? '10px 14px' : '13px 16px',
                  borderRadius: 13,
                  backgroundColor: PALETTE.subtle,
                  border: `1.5px solid ${PALETTE.border}`,
                  borderLeft: `5px solid ${c}`,
                  fontSize: compact ? 19 : 21,
                  fontWeight: 600,
                  color: PALETTE.text,
                  lineHeight: 1.38,
                  opacity: interpolate(psp, [0, 1], [0, 1], CLAMP),
                  transform: settledTransform(ptSettled, `translateX(${((1 - psp) * -14).toFixed(1)}px)`),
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

  const vsRingDash = 2 * Math.PI * 33;
  const vsColor = mixColor(toneColor(left.tone), toneColor(right.tone), shift);

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      {/* Flex column strictly separates comparison cards from verdict banner (zero overlap) */}
      <div
        style={{
          width: '100%',
          height: '100%',
          padding: '20px 32px 24px',
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          gap: 24,
          boxSizing: 'border-box',
        }}
      >
        <div
          style={{
            width: '100%',
            flex: 1,
            minHeight: 0,
            display: 'grid',
            gridTemplateColumns: 'minmax(0, 1fr) 88px minmax(0, 1fr)',
            gap: 20,
            alignItems: 'center',
          }}
        >
          {renderSide(left, leftSp, 1 - shift)}
          <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center' }}>
            <div style={{ position: 'relative', width: 74, height: 74, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
              <svg width={74} height={74} style={{ position: 'absolute', inset: 0, transform: 'rotate(-90deg)' }}>
                <circle cx={37} cy={37} r={33} fill={PALETTE.card} stroke={PALETTE.border} strokeWidth={3} />
                <circle
                  cx={37}
                  cy={37}
                  r={33}
                  fill="none"
                  stroke={vsColor}
                  strokeWidth={3.5}
                  strokeDasharray={vsRingDash}
                  strokeDashoffset={vsRingDash * (1 - (0.35 + 0.65 * shift))}
                  strokeLinecap="round"
                />
              </svg>
              <span style={{ position: 'relative', fontFamily: FONTS.mono, fontSize: 22, fontWeight: 800, color: vsColor }}>
                VS
              </span>
            </div>
          </div>
          {renderSide(right, rightSp, shift)}
        </div>

        {verdict ? (
          <div
            style={{
              width: 1180,
              maxWidth: '100%',
              height: 64,
              padding: '0 28px',
              borderRadius: 16,
              backgroundColor: toneSoftBg(verdict.tone ?? 'blue'),
              border: `2px solid ${toneColor(verdict.tone ?? 'blue')}`,
              boxShadow: '0 8px 22px rgba(15,23,42,0.06)',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              gap: 12,
              fontSize: fitFontSize(verdict.text, 1080, 23, 18),
              fontWeight: 700,
              color: toneColor(verdict.tone ?? 'blue'),
              opacity: interpolate(vSp, [0, 1], [0, 1], CLAMP),
              transform: settledTransform(vSettled, `translateY(${((1 - vSp) * 14).toFixed(1)}px)`),
              flexShrink: 0,
              boxSizing: 'border-box',
            }}
          >
            <SchematicIcon name="check" color={toneColor(verdict.tone ?? 'blue')} size={24} />
            <span style={{ whiteSpace: 'nowrap' }}>{verdict.text}</span>
          </div>
        ) : null}
      </div>
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 4: CascadeTreeCard — Root -> Animated Bezier Branches -> 2..5 Children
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
  const count = Math.max(2, Math.min(5, branches.length));
  const stageW = 1784;
  const stageH = 748;

  // Vertically centered composition (eliminates bottom dead space)
  const rootW = Math.max(460, Math.min(680, Math.ceil(Math.max(root.title.length * 30, root.desc.length * 20) + 120)));
  const rootH = 142;
  const rootX = (stageW - rootW) / 2;
  const rootY = 64;
  const rootSp = springAt(frame, fps, 0.06, SNAPPY_SPRING);
  const rootSettled = rootSp >= 0.998;
  const rootColor = toneColor(root.tone ?? 'blue');

  const childW = count === 2 ? 540 : count === 3 ? 460 : count === 4 ? 386 : 316;
  const childH = 264;
  const gap = count === 2 ? 120 : count === 3 ? 64 : count === 4 ? 42 : 32;
  const rowW = count * childW + (count - 1) * gap;
  const startX = (stageW - rowW) / 2;
  const childY = 394;
  const childX = (i: number) => startX + i * (childW + gap);

  const weights = branches.slice(0, count).map((b) =>
    b.highlight ? winWeight(frame, fps, b.highlight[0], b.highlight[1], 0.35) : 0
  );
  const anyActive = weights.some((w) => w > 0.25);

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      <svg
        style={{ position: 'absolute', inset: 0, width: stageW, height: stageH, zIndex: 1, pointerEvents: 'none' }}
        viewBox={`0 0 ${stageW} ${stageH}`}
      >
        <defs>
          {branches.slice(0, count).map((b, i) => (
            <marker
              key={i}
              id={`d2lTreeArw${i}`}
              markerWidth={14}
              markerHeight={14}
              refX={10}
              refY={5}
              orient="auto"
              markerUnits="userSpaceOnUse"
            >
              <path d="M0,0 L10,5 L0,10 Z" fill={toneColor(b.tone)} />
            </marker>
          ))}
        </defs>
        {branches.slice(0, count).map((b, i) => {
          const x1 = stageW / 2;
          const y1 = rootY + rootH + 4;
          const x2 = childX(i) + childW / 2;
          const y2 = childY - 12;
          const midY = (y1 + y2) / 2;
          const c = toneColor(b.tone);
          const edgeStart = Math.max(0.18, b.enterSec - 0.38);
          return (
            <AnimatedConnector
              key={i}
              d={`M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`}
              color={c}
              strokeWidth={3}
              startSec={edgeStart}
              drawDurSec={0.62}
              markerEndId={`d2lTreeArw${i}`}
              flowDash
              dashSpeedPx={30}
              pulse={{ startSec: edgeStart + 0.65, periodSec: 2.6, color: c, radius: 5, phase: i * 0.2 }}
              opacity={anyActive ? 0.45 + 0.55 * weights[i] : 0.9}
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
          backgroundColor: toneSoftBg(root.tone ?? 'blue'),
          border: `2px solid ${rootColor}`,
          boxShadow: '0 10px 26px rgba(37,99,235,0.11)',
          padding: '20px 26px',
          display: 'flex',
          alignItems: 'center',
          gap: 16,
          opacity: interpolate(rootSp, [0, 1], [0.2, 1], CLAMP),
          transform: settledTransform(rootSettled, `translateY(${((1 - rootSp) * 16).toFixed(1)}px)`),
          zIndex: 3,
          boxSizing: 'border-box',
        }}
      >
        <div
          style={{
            width: 54,
            height: 54,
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
        <div style={{ minWidth: 0 }}>
          <div style={{ fontSize: fitFontSize(root.title, rootW - 128, 28, 21), fontWeight: 800, color: PALETTE.text, lineHeight: 1.2 }}>
            {root.title}
          </div>
          <div style={{ fontSize: 19, color: PALETTE.text2, marginTop: 6, lineHeight: 1.38 }}>{root.desc}</div>
        </div>
      </div>

      {/* Child Cards */}
      {branches.slice(0, count).map((b, i) => {
        const sp = springAt(frame, fps, b.enterSec);
        const w = weights[i];
        const c = toneColor(b.tone);
        const dim = anyActive ? 0.82 + 0.18 * w : 1;
        const enterSettled = sp >= 0.998;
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
              backgroundColor: mixColor(PALETTE.card, toneSoftBg(b.tone), w),
              border: `2px solid ${mixColor(PALETTE.border, c, w)}`,
              boxShadow:
                w > 0.05
                  ? `0 ${(10 + 8 * w).toFixed(1)}px ${(22 + 12 * w).toFixed(1)}px rgba(37,99,235,${(0.06 + 0.12 * w).toFixed(3)})`
                  : '0 8px 24px rgba(15,23,42,0.06)',
              padding: count >= 5 ? '20px 20px' : '24px 26px',
              opacity: interpolate(sp, [0, 1], [0, 1], CLAMP) * dim,
              transform: settledTransform(
                enterSettled,
                `translate3d(0, ${((1 - sp) * 26).toFixed(1)}px, 0) scale(${(0.94 + 0.06 * sp).toFixed(4)})`
              ),
              overflow: 'hidden',
              zIndex: 3,
              boxSizing: 'border-box',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 14 }}>
              <div
                style={{
                  width: 44,
                  height: 44,
                  borderRadius: 12,
                  backgroundColor: toneTint(b.tone),
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  flexShrink: 0,
                }}
              >
                <SchematicIcon name={b.icon} color={c} size={24} />
              </div>
              <div style={{ fontSize: fitFontSize(b.title, childW - 104, 25, 19), fontWeight: 700, color: PALETTE.text, lineHeight: 1.2 }}>
                {b.title}
              </div>
            </div>
            <div style={{ fontSize: count >= 5 ? 18 : 20, color: PALETTE.text2, lineHeight: 1.5 }}>{b.desc}</div>
          </div>
        );
      })}
    </WhiteboardStage>
  );
};
