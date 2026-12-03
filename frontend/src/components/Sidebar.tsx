import {
  CheckCircle2,
  Clapperboard,
  FolderKanban,
  Layers,
  ListChecks,
  Play,
  SlidersHorizontal,
} from 'lucide-react';
import type { EnvHealth, ProjectLessonSummary, ProjectSummary, ViewKey } from '../types';
import { Badge, StatusDot } from './Badge';

export interface SidebarProps {
  currentView: ViewKey;
  onNavigate: (view: ViewKey, opts?: { projectId?: string; lessonId?: string }) => void;
  projects: ProjectSummary[];
  activeProjectId: string | null;
  activeLessonId: string | null;
  onSelectProject: (projectId: string | null) => void;
  lessons: ProjectLessonSummary[];
  env: EnvHealth | null;
  activeJobCount?: number;
  queuedJobCount?: number;
  resumableBatchCount?: number;
  taskCenterOpen?: boolean;
  onToggleTaskCenter?: () => void;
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
  projects,
  activeProjectId,
  activeLessonId,
  onSelectProject,
  lessons,
  env,
  activeJobCount = 0,
  queuedJobCount = 0,
  resumableBatchCount = 0,
  taskCenterOpen = false,
  onToggleTaskCenter,
}: SidebarProps) {
  const ttsComp = env?.components.find((c) => c.id === 'tts' || c.id === 'qwen3-tts');
  const asrComp = env?.components.find((c) => c.id === 'asr' || c.id === 'qwen3-asr+aligner');
  const allOk = env ? env.components.every((c) => c.ok) : true;
  const usesOnlineAudio = Boolean(
    env?.audio_mode &&
      (env.audio_mode.tts_provider !== 'local' ||
        (env.audio_mode.asr_provider !== 'local' && env.audio_mode.asr_provider !== 'disabled')),
  );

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

      <div className="sidebar-lessons">
        <div className="nav-label" style={{ marginBottom: 6 }}>
          当前工作项目
        </div>
        {projects.length > 0 ? (
          <select
            className="select"
            aria-label="选择或切换当前工作项目"
            style={{
              width: '100%',
              fontSize: 12,
              padding: '6px 8px',
              marginBottom: 10,
              fontWeight: activeProjectId ? 600 : 400,
              color: activeProjectId ? 'var(--text-primary)' : 'var(--text-muted)',
            }}
            value={activeProjectId || ''}
            onChange={(e) => {
              const nextPid = e.target.value || null;
              onSelectProject(nextPid);
            }}
          >
            <option value="">-- 请选择课程项目（共 {projects.length} 个）--</option>
            {projects.map((p) => (
              <option key={p.project_id} value={p.project_id}>
                {p.course_title || p.project_id}
              </option>
            ))}
          </select>
        ) : (
          <div
            style={{
              padding: '8px 10px',
              borderRadius: 8,
              background: 'var(--bg-subtle)',
              fontSize: 11,
              color: 'var(--text-muted)',
              lineHeight: 1.5,
            }}
          >
            暂无课程项目，请在「课程项目」导入资料建课。
          </div>
        )}

        {activeProjectId ? (
          <>
            <div className="nav-label">课时列表（{lessons.length}）</div>
            {lessons.length > 0 ? (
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
            ) : (
              <div style={{ fontSize: 11, color: 'var(--text-muted)', padding: '6px 4px' }}>
                尚未规划课时，请先运行 Stage 1
              </div>
            )}
          </>
        ) : projects.length > 0 ? (
          <div style={{ fontSize: 11, color: 'var(--text-muted)', padding: '2px 4px', lineHeight: 1.5 }}>
            在上方下拉框选定项目后，此处将显示该项目的课时列表。
          </div>
        ) : null}
      </div>

      {onToggleTaskCenter && (
        <button
          type="button"
          className={`nav-item ${taskCenterOpen ? 'active' : ''}`.trim()}
          style={{
            marginBottom: 8,
            justifyContent: 'space-between',
            border: '1px solid var(--border-subtle)',
            background: activeJobCount > 0 ? 'var(--bg-highlight)' : undefined,
          }}
          onClick={onToggleTaskCenter}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <Layers size={15} />
            <span>任务队列中心</span>
          </span>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            {activeJobCount > 0 && <Badge tone="blue">{activeJobCount} 运行</Badge>}
            {queuedJobCount > 0 && <Badge tone="amber">{queuedJobCount} 排队</Badge>}
            {activeJobCount === 0 && queuedJobCount === 0 && resumableBatchCount > 0 && (
              <Badge tone="amber">{resumableBatchCount} 待续</Badge>
            )}
          </span>
        </button>
      )}

      <div className="engine-card">
        <div className="engine-card-top">
          <StatusDot ok={allOk} />
          <strong>{allOk ? '运行时就绪' : '部分依赖待检'}</strong>
          <Badge tone={usesOnlineAudio ? 'blue' : 'green'}>
            {usesOnlineAudio ? '本地+线上' : '零端口'}
          </Badge>
        </div>
        <div className="engine-meta" title={ttsComp?.detail || ''}>
          {ttsComp ? `TTS：${ttsComp.detail}` : env ? '进程直调就绪' : '引擎检测中…'}
        </div>
        {asrComp && (
          <div className="engine-meta" title={asrComp.detail}>
            ASR：{asrComp.detail}
          </div>
        )}
        <div className="engine-foot">
          {usesOnlineAudio ? '云端语音免显存 · 渲染本地直出' : '跑完自动释放显存与浏览器'}
        </div>
      </div>
    </aside>
  );
}
