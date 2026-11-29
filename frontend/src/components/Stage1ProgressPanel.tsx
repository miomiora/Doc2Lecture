import { useState } from 'react';
import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  ChevronRight,
  Clock,
  Loader2,
  Play,
  Square,
  Terminal,
} from 'lucide-react';
import { apiRequest } from '../api/client';
import type { ChapterProgressItem, JobRecord, KnowledgePoint, ProjectDetail } from '../types';
import { Badge } from './Badge';
import { Button } from './Button';
import { Card, CardHeader } from './Card';
import { KnowledgeListModal, KnowledgePointModal } from './KnowledgePointModal';
import { ProgressBar } from './ProgressBar';
import { useToast } from './ToastStack';

export interface Stage1ProgressPanelProps {
  detail: ProjectDetail;
  liveJob: JobRecord | null;
  onCancelJob: (jobId: string) => void;
  onRetryStage1: (force?: boolean) => void;
}

export function Stage1ProgressPanel({
  detail,
  liveJob,
  onCancelJob,
  onRetryStage1,
}: Stage1ProgressPanelProps) {
  const { toast } = useToast();
  const [inspectChapter, setInspectChapter] = useState<ChapterProgressItem | null>(null);
  const [chapterKps, setChapterKps] = useState<KnowledgePoint[]>([]);
  const [loadingChapterKps, setLoadingChapterKps] = useState(false);
  const [activeKp, setActiveKp] = useState<KnowledgePoint | null>(null);

  async function openChapterKps(ch: ChapterProgressItem) {
    if (ch.status !== 'SUCCESS' || ch.kp_count <= 0) return;
    setInspectChapter(ch);
    setChapterKps([]);
    setLoadingChapterKps(true);
    try {
      const res = await apiRequest<{ knowledge_points?: KnowledgePoint[] }>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/chapters/${encodeURIComponent(ch.chapter_id)}/knowledge`,
      );
      setChapterKps(res.knowledge_points || []);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
      setInspectChapter(null);
    } finally {
      setLoadingChapterKps(false);
    }
  }

  const chapterKpMap = Object.fromEntries(chapterKps.map((k) => [k.knowledge_id, k]));

  const job = liveJob || detail.active_job || detail.latest_job || null;
  const isRunning = Boolean(job && (job.status === 'RUNNING' || job.status === 'PENDING'));
  const isFailed = Boolean(job && job.status === 'FAILED');
  const isCancelled = Boolean(job && job.status === 'CANCELLED');

  const steps = detail.steps || {};
  const chapters = detail.chapter_progress || [];
  const totalChapters = chapters.length;
  const doneChapters = chapters.filter((c) => c.status === 'SUCCESS').length;
  const runningChapters = chapters.filter((c) => c.status === 'RUNNING').length;
  const totalKps = chapters.reduce((acc, c) => acc + (c.kp_count || 0), 0);

  const a0Status = steps['A0_parse_pdf']?.status || (detail.total_pages > 0 ? 'SUCCESS' : 'PENDING');
  const a1Status =
    steps['A1_book_structure']?.status || (detail.book_structure ? 'SUCCESS' : 'PENDING');
  const a2Status =
    totalChapters > 0 && doneChapters === totalChapters
      ? 'SUCCESS'
      : runningChapters > 0 || doneChapters > 0
        ? 'RUNNING'
        : a1Status === 'SUCCESS' && isRunning
          ? 'RUNNING'
          : 'PENDING';
  const a3Status =
    steps['A3_curriculum_and_audit']?.status || (detail.curriculum_plan ? 'SUCCESS' : 'PENDING');

  // Compute smooth overall percentage
  let overallPct = 5;
  if (a0Status === 'SUCCESS') overallPct = 15;
  if (a1Status === 'SUCCESS') overallPct = 28;
  if (totalChapters > 0) {
    overallPct = 28 + Math.round((doneChapters / totalChapters) * 52);
  }
  if (a3Status === 'RUNNING') overallPct = Math.max(overallPct, 85);
  if (a3Status === 'SUCCESS' || detail.curriculum_plan) overallPct = 100;

  const phaseCards = [
    {
      code: 'A0',
      title: '文档解析入库',
      desc: `共 ${detail.total_pages} 页（${detail.source_files.length} 份资料）`,
      status: a0Status,
    },
    {
      code: 'A1',
      title: '全书结构识别',
      desc: detail.book_structure
        ? `已识别 ${totalChapters} 个章节`
        : a1Status === 'RUNNING'
          ? '大模型分析目录中…'
          : '等待识别',
      status: a1Status,
    },
    {
      code: 'A2',
      title: '逐章知识点提取',
      desc:
        totalChapters > 0
          ? `已完成 ${doneChapters} / ${totalChapters} 章 · ${totalKps} 个知识点`
          : '等待章节列表',
      status: a2Status,
    },
    {
      code: 'A3/A4',
      title: '课程规划与审计',
      desc:
        a3Status === 'SUCCESS'
          ? '规划与独立审计完成'
          : a3Status === 'RUNNING'
            ? '生成大纲、依赖图与审计中…'
            : a3Status === 'NEEDS_REVIEW'
              ? '存在待人工复核项'
              : '等待知识点汇总',
      status: a3Status,
    },
  ];

  function renderStatusBadge(status: string) {
    if (status === 'SUCCESS') return <Badge tone="green">✓ 完成</Badge>;
    if (status === 'RUNNING') {
      return (
        <Badge tone="blue">
          <Loader2 size={11} className="spin" /> 进行中
        </Badge>
      );
    }
    if (status === 'FAILED') return <Badge tone="red">✗ 失败</Badge>;
    if (status === 'NEEDS_REVIEW') return <Badge tone="amber">待人工复核</Badge>;
    return <Badge tone="gray">等待中</Badge>;
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      {/* Top Live Status & 4-Phase Step Progress */}
      <Card>
        <CardHeader
          title={
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              {isRunning ? (
                <Loader2 size={18} className="spin" color="#2563EB" />
              ) : isFailed ? (
                <AlertTriangle size={18} color="#DC2626" />
              ) : (
                <BookOpen size={18} color="#2563EB" />
              )}
              <span>
                {isRunning
                  ? `Stage 1 正在自动提取知识点并规划课程大纲（${overallPct}%）`
                  : isFailed
                    ? 'Stage 1 执行中断（已完成步骤已缓存，可直接断点续跑）'
                    : isCancelled
                      ? 'Stage 1 任务已取消（已完成步骤已缓存，可随时继续）'
                      : 'Stage 1 中间执行进度'}
              </span>
            </div>
          }
          subtitle={
            job
              ? `任务 ${job.job_id} · ${job.logs[job.logs.length - 1] || '实时同步中（每 5 秒自动刷新）'}`
              : '每 5 秒自动同步后端步骤状态与章节提取结果'
          }
          right={
            isRunning && job ? (
              <Button
                variant="danger"
                size="sm"
                icon={<Square size={13} />}
                onClick={() => onCancelJob(job.job_id)}
              >
                取消任务
              </Button>
            ) : (
              <Button
                variant="primary"
                size="sm"
                icon={<Play size={14} />}
                onClick={() => onRetryStage1(false)}
              >
                {doneChapters > 0 ? '断点续跑 Stage 1' : '重新运行 Stage 1'}
              </Button>
            )
          }
        />

        <div style={{ marginBottom: 16 }}>
          <ProgressBar
            percent={overallPct}
            tone={isFailed ? 'amber' : overallPct === 100 ? 'green' : 'blue'}
          />
        </div>

        <div className="grid-4">
          {phaseCards.map((pc) => (
            <div
              key={pc.code}
              className={`para-card ${pc.status === 'RUNNING' ? 'editing' : ''}`.trim()}
              style={{ marginBottom: 0 }}
            >
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  marginBottom: 6,
                }}
              >
                <strong className="mono" style={{ fontSize: 12 }}>
                  {pc.code} · {pc.title}
                </strong>
                {renderStatusBadge(pc.status)}
              </div>
              <div className="card-sub">{pc.desc}</div>
            </div>
          ))}
        </div>

        {(isFailed || isCancelled) && job?.error && (
          <div
            className="para-card warn"
            style={{ marginTop: 14, marginBottom: 0, color: '#991B1B', background: '#FEF2F2', borderColor: '#FECACA' }}
          >
            <strong>中断原因：</strong> {job.error}
          </div>
        )}
      </Card>

      {/* Split: Left = Live Chapter Extraction Progress, Right = Live Logs Console */}
      <div className="split-main-aside">
        <Card>
          <CardHeader
            title={`章节结构与逐章知识点提取进度${totalChapters ? `（${doneChapters} / ${totalChapters}）` : ''}`}
            subtitle={
              detail.book_structure?.book_title
                ? `已识别书名：《${detail.book_structure.book_title}》 · 累计提取 ${totalKps} 个知识点`
                : '正在等待 A1 识别全书目录与页码切分…（整本大 PDF 约需 20~60 秒）'
            }
          />

          {chapters.length === 0 ? (
            <div
              className="para-card"
              style={{
                textAlign: 'center',
                padding: '32px 16px',
                color: 'var(--text-muted)',
                marginBottom: 0,
              }}
            >
              {isRunning ? (
                <div style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                  <Loader2 size={15} className="spin" />
                  <span>正在识别全书章节结构，完成后将在此处实时列出每一章的提取进度…</span>
                </div>
              ) : (
                '尚未生成章节结构，请点击上方按钮启动 Stage 1。'
              )}
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: 420, overflowY: 'auto' }}>
              {chapters.map((ch) => {
                const canInspect = ch.status === 'SUCCESS' && ch.kp_count > 0;
                return (
                  <div
                    className={`basket-row ${canInspect ? 'clickable-row' : ''}`.trim()}
                    key={ch.chapter_id}
                    title={canInspect ? '点击查看本章已提取的全部知识点与详情' : undefined}
                    onClick={() => canInspect && void openChapterKps(ch)}
                  >
                    <span style={{ flexShrink: 0 }}>
                      {ch.status === 'SUCCESS' ? (
                        <CheckCircle2 size={15} color="#059669" />
                      ) : ch.status === 'RUNNING' ? (
                        <Loader2 size={15} className="spin" color="#2563EB" />
                      ) : ch.status === 'FAILED' ? (
                        <AlertTriangle size={15} color="#DC2626" />
                      ) : (
                        <Clock size={15} color="#94A3B8" />
                      )}
                    </span>
                    <Badge tone={ch.status === 'SUCCESS' ? 'green' : ch.status === 'RUNNING' ? 'blue' : 'gray'}>
                      {ch.chapter_id}
                    </Badge>
                    <span className="basket-row-name" title={ch.title}>
                      {ch.title}
                    </span>
                    <span className="mono card-sub" style={{ flexShrink: 0 }}>
                      P{ch.start_pdf_page ?? '?'}~P{ch.end_pdf_page ?? '?'}
                    </span>
                    {ch.status === 'SUCCESS' ? (
                      <Badge tone="green">{ch.kp_count} 个知识点</Badge>
                    ) : ch.status === 'RUNNING' ? (
                      <Badge tone="blue">提取中…</Badge>
                    ) : ch.status === 'FAILED' ? (
                      <Badge tone="red">失败</Badge>
                    ) : (
                      <Badge tone="gray">排队中</Badge>
                    )}
                    {canInspect && <ChevronRight size={14} color="#94A3B8" style={{ flexShrink: 0 }} />}
                  </div>
                );
              })}
            </div>
          )}
        </Card>

        <Card>
          <CardHeader
            title={
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Terminal size={15} /> 实时执行日志
              </span>
            }
            subtitle={job ? `任务状态：${job.status}` : '暂无运行日志'}
          />
          <div
            className="mono"
            style={{
              background: '#1E293B',
              color: '#E2E8F0',
              borderRadius: 10,
              padding: '12px 14px',
              fontSize: 12,
              lineHeight: 1.65,
              minHeight: 260,
              maxHeight: 420,
              overflowY: 'auto',
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
            }}
          >
            {job && job.logs.length > 0 ? (
              job.logs.map((line, i) => <div key={i}>{line}</div>)
            ) : (
              <div style={{ color: '#94A3B8' }}>等待任务输出日志…</div>
            )}
          </div>
        </Card>
      </div>
      {/* Chapter Knowledge Points List Modal */}
      <KnowledgeListModal
        open={Boolean(inspectChapter)}
        title={
          inspectChapter
            ? `${inspectChapter.chapter_id} · ${inspectChapter.title}`
            : '章节知识点'
        }
        subtitle={
          inspectChapter
            ? `页码 P${inspectChapter.start_pdf_page ?? '?'}~P${inspectChapter.end_pdf_page ?? '?'} · 共提取 ${inspectChapter.kp_count} 个知识点，点击任意一项查看详情`
            : undefined
        }
        points={chapterKps}
        loading={loadingChapterKps}
        onClose={() => setInspectChapter(null)}
        onSelectKp={(kp) => setActiveKp(kp)}
      />

      {/* Single Knowledge Point Detail Modal */}
      <KnowledgePointModal
        kp={activeKp}
        kpMap={chapterKpMap}
        onClose={() => setActiveKp(null)}
        onSelectKp={(kp) => setActiveKp(kp)}
      />
    </div>
  );
}
