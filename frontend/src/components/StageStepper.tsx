import { Check, Pause } from 'lucide-react';

export type StudioStageTab = 'stage2' | 'stage3a' | 'stage3b' | 'stage4';

export interface StageStepItem {
  key: StudioStageTab;
  num: string;
  title: string;
  subtitle: string;
  modelLabel?: string;
  status: 'done' | 'paused' | 'active' | 'pending';
}

export function StageStepper({
  steps,
  activeKey,
  onSelect,
}: {
  steps: StageStepItem[];
  activeKey: StudioStageTab;
  onSelect: (key: StudioStageTab) => void;
}) {
  return (
    <div className="stepper-bar" role="tablist" aria-label="课程生产阶段导航">
      {steps.map((st) => {
        const isSelected = st.key === activeKey;
        const tabClass = [
          'step-tab',
          isSelected ? 'active' : '',
          !isSelected && st.status === 'paused' ? 'paused' : '',
        ]
          .filter(Boolean)
          .join(' ');
        const circleClass = [
          'step-circle',
          st.status === 'done'
            ? 'done'
            : st.status === 'paused'
              ? 'paused'
              : isSelected
                ? 'active'
                : '',
        ]
          .filter(Boolean)
          .join(' ');

        return (
          <button
            key={st.key}
            type="button"
            role="tab"
            aria-selected={isSelected}
            className={tabClass}
            onClick={() => onSelect(st.key)}
          >
            <div className={circleClass}>
              {st.status === 'done' ? (
                <Check size={14} strokeWidth={2.6} />
              ) : st.status === 'paused' ? (
                <Pause size={13} strokeWidth={2.5} />
              ) : (
                st.num
              )}
            </div>
            <div style={{ minWidth: 0 }}>
              <div style={{ fontSize: 13, fontWeight: 700, color: 'var(--text-primary)' }}>
                {st.title}
              </div>
              <div
                style={{
                  fontSize: 11,
                  color:
                    st.status === 'paused'
                      ? '#B45309'
                      : st.status === 'done'
                        ? 'var(--accent-green)'
                        : 'var(--text-muted)',
                  marginTop: 1,
                }}
              >
                {st.subtitle}
              </div>
              {st.modelLabel && (
                <div
                  className="mono"
                  style={{
                    fontSize: 10.5,
                    color: 'var(--text-muted)',
                    marginTop: 2,
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                  title={st.modelLabel}
                >
                  {st.modelLabel}
                </div>
              )}
            </div>
          </button>
        );
      })}
    </div>
  );
}
