import { useEffect, useState } from 'react';
import {
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  Loader2,
  Play,
  Square,
  Terminal,
} from 'lucide-react';
import type { JobRecord, ProjectDetail } from '../../types';
import { Badge, Button, Card, ProgressBar } from '../../components';

export type Stage1TabKey = 'a0' | 'a1' | 'a2' | 'a3' | 'a4';

export interface Stage1StepperProps {
  detail: ProjectDetail;
  liveJob: JobRecord | null;
  activeTab: Stage1TabKey;
  onSelectTab: (tab: Stage1TabKey) => void;
  onCancelJob: (jobId: string) => void;
  onRunStage1: (force?: boolean) => void;
}

function detectLiveStage1Phase(liveJob: JobRecord | null): Stage1TabKey | null {
  if (!liveJob) return null;
  if (liveJob.stage === 'a4_revise' || liveJob.stage === 'a4_reaudit') return 'a4';
  if (liveJob.stage && liveJob.stage !== 'stage1') return null;
  const logs = liveJob.logs || [];
  for (let i = logs.length - 1; i >= 0; i -= 1) {
    const line = logs[i] || '';
    if (line.includes('[A4]')) return 'a4';
    if (line.includes('[A3]')) return 'a3';
    if (line.includes('[A2]')) return 'a2';
    if (line.includes('[A1]')) return 'a1';
    if (line.includes('[A0]')) return 'a0';
  }
  return null;
}

export function computeStage1Statuses(detail: ProjectDetail, liveJob: JobRecord | null) {
  const isRunning = Boolean(
    liveJob &&
      (liveJob.status === 'RUNNING' ||
        liveJob.status === 'PENDING' ||
        liveJob.status === 'WAITING_QUOTA'),
  );
  const livePhase = isRunning ? detectLiveStage1Phase(liveJob) : null;
  const steps = detail.steps || {};
  const chapters = detail.chapter_progress || [];
  const totalChapters = chapters.length;
  const doneChapters = chapters.filter((c) => c.status === 'SUCCESS').length;
  const failedChapters = chapters.filter((c) => c.status === 'FAILED').length;
  const runningChapters = chapters.filter((c) => c.status === 'RUNNING').length;
  const totalKps =
    detail.knowledge_master?.knowledge_points?.length ||
    chapters.reduce((acc, c) => acc + (c.kp_count || 0), 0);

  const a0Status =
    livePhase === 'a0'
      ? 'RUNNING'
      : steps['A0_parse_pdf']?.status || (detail.total_pages > 0 ? 'SUCCESS' : 'PENDING');
  const a1Status =
    livePhase === 'a1'
      ? 'RUNNING'
      : steps['A1_book_structure']?.status || (detail.book_structure ? 'SUCCESS' : 'PENDING');
  const a2Status =
    livePhase === 'a2'
      ? 'RUNNING'
      : failedChapters > 0 && !isRunning
        ? 'FAILED'
        : totalChapters > 0 && doneChapters === totalChapters
          ? 'SUCCESS'
          : runningChapters > 0 || doneChapters > 0 || (a1Status === 'SUCCESS' && isRunning)
            ? 'RUNNING'
            : 'PENDING';

  const a3Raw = steps['A3_curriculum_and_audit']?.status;
  const a3Status =
    livePhase === 'a3'
      ? 'RUNNING'
      : detail.curriculum_plan
        ? 'SUCCESS'
        : a3Raw === 'RUNNING'
          ? 'RUNNING'
          : a3Raw === 'FAILED'
            ? 'FAILED'
            : 'PENDING';

  const a4Status =
    livePhase === 'a4'
      ? 'RUNNING'
      : detail.curriculum_audit
        ? detail.curriculum_audit.verdict === 'PASS'
          ? 'SUCCESS'
          : 'NEEDS_REVIEW'
        : a3Raw === 'RUNNING' && detail.curriculum_plan
          ? 'RUNNING'
          : 'PENDING';

  let overallPct = 0;
  if (a0Status === 'SUCCESS') overallPct = 15;
  if (a1Status === 'SUCCESS') overallPct = 28;
  if (totalChapters > 0) overallPct = 28 + Math.round((doneChapters / totalChapters) * 44);
  if (a3Status === 'RUNNING') overallPct = Math.max(overallPct, 80);
  if (a3Status === 'SUCCESS') overallPct = 90;
  if (detail.curriculum_audit && a4Status !== 'RUNNING') overallPct = 100;

  return {
    isRunning,
    livePhase,
    totalChapters,
    doneChapters,
    failedChapters,
    totalKps,
    a0Status,
    a1Status,
    a2Status,
    a3Status,
    a4Status,
    overallPct,
  };
}

function StatusPill({ status }: { status: string }) {
  if (status === 'SUCCESS') return <Badge tone="green">✓ 完成</Badge>;
  if (status === 'RUNNING') {
    return (
      <Badge tone="blue">
        <Loader2 size={11} className="spin" /> 进行中
      </Badge>
    );
  }
  if (status === 'FAILED') return <Badge tone="red">✗ 失败</Badge>;
  if (status === 'NEEDS_REVIEW') return <Badge tone="amber">待复核</Badge>;
  return <Badge tone="gray">等待中</Badge>;
}

export function Stage1Stepper({
  detail,
  liveJob,
  activeTab,
  onSelectTab,
  onCancelJob,
  onRunStage1,
}: Stage1StepperProps) {
  const [logsOpen, setLogsOpen] = useState(false);
  const [elapsedSec, setElapsedSec] = useState(0);

  const st = computeStage1Statuses(detail, liveJob);
  const isFailed = Boolean(liveJob && liveJob.status === 'FAILED');
  const isCancelled = Boolean(liveJob && liveJob.status === 'CANCELLED');
  const isStage1Job = Boolean(liveJob && (!liveJob.stage || liveJob.stage === 'stage1'));
  const displayPct =
    st.isRunning && typeof liveJob?.progress === 'number'
      ? liveJob.progress
      : st.overallPct;

  useEffect(() => {
    if (!st.isRunning || !liveJob?.created_at) {
      setElapsedSec(0);
      return;
    }
    const startMs = Date.parse(liveJob.created_at) || Date.now();
    const update = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - startMs) / 1000)));
    update();
    const t = window.setInterval(update, 1000);
    return () => window.clearInterval(t);
  }, [st.isRunning, liveJob?.created_at]);

  const sm = detail.step_models;
  const stepsRec = detail.steps || {};
  const a2Engines = Array.from(
    new Set(
      Object.entries(stepsRec)
        .filter(([k]) => k.startsWith('A2_extract_'))
        .flatMap(([, v]) => v.fingerprint?.engines || []),
    ),
  );
  const resolveModelTag = (stepKey: string | null, cfgKey: string, overrideEngines?: string[]) => {
    const engines = overrideEngines?.length
      ? overrideEngines
      : stepKey
        ? stepsRec[stepKey]?.fingerprint?.engines || []
        : [];
    if (engines.length > 0) {
      const localOnly = engines.every((e) => e.startsWith('local:'));
      return `${localOnly ? '⚙' : '🤖'} ${engines.join(' + ')}`;
    }
    const cfg = sm?.[cfgKey];
    if (!cfg) return '';
    return `${cfg.kind === 'local' ? '⚙' : '🤖'} ${cfg.model}`;
  };

  const activeLlmOp = (liveJob?.active_ops || []).find((o) => o.kind === 'llm' && o.model);
  const liveOperatingModel = activeLlmOp?.model || liveJob?.current_model || '';

  const cards: Array<{
    key: Stage1TabKey;
    code: string;
    title: string;
    desc: string;
    modelTag: string;
    status: string;
  }> = [
    {
      key: 'a0',
      code: 'A0',
      title: '文档解析',
      desc: `${detail.source_files.length} 份资料 · ${detail.total_pages} 页`,
      modelTag: resolveModelTag('A0_parse_pdf', 'A0'),
      status: st.a0Status,
    },
    {
      key: 'a1',
      code: 'A1',
      title: '全书结构',
      desc: detail.book_structure ? `已识别 ${st.totalChapters} 章` : '待识别目录结构',
      modelTag: resolveModelTag('A1_book_structure', 'A1'),
      status: st.a1Status,
    },
    {
      key: 'a2',
      code: 'A2',
      title: '逐章知识点',
      desc:
        st.totalChapters > 0
          ? `${st.doneChapters}/${st.totalChapters} 章 · ${st.totalKps} 项`
          : '待提取知识点',
      modelTag: resolveModelTag(null, 'A2', a2Engines),
      status: st.a2Status,
    },
    {
      key: 'a3',
      code: 'A3',
      title: '课程大纲',
      desc:
        st.a3Status === 'RUNNING'
          ? detail.curriculum_plan
            ? `重新规划大纲中（当前 ${detail.lesson_count} 课）…`
            : '规划大纲与依赖图中…'
          : detail.curriculum_plan
            ? `已规划 ${detail.lesson_count} 节课`
            : '待规划课程',
      modelTag: resolveModelTag('A3_curriculum_and_audit', 'A3'),
      status: st.a3Status,
    },
    {
      key: 'a4',
      code: 'A4',
      title: '独立审计',
      desc:
        st.a4Status === 'RUNNING'
          ? liveJob?.stage === 'a4_revise'
            ? '正在按建议局部修订…'
            : '正在执行独立教学审计…'
          : detail.curriculum_audit
            ? `${detail.curriculum_audit.verdict} · ${(detail.curriculum_audit.issues || []).length} 条意见`
            : '待独立教学审计',
      modelTag: resolveModelTag(null, 'A4'),
      status: st.a4Status,
    },
  ];

  const showRunStrip = st.isRunning || isFailed || isCancelled;

  return (
    <Card style={{ marginBottom: 20, padding: '16px 20px' }}>
      {/* Live Run / Error Header Strip (shown when active, failed, or cancelled) */}
      {showRunStrip && liveJob && (
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            marginBottom: 12,
            paddingBottom: 12,
            borderBottom: '1px solid var(--bg-subtle)',
            flexWrap: 'wrap',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0, flex: 1 }}>
            {st.isRunning ? (
              <Loader2 size={16} className="spin" color="#2563EB" style={{ flexShrink: 0 }} />
            ) : (
              <AlertTriangle size={16} color="#DC2626" style={{ flexShrink: 0 }} />
            )}
            <div style={{ minWidth: 0 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span style={{ fontSize: 13, fontWeight: 700 }}>
                  {st.isRunning
                    ? isStage1Job
                      ? `Stage 1 正在后台执行（${displayPct}% · 已耗时 ${elapsedSec}s）· 点击下方任意阶段卡片可随时查看对应产物`
                      : `${liveJob.title}（${displayPct}% · 已耗时 ${elapsedSec}s）`
                    : isFailed
                      ? '任务执行中断（已完成步骤已缓存，可直接断点续跑）'
                      : liveJob.error?.includes('服务关闭中断')
                        ? '服务关闭中断（已完成步骤已缓存，可点击右侧按钮继续）'
                        : '任务已手动取消（已完成步骤已缓存）'}
                </span>
                {st.isRunning && liveOperatingModel && (
                  <Badge tone="blue">
                    🤖 当前 LLM：{liveOperatingModel}
                    {liveJob.current_role ? ` (${liveJob.current_role})` : ''}
                  </Badge>
                )}
              </div>
              <div
                className="mono card-sub"
                style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                title={liveJob.error || liveJob.logs[liveJob.logs.length - 1] || ''}
              >
                {liveJob.error || liveJob.logs[liveJob.logs.length - 1] || '等待日志输出…'}
              </div>
            </div>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
            {liveJob.logs.length > 0 && (
              <Button
                size="sm"
                icon={logsOpen ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
                onClick={() => setLogsOpen((v) => !v)}
              >
                <Terminal size={12} /> 执行日志 ({liveJob.logs.length})
              </Button>
            )}
            {st.isRunning ? (
              <Button
                size="sm"
                variant="danger"
                icon={<Square size={12} />}
                onClick={() => onCancelJob(liveJob.job_id)}
              >
                取消任务
              </Button>
            ) : (
              <Button
                size="sm"
                variant="primary"
                icon={<Play size={13} />}
                onClick={() => onRunStage1(false)}
              >
                断点续跑 Stage 1
              </Button>
            )}
          </div>
        </div>
      )}

      {/* Progress Bar */}
      <div style={{ marginBottom: 14 }}>
        <ProgressBar
          percent={displayPct}
          tone={isFailed ? 'amber' : displayPct === 100 && !st.isRunning ? 'green' : 'blue'}
        />
      </div>

      {/* 5 Clickable Stage 1 Step Cards */}
      <div className="grid-5" role="tablist" aria-label="Stage 1 阶段产物切换">
        {cards.map((c) => {
          const isSelected = activeTab === c.key;
          return (
            <button
              key={c.key}
              type="button"
              role="tab"
              aria-selected={isSelected}
              className={`step-tab ${isSelected ? 'active' : ''}`.trim()}
              style={{
                flexDirection: 'column',
                alignItems: 'stretch',
                gap: 6,
                padding: '11px 13px',
              }}
              onClick={() => onSelectTab(c.key)}
            >
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                <strong className="mono" style={{ fontSize: 12, color: isSelected ? 'var(--accent-blue-dark)' : 'var(--text-primary)' }}>
                  {c.code} · {c.title}
                </strong>
                <StatusPill status={c.status} />
              </div>
              <div
                className="card-sub"
                style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                title={c.desc}
              >
                {c.desc}
              </div>
              {c.modelTag && (
                <div
                  className="mono"
                  style={{
                    fontSize: 10.5,
                    color: '#2563EB',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                  title={c.modelTag}
                >
                  {c.modelTag}
                </div>
              )}
            </button>
          );
        })}
      </div>

      {/* Collapsible Live Log Drawer */}
      {logsOpen && liveJob && liveJob.logs.length > 0 && (
        <div
          className="mono"
          style={{
            marginTop: 14,
            background: '#1E293B',
            color: '#E2E8F0',
            borderRadius: 10,
            padding: '12px 14px',
            fontSize: 12,
            lineHeight: 1.65,
            maxHeight: 240,
            overflowY: 'auto',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}
        >
          {liveJob.logs.map((line, i) => (
            <div key={i}>{line}</div>
          ))}
        </div>
      )}
    </Card>
  );
}
