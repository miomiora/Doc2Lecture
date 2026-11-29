import type { ReactNode } from 'react';

export type BadgeTone = 'green' | 'blue' | 'amber' | 'gray' | 'red';

export interface BadgeProps {
  tone?: BadgeTone;
  children: ReactNode;
  className?: string;
}

export function Badge({ tone = 'gray', children, className = '' }: BadgeProps) {
  return <span className={`badge badge-${tone} ${className}`.trim()}>{children}</span>;
}

export function StatusDot({ ok = true }: { ok?: boolean }) {
  return <span className={`status-dot ${ok ? '' : 'warn'}`.trim()} />;
}
