import type { ReactNode } from 'react';

export interface TopbarProps {
  crumb?: ReactNode;
  title: ReactNode;
  actions?: ReactNode;
}

export function Topbar({ crumb, title, actions }: TopbarProps) {
  return (
    <header className="topbar">
      <div className="topbar-title-group">
        {crumb && <div className="topbar-crumb">{crumb}</div>}
        <h1 className="topbar-title">{title}</h1>
      </div>
      {actions && <div className="topbar-actions">{actions}</div>}
    </header>
  );
}
