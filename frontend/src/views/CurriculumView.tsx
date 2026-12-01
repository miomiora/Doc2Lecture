import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Check, Edit3, Pause, Play, RefreshCw, Save, Square, X, Zap } from 'lucide-react';
import { apiRequest } from '../api/client';
import {
  ApprovalGateBar,
  Badge,
  Button,
  Card,
  CardHeader,
  KnowledgeListModal,
  KnowledgePointModal,
  SegmentedControl,
  Topbar,
  useToast,
} from '../components';
import type {
  CurriculumLesson,
  CurriculumPlan,
  ExecutionMode,
  JobRecord,
  KnowledgePoint,
  ProjectDetail,
  ProjectSummary,
  ViewKey,
} from '../types';
import {
  A0SourcePanel,
  A1StructurePanel,
  A2ChaptersPanel,
  A4AuditPanel,
} from './curriculum/Stage1ArtifactPanels';
import {
  computeStage1Statuses,
  Stage1Stepper,
  type Stage1TabKey,
} from './curriculum/Stage1Stepper';

export interface CurriculumViewProps {
  projectId: string | null;
  projects: ProjectSummary[];
  activeGlobalJob: JobRecord | null;
  onSelectProject: (projectId: string | null) => void;
  onProjectDetailLoaded: (detail: ProjectDetail) => void;
  onNavigate: (view: ViewKey, opts?: { projectId?: string; lessonId?: string }) => void;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
  onCancelJob: (jobId: string) => void;
}

export function CurriculumView({
  projectId,
  projects,
  activeGlobalJob,
  onSelectProject,
  onProjectDetailLoaded,
  onNavigate,
  onTrackJob,
  onCancelJob,
}: CurriculumViewProps) {
  const { toast } = useToast();
  const effectivePid = projectId;

  const [detail, setDetail] = useState<ProjectDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [activeTab, setActiveTab] = useState<Stage1TabKey>('a3');
  const [userPickedTab, setUserPickedTab] = useState(false);

  const [checkedIds, setCheckedIds] = useState<Set<string>>(new Set());
  const [selectedLessonId, setSelectedLessonId] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [activeKp, setActiveKp] = useState<KnowledgePoint | null>(null);
  const [allKpsModalOpen, setAllKpsModalOpen] = useState(false);

  const attachedJobIdRef = useRef<string | null>(null);
  const inFlightRef = useRef(false);
  const activeGlobalJobIdRef = useRef<string | null>(activeGlobalJob?.job_id || null);
  activeGlobalJobIdRef.current = activeGlobalJob?.job_id || null;
  const userPickedTabRef = useRef(false);
  userPickedTabRef.current = userPickedTab;

  // Inline LessonSpec edit draft
  const [draftTitle, setDraftTitle] = useState('');
  const [draftDuration, setDraftDuration] = useState(12);
  const [draftObjectives, setDraftObjectives] = useState('');
  const [draftVisReqs, setDraftVisReqs] = useState('');
  const [draftExamples, setDraftExamples] = useState('');

  const pickDefaultTab = useCallback((d: ProjectDetail) => {
    if (d.curriculum_plan) return 'a3' as Stage1TabKey;
    if ((d.chapter_progress?.length ?? 0) > 0) return 'a2' as Stage1TabKey;
    if (d.book_structure) return 'a1' as Stage1TabKey;
    return 'a0' as Stage1TabKey;
  }, []);

  const loadDetail = useCallback(
    async (silent = false) => {
      if (!effectivePid) {
        setDetail(null);
        return;
      }
      if (inFlightRef.current) return;
      inFlightRef.current = true;
      if (!silent) setLoading(true);
      try {
        const d = await apiRequest<ProjectDetail>(
          `/api/projects/${encodeURIComponent(effectivePid)}`,
        );
        setDetail(d);
        onProjectDetailLoaded(d);

        if (!userPickedTabRef.current) {
          setActiveTab(pickDefaultTab(d));
        }

        const allIds: string[] = [];
        for (const m of d.curriculum_plan?.modules || []) {
          for (const ch of m.chapters || []) {
            for (const les of ch.lessons || []) {
              allIds.push(les.lesson_id);
            }
          }
        }
        if (allIds.length > 0) {
          setCheckedIds((prev) => {
            if (prev.size > 0 && Array.from(prev).some((id) => allIds.includes(id))) return prev;
            return new Set(
              d.approved_lessons && d.approved_lessons.length ? d.approved_lessons : allIds,
            );
          });
          setSelectedLessonId((cur) => (cur && allIds.includes(cur) ? cur : allIds[0] || null));
        }

        const aj = d.active_job;
        if (
          aj &&
          (aj.status === 'RUNNING' || aj.status === 'PENDING' || aj.status === 'WAITING_QUOTA') &&
          attachedJobIdRef.current !== aj.job_id &&
          activeGlobalJobIdRef.current !== aj.job_id
        ) {
          attachedJobIdRef.current = aj.job_id;
          onTrackJob(aj, () => {
            setUserPickedTab(false);
            void loadDetail(true);
          });
        }
      } catch (err) {
        if (!silent) toast(err instanceof Error ? err.message : String(err), 'error');
      } finally {
        inFlightRef.current = false;
        if (!silent) setLoading(false);
      }
    },
    [effectivePid, onProjectDetailLoaded, onTrackJob, pickDefaultTab, toast],
  );

  useEffect(() => {
    if (effectivePid && effectivePid !== projectId) {
      onSelectProject(effectivePid);
    }
  }, [effectivePid, projectId, onSelectProject]);

  useEffect(() => {
    attachedJobIdRef.current = null;
    setUserPickedTab(false);
    setEditing(false);
    void loadDetail(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [effectivePid]);

  const scopeKey = effectivePid ? `project:${effectivePid}` : '';
  const projectLiveJob: JobRecord | null =
    (activeGlobalJob && activeGlobalJob.scope_key === scopeKey ? activeGlobalJob : null) ||
    detail?.active_job ||
    detail?.latest_job ||
    null;

  const isStage1Running = Boolean(
    projectLiveJob &&
      (projectLiveJob.status === 'RUNNING' ||
        projectLiveJob.status === 'PENDING' ||
        projectLiveJob.status === 'WAITING_QUOTA'),
  );

  // Gentle 5-second background polling ONLY while Stage 1 is running
  useEffect(() => {
    if (!isStage1Running || !effectivePid) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) {
        void loadDetail(true);
      }
    }, 5000);
    return () => window.clearInterval(timer);
  }, [isStage1Running, effectivePid, loadDetail]);

  const flatLessons = useMemo(() => {
    const out: Array<{ moduleTitle: string; chapterTitle: string; lesson: CurriculumLesson }> = [];
    for (const m of detail?.curriculum_plan?.modules || []) {
      for (const ch of m.chapters || []) {
        for (const les of ch.lessons || []) {
          out.push({ moduleTitle: m.module_title, chapterTitle: ch.chapter_title, lesson: les });
        }
      }
    }
    return out;
  }, [detail]);

  const selectedEntry =
    flatLessons.find((x) => x.lesson.lesson_id === selectedLessonId) || flatLessons[0] || null;

  const allKps = useMemo(() => detail?.knowledge_master?.knowledge_points || [], [detail]);

  const kpMap = useMemo(() => {
    const map: Record<string, KnowledgePoint> = {};
    for (const kp of allKps) {
      map[kp.knowledge_id] = kp;
    }
    return map;
  }, [allKps]);

  const lessonStatusMap = useMemo(() => {
    return Object.fromEntries((detail?.lessons || []).map((l) => [l.lesson_id, l]));
  }, [detail]);

  function startEdit(les: CurriculumLesson) {
    setDraftTitle(les.lesson_title);
    setDraftDuration(les.duration_minutes || 12);
    setDraftObjectives((les.learning_objectives || []).join('\n'));
    setDraftVisReqs((les.visualization_requirements || []).join('\n'));
    setDraftExamples((les.practical_examples || []).join('\n'));
    setEditing(true);
  }

  async function saveLessonEdit() {
    if (!detail?.curriculum_plan || !selectedEntry) return;
    setSaving(true);
    try {
      const updatedPlan: CurriculumPlan = structuredClone(detail.curriculum_plan);
      for (const m of updatedPlan.modules) {
        for (const ch of m.chapters) {
          for (const les of ch.lessons) {
            if (les.lesson_id === selectedEntry.lesson.lesson_id) {
              les.lesson_title = draftTitle.trim() || les.lesson_title;
              les.duration_minutes = Math.max(3, Math.min(90, Number(draftDuration) || 12));
              les.learning_objectives = draftObjectives
                .split('\n')
                .map((s) => s.trim())
                .filter(Boolean);
              les.visualization_requirements = draftVisReqs
                .split('\n')
                .map((s) => s.trim())
                .filter(Boolean);
              les.practical_examples = draftExamples
                .split('\n')
                .map((s) => s.trim())
                .filter(Boolean);
            }
          }
        }
      }
      const res = await apiRequest<{ warnings?: string[] }>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/curriculum`,
        {
          method: 'PUT',
          body: JSON.stringify({ curriculum_plan: updatedPlan }),
        },
      );
      setEditing(false);
      toast(
        res.warnings?.length
          ? `大纲已保存（注意：${res.warnings[0]}）`
          : '课程大纲修改已保存并重新校验覆盖率',
        res.warnings?.length ? 'amber' : 'success',
      );
      await loadDetail(true);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setSaving(false);
    }
  }

  async function updateProjectMode(mode: ExecutionMode) {
    if (!detail) return;
    try {
      await apiRequest(`/api/projects/${encodeURIComponent(detail.project_id)}/mode`, {
        method: 'POST',
        body: JSON.stringify({ execution_mode: mode, apply_to_lessons: true }),
      });
      setDetail((prev) => (prev ? { ...prev, execution_mode: mode } : prev));
      toast(
        mode === 'auto'
          ? isStage1Running
            ? '已切换为全自动直出：当前阶段结束后将自动放行大纲并连续出片！'
            : '已切换为全自动直出：可直接一键完成大纲规划与逐课出片'
          : isStage1Running
            ? '已切换为半自动步进：当前阶段结束后将自动暂停等待人工审校'
            : '已切换为半自动步进：每个 Stage 完成后都将暂停等待审校',
        'success',
      );
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  async function runStage1(forceOverride?: boolean) {
    if (!detail || isStage1Running) return;
    try {
      const shouldForce =
        forceOverride !== undefined ? forceOverride : Boolean(detail.curriculum_plan);
      const job = await apiRequest<JobRecord>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/stage1/run`,
        {
          method: 'POST',
          body: JSON.stringify({
            force: shouldForce,
            auto_produce: detail.execution_mode === 'auto',
          }),
        },
      );
      attachedJobIdRef.current = job.job_id;
      toast(
        detail.execution_mode === 'auto'
          ? '已启动全自动规划与出片任务（随时可切回半自动或取消）'
          : '已启动 Stage 1 课程规划任务，可点击 A0~A4 卡片随时查看各步产物',
        'info',
      );
      onTrackJob(job, () => {
        setUserPickedTab(false);
        void loadDetail(true);
      });
      void loadDetail(true);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
      void loadDetail(true);
    }
  }

  async function produceSelectedAuto() {
    if (!detail || isStage1Running) return;
    if (!checkedIds.size) {
      toast('请至少勾选 1 节要全自动出片的课程', 'error');
      return;
    }
    try {
      const job = await apiRequest<JobRecord>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/produce`,
        {
          method: 'POST',
          body: JSON.stringify({ lessons: Array.from(checkedIds), force: false }),
        },
      );
      attachedJobIdRef.current = job.job_id;
      toast(`已启动全自动批量出片：共 ${checkedIds.size} 节课（运行中随时可切回半自动暂停）`, 'info');
      onTrackJob(job, () => {
        void loadDetail(true);
      });
      void loadDetail(true);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  async function approveCurriculum() {
    if (!detail) return;
    if (!checkedIds.size) {
      toast('请至少勾选 1 节要放行的课程', 'error');
      return;
    }
    try {
      await apiRequest(`/api/projects/${encodeURIComponent(detail.project_id)}/approve`, {
        method: 'POST',
        body: JSON.stringify({ lessons: Array.from(checkedIds) }),
      });
      toast(`已放行 ${checkedIds.size} 节课，正在进入单课生产工坊！`, 'success');
      const targetLid = selectedLessonId || Array.from(checkedIds)[0];
      onNavigate('studio', { projectId: detail.project_id, lessonId: targetLid });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  function toggleChecked(lid: string) {
    setCheckedIds((prev) => {
      const next = new Set(prev);
      if (next.has(lid)) next.delete(lid);
      else next.add(lid);
      return next;
    });
  }

  const plan = detail?.curriculum_plan;
  const cov = detail?.coverage_report;
  const totalMin = flatLessons.reduce((acc, x) => acc + (x.lesson.duration_minutes || 0), 0);
  const corePct = cov ? Math.round((cov.core?.coverage_rate ?? 1) * 100) : 100;
  const edgeCount = detail?.dependency_graph?.edges?.length || 0;
  const hasPartialProgress = Boolean(
    detail && computeStage1Statuses(detail, projectLiveJob).doneChapters > 0 && !plan,
  );
  const openAuditCount = (detail?.curriculum_audit?.issues || []).filter(
    (i) => i.status !== 'resolved' && i.status !== 'accepted',
  ).length;

  return (
    <>
      <Topbar
        crumb={
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <span>课程项目 /</span>
            {projects.length > 1 ? (
              <select
                className="select"
                style={{ width: 'auto', padding: '2px 8px', fontSize: 12 }}
                value={effectivePid || ''}
                onChange={(e) => onSelectProject(e.target.value)}
              >
                {projects.map((p) => (
                  <option key={p.project_id} value={p.project_id}>
                    {p.project_id} · {p.course_title}
                  </option>
                ))}
              </select>
            ) : (
              <span className="mono">{effectivePid || '未选择'}</span>
            )}
          </div>
        }
        title="Stage 1 · 课程大纲规划与放行控制"
        actions={
          <>
            {detail && (
              <SegmentedControl<ExecutionMode>
                ariaLabel="项目全自动或半自动模式"
                value={detail.execution_mode || 'semi_auto'}
                onChange={(m) => void updateProjectMode(m)}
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
            )}
            {isStage1Running && projectLiveJob ? (
              <>
                <Button loading disabled>
                  {detail?.execution_mode === 'auto' ? '全自动执行中…' : 'Stage 1 执行中…'}
                </Button>
                <Button
                  variant="danger"
                  icon={<Square size={13} />}
                  onClick={() => onCancelJob(projectLiveJob.job_id)}
                >
                  取消任务
                </Button>
              </>
            ) : (
              <Button
                disabled={!detail}
                icon={plan ? <RefreshCw size={14} /> : <Play size={14} />}
                onClick={() => void runStage1()}
              >
                {plan
                  ? '重跑 Stage 1'
                  : hasPartialProgress
                    ? '断点续跑 Stage 1'
                    : detail?.execution_mode === 'auto'
                      ? '⚡ 全自动规划并出片'
                      : '运行 Stage 1 规划'}
              </Button>
            )}
            {detail?.execution_mode === 'auto' ? (
              <Button
                variant="primary"
                disabled={!plan || isStage1Running}
                icon={<Zap size={14} />}
                onClick={() => void produceSelectedAuto()}
              >
                全自动出片 ({checkedIds.size} 课)
              </Button>
            ) : (
              <Button
                variant="success"
                disabled={!plan || isStage1Running}
                icon={<Check size={15} />}
                onClick={approveCurriculum}
              >
                放行已选 {checkedIds.size} 节课生产
              </Button>
            )}
          </>
        }
      />

      <main className="content-scroll">
        {!effectivePid ? (
          <Card>
            <div style={{ fontSize: 16, fontWeight: 700, marginBottom: 6 }}>
              请先选择要查看或审批大纲的课程项目
            </div>
            <div className="card-sub" style={{ marginBottom: 16 }}>
              选择项目后可查看 A0~A4 产物、执行独立审计修订或放行课时生产。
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
                    onClick={() => onSelectProject(p.project_id)}
                  >
                    <div style={{ fontWeight: 700, fontSize: 14 }}>{p.course_title}</div>
                    <div className="card-sub">
                      <span className="mono">{p.project_id}</span> · 共 {p.total_pages} 页 ·{' '}
                      {p.lesson_count} 课
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Card>
        ) : loading && !detail ? (
          <Card>正在加载 Stage 1 课程规划…</Card>
        ) : detail ? (
          <>
            {/* 5-Card Clickable Stage 1 Stepper (A0 / A1 / A2 / A3 / A4) */}
            <Stage1Stepper
              detail={detail}
              liveJob={projectLiveJob}
              activeTab={activeTab}
              onSelectTab={(tab) => {
                setUserPickedTab(true);
                setActiveTab(tab);
              }}
              onCancelJob={onCancelJob}
              onRunStage1={(force) => void runStage1(force)}
            />

            {/* Unmistakable Stage 1 Human Approval Gate / Full-Auto Action Banner */}
            {plan && (!detail.curriculum_approved || detail.execution_mode === 'auto') && !isStage1Running && (
              <ApprovalGateBar
                approved={detail.curriculum_approved}
                title={
                  detail.execution_mode === 'auto'
                    ? '⚡ 全自动直出模式 · 随时可一键全自动批量出片，或切回「半自动步进」逐节精修'
                    : '⏸ 半自动审核闸门 · 确认大纲无误后点击放行，即可解锁单课视频生产'
                }
                description={`当前已勾选 ${checkedIds.size} / ${flatLessons.length} 节课${openAuditCount > 0 ? ` · A4 有 ${openAuditCount} 条可选优化建议（可直接点「一键全部修订 + 复审」或跳过直接继续）` : ' · 审计已通过'}。`}
                actions={
                  <>
                    {openAuditCount > 0 && activeTab !== 'a4' && (
                      <Button
                        size="sm"
                        onClick={() => {
                          setUserPickedTab(true);
                          setActiveTab('a4');
                        }}
                      >
                        查看 A4 建议 ({openAuditCount})
                      </Button>
                    )}
                    {activeTab !== 'a3' && (
                      <Button
                        size="sm"
                        onClick={() => {
                          setUserPickedTab(true);
                          setActiveTab('a3');
                        }}
                      >
                        去 A3 勾选课时
                      </Button>
                    )}
                    {detail.execution_mode === 'auto' ? (
                      <>
                        <Button
                          size="sm"
                          icon={<Check size={14} />}
                          onClick={approveCurriculum}
                        >
                          仅放行进单课工坊
                        </Button>
                        <Button
                          variant="primary"
                          icon={<Zap size={15} />}
                          onClick={() => void produceSelectedAuto()}
                        >
                          ⚡ 全自动批量出片 ({checkedIds.size} 课)
                        </Button>
                      </>
                    ) : (
                      <Button
                        variant="success"
                        icon={<Check size={15} />}
                        onClick={approveCurriculum}
                      >
                        确认放行已选 {checkedIds.size} 节课生产
                      </Button>
                    )}
                  </>
                }
              />
            )}

            {/* Persistent Batch Queue & Project LLM Token Audit Bar */}
            {(detail.batch_queue || (detail.audit_summary && detail.audit_summary.totals.calls > 0)) && (
              <Card style={{ marginBottom: 14, padding: '12px 14px' }}>
                {detail.batch_queue && (
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 10,
                      flexWrap: 'wrap',
                      marginBottom:
                        detail.audit_summary && detail.audit_summary.totals.calls > 0 ? 10 : 0,
                      paddingBottom:
                        detail.audit_summary && detail.audit_summary.totals.calls > 0 ? 10 : 0,
                      borderBottom:
                        detail.audit_summary && detail.audit_summary.totals.calls > 0
                          ? '1px solid var(--border-subtle)'
                          : undefined,
                    }}
                  >
                    <div>
                      <div style={{ fontWeight: 700, fontSize: 13 }}>
                        📦 持久化批量生产队列（状态：{detail.batch_queue.status}）
                      </div>
                      <div className="mono card-sub" style={{ marginTop: 2 }}>
                        总计 {detail.batch_queue.lesson_ids.length} 课 · 已交付{' '}
                        {detail.batch_queue.completed_lessons.length} · 已跳过{' '}
                        {detail.batch_queue.skipped_lessons.length} · 失败隔离{' '}
                        {Object.keys(detail.batch_queue.failed_lessons || {}).length}
                        {detail.batch_queue.current_lesson_id
                          ? ` · 当前：${detail.batch_queue.current_lesson_id}`
                          : ''}
                      </div>
                      {detail.batch_queue.halt_reason && (
                        <div style={{ color: '#DC2626', fontSize: 12, marginTop: 3 }}>
                          熔断/暂停原因：{detail.batch_queue.halt_reason}
                        </div>
                      )}
                    </div>
                    {!isStage1Running &&
                      detail.batch_queue.status !== 'COMPLETED' && (
                        <Button
                          size="sm"
                          variant="primary"
                          icon={<Play size={13} />}
                          onClick={async () => {
                            try {
                              const job = await apiRequest<JobRecord>(
                                `/api/projects/${encodeURIComponent(detail.project_id)}/batch-queue/resume?retry_failed=true`,
                                { method: 'POST' },
                              );
                              toast('已启动断点续跑批量队列（含失败课时重试）', 'info');
                              attachedJobIdRef.current = job.job_id;
                              onTrackJob(job, () => void loadDetail(true));
                            } catch (err) {
                              toast(err instanceof Error ? err.message : String(err), 'error');
                            }
                          }}
                        >
                          断点续跑 / 重试失败课
                        </Button>
                      )}
                  </div>
                )}

                {detail.audit_summary && detail.audit_summary.totals.calls > 0 && (
                  <div>
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        flexWrap: 'wrap',
                        marginBottom: 6,
                      }}
                    >
                      <span style={{ fontWeight: 700, fontSize: 13 }}>
                        📊 项目 LLM 模型指纹与 Token 审计
                      </span>
                      <span className="mono" style={{ fontSize: 12, color: '#475569' }}>
                        总调用 {detail.audit_summary.totals.calls} 次（成功{' '}
                        {detail.audit_summary.totals.success_calls} / 失败{' '}
                        {detail.audit_summary.totals.failed_calls}）· 总计{' '}
                        {detail.audit_summary.totals.total_tokens.toLocaleString()} tokens（输入{' '}
                        {detail.audit_summary.totals.prompt_tokens.toLocaleString()} / 输出{' '}
                        {detail.audit_summary.totals.completion_tokens.toLocaleString()}）
                      </span>
                    </div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                      {Object.entries(detail.audit_summary.by_stage).map(([stKey, b]) => (
                        <Badge key={stKey} tone="blue">
                          {stKey}: {b.models.join('/') || '-'} · {b.total_tokens.toLocaleString()} tok ({b.calls}次)
                        </Badge>
                      ))}
                    </div>
                  </div>
                )}
              </Card>
            )}

            {/* A0 Artifact Panel */}
            {activeTab === 'a0' && <A0SourcePanel detail={detail} />}

            {/* A1 Artifact Panel */}
            {activeTab === 'a1' && (
              <A1StructurePanel
                detail={detail}
                isRunning={isStage1Running}
                onRunStage1={(force) => void runStage1(force)}
                onJumpToA2={() => {
                  setUserPickedTab(true);
                  setActiveTab('a2');
                }}
              />
            )}

            {/* A2 Artifact Panel */}
            {activeTab === 'a2' && (
              <A2ChaptersPanel
                detail={detail}
                liveJob={projectLiveJob}
                isRunning={isStage1Running}
                onRunStage1={(force) => void runStage1(force)}
              />
            )}

            {/* A3 Artifact Panel: Curriculum Plan & Approval Gate */}
            {activeTab === 'a3' &&
              (!plan ? (
                <Card style={{ textAlign: 'center', padding: '48px 24px' }}>
                  <div style={{ fontSize: 17, fontWeight: 700, marginBottom: 8 }}>
                    {isStage1Running
                      ? '正在等待 A2 完成并进入 A3 课程大纲规划…'
                      : '尚未生成 A3 课程大纲产物（curriculum_plan.json）'}
                  </div>
                  <div className="card-sub" style={{ marginBottom: 18 }}>
                    你可以点击上方 <strong>A0 / A1 / A2</strong> 卡片随时查看已完成的源文档、章节结构与逐章知识点
                  </div>
                  {!isStage1Running && (
                    <Button
                      variant="primary"
                      icon={<Play size={15} />}
                      onClick={() => void runStage1(false)}
                    >
                      {hasPartialProgress ? '断点续跑 Stage 1 生成大纲' : '启动 Stage 1 规划课程大纲'}
                    </Button>
                  )}
                </Card>
              ) : (
                <>
                  {/* 4 KPI Cards */}
                  <div className="grid-4" style={{ marginBottom: 20 }}>
                    <Card>
                      <div
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 6,
                        }}
                      >
                        <div className="card-sub">核心知识点覆盖率</div>
                        {allKps.length > 0 && (
                          <Button size="sm" variant="ghost" onClick={() => setAllKpsModalOpen(true)}>
                            全部 {allKps.length} 项 →
                          </Button>
                        )}
                      </div>
                      <div
                        style={{
                          fontSize: 28,
                          fontWeight: 700,
                          color: 'var(--accent-green)',
                          marginTop: 4,
                        }}
                      >
                        {corePct}%
                      </div>
                      <div className="card-sub">
                        Core{' '}
                        {cov?.core?.covered_count ??
                          cov?.core?.covered ??
                          (cov?.core
                            ? Math.round((cov.core.coverage_rate ?? 0) * cov.core.total)
                            : '-')}{' '}
                        / {cov?.core?.total ?? '-'}
                      </div>
                    </Card>
                    <Card>
                      <div className="card-sub">规划课时总数</div>
                      <div style={{ fontSize: 28, fontWeight: 700, marginTop: 4 }}>
                        {flatLessons.length} 节
                      </div>
                      <div className="card-sub">预计总时长 {totalMin} 分钟</div>
                    </Card>
                    <Card>
                      <div className="card-sub">前置依赖关系</div>
                      <div style={{ fontSize: 28, fontWeight: 700, marginTop: 4 }}>
                        {edgeCount} 条
                      </div>
                      <div className="card-sub">知识点 DAG 拓扑无环</div>
                    </Card>
                    <Card>
                      <div
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                        }}
                      >
                        <div className="card-sub">A4 审计结论</div>
                        {detail.curriculum_audit && (
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => {
                              setUserPickedTab(true);
                              setActiveTab('a4');
                            }}
                          >
                            看详情 →
                          </Button>
                        )}
                      </div>
                      <div style={{ marginTop: 10 }}>
                        <Badge
                          tone={
                            detail.curriculum_audit?.verdict === 'PASS'
                              ? 'green'
                              : detail.curriculum_audit
                                ? 'amber'
                                : 'gray'
                          }
                        >
                          {detail.curriculum_audit?.verdict || '已规划'}
                        </Badge>
                      </div>
                      <div className="card-sub" style={{ marginTop: 6 }}>
                        {detail.curriculum_approved ? '✓ 已人工放行' : '⏸ 等待勾选放行'}
                      </div>
                    </Card>
                  </div>

                  {/* Split Tree + Lesson Spec Inspector */}
                  <div className="split-main-aside">
                    <Card>
                      <CardHeader
                        title={plan.course_title}
                        subtitle="勾选要生产的课时，点击任意课时可在右侧审核或手动修改其大纲规格"
                        right={
                          <div style={{ display: 'flex', gap: 6 }}>
                            <Button
                              size="sm"
                              onClick={() =>
                                setCheckedIds(new Set(flatLessons.map((x) => x.lesson.lesson_id)))
                              }
                            >
                              全选
                            </Button>
                            <Button size="sm" onClick={() => setCheckedIds(new Set())}>
                              清空
                            </Button>
                          </div>
                        }
                      />

                      {plan.modules.map((mod) => (
                        <div key={mod.module_id} style={{ marginBottom: 14 }}>
                          <div
                            style={{
                              padding: '8px 12px',
                              borderRadius: 8,
                              background: 'var(--bg-canvas)',
                              fontSize: 13,
                              fontWeight: 700,
                              color: 'var(--text-secondary)',
                              marginBottom: 8,
                            }}
                          >
                            {mod.module_id} · {mod.module_title}
                          </div>
                          {mod.chapters
                            .flatMap((ch) => ch.lessons)
                            .map((les) => {
                              const isSel = selectedEntry?.lesson.lesson_id === les.lesson_id;
                              const st = lessonStatusMap[les.lesson_id];
                              return (
                                <div
                                  key={les.lesson_id}
                                  className={`lesson-row-card ${isSel ? 'selected' : ''}`.trim()}
                                  onClick={() => {
                                    setSelectedLessonId(les.lesson_id);
                                    setEditing(false);
                                  }}
                                >
                                  <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                                    <input
                                      type="checkbox"
                                      checked={checkedIds.has(les.lesson_id)}
                                      onClick={(e) => e.stopPropagation()}
                                      onChange={() => toggleChecked(les.lesson_id)}
                                    />
                                    <Badge tone="blue">{les.lesson_id}</Badge>
                                    <strong style={{ flex: 1 }}>{les.lesson_title}</strong>
                                    <span className="card-sub">{les.duration_minutes} 分钟</span>
                                    {st?.is_delivered && <Badge tone="green">✓ 已出片</Badge>}
                                  </div>
                                  <div
                                    className="card-sub"
                                    style={{ marginTop: 6, paddingLeft: 24, lineHeight: 1.5 }}
                                  >
                                    {(les.learning_objectives || []).join(' · ') ||
                                      '点击右侧查看或编辑本课大纲'}
                                  </div>
                                </div>
                              );
                            })}
                        </div>
                      ))}
                    </Card>

                    {/* Right Inspector & Inline Manual Editor */}
                    <Card>
                      {selectedEntry ? (
                        <>
                          <CardHeader
                            title={`${selectedEntry.lesson.lesson_id} 课时规格`}
                            subtitle={selectedEntry.chapterTitle}
                            right={
                              !editing ? (
                                <Button
                                  size="sm"
                                  icon={<Edit3 size={13} />}
                                  onClick={() => startEdit(selectedEntry.lesson)}
                                >
                                  手动编辑
                                </Button>
                              ) : (
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  icon={<X size={13} />}
                                  onClick={() => setEditing(false)}
                                >
                                  取消
                                </Button>
                              )
                            }
                          />

                          {!editing ? (
                            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                              <div>
                                <div className="field-label">课时标题</div>
                                <div style={{ fontWeight: 700, fontSize: 15 }}>
                                  {selectedEntry.lesson.lesson_title}
                                </div>
                              </div>
                              <div>
                                <div className="field-label">学习目标</div>
                                <ul
                                  style={{
                                    paddingLeft: 18,
                                    color: 'var(--text-secondary)',
                                    fontSize: 13,
                                  }}
                                >
                                  {(selectedEntry.lesson.learning_objectives || []).map(
                                    (obj, idx) => (
                                      <li key={idx} style={{ marginBottom: 4 }}>
                                        {obj}
                                      </li>
                                    ),
                                  )}
                                </ul>
                              </div>
                              {(selectedEntry.lesson.visualization_requirements || []).length >
                                0 && (
                                <div>
                                  <div className="field-label">白板可视化建议</div>
                                  <div style={{ color: 'var(--text-secondary)', fontSize: 13 }}>
                                    {(selectedEntry.lesson.visualization_requirements || []).join(
                                      '；',
                                    )}
                                  </div>
                                </div>
                              )}
                              <div>
                                <div className="field-label">
                                  绑定知识点（
                                  {(selectedEntry.lesson.knowledge_points || []).length} · 点击查看详情）
                                </div>
                                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                                  {(selectedEntry.lesson.knowledge_points || []).map((kid) => {
                                    const kpObj = kpMap[kid];
                                    return kpObj ? (
                                      <button
                                        key={kid}
                                        type="button"
                                        className="kp-pill"
                                        title="点击查看知识点详情、原文溯源与教学要求"
                                        onClick={() => setActiveKp(kpObj)}
                                      >
                                        {kid} · {kpObj.name}
                                      </button>
                                    ) : (
                                      <Badge key={kid} tone="blue">
                                        {kid}
                                      </Badge>
                                    );
                                  })}
                                </div>
                              </div>
                              <div
                                style={{
                                  paddingTop: 10,
                                  borderTop: '1px solid var(--bg-subtle)',
                                }}
                              >
                                <Button
                                  variant="primary"
                                  style={{ width: '100%' }}
                                  onClick={() =>
                                    onNavigate('studio', {
                                      projectId: detail.project_id,
                                      lessonId: selectedEntry.lesson.lesson_id,
                                    })
                                  }
                                >
                                  进入 {selectedEntry.lesson.lesson_id} 单课生产工坊 →
                                </Button>
                              </div>
                            </div>
                          ) : (
                            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                              <div>
                                <label className="field-label">课时标题</label>
                                <input
                                  className="input"
                                  value={draftTitle}
                                  onChange={(e) => setDraftTitle(e.target.value)}
                                />
                              </div>
                              <div>
                                <label className="field-label">建议时长（分钟）</label>
                                <input
                                  className="input mono"
                                  type="number"
                                  min={3}
                                  max={90}
                                  value={draftDuration}
                                  onChange={(e) => setDraftDuration(Number(e.target.value))}
                                />
                              </div>
                              <div>
                                <label className="field-label">学习目标（每行一条）</label>
                                <textarea
                                  className="textarea"
                                  rows={3}
                                  value={draftObjectives}
                                  onChange={(e) => setDraftObjectives(e.target.value)}
                                />
                              </div>
                              <div>
                                <label className="field-label">可视化要求（每行一条）</label>
                                <textarea
                                  className="textarea"
                                  rows={2}
                                  value={draftVisReqs}
                                  onChange={(e) => setDraftVisReqs(e.target.value)}
                                />
                              </div>
                              <div>
                                <label className="field-label">实战案例（每行一条）</label>
                                <textarea
                                  className="textarea"
                                  rows={3}
                                  value={draftExamples}
                                  onChange={(e) => setDraftExamples(e.target.value)}
                                />
                              </div>
                              <Button
                                variant="primary"
                                loading={saving}
                                icon={<Save size={14} />}
                                onClick={saveLessonEdit}
                              >
                                保存大纲修改并校验覆盖率
                              </Button>
                            </div>
                          )}
                        </>
                      ) : (
                        <div className="card-sub">请从左侧选择一节课</div>
                      )}
                    </Card>
                  </div>
                </>
              ))}

            {/* A4 Artifact Panel: Independent Pedagogical Audit + Surgical Revision */}
            {activeTab === 'a4' && (
              <A4AuditPanel
                detail={detail}
                kpMap={kpMap}
                liveJob={projectLiveJob}
                isRunning={isStage1Running}
                onSelectKp={(kp) => setActiveKp(kp)}
                onJumpToA3={(lessonId) => {
                  setUserPickedTab(true);
                  setActiveTab('a3');
                  if (lessonId) {
                    setSelectedLessonId(lessonId);
                    setEditing(false);
                  }
                }}
                onReload={() => loadDetail(true)}
                onTrackJob={onTrackJob}
              />
            )}
          </>
        ) : null}
      </main>

      {/* Browse All Extracted Knowledge Points Modal */}
      <KnowledgeListModal
        open={allKpsModalOpen}
        title={`${detail?.course_title || ''} · 全部提取知识点`}
        points={allKps}
        onClose={() => setAllKpsModalOpen(false)}
        onSelectKp={(kp) => setActiveKp(kp)}
      />

      {/* Single Knowledge Point Detail Modal */}
      <KnowledgePointModal
        kp={activeKp}
        kpMap={kpMap}
        onClose={() => setActiveKp(null)}
        onSelectKp={(kp) => setActiveKp(kp)}
      />
    </>
  );
}
