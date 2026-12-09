import { useEffect, useRef, useState } from 'react';
import {
  Activity,
  ArrowUp,
  BarChart3,
  Check,
  ClipboardPaste,
  Download,
  FileText,
  FolderPlus,
  Pause,
  Play,
  Plus,
  Trash2,
  UploadCloud,
  Zap,
} from 'lucide-react';
import { apiRequest, formatDurationMs, inferProjectId } from '../api/client';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  Modal,
  ProgressBar,
  ProjectAuditModal,
  ProjectExportModal,
  SegmentedControl,
  Topbar,
  useToast,
} from '../components';
import type {
  EnvHealth,
  ExecutionMode,
  JobRecord,
  ProjectSummary,
  SettingsResponse,
  StoryboardMode,
  ViewKey,
} from '../types';

interface BasketItem {
  id: string;
  kind: 'file' | 'text';
  file?: File;
  name: string;
  docType: 'pdf' | 'text';
  startPage: string;
  endPage: string;
  content?: string;
}

export interface ProjectsViewProps {
  projects: ProjectSummary[];
  env: EnvHealth | null;
  onRefreshProjects: () => Promise<void>;
  onRefreshEnv: (pingLlm?: boolean) => Promise<EnvHealth | null | void>;
  onNavigate: (view: ViewKey, opts?: { projectId?: string; lessonId?: string }) => void;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
  onResumeBatch?: (projectId: string) => void;
  onProjectDeleted: (projectId: string) => void;
}

export function ProjectsView({
  projects,
  env,
  onRefreshProjects,
  onRefreshEnv,
  onNavigate,
  onTrackJob,
  onResumeBatch,
  onProjectDeleted,
}: ProjectsViewProps) {
  const { toast } = useToast();
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [items, setItems] = useState<BasketItem[]>([]);
  const [projectId, setProjectId] = useState('');
  const [executionMode, setExecutionMode] = useState<ExecutionMode>('semi_auto');
  const [storyboardMode, setStoryboardMode] = useState<StoryboardMode>('fast');
  const [autoRunStage1, setAutoRunStage1] = useState(true);
  const [dragOver, setDragOver] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [checkingEnv, setCheckingEnv] = useState(false);

  const [pasteModalOpen, setPasteModalOpen] = useState(false);
  const [pasteTitle, setPasteTitle] = useState('');
  const [pasteContent, setPasteContent] = useState('');
  const [deleteTarget, setDeleteTarget] = useState<ProjectSummary | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [auditProjectId, setAuditProjectId] = useState<string | null>(null);
  const [exportProjectId, setExportProjectId] = useState<string | null>(null);

  useEffect(() => {
    void onRefreshProjects();
    // Sync default storyboard mode for new projects from saved global Settings
    void (async () => {
      try {
        const s = await apiRequest<SettingsResponse>('/api/settings');
        const defMode = s.config.pipeline?.storyboard_mode;
        if (defMode === 'fast' || defMode === 'pro') {
          setStoryboardMode(defMode);
        }
      } catch {
        // keep fallback if settings cannot be fetched
      }
    })();
  }, [onRefreshProjects]);

  function addFiles(fileList: FileList | File[]) {
    const allowed = ['.pdf', '.txt', '.md', '.markdown', '.rst'];
    const next: BasketItem[] = [];
    for (const file of Array.from(fileList)) {
      const lower = file.name.toLowerCase();
      const matched = allowed.find((ext) => lower.endsWith(ext));
      if (!matched) {
        toast(`已忽略不支持的格式：${file.name}（仅支持 PDF / TXT / MD）`, 'error');
        continue;
      }
      next.push({
        id: `${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
        kind: 'file',
        file,
        name: file.name,
        docType: matched === '.pdf' ? 'pdf' : 'text',
        startPage: '',
        endPage: '',
      });
    }
    if (!next.length) return;
    setItems((prev) => [...prev, ...next]);
    setProjectId((cur) => cur || inferProjectId(next[0].name));
  }

  function handleAddPastedText() {
    const trimmed = pasteContent.trim();
    if (!trimmed) {
      toast('请输入文本内容', 'error');
      return;
    }
    const title = pasteTitle.trim() || `note_${items.length + 1}`;
    const displayName = title.endsWith('.md') || title.endsWith('.txt') ? title : `${title}.md`;
    setItems((prev) => [
      ...prev,
      {
        id: `${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
        kind: 'text',
        name: displayName,
        docType: 'text',
        startPage: '',
        endPage: '',
        content: trimmed,
      },
    ]);
    setProjectId((cur) => cur || inferProjectId(title));
    setPasteTitle('');
    setPasteContent('');
    setPasteModalOpen(false);
    toast(`已添加纯文本资料：${displayName}`, 'success');
  }

  function moveItemUp(idx: number) {
    if (idx <= 0) return;
    setItems((prev) => {
      const copy = [...prev];
      [copy[idx - 1], copy[idx]] = [copy[idx], copy[idx - 1]];
      return copy;
    });
  }

  function removeItem(idx: number) {
    setItems((prev) => prev.filter((_, i) => i !== idx));
  }

  function updateSlice(idx: number, field: 'startPage' | 'endPage', value: string) {
    setItems((prev) =>
      prev.map((item, i) => (i === idx ? { ...item, [field]: value } : item)),
    );
  }

  async function handleCreateProject() {
    if (!items.length) {
      toast('请先添加至少 1 份 PDF / TXT / MD 或粘贴文本', 'error');
      return;
    }
    const pid = (projectId.trim() || inferProjectId(items[0].name)).trim();
    setSubmitting(true);
    try {
      const fd = new FormData();
      fd.append('project_id', pid);
      fd.append('execution_mode', executionMode);
      fd.append('storyboard_mode', storyboardMode);
      const fileSpecs: Array<{ start_page: number | null; end_page: number | null }> = [];
      const pastedTexts: Array<{ title: string; content: string }> = [];

      for (const item of items) {
        if (item.kind === 'file' && item.file) {
          fd.append('files', item.file, item.name);
          fileSpecs.push({
            start_page: item.startPage ? Number(item.startPage) : null,
            end_page: item.endPage ? Number(item.endPage) : null,
          });
        } else if (item.kind === 'text' && item.content) {
          pastedTexts.push({ title: item.name, content: item.content });
        }
      }
      fd.append('file_specs_json', JSON.stringify(fileSpecs));
      fd.append('pasted_texts_json', JSON.stringify(pastedTexts));

      const res = await apiRequest<{ project: ProjectSummary }>('/api/projects', {
        method: 'POST',
        body: fd,
      });
      toast(
        `项目 ${res.project.project_id} 创建成功（共解析 ${res.project.total_pages} 页）`,
        'success',
      );
      setItems([]);
      setProjectId('');
      await onRefreshProjects();

      if (autoRunStage1) {
        const job = await apiRequest<JobRecord>(
          `/api/projects/${encodeURIComponent(res.project.project_id)}/stage1/run`,
          {
            method: 'POST',
            body: JSON.stringify({
              force: false,
              auto_produce: executionMode === 'auto',
            }),
          },
        );
        onTrackJob(job, () => {
          void onRefreshProjects();
        });
      }
      onNavigate('curriculum', { projectId: res.project.project_id });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setSubmitting(false);
    }
  }

  async function handleConfirmDelete() {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await apiRequest(`/api/projects/${encodeURIComponent(deleteTarget.project_id)}`, {
        method: 'DELETE',
      });
      const deletedId = deleteTarget.project_id;
      setDeleteTarget(null);
      toast(`已永久删除课程项目：${deletedId}`, 'success');
      onProjectDeleted(deletedId);
      await onRefreshProjects();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setDeleting(false);
    }
  }

  async function handleDownloadMissingModels() {
    try {
      const job = await apiRequest<JobRecord>('/api/env/download-models', {
        method: 'POST',
        body: JSON.stringify({ models: env?.missing_models || [] }),
      });
      toast('已启动 Qwen3 本地模型下载任务，进度见顶部状态栏', 'info');
      onTrackJob(job, () => {
        void onRefreshEnv(false);
      });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  const runtimeLabelMap: Record<string, string> = {
    ffmpeg: 'FFmpeg',
    playwright: 'Playwright 浏览器',
    fonts: '开源字体',
    remotion: 'Remotion 动效引擎',
  };

  async function handleInstallMissingRuntime() {
    try {
      const job = await apiRequest<JobRecord>('/api/env/install-runtime', {
        method: 'POST',
        body: JSON.stringify({ components: env?.missing_runtime_components || [] }),
      });
      toast('已启动基础运行组件一键安装任务，进度见顶部状态栏', 'info');
      onTrackJob(job, () => {
        void onRefreshEnv(false);
      });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  async function handleEnvCheck() {
    setCheckingEnv(true);
    try {
      await onRefreshEnv(true);
      toast('已完成本地零端口环境与 LLM 连通性体检', 'success');
    } finally {
      setCheckingEnv(false);
    }
  }

  return (
    <>
      <Topbar
        title="课程项目"
        crumb="管理多份 PDF / 纯文本资料导入、页码切片与各课视频生产进度"
        actions={
          <>
            <Button
              loading={checkingEnv}
              icon={<Activity size={15} />}
              onClick={handleEnvCheck}
            >
              环境体检
            </Button>
            <Button
              variant="primary"
              icon={<Plus size={15} />}
              onClick={() => fileInputRef.current?.click()}
            >
              导入资料建课
            </Button>
          </>
        }
      />

      <main className="content-scroll">
        {/* Multi-Source Basket Card */}
        <Card style={{ marginBottom: 24 }}>
          <CardHeader
            title="新建课程：多资料导入篮（支持多个 PDF 组合 + 纯文本 .txt / .md + 粘贴文本）"
            subtitle="按顺序合并解析；每份 PDF 均可单独设置起止页码切片，零端口直接本地入库"
            right={
              <SegmentedControl<ExecutionMode>
                ariaLabel="默认执行节奏"
                value={executionMode}
                onChange={setExecutionMode}
                options={[
                  {
                    value: 'auto',
                    label: (
                      <>
                        <Zap size={12} /> 全自动直出
                      </>
                    ),
                  },
                  {
                    value: 'semi_auto',
                    tone: 'amber',
                    label: (
                      <>
                        <Pause size={12} /> 半自动步进
                      </>
                    ),
                  },
                ]}
              />
            }
          />

          <div className="basket-layout">
            {/* Left Dropzone */}
            <div
              className={`dropzone ${dragOver ? 'dragover' : ''}`.trim()}
              onDragOver={(e) => {
                e.preventDefault();
                setDragOver(true);
              }}
              onDragLeave={() => setDragOver(false)}
              onDrop={(e) => {
                e.preventDefault();
                setDragOver(false);
                if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files);
              }}
            >
              <UploadCloud size={28} color="#2563EB" strokeWidth={1.8} />
              <div style={{ fontWeight: 700, fontSize: 15 }}>拖入多份教材文件到此区域</div>
              <div className="format-chips">
                <Badge tone="blue">.pdf（可多份）</Badge>
                <Badge tone="green">.txt</Badge>
                <Badge tone="green">.md</Badge>
              </div>
              <div style={{ display: 'flex', gap: 8, marginTop: 4 }}>
                <Button
                  variant="primary"
                  size="sm"
                  icon={<FolderPlus size={14} />}
                  onClick={() => fileInputRef.current?.click()}
                >
                  选择多个文件
                </Button>
                <Button
                  size="sm"
                  icon={<ClipboardPaste size={14} />}
                  onClick={() => setPasteModalOpen(true)}
                >
                  直接粘贴文本
                </Button>
              </div>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept=".pdf,.txt,.md,.markdown,.rst"
                style={{ display: 'none' }}
                onChange={(e) => {
                  if (e.target.files?.length) addFiles(e.target.files);
                  e.target.value = '';
                }}
              />
            </div>

            {/* Right Basket Queue & Controls */}
            <div>
              <div className="basket-list">
                {items.length === 0 ? (
                  <div
                    className="para-card"
                    style={{ textAlign: 'center', color: 'var(--text-muted)', padding: '34px 16px' }}
                  >
                    素材篮为空：请从左侧拖入多个 <strong>PDF / .txt / .md</strong> 文件，或点击「直接粘贴文本」
                  </div>
                ) : (
                  items.map((item, idx) => (
                    <div className="basket-row" key={item.id}>
                      <Badge tone={item.docType === 'pdf' ? 'blue' : 'green'}>
                        {item.docType === 'pdf' ? 'PDF' : 'TXT'}
                      </Badge>
                      <span className="basket-row-name" title={item.name}>
                        {String(idx + 1).padStart(2, '0')} · {item.name}
                      </span>
                      {item.docType === 'pdf' ? (
                        <div className="slice-inputs">
                          <span>切片</span>
                          <input
                            type="number"
                            min={1}
                            placeholder="起始"
                            value={item.startPage}
                            onChange={(e) => updateSlice(idx, 'startPage', e.target.value)}
                          />
                          <span>~</span>
                          <input
                            type="number"
                            min={1}
                            placeholder="结束"
                            value={item.endPage}
                            onChange={(e) => updateSlice(idx, 'endPage', e.target.value)}
                          />
                        </div>
                      ) : (
                        <span className="card-sub">纯文本 · 自动按标题分页</span>
                      )}
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={idx === 0}
                        title="上移"
                        onClick={() => moveItemUp(idx)}
                      >
                        <ArrowUp size={13} />
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        title="移除"
                        onClick={() => removeItem(idx)}
                      >
                        <Trash2 size={13} />
                      </Button>
                    </div>
                  ))
                )}
              </div>

              <div className="basket-actions">
                <input
                  className="input mono"
                  style={{ width: 220 }}
                  placeholder="项目 ID（如 react_hooks_ch1）"
                  value={projectId}
                  onChange={(e) => setProjectId(e.target.value)}
                />
                <SegmentedControl<StoryboardMode>
                  ariaLabel="视觉分镜模式"
                  value={storyboardMode}
                  onChange={setStoryboardMode}
                  options={[
                    { value: 'fast', label: 'Fast 极速' },
                    { value: 'pro', label: 'Pro 动效' },
                  ]}
                />
                <label
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    fontSize: 12,
                    color: 'var(--text-secondary)',
                    cursor: 'pointer',
                  }}
                >
                  <input
                    type="checkbox"
                    checked={autoRunStage1}
                    onChange={(e) => setAutoRunStage1(e.target.checked)}
                  />
                  {executionMode === 'auto'
                    ? '入库后全自动运行（Stage 1 → 自动放行 → 逐课出片 MP4）'
                    : '入库后运行 Stage 1 规划（完成后停在人工大纲审批闸门）'}
                </label>
                <div style={{ flex: 1 }} />
                <Button
                  variant="primary"
                  loading={submitting}
                  disabled={!items.length}
                  onClick={handleCreateProject}
                >
                  {executionMode === 'auto' && autoRunStage1
                    ? '⚡ 合并解析并全自动出片 →'
                    : '合并解析并开始规划 →'}
                </Button>
              </div>
            </div>
          </div>
        </Card>

        {/* Existing Projects Grid */}
        <div style={{ fontSize: 15, fontWeight: 700, marginBottom: 14 }}>
          进行中的课程项目（{projects.length}）
        </div>
        <div className="grid-2" style={{ marginBottom: 24 }}>
          {projects.length === 0 ? (
            <Card>
              <div className="card-sub">暂无已创建的课程项目，请在上方导入资料开始第一门课程。</div>
            </Card>
          ) : (
            projects.map((p) => {
              const pct =
                p.lesson_count > 0
                  ? Math.round((p.delivered_count / p.lesson_count) * 100)
                  : p.curriculum_approved
                    ? 25
                    : 15;
              const isAllDone = p.lesson_count > 0 && p.delivered_count === p.lesson_count;
              const srcDesc = (p.source_files || [])
                .map((s) => `${s.filename}(${s.page_count || '?'}页)`)
                .slice(0, 3)
                .join(' + ');

              const isProjectRunning = Boolean(
                p.active_job &&
                  (p.active_job.status === 'RUNNING' ||
                    p.active_job.status === 'PENDING' ||
                    p.active_job.status === 'WAITING_QUOTA'),
              );
              const activeLessonJobs = p.active_lesson_jobs || [];
              const queuedProjectJobs = p.queued_jobs || [];
              const bq = p.batch_queue || null;
              const bqFailedCount = bq ? Object.keys(bq.failed_lessons || {}).length : 0;
              const bqDoneCount = bq
                ? (bq.completed_lessons?.length || 0) + (bq.skipped_lessons?.length || 0)
                : 0;
              const hasResumableBatch = Boolean(
                !isProjectRunning &&
                  bq &&
                  bq.status !== 'COMPLETED' &&
                  bq.lesson_ids.length > bqDoneCount,
              );
              const liveLessonId =
                p.active_job?.active_lesson_id || bq?.current_lesson_id || '';

              return (
                <Card key={p.project_id}>
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 8,
                      marginBottom: 10,
                      flexWrap: 'wrap',
                    }}
                  >
                    <div style={{ fontSize: 16, fontWeight: 700 }}>{p.course_title}</div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                      {isProjectRunning && p.active_job ? (
                        <Badge tone={p.active_job.status === 'WAITING_QUOTA' ? 'amber' : 'blue'}>
                          {p.active_job.status === 'WAITING_QUOTA'
                            ? '⏸ 额度冷却等待中'
                            : p.active_job.stage === 'stage1'
                              ? '⏳ Stage 1 运行中'
                              : liveLessonId
                                ? `⏳ 批量出片中 · ${liveLessonId}`
                                : `⏳ ${p.active_job.title}`}
                        </Badge>
                      ) : hasResumableBatch && bq ? (
                        <Badge tone="amber">📦 批量队列：{bq.status}</Badge>
                      ) : isAllDone ? (
                        <Badge tone="green">✓ 全部 {p.lesson_count} 课已出片</Badge>
                      ) : p.lesson_count > 0 && !p.curriculum_approved ? (
                        <Badge tone="amber">待人工审批大纲</Badge>
                      ) : p.lesson_count > 0 ? (
                        <Badge tone="green">
                          ✓ 已出片 {p.delivered_count} / {p.lesson_count} 课
                        </Badge>
                      ) : (
                        <Badge tone="gray">已解析 · 待规划 Stage 1</Badge>
                      )}
                      {activeLessonJobs.length > 0 && (
                        <Badge tone="green">
                          🎨 单课并行中 ({activeLessonJobs[0].lesson_id || activeLessonJobs.length})
                        </Badge>
                      )}
                      {queuedProjectJobs.length > 0 && (
                        <Badge tone="amber">🕒 排队 {queuedProjectJobs.length}</Badge>
                      )}
                    </div>
                  </div>

                  <div className="card-sub" style={{ marginBottom: 12, display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    <Badge tone={p.execution_mode === 'auto' ? 'blue' : 'amber'}>
                      {p.execution_mode === 'auto' ? '⚡ 全自动' : '⏸ 半自动'}
                    </Badge>
                    <span className="mono">{p.project_id}</span> · 共 {p.total_pages} 页 ·{' '}
                    {srcDesc || '单资料'}
                  </div>

                  <div style={{ marginBottom: 14 }}>
                    <ProgressBar
                      percent={pct}
                      tone={isAllDone ? 'green' : p.curriculum_approved ? 'blue' : 'amber'}
                    />
                  </div>

                  {isProjectRunning && p.active_job && (
                    <div
                      className="para-card"
                      style={{
                        marginBottom: 10,
                        padding: '8px 12px',
                        background: p.active_job.status === 'WAITING_QUOTA' ? '#FFFBEB' : '#EFF6FF',
                        borderColor: p.active_job.status === 'WAITING_QUOTA' ? '#FCD34D' : '#BFDBFE',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div className="mono" style={{ fontSize: 11, color: 'var(--text-secondary)', minWidth: 0, flex: 1 }}>
                        {p.active_job.message || p.active_job.title}
                      </div>
                      {liveLessonId && (
                        <Button
                          size="sm"
                          variant="primary"
                          onClick={() =>
                            onNavigate('studio', { projectId: p.project_id, lessonId: liveLessonId })
                          }
                        >
                          查看 {liveLessonId} →
                        </Button>
                      )}
                    </div>
                  )}

                  {hasResumableBatch && bq && (
                    <div
                      className="para-card"
                      style={{
                        marginBottom: 10,
                        padding: '8px 12px',
                        background: '#FFFBEB',
                        borderColor: '#FCD34D',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div style={{ fontSize: 12, fontWeight: 700, color: '#92400E' }}>
                          📦 批量队列未完成（{bq.status}）
                        </div>
                        <div className="mono" style={{ fontSize: 11, color: '#78350F' }}>
                          已处理 {bqDoneCount}/{bq.lesson_ids.length} 课 · 剩余{' '}
                          {bq.lesson_ids.length - bqDoneCount} 课
                          {bqFailedCount > 0 ? `（含 ${bqFailedCount} 节失败待重试）` : ''}
                        </div>
                      </div>
                      {onResumeBatch && (
                        <Button
                          size="sm"
                          variant="primary"
                          icon={<Play size={12} />}
                          onClick={() => onResumeBatch(p.project_id)}
                        >
                          断点续跑批量
                        </Button>
                      )}
                    </div>
                  )}

                  {p.lessons.slice(0, 2).map((l) => (
                    <div
                      key={l.lesson_id}
                      className="basket-row"
                      style={{ marginBottom: 6, cursor: 'pointer' }}
                      onClick={() =>
                        onNavigate('studio', { projectId: p.project_id, lessonId: l.lesson_id })
                      }
                    >
                      <FileText size={14} color="#64748B" />
                      <span className="basket-row-name">
                        {l.lesson_id} · {l.lesson_title}
                      </span>
                      {l.is_delivered ? (
                        <Badge tone="green">
                          ✓ {formatDurationMs(l.actual_duration_ms)} 已交付
                        </Badge>
                      ) : (
                        <Badge tone="gray">{l.current_stage}</Badge>
                      )}
                    </div>
                  ))}

                  <div style={{ display: 'flex', gap: 10, marginTop: 14, alignItems: 'center' }}>
                    <Button
                      size="sm"
                      onClick={() => onNavigate('curriculum', { projectId: p.project_id })}
                    >
                      课程大纲审批
                    </Button>
                    {p.lessons.length > 0 && (
                      <Button
                        size="sm"
                        variant="primary"
                        onClick={() =>
                          onNavigate('studio', {
                            projectId: p.project_id,
                            lessonId: p.lessons[0].lesson_id,
                          })
                        }
                      >
                        进入单课工坊 →
                      </Button>
                    )}
                    {p.delivered_count > 0 && (
                      <Button
                        size="sm"
                        icon={<Download size={13} />}
                        onClick={() => setExportProjectId(p.project_id)}
                        title="一键导出全部已交付成片至 production/ 并生成审计清单 JSON"
                      >
                        导出成片 ({p.delivered_count})
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant="ghost"
                      icon={<BarChart3 size={13} />}
                      onClick={() => setAuditProjectId(p.project_id)}
                      title="查看该项目模型指纹与 Token 消耗账单"
                    >
                      模型/Token
                    </Button>
                    <div style={{ flex: 1 }} />
                    <Button
                      size="sm"
                      variant="ghost"
                      title="删除此课程项目"
                      disabled={Boolean(
                        isProjectRunning ||
                          activeLessonJobs.length > 0 ||
                          queuedProjectJobs.length > 0,
                      )}
                      icon={<Trash2 size={13} color="#DC2626" />}
                      onClick={() => setDeleteTarget(p)}
                    >
                      <span style={{ color: '#DC2626' }}>删除</span>
                    </Button>
                  </div>
                </Card>
              );
            })
          )}
        </div>

        {/* Zero-Port Runtime Health Strip */}
        <Card>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 10,
              marginBottom: 10,
              flexWrap: 'wrap',
            }}
          >
            <div style={{ fontSize: 13, fontWeight: 700 }}>
              运行时组件状态（支持本地 GPU 与线上 TTS/ASR 混编，按需加载）
            </div>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
              {env?.missing_runtime_components && env.missing_runtime_components.length > 0 && (
                <Button
                  size="sm"
                  variant="primary"
                  icon={<Download size={13} />}
                  onClick={() => void handleInstallMissingRuntime()}
                >
                  一键安装缺失组件（
                  {env.missing_runtime_components
                    .map((c) => runtimeLabelMap[c] || c)
                    .join(' / ')}
                  ）
                </Button>
              )}
              {env?.missing_models && env.missing_models.length > 0 && (
                <Button
                  size="sm"
                  variant="primary"
                  icon={<Download size={13} />}
                  onClick={() => void handleDownloadMissingModels()}
                >
                  一键下载缺失模型（{env.missing_models.join(' / ')}）
                </Button>
              )}
            </div>
          </div>
          <div className="env-pills">
            {env ? (
              env.components.map((c) => (
                <div
                  key={c.id}
                  className={`env-pill ${c.ok ? '' : 'warn'}`.trim()}
                  title={c.detail}
                >
                  {c.ok ? <Check size={13} /> : '⚠'} {c.id}
                </div>
              ))
            ) : (
              <span className="card-sub">正在检测本地运行时组件…</span>
            )}
          </div>
        </Card>
      </main>

      {/* Paste Plain Text Modal */}
      <Modal
        open={pasteModalOpen}
        onClose={() => setPasteModalOpen(false)}
        title="直接粘贴纯文本 / Markdown 讲义"
        subtitle="内容将作为一份独立资料入库，并按标题结构自动分页"
        maxWidth={680}
        footer={
          <>
            <Button onClick={() => setPasteModalOpen(false)}>取消</Button>
            <Button variant="primary" onClick={handleAddPastedText}>
              添加到素材篮
            </Button>
          </>
        }
      >
        <div style={{ marginBottom: 14 }}>
          <label className="field-label">资料标题（将自动保存为 .md 文件）</label>
          <input
            className="input"
            placeholder="例如：个人补充笔记_Hooks避坑"
            value={pasteTitle}
            onChange={(e) => setPasteTitle(e.target.value)}
          />
        </div>
        <div>
          <label className="field-label">纯文本 / Markdown 正文</label>
          <textarea
            className="textarea"
            rows={11}
            placeholder="# 第一节 核心概念&#10;粘贴您的文档、笔记、博客或教材摘录..."
            value={pasteContent}
            onChange={(e) => setPasteContent(e.target.value)}
          />
        </div>
      </Modal>
      {/* Delete Project Confirmation Modal */}
      <Modal
        open={Boolean(deleteTarget)}
        onClose={() => {
          if (!deleting) setDeleteTarget(null);
        }}
        title="确认删除课程项目"
        subtitle="该操作将永久删除磁盘上的项目目录及全部产物，不可恢复"
        maxWidth={500}
        footer={
          <>
            <Button disabled={deleting} onClick={() => setDeleteTarget(null)}>
              取消
            </Button>
            <Button
              variant="danger"
              loading={deleting}
              icon={<Trash2 size={14} />}
              onClick={() => void handleConfirmDelete()}
            >
              确认永久删除
            </Button>
          </>
        }
      >
        {deleteTarget && (
          <div style={{ fontSize: 13, lineHeight: 1.7, color: 'var(--text-primary)' }}>
            <div>
              确定删除课程项目 <strong>{deleteTarget.course_title}</strong>（
              <span className="mono">{deleteTarget.project_id}</span>）吗？
            </div>
            <div className="card-sub" style={{ marginTop: 8 }}>
              包含 {deleteTarget.total_pages} 页已解析资料、{deleteTarget.lesson_count} 节规划课时（其中{' '}
              {deleteTarget.delivered_count} 节已出片），所有本地目录文件将被彻底移除。
            </div>
          </div>
        )}
      </Modal>

      {auditProjectId && (
        <ProjectAuditModal
          open={Boolean(auditProjectId)}
          onClose={() => setAuditProjectId(null)}
          projectId={auditProjectId}
        />
      )}

      {exportProjectId && (
        <ProjectExportModal
          open={Boolean(exportProjectId)}
          onClose={() => setExportProjectId(null)}
          projectId={exportProjectId}
        />
      )}
    </>
  );
}
