import React from 'react';
import { interpolate, useCurrentFrame, useVideoConfig } from 'remotion';
import { evolvePath, getLength, getPointAtLength } from '@remotion/paths';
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
  countUpVal,
  easeInOutSec,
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
 * High-Craft Interactive Teaching Motion Cards (`./d2l-kit/interactive_cards`).
 *
 * Purpose-built for complex multi-actor protocols, live code/state traces,
 * layered data pipelines, and animated quantitative charts where Remotion shines.
 */

/* ============================================================================
   Card 5: SequenceSwimlaneCard — Multi-Actor Message Protocol & Lifelines
   ============================================================================ */

export interface SequenceActorSpec {
  id: string;
  label: string;
  subtitle?: string;
  icon: IconName;
  tone: AccentTone;
}

export interface SequenceMessageSpec {
  fromIndex: number;
  toIndex: number;
  label: string;
  payload?: string;
  tone?: AccentTone;
  startSec: number;
  highlightEndSec?: number;
  dashed?: boolean;
}

export interface SequenceSwimlaneCardProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  actors: SequenceActorSpec[];
  messages: SequenceMessageSpec[];
  strips?: TimedStrip[];
}

export const SequenceSwimlaneCard: React.FC<SequenceSwimlaneCardProps> = ({
  title,
  subtitle,
  kpBadge,
  actors,
  messages,
  strips,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const totalSec = durationInFrames / fps;

  const actorCount = Math.max(2, Math.min(4, actors.length));
  const msgList = messages.slice(0, 6);
  const stageW = 1784;
  const stageH = 748;
  const hasStrips = Boolean(strips && strips.length);

  const actorY = hasStrips ? 82 : 24;
  const actorH = 84;
  const actorW = actorCount === 2 ? 360 : actorCount === 3 ? 320 : 284;
  const marginX = Math.max(actorW / 2 + 28, actorCount === 2 ? 320 : actorCount === 3 ? 210 : 176);
  const laneSpan = stageW - marginX * 2;
  const laneX = (i: number) =>
    actorCount === 1 ? stageW / 2 : marginX + (laneSpan * i) / (actorCount - 1);

  const lifelineTop = actorY + actorH + 10;
  const lifelineBottom = stageH - 26;
  const rowCount = Math.max(1, msgList.length);
  const availH = lifelineBottom - lifelineTop - 36;
  const rowStep = Math.min(92, Math.max(66, Math.floor(availH / rowCount)));
  const firstRowY = lifelineTop + 44 + Math.max(0, Math.floor((availH - rowStep * rowCount) / 2));

  const activeMsgWeights = msgList.map((m, idx) => {
    const end = m.highlightEndSec ?? (msgList[idx + 1]?.startSec ?? totalSec + 1);
    return winWeight(frame, fps, m.startSec, end, 0.3);
  });

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      {hasStrips ? <TakeawayStrip strips={strips!} top={10} width={1200} /> : null}

      {/* Lifelines + Activation Bars + Message Arrows */}
      <svg
        style={{ position: 'absolute', inset: 0, width: stageW, height: stageH, zIndex: 2, pointerEvents: 'none' }}
        viewBox={`0 0 ${stageW} ${stageH}`}
      >
        <defs>
          {msgList.map((m, idx) => {
            const c = toneColor(m.tone ?? actors[Math.min(actorCount - 1, Math.max(0, m.fromIndex))]?.tone ?? 'blue');
            return (
              <marker
                key={idx}
                id={`d2lSeqArw${idx}`}
                markerWidth={14}
                markerHeight={14}
                refX={10}
                refY={5}
                orient="auto"
                markerUnits="userSpaceOnUse"
              >
                <path d="M0,0 L10,5 L0,10 Z" fill={c} />
              </marker>
            );
          })}
        </defs>

        {/* Vertical Lifelines */}
        {actors.slice(0, actorCount).map((a, i) => {
          const x = laneX(i);
          const lineProg = progSec(frame, fps, 0.08 + i * 0.06, 0.45);
          const yEnd = lifelineTop + (lifelineBottom - lifelineTop) * lineProg;
          return (
            <line
              key={a.id || i}
              x1={x}
              y1={lifelineTop}
              x2={x}
              y2={yEnd}
              stroke={PALETTE.borderStrong}
              strokeWidth={2.5}
              strokeDasharray="8 8"
            />
          );
        })}

        {/* Active Processing Bars on Lifelines */}
        {msgList.map((m, idx) => {
          const toIdx = Math.min(actorCount - 1, Math.max(0, m.toIndex));
          const x = laneX(toIdx);
          const y = firstRowY + idx * rowStep;
          const barProg = progSec(frame, fps, m.startSec + 0.25, 0.35);
          if (barProg <= 0.01) return null;
          const barH = Math.min(rowStep * 0.72, 54) * barProg;
          const c = toneColor(m.tone ?? actors[toIdx]?.tone ?? 'blue');
          return (
            <rect
              key={`act-${idx}`}
              x={x - 6}
              y={y - 6}
              width={12}
              height={barH}
              rx={5}
              fill={toneSoftBg(m.tone ?? actors[toIdx]?.tone ?? 'blue')}
              stroke={c}
              strokeWidth={2}
              opacity={0.45 + 0.55 * activeMsgWeights[idx]}
            />
          );
        })}

        {/* Message Arrows */}
        {msgList.map((m, idx) => {
          const fromIdx = Math.min(actorCount - 1, Math.max(0, m.fromIndex));
          const toIdx = Math.min(actorCount - 1, Math.max(0, m.toIndex));
          const x1 = laneX(fromIdx);
          const x2 = laneX(toIdx);
          const y = firstRowY + idx * rowStep;
          const c = toneColor(m.tone ?? actors[fromIdx]?.tone ?? 'blue');
          const w = activeMsgWeights[idx];

          let d: string;
          if (fromIdx === toIdx) {
            // Self-loop message arc
            const loopW = 104;
            const loopH = 38;
            d = `M ${x1 + 8} ${y - 12} C ${x1 + loopW} ${y - 12}, ${x1 + loopW} ${y + loopH}, ${x1 + 14} ${y + loopH}`;
          } else {
            const dir = x2 > x1 ? 1 : -1;
            d = `M ${x1 + dir * 10} ${y} L ${x2 - dir * 16} ${y}`;
          }

          return (
            <AnimatedConnector
              key={`msg-${idx}`}
              d={d}
              color={c}
              strokeWidth={w > 0.2 ? 3.5 : 2.8}
              startSec={m.startSec}
              drawDurSec={0.5}
              markerEndId={`d2lSeqArw${idx}`}
              flowDash={Boolean(m.dashed)}
              dashSpeedPx={28}
              pulse={{ startSec: m.startSec + 0.12, periodSec: 2.2, color: c, radius: 5.5 }}
              opacity={0.55 + 0.45 * w}
            />
          );
        })}
      </svg>

      {/* Actor Header Cards */}
      {actors.slice(0, actorCount).map((a, i) => {
        const sp = springAt(frame, fps, 0.04 + i * 0.1, SNAPPY_SPRING);
        const settled = sp >= 0.998;
        const c = toneColor(a.tone);
        const actorActive = msgList.some(
          (m, idx) => activeMsgWeights[idx] > 0.3 && (m.fromIndex === i || m.toIndex === i)
        );
        const aw = actorActive ? 1 : 0;
        return (
          <div
            key={a.id || i}
            style={{
              position: 'absolute',
              left: laneX(i) - actorW / 2,
              top: actorY,
              width: actorW,
              height: actorH,
              borderRadius: 16,
              backgroundColor: mixColor(PALETTE.card, toneSoftBg(a.tone), aw),
              border: `2px solid ${mixColor(PALETTE.border, c, aw)}`,
              boxShadow: '0 8px 20px rgba(15, 23, 42, 0.06)',
              padding: '0 18px',
              display: 'flex',
              alignItems: 'center',
              gap: 12,
              opacity: interpolate(sp, [0, 1], [0.2, 1], CLAMP),
              transform: settledTransform(settled, `translateY(${((1 - sp) * 16).toFixed(1)}px)`),
              zIndex: 4,
              boxSizing: 'border-box',
            }}
          >
            <div
              style={{
                width: 44,
                height: 44,
                borderRadius: 12,
                backgroundColor: toneTint(a.tone),
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                flexShrink: 0,
              }}
            >
              <SchematicIcon name={a.icon} color={c} size={24} />
            </div>
            <div style={{ minWidth: 0 }}>
              <div style={{ fontSize: fitFontSize(a.label, actorW - 96, 23, 18), fontWeight: 700, color: PALETTE.text, whiteSpace: 'nowrap' }}>
                {a.label}
              </div>
              {a.subtitle ? (
                <div style={{ fontSize: 15, color: PALETTE.muted, marginTop: 2, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                  {a.subtitle}
                </div>
              ) : null}
            </div>
          </div>
        );
      })}

      {/* Message Callout Labels */}
      {msgList.map((m, idx) => {
        const fromIdx = Math.min(actorCount - 1, Math.max(0, m.fromIndex));
        const toIdx = Math.min(actorCount - 1, Math.max(0, m.toIndex));
        const x1 = laneX(fromIdx);
        const x2 = laneX(toIdx);
        const y = firstRowY + idx * rowStep;
        const c = toneColor(m.tone ?? actors[fromIdx]?.tone ?? 'blue');
        const sp = springAt(frame, fps, m.startSec + 0.06, SNAPPY_SPRING);
        const settled = sp >= 0.998;
        const w = activeMsgWeights[idx];
        if (sp <= 0.01) return null;

        const isSelf = fromIdx === toIdx;
        const spanW = isSelf ? 300 : Math.max(220, Math.abs(x2 - x1) - 48);
        const pillLeft = isSelf ? Math.min(stageW - spanW - 24, x1 + 114) : Math.min(x1, x2) + (Math.abs(x2 - x1) - spanW) / 2;
        const pillTop = isSelf ? y - 6 : y - 40;

        return (
          <div
            key={`lbl-${idx}`}
            style={{
              position: 'absolute',
              left: pillLeft,
              top: pillTop,
              width: spanW,
              display: 'flex',
              alignItems: 'center',
              justifyContent: isSelf ? 'flex-start' : 'center',
              opacity: interpolate(sp, [0, 1], [0, 1], CLAMP),
              transform: settledTransform(settled, `translateY(${((1 - sp) * 8).toFixed(1)}px)`),
              zIndex: 5,
            }}
          >
            <div
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 8,
                padding: '5px 14px',
                borderRadius: 10,
                backgroundColor: mixColor(PALETTE.card, toneSoftBg(m.tone ?? 'blue'), w),
                border: `1.5px solid ${mixColor(PALETTE.border, c, 0.35 + 0.65 * w)}`,
                boxShadow: w > 0.2 ? '0 6px 16px rgba(37,99,235,0.12)' : '0 3px 10px rgba(15,23,42,0.05)',
                maxWidth: '100%',
              }}
            >
              <span
                style={{
                  fontFamily: FONTS.mono,
                  fontSize: 15,
                  fontWeight: 700,
                  color: c,
                  flexShrink: 0,
                }}
              >
                {idx + 1}.
              </span>
              <span
                style={{
                  fontSize: fitFontSize(m.label, spanW - (m.payload ? 130 : 60), 18, 15),
                  fontWeight: 700,
                  color: PALETTE.text,
                  whiteSpace: 'nowrap',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                }}
              >
                {m.label}
              </span>
              {m.payload ? (
                <span
                  style={{
                    fontFamily: FONTS.mono,
                    fontSize: 14,
                    fontWeight: 600,
                    color: c,
                    backgroundColor: toneTint(m.tone ?? 'blue'),
                    padding: '2px 8px',
                    borderRadius: 6,
                    whiteSpace: 'nowrap',
                    flexShrink: 0,
                  }}
                >
                  {m.payload}
                </span>
              ) : null}
            </div>
          </div>
        );
      })}
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 6: CodeWalkthroughCard — Animated Code Spotlight + Live State Inspector
   ============================================================================ */

export interface CodeStateDelta {
  key: string;
  value: string;
  tone?: AccentTone;
}

export interface CodeStepSpec {
  title: string;
  explain: string;
  /** 1-based inclusive [startLine, endLine] highlighted in code viewer. */
  lines: [number, number];
  startSec: number;
  endSec?: number;
  tone?: AccentTone;
  stateChanges?: CodeStateDelta[];
}

export interface CodeWalkthroughCardProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  filename: string;
  code: string;
  steps: CodeStepSpec[];
  takeaway?: { text: string; startSec: number; tone?: AccentTone };
}

const CODE_KW_RE =
  /\b(async|await|const|let|var|function|return|if|else|for|while|def|class|import|from|export|default|try|except|catch|True|False|None|true|false|null|yield|with|as)\b/g;

function renderTokenizedLine(line: string): React.ReactNode {
  const trimmed = line.trimStart();
  if (trimmed.startsWith('//') || trimmed.startsWith('#')) {
    return <span style={{ color: '#64748B', fontStyle: 'italic' }}>{line}</span>;
  }
  const parts: React.ReactNode[] = [];
  const tokenRe = /("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\b\d+(?:\.\d+)?\b|\b(?:async|await|const|let|var|function|return|if|else|for|while|def|class|import|from|export|default|try|except|catch|True|False|None|true|false|null)\b)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  let k = 0;
  while ((m = tokenRe.exec(line)) !== null) {
    if (m.index > last) parts.push(line.slice(last, m.index));
    const tok = m[0];
    let color: string = PALETTE.text;
    let weight: number | undefined;
    if (tok.startsWith('"') || tok.startsWith("'")) {
      color = '#047857';
    } else if (/^\d/.test(tok)) {
      color = '#B45309';
    } else if (CODE_KW_RE.test(tok)) {
      CODE_KW_RE.lastIndex = 0;
      color = '#4F46E5';
      weight = 700;
    }
    parts.push(
      <span key={k++} style={{ color, fontWeight: weight }}>
        {tok}
      </span>
    );
    last = m.index + tok.length;
  }
  if (last < line.length) parts.push(line.slice(last));
  return parts.length ? parts : ' ';
}

export const CodeWalkthroughCard: React.FC<CodeWalkthroughCardProps> = ({
  title,
  subtitle,
  kpBadge,
  filename,
  code,
  steps,
  takeaway,
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const t = frame / fps;
  const totalSec = durationInFrames / fps;

  const codeLines = code.replace(/\r\n/g, '\n').split('\n').slice(0, 18);
  const stepList = steps.slice(0, 5);
  const lineH = codeLines.length > 14 ? 32 : codeLines.length > 10 ? 36 : 42;
  const codeFontPx = codeLines.length > 14 ? 17 : codeLines.length > 10 ? 19 : 20;

  // Determine active step and smooth animated focus band position
  let activeIdx = 0;
  for (let i = 0; i < stepList.length; i++) {
    if (t >= stepList[i].startSec) activeIdx = i;
  }
  const activeStep = stepList[activeIdx];
  const prevStep = activeIdx > 0 ? stepList[activeIdx - 1] : activeStep;
  const glide = activeIdx === 0 ? 1 : easeInOutSec(frame, fps, activeStep.startSec, 0.36);

  const curStart = Math.max(1, Math.min(codeLines.length, activeStep?.lines[0] ?? 1));
  const curEnd = Math.max(curStart, Math.min(codeLines.length, activeStep?.lines[1] ?? curStart));
  const prevStart = Math.max(1, Math.min(codeLines.length, prevStep?.lines[0] ?? curStart));
  const prevEnd = Math.max(prevStart, Math.min(codeLines.length, prevStep?.lines[1] ?? curEnd));

  const bandTop = ((prevStart - 1) + (curStart - prevStart) * glide) * lineH;
  const bandHeight = ((prevEnd - prevStart + 1) + (curEnd - curStart - (prevEnd - prevStart)) * glide) * lineH;
  const activeColor = toneColor(activeStep?.tone ?? 'blue');

  const panelSp = springAt(frame, fps, 0.05, SNAPPY_SPRING);
  const panelSettled = panelSp >= 0.998;
  const tkSp = takeaway ? springAt(frame, fps, takeaway.startSec, SNAPPY_SPRING) : 0;
  const tkSettled = tkSp >= 0.998;

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      <div
        style={{
          width: '100%',
          height: '100%',
          padding: '16px 24px 20px',
          display: 'flex',
          flexDirection: 'column',
          gap: 18,
          boxSizing: 'border-box',
        }}
      >
        <div
          style={{
            flex: 1,
            minHeight: 0,
            display: 'grid',
            gridTemplateColumns: 'minmax(0, 1.48fr) minmax(0, 1fr)',
            gap: 24,
            alignItems: 'stretch',
          }}
        >
          {/* Left: Clean Light Code Editor Panel */}
          <div
            style={{
              backgroundColor: PALETTE.card,
              border: `2px solid ${PALETTE.border}`,
              borderRadius: 20,
              boxShadow: '0 8px 24px rgba(15, 23, 42, 0.06)',
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
              opacity: interpolate(panelSp, [0, 1], [0.25, 1], CLAMP),
              transform: settledTransform(panelSettled, `translateY(${((1 - panelSp) * 14).toFixed(1)}px)`),
            }}
          >
            {/* Editor Title Bar */}
            <div
              style={{
                height: 46,
                padding: '0 20px',
                backgroundColor: PALETTE.subtle,
                borderBottom: `1.5px solid ${PALETTE.border}`,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                flexShrink: 0,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                <SchematicIcon name="code" color={PALETTE.blue} size={20} />
                <span style={{ fontFamily: FONTS.mono, fontSize: 17, fontWeight: 700, color: PALETTE.text }}>
                  {filename}
                </span>
              </div>
              <span style={{ fontFamily: FONTS.mono, fontSize: 15, fontWeight: 600, color: activeColor }}>
                L{curStart}{curEnd > curStart ? `–L${curEnd}` : ''}
              </span>
            </div>

            {/* Code Body with Smooth Sliding Focus Spotlight */}
            <div style={{ position: 'relative', flex: 1, padding: '14px 0', overflow: 'hidden' }}>
              <div
                style={{
                  position: 'absolute',
                  left: 0,
                  right: 0,
                  top: 14 + bandTop,
                  height: bandHeight,
                  backgroundColor: toneSoftBg(activeStep?.tone ?? 'blue'),
                  borderLeft: `5px solid ${activeColor}`,
                  pointerEvents: 'none',
                }}
              />
              {codeLines.map((line, li) => {
                const lineNum = li + 1;
                const inFocus = lineNum >= curStart && lineNum <= curEnd;
                return (
                  <div
                    key={li}
                    style={{
                      position: 'relative',
                      height: lineH,
                      padding: '0 20px 0 18px',
                      display: 'flex',
                      alignItems: 'center',
                      fontFamily: FONTS.mono,
                      fontSize: codeFontPx,
                      lineHeight: `${lineH}px`,
                      opacity: inFocus ? 1 : 0.62,
                      whiteSpace: 'pre',
                      overflow: 'hidden',
                    }}
                  >
                    <span
                      style={{
                        width: 38,
                        textAlign: 'right',
                        marginRight: 16,
                        color: inFocus ? activeColor : PALETTE.slateLine,
                        fontWeight: inFocus ? 700 : 500,
                        flexShrink: 0,
                      }}
                    >
                      {lineNum}
                    </span>
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                      {renderTokenizedLine(line)}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>

          {/* Right: Synchronized Execution Steps & Live State Panel */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12, justifyContent: 'center', minHeight: 0 }}>
            {stepList.map((st, si) => {
              const end = st.endSec ?? (stepList[si + 1]?.startSec ?? totalSec + 1);
              const w = winWeight(frame, fps, st.startSec, end, 0.3);
              const sp = springAt(frame, fps, Math.max(0.06, Math.min(st.startSec, 0.25 + si * 0.14)), SNAPPY_SPRING);
              const settled = sp >= 0.998;
              const sc = toneColor(st.tone ?? 'blue');
              const isPast = t >= st.startSec;
              return (
                <div
                  key={si}
                  style={{
                    backgroundColor: mixColor(PALETTE.card, toneSoftBg(st.tone ?? 'blue'), w),
                    border: `2px solid ${mixColor(PALETTE.border, sc, w)}`,
                    borderLeft: `5px solid ${mixColor(PALETTE.borderStrong, sc, isPast ? 1 : 0.3)}`,
                    borderRadius: 16,
                    padding: stepList.length >= 4 ? '12px 16px' : '16px 20px',
                    boxShadow: w > 0.1 ? '0 8px 20px rgba(37,99,235,0.10)' : '0 4px 14px rgba(15,23,42,0.04)',
                    opacity: interpolate(sp, [0, 1], [0.2, 1], CLAMP) * (w > 0.15 ? 1 : isPast ? 0.84 : 0.62),
                    transform: settledTransform(settled, `translateX(${((1 - sp) * 16).toFixed(1)}px)`),
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
                    <div style={{ fontSize: stepList.length >= 4 ? 19 : 21, fontWeight: 700, color: PALETTE.text }}>
                      {st.title}
                    </div>
                    <span
                      style={{
                        fontFamily: FONTS.mono,
                        fontSize: 14,
                        fontWeight: 700,
                        color: sc,
                        backgroundColor: toneTint(st.tone ?? 'blue'),
                        padding: '2px 9px',
                        borderRadius: 999,
                        flexShrink: 0,
                      }}
                    >
                      L{st.lines[0]}{st.lines[1] > st.lines[0] ? `-${st.lines[1]}` : ''}
                    </span>
                  </div>
                  <div style={{ marginTop: 5, fontSize: stepList.length >= 4 ? 16 : 18, color: PALETTE.text2, lineHeight: 1.4 }}>
                    {st.explain}
                  </div>
                  {st.stateChanges && st.stateChanges.length && t >= st.startSec ? (
                    <div style={{ marginTop: 8, display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                      {st.stateChanges.map((delta, di) => {
                        const dc = toneColor(delta.tone ?? st.tone ?? 'blue');
                        return (
                          <span
                            key={di}
                            style={{
                              fontFamily: FONTS.mono,
                              fontSize: 15,
                              fontWeight: 600,
                              color: dc,
                              backgroundColor: toneTint(delta.tone ?? st.tone ?? 'blue'),
                              border: `1px solid ${dc}44`,
                              borderRadius: 8,
                              padding: '3px 10px',
                              whiteSpace: 'nowrap',
                            }}
                          >
                            {delta.key} = {delta.value}
                          </span>
                        );
                      })}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        </div>

        {takeaway ? (
          <div
            style={{
              height: 54,
              padding: '0 24px',
              borderRadius: 14,
              backgroundColor: toneSoftBg(takeaway.tone ?? 'blue'),
              border: `1.5px solid ${toneColor(takeaway.tone ?? 'blue')}`,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              gap: 10,
              fontSize: fitFontSize(takeaway.text, 1520, 21, 17),
              fontWeight: 700,
              color: toneColor(takeaway.tone ?? 'blue'),
              opacity: interpolate(tkSp, [0, 1], [0, 1], CLAMP),
              transform: settledTransform(tkSettled, `translateY(${((1 - tkSp) * 10).toFixed(1)}px)`),
              flexShrink: 0,
            }}
          >
            <SchematicIcon name="spark" color={toneColor(takeaway.tone ?? 'blue')} size={22} />
            <span style={{ whiteSpace: 'nowrap' }}>{takeaway.text}</span>
          </div>
        ) : null}
      </div>
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 7: LayeredPipelineCard — 3..5 Layer Architecture + Data Packet Flow
   ============================================================================ */

export interface PipelineLayerSpec {
  title: string;
  desc: string;
  icon: IconName;
  tone: AccentTone;
  badge?: string;
  metrics?: string[];
  enterSec?: number;
  highlight: [number, number];
}

export interface PipelineBypassSpec {
  fromIndex: number;
  toIndex: number;
  label: string;
  startSec: number;
  tone?: AccentTone;
}

export interface LayeredPipelineCardProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  layout?: 'horizontal' | 'vertical';
  layers: PipelineLayerSpec[];
  bypass?: PipelineBypassSpec;
  strips?: TimedStrip[];
}

export const LayeredPipelineCard: React.FC<LayeredPipelineCardProps> = ({
  title,
  subtitle,
  kpBadge,
  layout = 'vertical',
  layers,
  bypass,
  strips,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const count = Math.max(3, Math.min(5, layers.length));
  const stageW = 1784;
  const stageH = 748;
  const hasStrips = Boolean(strips && strips.length);

  const weights = layers.slice(0, count).map((l) => winWeight(frame, fps, l.highlight[0], l.highlight[1], 0.36));
  const anyActive = weights.some((w) => w > 0.25);

  if (layout === 'horizontal') {
    const cardW = count === 3 ? 470 : count === 4 ? 364 : 296;
    const gap = count === 3 ? 96 : count === 4 ? 68 : 48;
    const totalW = count * cardW + (count - 1) * gap;
    const startX = (stageW - totalW) / 2;
    const cardY = hasStrips ? 120 : 88;
    const cardH = bypass ? 360 : 440;
    const cardX = (i: number) => startX + i * (cardW + gap);
    const midY = cardY + cardH / 2;

    const bpFrom = Math.min(count - 1, Math.max(0, bypass?.fromIndex ?? 0));
    const bpTo = Math.min(count - 1, Math.max(0, bypass?.toIndex ?? count - 1));
    const bpX1 = cardX(bpFrom) + cardW / 2;
    const bpX2 = cardX(bpTo) + cardW / 2;
    const bpY = cardY + cardH + 110;
    const bpColor = toneColor(bypass?.tone ?? 'amber');
    const bpD = `M ${bpX1} ${cardY + cardH + 6} Q ${bpX1} ${bpY} ${(bpX1 + bpX2) / 2} ${bpY} Q ${bpX2} ${bpY} ${bpX2} ${cardY + cardH + 16}`;
    const bpSp = bypass ? progSec(frame, fps, bypass.startSec + 0.35, 0.45) : 0;

    return (
      <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
        {hasStrips ? <TakeawayStrip strips={strips!} top={12} width={1200} /> : null}
        <svg style={{ position: 'absolute', inset: 0, width: stageW, height: stageH, zIndex: 1, pointerEvents: 'none' }} viewBox={`0 0 ${stageW} ${stageH}`}>
          <defs>
            <marker id="d2lPipeArw" markerWidth={14} markerHeight={14} refX={10} refY={5} orient="auto" markerUnits="userSpaceOnUse">
              <path d="M0,0 L10,5 L0,10 Z" fill={PALETTE.blue} />
            </marker>
            <marker id="d2lPipeBpArw" markerWidth={15} markerHeight={15} refX={10} refY={5} orient="auto" markerUnits="userSpaceOnUse">
              <path d="M0,0 L10,5 L0,10 Z" fill={bpColor} />
            </marker>
          </defs>
          {Array.from({ length: count - 1 }).map((_, i) => (
            <AnimatedConnector
              key={i}
              d={`M ${cardX(i) + cardW + 6} ${midY} L ${cardX(i + 1) - 14} ${midY}`}
              color={PALETTE.blue}
              strokeWidth={3}
              startSec={0.55 + i * 0.35}
              drawDurSec={0.5}
              markerEndId="d2lPipeArw"
              flowDash
              dashSpeedPx={32}
              pulse={{ startSec: 1.0 + i * 0.35, periodSec: 2.0, color: PALETTE.indigo, radius: 5, phase: i * 0.25 }}
            />
          ))}
          {bypass ? (
            <AnimatedConnector
              d={bpD}
              color={bpColor}
              strokeWidth={3.2}
              startSec={bypass.startSec}
              drawDurSec={0.8}
              markerEndId="d2lPipeBpArw"
              flowDash
              dashSpeedPx={32}
              pulse={{ startSec: bypass.startSec + 0.7, periodSec: 2.6, color: bpColor, radius: 6 }}
            />
          ) : null}
        </svg>

        {layers.slice(0, count).map((layer, i) => {
          const sp = springAt(frame, fps, layer.enterSec ?? 0.08 + i * 0.16);
          const settled = sp >= 0.998;
          const w = weights[i];
          const c = toneColor(layer.tone);
          const dim = anyActive ? 0.82 + 0.18 * w : 1;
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
                backgroundColor: mixColor(PALETTE.card, toneSoftBg(layer.tone), w),
                border: `2px solid ${mixColor(PALETTE.border, c, w)}`,
                boxShadow: w > 0.05 ? '0 12px 28px rgba(37,99,235,0.12)' : '0 8px 22px rgba(15,23,42,0.06)',
                padding: '22px 22px',
                display: 'flex',
                flexDirection: 'column',
                opacity: interpolate(sp, [0, 1], [0.2, 1], CLAMP) * dim,
                transform: settledTransform(settled, `translateY(${((1 - sp) * 20).toFixed(1)}px)`),
                zIndex: 3,
                boxSizing: 'border-box',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 14 }}>
                <div style={{ width: 46, height: 46, borderRadius: 13, backgroundColor: toneTint(layer.tone), display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <SchematicIcon name={layer.icon} color={c} size={25} />
                </div>
                {layer.badge ? (
                  <span style={{ fontFamily: FONTS.mono, fontSize: 15, fontWeight: 700, color: c, backgroundColor: toneTint(layer.tone), padding: '4px 11px', borderRadius: 999 }}>
                    {layer.badge}
                  </span>
                ) : null}
              </div>
              <div style={{ fontSize: fitFontSize(layer.title, cardW - 44, 25, 19), fontWeight: 800, color: PALETTE.text }}>
                {layer.title}
              </div>
              <div style={{ marginTop: 10, fontSize: count >= 5 ? 17 : 19, color: PALETTE.text2, lineHeight: 1.48 }}>
                {layer.desc}
              </div>
              {layer.metrics && layer.metrics.length ? (
                <div style={{ marginTop: 'auto', paddingTop: 12, display: 'flex', flexDirection: 'column', gap: 7 }}>
                  {layer.metrics.slice(0, 3).map((m, mi) => (
                    <div
                      key={mi}
                      style={{
                        fontFamily: FONTS.mono,
                        fontSize: 15,
                        fontWeight: 600,
                        color: PALETTE.text2,
                        backgroundColor: PALETTE.subtle,
                        border: `1px solid ${PALETTE.border}`,
                        borderLeft: `3px solid ${c}`,
                        borderRadius: 8,
                        padding: '5px 10px',
                        whiteSpace: 'nowrap',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                      }}
                    >
                      {m}
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          );
        })}

        {bypass && bpSp > 0.01 ? (
          <div
            style={{
              position: 'absolute',
              left: (bpX1 + bpX2) / 2 - 200,
              top: bpY + 12,
              width: 400,
              height: 44,
              borderRadius: 12,
              backgroundColor: PALETTE.card,
              border: `2px solid ${bpColor}55`,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              fontSize: 19,
              fontWeight: 700,
              color: bpColor,
              opacity: bpSp,
              zIndex: 4,
            }}
          >
            {bypass.label}
          </div>
        ) : null}
      </WhiteboardStage>
    );
  }

  // Vertical Stack Architecture (default): crisp layered stack + right bypass channel
  const topOffset = hasStrips ? 88 : 28;
  const availH = stageH - topOffset - 26;
  const layerGap = count >= 5 ? 24 : 32;
  const layerH = Math.min(132, Math.floor((availH - (count - 1) * layerGap) / count));
  const totalStackH = count * layerH + (count - 1) * layerGap;
  const stackStartY = topOffset + Math.floor((availH - totalStackH) / 2);
  const layerW = bypass ? 1260 : 1480;
  const layerX = bypass ? 100 : (stageW - layerW) / 2;
  const layerY = (i: number) => stackStartY + i * (layerH + layerGap);

  const bpFrom = Math.min(count - 1, Math.max(0, bypass?.fromIndex ?? 0));
  const bpTo = Math.min(count - 1, Math.max(0, bypass?.toIndex ?? count - 1));
  const bpX = layerX + layerW + 116;
  const bpY1 = layerY(bpFrom) + layerH / 2;
  const bpY2 = layerY(bpTo) + layerH / 2;
  const bpColor = toneColor(bypass?.tone ?? 'amber');
  const bpD = `M ${layerX + layerW + 8} ${bpY1} Q ${bpX} ${bpY1} ${bpX} ${(bpY1 + bpY2) / 2} Q ${bpX} ${bpY2} ${layerX + layerW + 18} ${bpY2}`;
  const bpSp = bypass ? progSec(frame, fps, bypass.startSec + 0.35, 0.45) : 0;

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      {hasStrips ? <TakeawayStrip strips={strips!} top={12} width={1200} /> : null}
      <svg style={{ position: 'absolute', inset: 0, width: stageW, height: stageH, zIndex: 1, pointerEvents: 'none' }} viewBox={`0 0 ${stageW} ${stageH}`}>
        <defs>
          <marker id="d2lPipeVArw" markerWidth={12} markerHeight={12} refX={8} refY={4.5} orient="auto" markerUnits="userSpaceOnUse">
            <path d="M0,0 L8,4.5 L0,9 Z" fill={PALETTE.blue} />
          </marker>
          <marker id="d2lPipeVBpArw" markerWidth={14} markerHeight={14} refX={10} refY={5} orient="auto" markerUnits="userSpaceOnUse">
            <path d="M0,0 L10,5 L0,10 Z" fill={bpColor} />
          </marker>
        </defs>
        {Array.from({ length: count - 1 }).map((_, i) => {
          const cx = layerX + layerW / 2;
          return (
            <AnimatedConnector
              key={i}
              d={`M ${cx} ${layerY(i) + layerH + 2} L ${cx} ${layerY(i + 1) - 10}`}
              color={PALETTE.blue}
              strokeWidth={3}
              startSec={0.45 + i * 0.3}
              drawDurSec={0.4}
              markerEndId="d2lPipeVArw"
              flowDash={false}
              pulse={{ startSec: 0.9 + i * 0.3, periodSec: 1.8, color: PALETTE.indigo, radius: 4.5 }}
            />
          );
        })}
        {bypass ? (
          <AnimatedConnector
            d={bpD}
            color={bpColor}
            strokeWidth={3.2}
            startSec={bypass.startSec}
            drawDurSec={0.8}
            markerEndId="d2lPipeVBpArw"
            flowDash
            dashSpeedPx={32}
            pulse={{ startSec: bypass.startSec + 0.7, periodSec: 2.6, color: bpColor, radius: 6 }}
          />
        ) : null}
      </svg>

      {layers.slice(0, count).map((layer, i) => {
        const sp = springAt(frame, fps, layer.enterSec ?? 0.06 + i * 0.14, SNAPPY_SPRING);
        const settled = sp >= 0.998;
        const w = weights[i];
        const c = toneColor(layer.tone);
        const dim = anyActive ? 0.82 + 0.18 * w : 1;
        return (
          <div
            key={i}
            style={{
              position: 'absolute',
              left: layerX,
              top: layerY(i),
              width: layerW,
              height: layerH,
              borderRadius: 18,
              backgroundColor: mixColor(PALETTE.card, toneSoftBg(layer.tone), w),
              border: `2px solid ${mixColor(PALETTE.border, c, w)}`,
              borderLeft: `6px solid ${c}`,
              boxShadow: w > 0.05 ? '0 10px 24px rgba(37,99,235,0.12)' : '0 6px 18px rgba(15,23,42,0.05)',
              padding: '0 26px',
              display: 'flex',
              alignItems: 'center',
              gap: 20,
              opacity: interpolate(sp, [0, 1], [0.2, 1], CLAMP) * dim,
              transform: settledTransform(settled, `translateX(${((1 - sp) * -20).toFixed(1)}px)`),
              zIndex: 3,
              boxSizing: 'border-box',
            }}
          >
            <div style={{ width: 52, height: 52, borderRadius: 14, backgroundColor: toneTint(layer.tone), display: 'flex', alignItems: 'center', justifyContent: 'center', flexShrink: 0 }}>
              <SchematicIcon name={layer.icon} color={c} size={26} />
            </div>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <span style={{ fontSize: 24, fontWeight: 800, color: PALETTE.text }}>{layer.title}</span>
                {layer.badge ? (
                  <span style={{ fontFamily: FONTS.mono, fontSize: 15, fontWeight: 700, color: c, backgroundColor: toneTint(layer.tone), padding: '3px 11px', borderRadius: 999 }}>
                    {layer.badge}
                  </span>
                ) : null}
              </div>
              <div style={{ marginTop: 4, fontSize: 19, color: PALETTE.text2, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                {layer.desc}
              </div>
            </div>
            {layer.metrics && layer.metrics.length ? (
              <div style={{ display: 'flex', gap: 10, flexShrink: 0 }}>
                {layer.metrics.slice(0, 3).map((m, mi) => (
                  <span
                    key={mi}
                    style={{
                      fontFamily: FONTS.mono,
                      fontSize: 15,
                      fontWeight: 600,
                      color: PALETTE.text2,
                      backgroundColor: PALETTE.subtle,
                      border: `1px solid ${PALETTE.border}`,
                      borderRadius: 10,
                      padding: '6px 12px',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {m}
                  </span>
                ))}
              </div>
            ) : null}
          </div>
        );
      })}

      {bypass && bpSp > 0.01 ? (
        <div
          style={{
            position: 'absolute',
            left: bpX + 18,
            top: (bpY1 + bpY2) / 2 - 26,
            width: Math.max(160, stageW - bpX - 36),
            padding: '10px 14px',
            borderRadius: 12,
            backgroundColor: PALETTE.card,
            border: `2px solid ${bpColor}55`,
            fontSize: 18,
            fontWeight: 700,
            color: bpColor,
            textAlign: 'center',
            opacity: bpSp,
            zIndex: 4,
            boxSizing: 'border-box',
          }}
        >
          {bypass.label}
        </div>
      ) : null}
    </WhiteboardStage>
  );
};

/* ============================================================================
   Card 8: MetricChartCard — Animated SVG Line / Bar Visualization + Callouts
   ============================================================================ */

export interface ChartSeriesSpec {
  name: string;
  tone: AccentTone;
  values: number[];
  startSec: number;
  drawDurSec?: number;
}

export interface ChartCalloutSpec {
  label: string;
  value: string;
  delta?: string;
  tone?: AccentTone;
  startSec: number;
  highlight?: [number, number];
}

export interface MetricChartCardProps {
  title: string;
  subtitle?: string;
  kpBadge?: string;
  mode: 'line' | 'bar';
  xLabels: string[];
  yUnit?: string;
  yMax?: number;
  series: ChartSeriesSpec[];
  threshold?: { value: number; label: string; tone?: AccentTone; startSec: number };
  callouts?: ChartCalloutSpec[];
}

function buildSmoothSvgPath(pts: Array<{ x: number; y: number }>): string {
  if (!pts.length) return '';
  if (pts.length === 1) return `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
  let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[i];
    const p1 = pts[i + 1];
    const mx = (p0.x + p1.x) / 2;
    d += ` C ${mx.toFixed(1)} ${p0.y.toFixed(1)}, ${mx.toFixed(1)} ${p1.y.toFixed(1)}, ${p1.x.toFixed(1)} ${p1.y.toFixed(1)}`;
  }
  return d;
}

export const MetricChartCard: React.FC<MetricChartCardProps> = ({
  title,
  subtitle,
  kpBadge,
  mode,
  xLabels,
  yUnit = '',
  yMax,
  series,
  threshold,
  callouts,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const sList = series.slice(0, 3);
  const cList = (callouts || []).slice(0, 4);
  const hasCallouts = cList.length > 0;

  const allVals = [
    ...sList.flatMap((s) => s.values),
    ...(threshold ? [threshold.value] : []),
  ];
  const rawMax = yMax ?? Math.max(1, ...allVals) * 1.15;
  const maxVal = rawMax <= 0 ? 100 : rawMax;

  const chartSvgW = hasCallouts ? 1080 : 1640;
  const chartSvgH = 560;
  const padL = 86;
  const padR = 44;
  const padT = 36;
  const padB = 64;
  const plotW = chartSvgW - padL - padR;
  const plotH = chartSvgH - padT - padB;
  const xCount = Math.max(2, xLabels.length);
  const yToPx = (v: number) => padT + plotH * (1 - Math.max(0, Math.min(1, v / maxVal)));
  const xLinePx = (i: number) => padL + (plotW * i) / Math.max(1, xCount - 1);

  const cardSp = springAt(frame, fps, 0.05, SNAPPY_SPRING);
  const cardSettled = cardSp >= 0.998;

  return (
    <WhiteboardStage title={title} subtitle={subtitle} kpBadge={kpBadge}>
      <div
        style={{
          width: '100%',
          height: '100%',
          padding: '20px 26px 24px',
          display: 'grid',
          gridTemplateColumns: hasCallouts ? 'minmax(0, 1.85fr) minmax(0, 1fr)' : '1fr',
          gap: 26,
          alignItems: 'center',
          boxSizing: 'border-box',
        }}
      >
        {/* Main Chart Card */}
        <div
          style={{
            backgroundColor: PALETTE.card,
            border: `2px solid ${PALETTE.border}`,
            borderRadius: 22,
            boxShadow: '0 8px 24px rgba(15, 23, 42, 0.06)',
            padding: '20px 24px',
            display: 'flex',
            flexDirection: 'column',
            gap: 12,
            opacity: interpolate(cardSp, [0, 1], [0.25, 1], CLAMP),
            transform: settledTransform(cardSettled, `translateY(${((1 - cardSp) * 16).toFixed(1)}px)`),
          }}
        >
          {/* Legend */}
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '0 10px' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 20 }}>
              {sList.map((s, si) => (
                <div key={si} style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span style={{ width: 14, height: 14, borderRadius: 4, backgroundColor: toneColor(s.tone) }} />
                  <span style={{ fontSize: 18, fontWeight: 700, color: PALETTE.text }}>{s.name}</span>
                </div>
              ))}
            </div>
            {yUnit ? (
              <span style={{ fontFamily: FONTS.mono, fontSize: 16, fontWeight: 600, color: PALETTE.muted }}>
                单位：{yUnit}
              </span>
            ) : null}
          </div>

          <svg width={chartSvgW} height={chartSvgH} viewBox={`0 0 ${chartSvgW} ${chartSvgH}`} style={{ width: '100%', height: 'auto' }}>
            {/* Horizontal grid lines & Y axis ticks */}
            {[0, 0.25, 0.5, 0.75, 1].map((frac, gi) => {
              const val = maxVal * frac;
              const y = yToPx(val);
              return (
                <g key={gi}>
                  <line
                    x1={padL}
                    y1={y}
                    x2={padL + plotW}
                    y2={y}
                    stroke={frac === 0 ? PALETTE.borderStrong : PALETTE.border}
                    strokeWidth={frac === 0 ? 2 : 1.5}
                    strokeDasharray={frac === 0 ? undefined : '6 6'}
                  />
                  <text
                    x={padL - 14}
                    y={y + 6}
                    textAnchor="end"
                    fill={PALETTE.muted}
                    fontSize={16}
                    fontFamily={FONTS.mono}
                    fontWeight={600}
                  >
                    {Number.isInteger(val) ? val : val.toFixed(1)}
                  </text>
                </g>
              );
            })}

            {/* Threshold Reference Line */}
            {threshold ? (() => {
              const tp = progSec(frame, fps, threshold.startSec, 0.5);
              if (tp <= 0.01) return null;
              const ty = yToPx(threshold.value);
              const tc = toneColor(threshold.tone ?? 'amber');
              return (
                <g opacity={tp}>
                  <line
                    x1={padL}
                    y1={ty}
                    x2={padL + plotW * tp}
                    y2={ty}
                    stroke={tc}
                    strokeWidth={2.5}
                    strokeDasharray="10 7"
                  />
                  <rect x={padL + plotW - 180} y={ty - 32} width={176} height={26} rx={7} fill={toneSoftBg(threshold.tone ?? 'amber')} stroke={tc} strokeWidth={1.2} />
                  <text x={padL + plotW - 92} y={ty - 14} textAnchor="middle" fill={tc} fontSize={15} fontWeight={700} fontFamily={FONTS.sans}>
                    {threshold.label}
                  </text>
                </g>
              );
            })() : null}

            {/* Line Mode */}
            {mode === 'line'
              ? sList.map((s, si) => {
                  const pts = s.values.slice(0, xCount).map((v, xi) => ({ x: xLinePx(xi), y: yToPx(v) }));
                  const d = buildSmoothSvgPath(pts);
                  const c = toneColor(s.tone);
                  const p = easeInOutSec(frame, fps, s.startSec, s.drawDurSec ?? 1.4);
                  if (p <= 0.005 || !d) return null;
                  const ev = evolvePath(p, d);
                  const pathLen = Math.max(1, getLength(d));
                  const lead = getPointAtLength(d, p * pathLen);
                  return (
                    <g key={si}>
                      <path
                        d={d}
                        fill="none"
                        stroke={c}
                        strokeWidth={4}
                        strokeLinecap="round"
                        strokeDasharray={ev.strokeDasharray}
                        strokeDashoffset={ev.strokeDashoffset}
                      />
                      {pts.map((pt, pi) => {
                        const ptFrac = pi / Math.max(1, pts.length - 1);
                        if (p < ptFrac) return null;
                        return (
                          <circle key={pi} cx={pt.x} cy={pt.y} r={5.5} fill="#FFFFFF" stroke={c} strokeWidth={3} />
                        );
                      })}
                      {p < 0.99 ? (
                        <circle cx={lead.x} cy={lead.y} r={7.5} fill={c} stroke="#FFFFFF" strokeWidth={2.5} />
                      ) : null}
                    </g>
                  );
                })
              : null}

            {/* Bar Mode */}
            {mode === 'bar'
              ? (() => {
                  const groupW = plotW / xCount;
                  const innerPad = groupW * 0.18;
                  const barW = Math.min(68, (groupW - innerPad * 2) / Math.max(1, sList.length) - 8);
                  return xLabels.map((_, xi) => {
                    const gx = padL + xi * groupW + groupW / 2;
                    const groupTotalW = sList.length * barW + (sList.length - 1) * 8;
                    return sList.map((s, si) => {
                      const rawV = s.values[xi] ?? 0;
                      const delay = s.startSec + xi * 0.14;
                      const sp = springAt(frame, fps, delay, SNAPPY_SPRING);
                      const curVal = countUpVal(frame, fps, delay, 0.6, 0, rawV);
                      const barH = Math.max(0, (yToPx(0) - yToPx(rawV)) * Math.max(0, sp));
                      const bx = gx - groupTotalW / 2 + si * (barW + 8);
                      const by = yToPx(0) - barH;
                      const c = toneColor(s.tone);
                      return (
                        <g key={`${xi}-${si}`}>
                          <rect x={bx} y={by} width={barW} height={barH} rx={8} fill={c} opacity={0.92} />
                          {sp > 0.25 ? (
                            <text
                              x={bx + barW / 2}
                              y={Math.max(padT + 14, by - 10)}
                              textAnchor="middle"
                              fill={c}
                              fontSize={16}
                              fontWeight={700}
                              fontFamily={FONTS.mono}
                            >
                              {Number.isInteger(rawV) ? Math.round(curVal) : curVal.toFixed(1)}
                              {yUnit}
                            </text>
                          ) : null}
                        </g>
                      );
                    });
                  });
                })()
              : null}

            {/* X Axis Labels */}
            {xLabels.map((lbl, xi) => {
              const x = mode === 'line' ? xLinePx(xi) : padL + (plotW / xCount) * (xi + 0.5);
              return (
                <text
                  key={xi}
                  x={x}
                  y={padT + plotH + 34}
                  textAnchor="middle"
                  fill={PALETTE.text2}
                  fontSize={17}
                  fontWeight={600}
                  fontFamily={FONTS.sans}
                >
                  {lbl}
                </text>
              );
            })}
          </svg>
        </div>

        {/* Right: Synchronized Key Metric Callouts */}
        {hasCallouts ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            {cList.map((mc, ci) => {
              const sp = springAt(frame, fps, mc.startSec, SNAPPY_SPRING);
              const settled = sp >= 0.998;
              const w = mc.highlight ? winWeight(frame, fps, mc.highlight[0], mc.highlight[1], 0.35) : 0;
              const c = toneColor(mc.tone ?? 'blue');
              return (
                <div
                  key={ci}
                  style={{
                    backgroundColor: mixColor(PALETTE.card, toneSoftBg(mc.tone ?? 'blue'), w),
                    border: `2px solid ${mixColor(PALETTE.border, c, 0.3 + 0.7 * w)}`,
                    borderLeft: `5px solid ${c}`,
                    borderRadius: 18,
                    padding: '18px 22px',
                    boxShadow: w > 0.1 ? '0 10px 24px rgba(37,99,235,0.12)' : '0 6px 18px rgba(15,23,42,0.05)',
                    opacity: interpolate(sp, [0, 1], [0, 1], CLAMP),
                    transform: settledTransform(settled, `translateX(${((1 - sp) * 18).toFixed(1)}px)`),
                  }}
                >
                  <div style={{ fontSize: 18, fontWeight: 600, color: PALETTE.muted }}>{mc.label}</div>
                  <div style={{ marginTop: 6, display: 'flex', alignItems: 'baseline', gap: 12 }}>
                    <span style={{ fontFamily: FONTS.mono, fontSize: 34, fontWeight: 800, color: c }}>
                      {mc.value}
                    </span>
                    {mc.delta ? (
                      <span
                        style={{
                          fontFamily: FONTS.mono,
                          fontSize: 16,
                          fontWeight: 700,
                          color: c,
                          backgroundColor: toneTint(mc.tone ?? 'blue'),
                          padding: '3px 10px',
                          borderRadius: 999,
                        }}
                      >
                        {mc.delta}
                      </span>
                    ) : null}
                  </div>
                </div>
              );
            })}
          </div>
        ) : null}
      </div>
    </WhiteboardStage>
  );
};
