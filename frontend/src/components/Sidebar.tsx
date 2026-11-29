import {
  CheckCircle2,
  Clapperboard,
  FolderKanban,
  ListChecks,
  Play,
  SlidersHorizontal,
} from 'lucide-react';
import type { EnvHealth, ProjectLessonSummary, ViewKey } from '../types';
import { Badge, StatusDot } from './Badge';

export interface SidebarProps {
  currentView: ViewKey;
  onNavigate: (view: ViewKey, opts?: { projectId?: string; lessonId?: string }) => void;
  activeProjectId: string | null;
  activeLessonId: string | null;
  lessons: ProjectLessonSummary[];
  env: EnvHealth | null;
}

const NAV_ITEMS: Array<{ key: ViewKey; label: string; icon: typeof FolderKanban }> = [
  { key: 'projects', label: '课程项目', icon: FolderKanban },
  { key: 'curriculum', label: '课程大纲审批', icon: ListChecks },
  { key: 'studio', label: '单课生产工坊', icon: Clapperboard },
  { key: 'settings', label: '画面与声音偏好', icon: SlidersHorizontal },
];

export function Sidebar({
  currentView,
  onNavigate,
  activeProjectId,
  activeLessonId,
  lessons,
  env,
}: SidebarProps) {
  const gpuComp = env?.components.find((c) => c.id === 'tts' || c.id === 'align');
  const allOk = env ? env.components.every((c) => c.ok) : true;

  return (
    <aside className="sidebar">
      <button
        type="button"
        className="brand"
        title="返回课程项目"
        onClick={() => onNavigate('projects')}
      >
        <div className="brand-icon">
          <Play size={17} fill="#FFFFFF" strokeWidth={0} />
        </div>
        <div>
          <div className="brand-name">Doc2Lecture</div>
          <div className="brand-sub">本地知识网课工坊</div>
        </div>
      </button>

      <div className="nav-label">工作流导航</div>
      <nav className="nav-list" aria-label="主导航">
        {NAV_ITEMS.map(({ key, label, icon: Icon }) => (
          <button
            key={key}
            type="button"
            className={`nav-item ${currentView === key ? 'active' : ''}`.trim()}
            onClick={() => onNavigate(key)}
          >
            <Icon size={16} strokeWidth={2} />
            <span>{label}</span>
          </button>
        ))}
      </nav>

      {activeProjectId && lessons.length > 0 && (
        <div className="sidebar-lessons">
          <div className="nav-label">当前项目课时（{lessons.length}）</div>
          <div className="lesson-mini-list">
            {lessons.map((les) => {
              const isSelected = currentView === 'studio' && activeLessonId === les.lesson_id;
              return (
                <button
                  key={les.lesson_id}
                  type="button"
                  className={`lesson-mini-btn ${isSelected ? 'active' : ''}`.trim()}
                  title={`${les.lesson_id} · ${les.lesson_title}`}
                  onClick={() =>
                    onNavigate('studio', { projectId: activeProjectId, lessonId: les.lesson_id })
                  }
                >
                  <span className="lesson-mini-title">
                    {les.lesson_id} · {les.lesson_title}
                  </span>
                  {les.is_delivered ? (
                    <CheckCircle2 size={14} color="#059669" style={{ flexShrink: 0 }} />
                  ) : (
                    <span style={{ fontSize: 10, color: 'var(--text-muted)', flexShrink: 0 }}>
                      {les.current_stage === 'pending' ? '待产' : '进行中'}
                    </span>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}

      <div className="engine-card">
        <div className="engine-card-top">
          <StatusDot ok={allOk} />
          <strong>{allOk ? '本地引擎就绪' : '部分依赖待检'}</strong>
          <Badge tone="green">零端口</Badge>
        </div>
        <div className="engine-meta" title={gpuComp?.detail || ''}>
          {gpuComp ? gpuComp.detail : env ? '本地进程直调就绪' : 'GPU 检测中…'}
        </div>
        <div className="engine-meta">字体：Noto Sans SC</div>
        <div className="engine-foot">跑完自动释放显存与浏览器</div>
      </div>
    </aside>
  );
}
