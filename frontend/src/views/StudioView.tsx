import { useCallback, useEffect, useRef, useState } from 'react';
import { BarChart3, FolderOpen, Pause, Play, Square, Zap } from 'lucide-react';
import { apiRequest } from '../api/client';
import {
  Button,
  Card,
  LessonAuditModal,
  SegmentedControl,
  StageStepper,
  Topbar,
  useToast,
  type StageStepItem,
  type StudioStageTab,
} from '../components';
import type {
  ExecutionMode,
  JobRecord,
  LessonDetail,
  ProjectDetail,
  ProjectSummary,
  StoryboardMode,
  ViewKey,
} from '../types';
import { LessonLiveProgressCard } from './studio/LessonLiveProgressCard';
import { Stage2ScriptPanel } from './studio/Stage2ScriptPanel';
import { Stage3AudioStoryboardPanel } from './studio/Stage3AudioStoryboardPanel';
import { Stage4ProductionPanel } from './studio/Stage4ProductionPanel';

export interface StudioViewProps {
  projectId: string | null;
  lessonId: string | null;
  projects: ProjectSummary[];
  activeGlobalJob: JobRecord | null;
  activeJobs?: JobRecord[];
  queuedJobs?: JobRecord[];
  jobEventTick?: number;
  onSelectProject: (projectId: string | null) => void;
  onSelectTarget: (projectId: string, lessonId: string) => void;
  onProjectDetailLoaded: (detail: ProjectDetail) => void;
  onNavigate: (view: ViewKey, opts?: { projectId?: string; lessonId?: string }) => void;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
  onCancelJob: (jobId: string) => void;
}

export function StudioView({
  projectId,
  lessonId,
  projects,
  activeGlobalJob,
  activeJobs = [],
  queuedJobs = [],
  jobEventTick = 0,
  onSelectProject,
  onSelectTarget,
  onProjectDetailLoaded,
  onNavigate,
  onTrackJob,
  onCancelJob,
}: StudioViewProps) {
  const { toast } = useToast();

  const [detail, setDetail] = useState<LessonDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [activeTab, setActiveTab] = useState<StudioStageTab>('stage2');
  const [userPickedTab, setUserPickedTab] = useState(false);
  const [auditModalOpen, setAuditModalOpen] = useState(false);
  const attachedJobIdRef = useRef<string | null>(null);
  const inFlightRef = useRef(false);
  const activeGlobalJobIdRef = useRef<string | null>(activeGlobalJob?.job_id || null);
  activeGlobalJobIdRef.current = activeGlobalJob?.job_id || null;
  const userPickedTabRef = useRef(false);
  userPickedTabRef.current = userPickedTab;

  // Only resolve lessons AFTER a project has been explicitly selected (never silently pick projects[0])
  const effectivePid = projectId;
  const matchedProj = effectivePid
    ? projects.find((p) => p.project_id === effectivePid) || null
    : null;
  const effectiveLid =
    effectivePid && matchedProj
      ? lessonId && matchedProj.lessons.some((l) => l.lesson_id === lessonId)
        ? lessonId
        : matchedProj.lessons[0]?.lesson_id || null
      : null;

  const loadLesson = useCallback(
    async (silent = false) => {
      if (!effectivePid || !effectiveLid) {
        setDetail(null);
        return;
      }
      if (inFlightRef.current) return;
      inFlightRef.current = true;
      if (!silent) setLoading(true);
      try {
        const [projDetail, lessonDetail] = await Promise.all([
          apiRequest<ProjectDetail>(`/api/projects/${encodeURIComponent(effectivePid)}`),
          apiRequest<LessonDetail>(
            `/api/projects/${encodeURIComponent(effectivePid)}/lessons/${encodeURIComponent(effectiveLid)}`,
          ),
        ]);
        onProjectDetailLoaded(projDetail);
        setDetail(lessonDetail);

        const aj = lessonDetail.active_job || lessonDetail.project_active_job;
        if (
          aj &&
          (aj.status === 'RUNNING' || aj.status === 'PENDING' || aj.status === 'WAITING_QUOTA') &&
          attachedJobIdRef.current !== aj.job_id &&
          activeGlobalJobIdRef.current !== aj.job_id
        ) {
          attachedJobIdRef.current = aj.job_id;
          onTrackJob(aj, () => {
            setUserPickedTab(false);
            void loadLesson(true);
          });
        }

        if (!userPickedTabRef.current) {
          const f = lessonDetail.stage_flags;
          if (f.stage4_done) setActiveTab('stage4');
          else if (f.stage3_done && !f.stage3_approved) setActiveTab('stage3a');
          else if (f.stage2_done && !f.stage2_approved) setActiveTab('stage2');
          else if (f.stage3_done) setActiveTab('stage4');
          else if (f.stage2_done) setActiveTab('stage3a');
          else setActiveTab('stage2');
        }
      } catch (err) {
        if (!silent) toast(err instanceof Error ? err.message : String(err), 'error');
      } finally {
        inFlightRef.current = false;
        if (!silent) setLoading(false);
      }
    },
    [effectivePid, effectiveLid, onProjectDetailLoaded, onTrackJob, toast],
  );

  const lessonScopeKey = effectivePid && effectiveLid ? `lesson:${effectivePid}:${effectiveLid}` : '';
  const projectScopeKey = effectivePid ? `project:${effectivePid}` : '';
  const projectActiveJob: JobRecord | null =
    activeJobs.find((j) => j.scope_key === projectScopeKey) ||
    (activeGlobalJob &&
    activeGlobalJob.scope_key === projectScopeKey &&
    (activeGlobalJob.status === 'RUNNING' ||
      activeGlobalJob.status === 'PENDING' ||
      activeGlobalJob.status === 'WAITING_QUOTA')
      ? activeGlobalJob
      : null) ||
    (detail?.project_active_job &&
    (detail.project_active_job.status === 'RUNNING' ||
      detail.project_active_job.status === 'PENDING' ||
      detail.project_active_job.status === 'WAITING_QUOTA')
      ? detail.project_active_job
      : null);
  const batchCurrentLessonId =
    projectActiveJob?.active_lesson_id || detail?.batch_queue?.current_lesson_id || '';
  const isBatchProducingThisLesson = Boolean(
    projectActiveJob && effectiveLid && batchCurrentLessonId === effectiveLid,
  );
  const lessonActiveJob: JobRecord | null =
    activeJobs.find((j) => j.scope_key === lessonScopeKey) ||
    (activeGlobalJob &&
    activeGlobalJob.scope_key === lessonScopeKey &&
    (activeGlobalJob.status === 'RUNNING' ||
      activeGlobalJob.status === 'PENDING' ||
      activeGlobalJob.status === 'WAITING_QUOTA')
      ? activeGlobalJob
      : null) ||
    detail?.active_job ||
    null;
  const lessonQueuedJobs: JobRecord[] =
    queuedJobs.filter((j) => j.scope_key === lessonScopeKey).length > 0
      ? queuedJobs.filter((j) => j.scope_key === lessonScopeKey)
      : detail?.queued_jobs || [];
  const lessonLiveJob =
    lessonActiveJob ||
    lessonQueuedJobs[0] ||
    (isBatchProducingThisLesson ? projectActiveJob : null) ||
    detail?.latest_job ||
    null;
  const isLessonRunning = Boolean(
    lessonLiveJob &&
      (lessonLiveJob.status === 'RUNNING' ||
        lessonLiveJob.status === 'PENDING' ||
        lessonLiveJob.status === 'WAITING_QUOTA'),
  );

  // Auto-refresh lesson detail whenever any background job (e.g. parallel redraw) completes
  useEffect(() => {
    if (jobEventTick > 0 && effectivePid && effectiveLid) {
      void loadLesson(true);
    }
  }, [jobEventTick, effectivePid, effectiveLid, loadLesson]);

  useEffect(() => {
    attachedJobIdRef.current = null;
    setUserPickedTab(false);
    if (effectivePid && effectiveLid && (effectivePid !== projectId || effectiveLid !== lessonId)) {
      onSelectTarget(effectivePid, effectiveLid);
    }
    void loadLesson(false);
  }, [effectivePid, effectiveLid]); // eslint-disable-line react-hooks/exhaustive-deps

  // Immediately refresh intermediate artifacts whenever live job transitions stage (e.g. stage3 -> stage4)
  useEffect(() => {
    if (isLessonRunning && lessonLiveJob?.stage && effectivePid && effectiveLid) {
      void loadLesson(true);
    }
  }, [isLessonRunning, lessonLiveJob?.stage, effectivePid, effectiveLid, loadLesson]);

  // Gentle 4-second background polling ONLY while a lesson job is running so intermediate WAVs/assets update live
  useEffect(() => {
    if (!isLessonRunning || !effectivePid || !effectiveLid) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) {
        void loadLesson(true);
      }
    }, 4000);
    return () => window.clearInterval(timer);
  }, [isLessonRunning, effectivePid, effectiveLid, loadLesson]);

  async function updateMode(patch: {
    execution_mode?: ExecutionMode;
    storyboard_mode?: StoryboardMode;
  }) {
    if (!detail) return;
    try {
      const res = await apiRequest<{ lesson_status: LessonDetail['lesson_status'] }>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/lessons/${encodeURIComponent(detail.lesson_id)}/mode`,
        { method: 'POST', body: JSON.stringify(patch) },
      );
      setDetail((prev) => (prev ? { ...prev, lesson_status: res.lesson_status } : prev));
      if (patch.execution_mode === 'auto') {
        toast(
          isLessonRunning
            ? '已切换为全自动直出：当前 Stage 完成后将无缝继续后续阶段直至出片！'
            : '已切换为全自动直出：点击「全自动出片」将一键直通 MP4 成片',
          'success',
        );
      } else if (patch.execution_mode === 'semi_auto') {
        toast(
          isLessonRunning
            ? '已切换为半自动步进：当前 Stage 完成后将自动暂停等待审校'
            : '已切换为半自动步进：每个 Stage 完成后都将暂停等待人工审核放行',
          'success',
        );
      } else {
        toast('已切换视觉分镜模式', 'success');
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  async function runAction(
    action: 'run_all' | 'run_stage2' | 'run_stage3' | 'run_stage4' | 'approve_and_next',
    force = false,
    acceptAudioReview = false,
    opts?: { storyboardModeOverride?: StoryboardMode; forceStoryboard?: boolean },
  ) {
    if (!detail) return;
    const effSbMode = opts?.storyboardModeOverride || detail.lesson_status.storyboard_mode;
    try {
      const job = await apiRequest<JobRecord>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/lessons/${encodeURIComponent(detail.lesson_id)}/run`,
        {
          method: 'POST',
          body: JSON.stringify({
            action,
            force,
            force_storyboard: Boolean(opts?.forceStoryboard),
            accept_audio_review: acceptAudioReview,
            execution_mode: detail.lesson_status.execution_mode,
            storyboard_mode: effSbMode,
          }),
        },
      );
      attachedJobIdRef.current = job.job_id;
      if (job.status === 'QUEUED') {
        toast(
          `已加入任务队列（第 ${job.queue_position ?? 1} 位）：${job.queued_reason || job.title}`,
          'amber',
        );
      } else {
        toast(`任务已启动：${job.title}`, 'info');
      }
      onTrackJob(job, () => {
        setUserPickedTab(false);
        void loadLesson(true);
      });
      void loadLesson(true);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  async function openFolder() {
    if (!detail) return;
    try {
      const res = await apiRequest<{ path: string }>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/lessons/${encodeURIComponent(detail.lesson_id)}/open-folder`,
        { method: 'POST' },
      );
      toast(`已打开本地目录：${res.path}`, 'success');
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  const execMode = detail?.lesson_status.execution_mode || 'semi_auto';
  const sbMode = detail?.lesson_status.storyboard_mode || 'fast';
  const flags = detail?.stage_flags;

  const s2EffectivelyDone = Boolean(flags?.stage2_approved || flags?.stage3_done || flags?.stage4_done);
  const s3EffectivelyDone = Boolean(flags?.stage3_approved || flags?.stage4_done);
  const waitingStage3aAudioConfirm = Boolean(flags?.stage3a_done && !flags?.stage3_done);
  const existingSbMode = detail?.stage3.storyboard?.mode;
  const sbModeChanged = Boolean(existingSbMode && existingSbMode !== sbMode);

  function getPrimaryRunButtonConfig(): {
    label: string;
    onClick: () => void;
  } {
    if (sbModeChanged) {
      return {
        label: `复用配音 → 切 ${sbMode.toUpperCase()} 重出`,
        onClick: () => void runAction('run_all', false, true),
      };
    }
    if (execMode === 'auto') {
      return {
        label: flags?.stage4_done ? '全自动重出片' : '全自动出片',
        onClick: () => void runAction('run_all', false, true),
      };
    }
    if (!flags?.stage2_done) {
      return {
        label: '运行 Stage 2 讲稿',
        onClick: () => void runAction('run_stage2', false),
      };
    }
    if (!s2EffectivelyDone) {
      return {
        label: '放行讲稿 → Stage 3',
        onClick: () => void runAction('approve_and_next', false),
      };
    }
    if (waitingStage3aAudioConfirm) {
      return {
        label: '确认配音 → 生成分镜',
        onClick: () => void runAction('run_stage3', false, true),
      };
    }
    if (!flags?.stage3_done) {
      return {
        label: '运行 Stage 3 配音分镜',
        onClick: () => void runAction('run_stage3', false),
      };
    }
    if (!s3EffectivelyDone) {
      return {
        label: '放行分镜 → Stage 4',
        onClick: () => void runAction('approve_and_next', false),
      };
    }
    if (!flags?.stage4_done) {
      return {
        label: '运行 Stage 4 渲染出片',
        onClick: () => void runAction('run_stage4', false),
      };
    }
    return {
      label: '重新渲染成片',
      onClick: () => void runAction('run_stage4', true),
    };
  }

  const primaryRunBtn = getPrimaryRunButtonConfig();

  const sm = detail?.step_models;
  const stepRecs = detail?.live_artifacts?.steps;
  const fmtModel = (
    stepKey: string,
    cfgKey: string,
    prefixFallback: 'llm' | 'local' = 'llm',
  ): string | undefined => {
    const fpEngines = stepRecs?.[stepKey]?.fingerprint?.engines || [];
    if (fpEngines.length > 0) {
      const hasLocalOnly = fpEngines.every((e) => e.startsWith('local:'));
      return `${hasLocalOnly ? '⚙' : '🤖'} ${fpEngines.join(' + ')}`;
    }
    const cfg = sm?.[cfgKey];
    if (!cfg) return undefined;
    return `${cfg.kind === 'llm' || prefixFallback === 'llm' ? (cfg.kind === 'local' ? '⚙' : '🤖') : '⚙'} ${cfg.model}`;
  };

  const steps: StageStepItem[] = [
    {
      key: 'stage2',
      num: '2',
      title: 'Stage 2 · 讲稿与双审',
      subtitle: s2EffectivelyDone
        ? '✓ 已放行'
        : flags?.stage2_done
          ? execMode === 'semi_auto'
            ? '⏸ 待审核放行'
            : '已生成'
          : '未执行',
      modelLabel: fmtModel('B2_script_and_audit', 'B2_write', 'llm'),
      status: s2EffectivelyDone
        ? 'done'
        : flags?.stage2_done
          ? execMode === 'semi_auto'
            ? 'paused'
            : 'done'
          : 'pending',
    },
    {
      key: 'stage3a',
      num: '3A',
      title: 'Stage 3A · 配音对齐',
      subtitle: s3EffectivelyDone
        ? '✓ 已放行'
        : flags?.stage3_done
          ? execMode === 'semi_auto'
            ? '⏸ 待试听核对'
            : '已完成'
          : flags?.stage3a_done
            ? '⏸ 待试听确认'
            : '未执行',
      modelLabel: fmtModel('C1_audio_pipeline', 'C1', 'local'),
      status: s3EffectivelyDone
        ? 'done'
        : flags?.stage3_done || flags?.stage3a_done
          ? execMode === 'semi_auto' || !flags?.stage3_done
            ? 'paused'
            : 'done'
          : 'pending',
    },
    {
      key: 'stage3b',
      num: '3B',
      title: 'Stage 3B · 分镜时间轴',
      subtitle: s3EffectivelyDone
        ? '✓ 已放行'
        : flags?.stage3_done
          ? execMode === 'semi_auto'
            ? '⏸ 待核对分镜'
            : '已规划'
          : '未执行',
      modelLabel: fmtModel('C2_storyboard_and_timeline', 'C2', 'llm'),
      status: s3EffectivelyDone
        ? 'done'
        : flags?.stage3_done
          ? execMode === 'semi_auto'
            ? 'paused'
            : 'done'
          : 'pending',
    },
    {
      key: 'stage4',
      num: '4',
      title: 'Stage 4 · 渲染与成片',
      subtitle: flags?.stage4_done ? '✓ 已交付 MP4' : '未渲染',
      modelLabel: fmtModel('D1_render_assets', 'D1', 'llm'),
      status: flags?.stage4_done ? 'done' : 'pending',
    },
  ];

  return (
    <>
      <Topbar
        crumb={
          effectivePid && matchedProj ? (
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span>项目</span>
              <select
                className="select"
                style={{ width: 'auto', padding: '2px 8px', fontSize: 12 }}
                value={effectivePid}
                onChange={(e) => onSelectProject(e.target.value || null)}
              >
                {projects.map((p) => (
                  <option key={p.project_id} value={p.project_id}>
                    {p.course_title || p.project_id}
                  </option>
                ))}
              </select>
              {matchedProj.lessons.length > 0 && effectiveLid && (
                <>
                  <span>/</span>
                  <select
                    className="select"
                    style={{ width: 'auto', maxWidth: 280, padding: '2px 8px', fontSize: 12 }}
                    value={effectiveLid}
                    onChange={(e) => onSelectTarget(effectivePid, e.target.value)}
                  >
                    {matchedProj.lessons.map((l) => (
                      <option key={l.lesson_id} value={l.lesson_id}>
                        {l.lesson_id} · {l.lesson_title}
                      </option>
                    ))}
                  </select>
                </>
              )}
            </div>
          ) : (
            '请先选择一个课程项目再进入单课生产'
          )
        }
        title={
          detail
            ? `${detail.lesson_id} · ${detail.lesson_meta.lesson_title || detail.lesson_id}`
            : '单课生产工坊'
        }
        actions={
          detail && (
            <>
              <SegmentedControl<ExecutionMode>
                ariaLabel="全自动或半自动模式"
                value={execMode}
                onChange={(m) => void updateMode({ execution_mode: m })}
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
              <SegmentedControl<StoryboardMode>
                ariaLabel="视觉分镜模式"
                value={sbMode}
                onChange={(m) => void updateMode({ storyboard_mode: m })}
                options={[
                  { value: 'fast', label: 'Fast' },
                  { value: 'pro', label: 'Pro' },
                ]}
              />
              <Button
                size="sm"
                icon={<BarChart3 size={14} />}
                onClick={() => setAuditModalOpen(true)}
                title="查看本课各阶段使用的 LLM 模型与 Token 消耗（已落盘至 llm_usage.json）"
              >
                模型/Token
              </Button>
              <Button size="sm" icon={<FolderOpen size={14} />} onClick={() => void openFolder()}>
                打开目录
              </Button>
              {isLessonRunning && lessonLiveJob ? (
                <>
                  <Button size="sm" loading disabled>
                    生产中…
                  </Button>
                  <Button
                    size="sm"
                    variant="danger"
                    icon={<Square size={12} />}
                    onClick={() => onCancelJob(lessonLiveJob.job_id)}
                  >
                    取消
                  </Button>
                </>
              ) : (
                <Button
                  variant="primary"
                  size="sm"
                  icon={execMode === 'auto' ? <Zap size={14} /> : <Play size={14} />}
                  onClick={primaryRunBtn.onClick}
                >
                  {primaryRunBtn.label}
                </Button>
              )}
            </>
          )
        }
      />

      <main className="content-scroll">
        {!effectivePid ? (
          <Card>
            <div style={{ fontSize: 16, fontWeight: 700, marginBottom: 6 }}>
              请先选择要生产的课程项目
            </div>
            <div className="card-sub" style={{ marginBottom: 16 }}>
              选定项目后，左侧边栏将列出该项目的全部课时，并加载对应单课工坊。
            </div>
            {projects.length === 0 ? (
              <Button variant="primary" onClick={() => onNavigate('projects')}>
                前往「课程项目」导入资料建课 →
              </Button>
            ) : (
              <div className="grid-2">
                {projects.map((p) => (
                  <div
                    key={p.project_id}
                    className="para-card"
                    style={{ cursor: 'pointer', display: 'flex', flexDirection: 'column', gap: 6 }}
                    onClick={() => {
                      if (p.lessons.length > 0) {
                        onSelectTarget(p.project_id, p.lessons[0].lesson_id);
                      } else {
                        onSelectProject(p.project_id);
                      }
                    }}
                  >
                    <div style={{ fontWeight: 700, fontSize: 14 }}>{p.course_title}</div>
                    <div className="card-sub">
                      <span className="mono">{p.project_id}</span> · {p.lesson_count} 课（已出片{' '}
                      {p.delivered_count} 课）
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Card>
        ) : !effectiveLid ? (
          <Card style={{ textAlign: 'center', padding: '44px 24px' }}>
            <div style={{ fontSize: 16, fontWeight: 700, marginBottom: 8 }}>
              当前项目尚未规划课时
            </div>
            <div className="card-sub" style={{ marginBottom: 16 }}>
              项目 <span className="mono">{effectivePid}</span> 还没有生成 Stage 1 课程大纲，请先完成大纲规划后再进入单课工坊。
            </div>
            <Button
              variant="primary"
              onClick={() => onNavigate('curriculum', { projectId: effectivePid })}
            >
              前往「课程大纲审批」运行 Stage 1 →
            </Button>
          </Card>
        ) : loading && !detail ? (
          <Card>正在加载单课工坊数据…</Card>
        ) : detail ? (
          <>
            <StageStepper
              steps={steps}
              activeKey={activeTab}
              onSelect={(tab) => {
                setUserPickedTab(true);
                setActiveTab(tab);
              }}
            />

            {projectActiveJob && !isBatchProducingThisLesson && (
              <Card
                style={{
                  marginBottom: 14,
                  padding: '11px 14px',
                  borderColor: projectActiveJob.status === 'WAITING_QUOTA' ? '#F59E0B' : '#93C5FD',
                  background: projectActiveJob.status === 'WAITING_QUOTA' ? '#FFFBEB' : '#EFF6FF',
                }}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 10,
                    flexWrap: 'wrap',
                  }}
                >
                  <div>
                    <div style={{ fontWeight: 700, fontSize: 13 }}>
                      ⚡ 后台批量出片正在运行：{projectActiveJob.title}（本课可随时直接单镜重绘或加入队列）
                    </div>
                    <div className="mono card-sub" style={{ marginTop: 2 }}>
                      批量当前课时：
                      {batchCurrentLessonId || projectActiveJob.stage || '队列任务'} ·
                      状态：{projectActiveJob.status} · 最新日志：
                      {projectActiveJob.logs?.[projectActiveJob.logs.length - 1] ||
                        projectActiveJob.message ||
                        '运行中…'}
                    </div>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    {batchCurrentLessonId && (
                      <Button
                        size="sm"
                        variant="primary"
                        onClick={() =>
                          onSelectTarget(detail.project_id, batchCurrentLessonId)
                        }
                      >
                        查看当前生产课时 ({batchCurrentLessonId}) →
                      </Button>
                    )}
                    <Button
                      size="sm"
                      onClick={() =>
                        onNavigate('curriculum', { projectId: detail.project_id })
                      }
                    >
                      查看批量队列
                    </Button>
                  </div>
                </div>
              </Card>
            )}

            <LessonLiveProgressCard
              detail={detail}
              liveJob={lessonLiveJob}
              onCancelJob={onCancelJob}
              disableRetry={isBatchProducingThisLesson}
              onRetryFailed={() =>
                void runAction(flags?.stage3_done ? 'run_stage4' : 'run_all', false, true)
              }
            />

            {activeTab === 'stage2' && (
              <Stage2ScriptPanel
                detail={detail}
                isRunning={isLessonRunning}
                onReload={() => loadLesson(true)}
                onRunAction={(act, force, acceptAudio) => runAction(act, force, acceptAudio)}
                onTrackJob={onTrackJob}
              />
            )}

            {(activeTab === 'stage3a' || activeTab === 'stage3b') && (
              <Stage3AudioStoryboardPanel
                detail={detail}
                focusTab={activeTab}
                isRunning={isLessonRunning}
                onReload={() => loadLesson(true)}
                onRunAction={(act, force, acceptAudio, opts) =>
                  runAction(act, force, acceptAudio, opts)
                }
                onTrackJob={onTrackJob}
              />
            )}

            {activeTab === 'stage4' && (
              <Stage4ProductionPanel
                detail={detail}
                isRunning={isLessonRunning}
                queuedJobs={lessonQueuedJobs}
                onReload={() => loadLesson(true)}
                onRunAction={(act, force) => runAction(act, force)}
                onSwitchStoryboardMode={(targetMode) =>
                  runAction('run_all', false, true, { storyboardModeOverride: targetMode })
                }
                onTrackJob={onTrackJob}
              />
            )}
          </>
        ) : null}
      </main>
      {detail && (
        <LessonAuditModal
          open={auditModalOpen}
          onClose={() => setAuditModalOpen(false)}
          projectId={detail.project_id}
          lessonId={detail.lesson_id}
        />
      )}
    </>
  );
}
