import React, { useMemo, useRef } from 'react';

export interface ContextWindowStop {
  tokens: number;
  shortLabel: string;
  showOnRuler?: boolean;
}

export const CONTEXT_WINDOW_STOPS: ContextWindowStop[] = [
  { tokens: 32768, shortLabel: '32K', showOnRuler: true },
  { tokens: 65536, shortLabel: '64K' },
  { tokens: 98304, shortLabel: '96K' },
  { tokens: 131072, shortLabel: '128K', showOnRuler: true },
  { tokens: 163840, shortLabel: '160K' },
  { tokens: 204800, shortLabel: '200K' },
  { tokens: 262144, shortLabel: '256K', showOnRuler: true },
  { tokens: 327680, shortLabel: '320K' },
  { tokens: 409600, shortLabel: '400K' },
  { tokens: 524288, shortLabel: '512K', showOnRuler: true },
  { tokens: 655360, shortLabel: '640K' },
  { tokens: 786432, shortLabel: '768K' },
  { tokens: 917504, shortLabel: '896K' },
  { tokens: 1048576, shortLabel: '1M', showOnRuler: true },
];

export function formatContextWindowLabel(tokens: number): string {
  const exact = CONTEXT_WINDOW_STOPS.find((s) => s.tokens === tokens);
  if (exact) return exact.shortLabel;
  if (tokens >= 1048576) {
    const m = tokens / 1048576;
    return Number.isInteger(m) ? `${m}M` : `${m.toFixed(1)}M`;
  }
  return `${Math.round(tokens / 1024)}K`;
}

export function deriveSafeOutputCeiling(contextTokens: number): number {
  if (contextTokens >= 131072) return 131072;
  return Math.max(8192, Math.floor(contextTokens / 2));
}

function nearestStopIndex(tokens: number): number {
  let bestIdx = 3; // default 128K
  let bestDist = Infinity;
  for (let i = 0; i < CONTEXT_WINDOW_STOPS.length; i += 1) {
    const dist = Math.abs(CONTEXT_WINDOW_STOPS[i].tokens - tokens);
    if (dist < bestDist) {
      bestDist = dist;
      bestIdx = i;
    }
  }
  return bestIdx;
}

interface ContextWindowSliderProps {
  label?: string;
  value: number;
  onChange: (tokens: number) => void;
  compact?: boolean;
}

export function ContextWindowSlider({
  label = '模型上下文窗口（context_window）',
  value,
  onChange,
  compact = false,
}: ContextWindowSliderProps) {
  const trackRef = useRef<HTMLDivElement | null>(null);
  const maxIdx = CONTEXT_WINDOW_STOPS.length - 1;
  const activeIdx = useMemo(() => nearestStopIndex(value), [value]);
  const pct = maxIdx > 0 ? (activeIdx / maxIdx) * 100 : 0;
  const safeOut = deriveSafeOutputCeiling(value);

  function updateFromClientX(clientX: number) {
    const el = trackRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const idx = Math.round(ratio * maxIdx);
    const stop = CONTEXT_WINDOW_STOPS[idx];
    if (stop && stop.tokens !== value) {
      onChange(stop.tokens);
    }
  }

  function handlePointerDown(e: React.PointerEvent<HTMLDivElement>) {
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    updateFromClientX(e.clientX);
  }

  function handlePointerMove(e: React.PointerEvent<HTMLDivElement>) {
    if (!e.currentTarget.hasPointerCapture(e.pointerId)) return;
    updateFromClientX(e.clientX);
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    if (e.key === 'ArrowRight' || e.key === 'ArrowUp') {
      e.preventDefault();
      const next = Math.min(maxIdx, activeIdx + 1);
      onChange(CONTEXT_WINDOW_STOPS[next].tokens);
    } else if (e.key === 'ArrowLeft' || e.key === 'ArrowDown') {
      e.preventDefault();
      const prev = Math.max(0, activeIdx - 1);
      onChange(CONTEXT_WINDOW_STOPS[prev].tokens);
    } else if (e.key === 'Home') {
      e.preventDefault();
      onChange(CONTEXT_WINDOW_STOPS[0].tokens);
    } else if (e.key === 'End') {
      e.preventDefault();
      onChange(CONTEXT_WINDOW_STOPS[maxIdx].tokens);
    }
  }

  // Clamp thumb indicator cleanly inside pill ends so it looks identical to a recessed bar handle
  const thumbLeft = `clamp(8px, ${pct.toFixed(3)}%, calc(100% - 10px))`;

  return (
    <div className={`ctx-slider ${compact ? 'compact' : ''}`}>
      <div className="ctx-slider-head">
        <label className="field-label" style={{ marginBottom: 0 }}>
          {label}
        </label>
        <div className="ctx-slider-readout mono">
          <strong>{formatContextWindowLabel(value)}</strong>
          <span className="ctx-slider-sep">·</span>
          <span>{value.toLocaleString()} tokens</span>
        </div>
      </div>

      <div
        ref={trackRef}
        className="ctx-slider-track"
        role="slider"
        tabIndex={0}
        aria-label={label}
        aria-valuemin={CONTEXT_WINDOW_STOPS[0].tokens}
        aria-valuemax={CONTEXT_WINDOW_STOPS[maxIdx].tokens}
        aria-valuenow={value}
        aria-valuetext={`${formatContextWindowLabel(value)} (${value} tokens)`}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onKeyDown={handleKeyDown}
      >
        <div className="ctx-slider-fill" style={{ width: `${Math.max(2, pct)}%` }} />
        <div className="ctx-slider-thumb" style={{ left: thumbLeft }} />
      </div>

      <div className="ctx-slider-ruler" aria-hidden="false">
        {CONTEXT_WINDOW_STOPS.map((stop, idx) => {
          const isSelected = idx === activeIdx;
          return (
            <button
              key={stop.tokens}
              type="button"
              className={`ctx-slider-tick-btn ${isSelected ? 'active' : ''} ${stop.showOnRuler ? 'major' : 'minor'}`}
              title={`${stop.shortLabel} (${stop.tokens.toLocaleString()} tokens)`}
              onClick={() => onChange(stop.tokens)}
            >
              {stop.showOnRuler ? (
                <span className="ctx-slider-tick-label">{stop.shortLabel}</span>
              ) : (
                <span className="ctx-slider-tick-mark" />
              )}
            </button>
          );
        })}
      </div>

      {!compact && (
        <div className="card-sub" style={{ marginTop: 4 }}>
          自动联动 Stage 1 章节分块/排课预算，并将单次请求 <span className="mono">max_tokens</span> 安全封顶在{' '}
          <span className="mono">{formatContextWindowLabel(safeOut)}</span>（超厂商上限自动降档）。
        </div>
      )}
    </div>
  );
}
