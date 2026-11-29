import { useCallback, useEffect, useRef, useState } from 'react';
import { FolderOpen, Pause, Play, Square, Zap } from 'lucide-react';
import { apiRequest } from '../api/client';
import {
  Button,
  Card,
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
  onSelectTarget: (projectId: string, lessonId: string) => void;
  onProjectDetailLoaded: (detail: ProjectDetail) => void;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
  onCancelJob: (jobId: string) => void;
}

export function StudioView({
  projectId,
  lessonId,
  projects,
  activeGlobalJob,
  onSelectTarget,
  onProjectDetailLoaded,
  onTrackJob,
  onCancelJob,
}: StudioViewProps) {
  const { toast } = useToast();

  const [detail, setDetail] = useState<LessonDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [activeTab, setActiveTab] = useState<StudioStageTab>('stage2');
  const [userPickedTab, setUserPickedTab] = useState(false);
  const attachedJobIdRef = useRef<string | null>(null);
  const inFlightRef = useRef(false);
  const activeGlobalJobIdRef = useRef<string | null>(activeGlobalJob?.job_id || null);
  activeGlobalJobIdRef.current = activeGlobalJob?.job_id || null;
  const userPickedTabRef = useRef(false);
  userPickedTabRef.current = userPickedTab;

  // Resolve default project/lesson if not explicitly picked
  const effectivePid = projectId || projects[0]?.project_id || null;
  const matchedProj = projects.find((p) => p.project_id === effectivePid);
  const effectiveLid = lessonId || matchedProj?.lessons[0]?.lesson_id || null;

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

        const aj = lessonDetail.active_job;
        if (
          aj &&
          (aj.status === 'RUNNING' || aj.status === 'PENDING') &&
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
  const lessonLiveJob =
    (activeGlobalJob && activeGlobalJob.scope_key === lessonScopeKey ? activeGlobalJob : null) ||
    detail?.active_job ||
    detail?.latest_job ||
    null;
  const isLessonRunning = Boolean(
    lessonLiveJob && (lessonLiveJob.status === 'RUNNING' || lessonLiveJob.status === 'PENDING'),
  );

  useEffect(() => {
    attachedJobIdRef.current = null;
    setUserPickedTab(false);
    if (effectivePid && effectiveLid && (effectivePid !== projectId || effectiveLid !== lessonId)) {
      onSelectTarget(effectivePid, effectiveLid);
    }
    void loadLesson(false);
  }, [effectivePid, effectiveLid]); // eslint-disable-line react-hooks/exhaustive-deps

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
  ) {
    if (!detail) return;
    try {
      const job = await apiRequest<JobRecord>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/lessons/${encodeURIComponent(detail.lesson_id)}/run`,
        {
          method: 'POST',
          body: JSON.stringify({
            action,
            force,
            accept_audio_review: acceptAudioReview,
            execution_mode: detail.lesson_status.execution_mode,
            storyboard_mode: detail.lesson_status.storyboard_mode,
          }),
        },
      );
      attachedJobIdRef.current = job.job_id;
      toast(`任务已启动：${job.title}`, 'info');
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

  function getPrimaryRunButtonConfig(): {
    label: string;
    onClick: () => void;
  } {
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
      status: flags?.stage4_done ? 'done' : 'pending',
    },
  ];

  return (
    <>
      <Topbar
        crumb={
          detail
            ? `${detail.project_id} / ${detail.lesson_id}`
            : '请从左侧课程项目选择要生产的课时'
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
        {!effectivePid || !effectiveLid ? (
          <Card>
            当前项目暂无可用课时，请先在「课程项目」导入资料并完成 Stage 1 课程大纲规划。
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

            <LessonLiveProgressCard
              detail={detail}
              liveJob={lessonLiveJob}
              onCancelJob={onCancelJob}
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
                onRunAction={(act, force, acceptAudio) => runAction(act, force, acceptAudio)}
                onTrackJob={onTrackJob}
              />
            )}

            {activeTab === 'stage4' && (
              <Stage4ProductionPanel
                detail={detail}
                isRunning={isLessonRunning}
                onReload={() => loadLesson(true)}
                onRunAction={(act, force) => runAction(act, force)}
                onTrackJob={onTrackJob}
              />
            )}
          </>
        ) : null}
      </main>
    </>
  );
}
