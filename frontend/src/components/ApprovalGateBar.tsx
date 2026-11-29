import type { ReactNode } from 'react';
import { CheckCircle2, PauseCircle } from 'lucide-react';

export interface ApprovalGateBarProps {
  approved?: boolean;
  title: string;
  description: string;
  actions: ReactNode;
}

export function ApprovalGateBar({
  approved = false,
  title,
  description,
  actions,
}: ApprovalGateBarProps) {
  return (
    <div className={`gate-bar ${approved ? 'approved' : ''}`.trim()}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, minWidth: 260, flex: 1 }}>
        {approved ? (
          <CheckCircle2 size={20} color="#059669" style={{ marginTop: 2, flexShrink: 0 }} />
        ) : (
          <PauseCircle size={20} color="#D97706" style={{ marginTop: 2, flexShrink: 0 }} />
        )}
        <div>
          <div
            style={{
              fontWeight: 700,
              fontSize: 14,
              color: approved ? '#065F46' : '#92400E',
            }}
          >
            {title}
          </div>
          <div
            style={{
              fontSize: 12,
              color: approved ? '#047857' : '#B45309',
              marginTop: 2,
            }}
          >
            {description}
          </div>
        </div>
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        {actions}
      </div>
    </div>
  );
}
