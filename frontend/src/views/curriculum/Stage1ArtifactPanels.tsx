import { useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  BookOpen,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock,
  Eye,
  FileText,
  Loader2,
  Play,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Terminal,
} from 'lucide-react';
import { apiRequest } from '../../api/client';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  KnowledgeListModal,
  KnowledgePointModal,
  Modal,
  ProgressBar,
  useToast,
} from '../../components';
import type {
  AuditIssueItem,
  ChapterProgressItem,
  CurriculumLesson,
  JobRecord,
  KnowledgePoint,
  ProjectDetail,
} from '../../types';

/* ---------------------------------------------------------------------------
 * A0 · Source Document Parsing & Interactive Page Preview
 * -------------------------------------------------------------------------*/
export function A0SourcePanel({ detail }: { detail: ProjectDetail }) {
  const { toast } = useToast();
  const [pageNum, setPageNum] = useState(1);
  const [pageData, setPageData] = useState<{
    pdf_page?: number;
    source_file?: string;
    char_count?: number;
    text?: string;
  } | null>(null);
  const [loadingPage, setLoadingPage] = useState(false);

  useEffect(() => {
    setPageNum(1);
  }, [detail.project_id]);

  useEffect(() => {
    if (detail.total_pages <= 0) {
      setPageData(null);
      return;
    }
    let cancelled = false;
    setLoadingPage(true);
    void apiRequest<{ page: typeof pageData }>(
      `/api/projects/${encodeURIComponent(detail.project_id)}/pages?page=${pageNum}`,
    )
      .then((res) => {
        if (!cancelled) setPageData(res.page);
      })
      .catch((err) => {
        if (!cancelled) toast(err instanceof Error ? err.message : String(err), 'error');
      })
      .finally(() => {
        if (!cancelled) setLoadingPage(false);
      });
    return () => {
      cancelled = true;
    };
  }, [detail.project_id, detail.total_pages, pageNum, toast]);

  const toc = (detail.toc || []) as Array<{ level?: number; title?: string; pdf_page?: number }>;

  return (
    <div className="split-main-aside">
      {/* Left: Interactive Page Text Preview */}
      <Card>
        <CardHeader
          title="A0 产物 · 源文档逐页解析文本预览"
          subtitle={
            pageData
              ? `第 ${pageData.pdf_page ?? pageNum} / ${detail.total_pages} 页 · 来源：${pageData.source_file || '-'} · ${pageData.char_count ?? 0} 字符`
              : `共解析 ${detail.total_pages} 页`
          }
          right={
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <Button
                size="sm"
                disabled={pageNum <= 1}
                onClick={() => setPageNum((p) => Math.max(1, p - 1))}
              >
                <ChevronLeft size={14} /> 上一页
              </Button>
              <input
                type="number"
                className="input mono"
                style={{ width: 68, padding: '4px 8px', textAlign: 'center' }}
                min={1}
                max={Math.max(1, detail.total_pages)}
                value={pageNum}
                onChange={(e) => {
                  const v = Number(e.target.value);
                  if (v >= 1 && v <= detail.total_pages) setPageNum(v);
                }}
              />
              <Button
                size="sm"
                disabled={pageNum >= detail.total_pages}
                onClick={() => setPageNum((p) => Math.min(detail.total_pages, p + 1))}
              >
                下一页 <ChevronRight size={14} />
              </Button>
            </div>
          }
        />

        {loadingPage ? (
          <div className="card-sub">正在读取第 {pageNum} 页原文…</div>
        ) : pageData?.text ? (
          <pre
            style={{
              background: 'var(--bg-canvas)',
              border: '1px solid var(--border-subtle)',
              borderRadius: 10,
              padding: '16px 18px',
              fontFamily: 'var(--font-sans)',
              fontSize: 13,
              lineHeight: 1.7,
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
              maxHeight: 520,
              overflowY: 'auto',
            }}
          >
            {pageData.text}
          </pre>
        ) : (
          <div className="card-sub">当前页无可提取纯文本（可能为封面、插图或空白页）。</div>
        )}
      </Card>

      {/* Right: Source Files + Suspect Pages + Clickable TOC */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <Card>
          <CardHeader
            title={`已入库资料（${detail.source_files.length} 份）`}
            subtitle={`共 ${detail.total_pages} 页 · 异常/疑似扫描页 ${detail.suspect_pages.length} 页`}
          />
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {detail.source_files.map((sf, idx) => (
              <div className="basket-row" key={idx}>
                <FileText size={14} color="#2563EB" />
                <Badge tone={sf.doc_type === 'pdf' ? 'blue' : 'green'}>
                  {(sf.doc_type || 'pdf').toUpperCase()}
                </Badge>
                <span className="basket-row-name" title={sf.filename}>
                  {sf.filename}
                </span>
                <span className="mono card-sub">{sf.page_count ?? '?'} 页</span>
              </div>
            ))}
          </div>
          {detail.suspect_pages.length > 0 && (
            <div className="para-card warn" style={{ marginTop: 12, marginBottom: 0, fontSize: 12 }}>
              疑似扫描或文字极少页码：P{detail.suspect_pages.slice(0, 15).join(', P')}
              {detail.suspect_pages.length > 15 ? ' …' : ''}
            </div>
          )}
        </Card>

        <Card>
          <CardHeader
            title={`原始文档书签目录（${toc.length} 条）`}
            subtitle="点击任意书签可直接跳转到对应页码预览原文"
          />
          {toc.length === 0 ? (
            <div className="card-sub">原文档未内嵌书签目录，A1 将自动根据正文采样识别章节。</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 5, maxHeight: 340, overflowY: 'auto' }}>
              {toc.map((t, i) => (
                <button
                  key={i}
                  type="button"
                  className="basket-row clickable-row"
                  style={{
                    paddingLeft: 10 + Math.max(0, (t.level || 1) - 1) * 14,
                    textAlign: 'left',
                    width: '100%',
                  }}
                  onClick={() => t.pdf_page && setPageNum(t.pdf_page)}
                >
                  <span className="basket-row-name">{t.title || '未命名目录'}</span>
                  <span className="mono card-sub">P{t.pdf_page ?? '?'}</span>
                </button>
              ))}
            </div>
          )}
        </Card>
      </div>
    </div>
  );
}

/* ---------------------------------------------------------------------------
 * A1 · Book Structure Identification (book_structure.json)
 * -------------------------------------------------------------------------*/
export function A1StructurePanel({
  detail,
  isRunning,
  onRunStage1,
  onJumpToA2,
}: {
  detail: ProjectDetail;
  isRunning: boolean;
  onRunStage1: (force?: boolean) => void;
  onJumpToA2: () => void;
}) {
  const bs = detail.book_structure;

  if (!bs) {
    return (
      <Card style={{ textAlign: 'center', padding: '48px 24px' }}>
        <div style={{ fontSize: 16, fontWeight: 700, marginBottom: 8 }}>
          {isRunning ? '正在执行 A1 · 全书结构识别…' : '尚未生成 A1 全书结构产物'}
        </div>
        <div className="card-sub" style={{ marginBottom: 16 }}>
          A1 会自动分析原书目录与前部页面，输出书名、核心知识主线及全部教学章节页码区间
        </div>
        {!isRunning && (
          <Button variant="primary" icon={<Play size={14} />} onClick={() => onRunStage1(false)}>
            启动 Stage 1 识别结构
          </Button>
        )}
      </Card>
    );
  }

  const chapters = bs.chapters || [];

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <Card>
        <CardHeader
          title={
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
              <BookOpen size={17} color="#2563EB" /> A1 产物 · 全书结构识别（book_structure.json）
            </span>
          }
          subtitle={`共识别 ${chapters.length} 个核心教学章节 · 全书总计 ${bs.total_pages ?? detail.total_pages} 页`}
          right={
            <Button size="sm" variant="primary" onClick={onJumpToA2}>
              查看 A2 逐章知识点提取 →
            </Button>
          }
        />

        <div className="grid-2" style={{ gap: 14, marginBottom: 16 }}>
          <div className="para-card" style={{ marginBottom: 0 }}>
            <div className="field-label">识别书名（book_title）</div>
            <div style={{ fontSize: 16, fontWeight: 700 }}>{bs.book_title || detail.course_title}</div>
          </div>
          <div className="para-card" style={{ marginBottom: 0 }}>
            <div className="field-label">全书核心知识主线（core_thread）</div>
            <div style={{ fontSize: 13, color: 'var(--text-secondary)' }}>
              {bs.core_thread || '暂无主线说明'}
            </div>
          </div>
        </div>

        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {chapters.map((ch) => {
            const span = Math.max(1, (ch.end_pdf_page || 1) - (ch.start_pdf_page || 1) + 1);
            return (
              <div className="basket-row" key={ch.chapter_id}>
                <Badge tone="blue">{ch.chapter_id}</Badge>
                <strong style={{ flex: 1 }}>{ch.title}</strong>
                <span className="mono card-sub">
                  PDF 第 {ch.start_pdf_page} ~ {ch.end_pdf_page} 页
                </span>
                <Badge tone="gray">共 {span} 页</Badge>
              </div>
            );
          })}
        </div>
      </Card>
    </div>
  );
}

/* ---------------------------------------------------------------------------
 * A2 · Per-Chapter Knowledge Extraction & Clickable KP Explorer
 * -------------------------------------------------------------------------*/
export function A2ChaptersPanel({
  detail,
  liveJob,
  isRunning,
  onRunStage1,
}: {
  detail: ProjectDetail;
  liveJob: JobRecord | null;
  isRunning: boolean;
  onRunStage1: (force?: boolean) => void;
}) {
  const { toast } = useToast();
  const [inspectChapter, setInspectChapter] = useState<ChapterProgressItem | null>(null);
  const [chapterKps, setChapterKps] = useState<KnowledgePoint[]>([]);
  const [loadingChapterKps, setLoadingChapterKps] = useState(false);
  const [activeKp, setActiveKp] = useState<KnowledgePoint | null>(null);

  const chapters = detail.chapter_progress || [];
  const doneCount = chapters.filter((c) => c.status === 'SUCCESS').length;
  const totalKps = chapters.reduce((acc, c) => acc + (c.kp_count || 0), 0);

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

  return (
    <>
      <div className="split-main-aside">
        <Card>
          <CardHeader
            title={`A2 产物 · 逐章知识点提取（${doneCount} / ${chapters.length} 章）`}
            subtitle={
              chapters.length > 0
                ? `累计提取 ${totalKps} 个知识点 · 点击任意已完成章节可浏览并点开每个知识点详情`
                : '等待 A1 识别出章节结构后开始逐章提取'
            }
            right={
              !isRunning && doneCount < chapters.length && chapters.length > 0 ? (
                <Button size="sm" variant="primary" icon={<Play size={13} />} onClick={() => onRunStage1(false)}>
                  继续提取剩余章节
                </Button>
              ) : undefined
            }
          />

          {chapters.length === 0 ? (
            <div
              className="para-card"
              style={{ textAlign: 'center', padding: '36px 16px', color: 'var(--text-muted)', marginBottom: 0 }}
            >
              {isRunning ? (
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                  <Loader2 size={15} className="spin" /> 正在识别全书章节，完成后将在此实时展示每章提取进度…
                </span>
              ) : (
                '尚未运行 A2 逐章提取，请先运行 Stage 1。'
              )}
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {chapters.map((ch) => {
                const canInspect = ch.status === 'SUCCESS' && ch.kp_count > 0;
                return (
                  <div
                    key={ch.chapter_id}
                    className={`basket-row ${canInspect ? 'clickable-row' : ''}`.trim()}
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
                    <Badge tone={ch.status === 'SUCCESS' ? 'green' : ch.status === 'RUNNING' ? 'blue' : ch.status === 'FAILED' ? 'red' : 'gray'}>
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

        {/* Right: Live Log Console */}
        <Card>
          <CardHeader
            title={
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Terminal size={15} /> Stage 1 实时执行日志
              </span>
            }
            subtitle={liveJob ? `任务 ${liveJob.job_id} · 状态：${liveJob.status}` : '暂无当前会话运行日志'}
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
              minHeight: 280,
              maxHeight: 460,
              overflowY: 'auto',
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
            }}
          >
            {liveJob && liveJob.logs.length > 0 ? (
              liveJob.logs.map((line, i) => <div key={i}>{line}</div>)
            ) : (
              <div style={{ color: '#94A3B8' }}>
                已完成章节均已缓存在本地磁盘，点击左侧任意已完成章节即可查看知识点详情。
              </div>
            )}
          </div>
        </Card>
      </div>

      <KnowledgeListModal
        open={Boolean(inspectChapter)}
        title={inspectChapter ? `${inspectChapter.chapter_id} · ${inspectChapter.title}` : '章节知识点'}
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

      <KnowledgePointModal
        kp={activeKp}
        kpMap={chapterKpMap}
        onClose={() => setActiveKp(null)}
        onSelectKp={(kp) => setActiveKp(kp)}
      />
    </>
  );
}

/* ---------------------------------------------------------------------------
 * A4 · Independent Pedagogical Audit (curriculum_audit.json) + Surgical Revision
 * -------------------------------------------------------------------------*/
export function A4AuditPanel({
  detail,
  kpMap,
  liveJob,
  isRunning,
  onSelectKp,
  onJumpToA3,
  onReload,
  onTrackJob,
}: {
  detail: ProjectDetail;
  kpMap: Record<string, KnowledgePoint>;
  liveJob: JobRecord | null;
  isRunning: boolean;
  onSelectKp: (kp: KnowledgePoint) => void;
  onJumpToA3: (lessonId?: string) => void;
  onReload: () => Promise<void>;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
}) {
  const { toast } = useToast();
  const audit = detail.curriculum_audit;

  const [activeIssue, setActiveIssue] = useState<AuditIssueItem | null>(null);
  const [selectedKps, setSelectedKps] = useState<Set<string>>(new Set());
  const [instruction, setInstruction] = useState('');
  const [reAuditAfter, setReAuditAfter] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [reAuditing, setReAuditing] = useState(false);
  const [applyingAll, setApplyingAll] = useState(false);
  const [elapsedSec, setElapsedSec] = useState(0);

  const isA4JobRunning = Boolean(
    isRunning && liveJob && (liveJob.stage === 'a4_revise' || liveJob.stage === 'a4_reaudit'),
  );

  useEffect(() => {
    if (!isA4JobRunning || !liveJob?.created_at) {
      setElapsedSec(0);
      return;
    }
    const startMs = Date.parse(liveJob.created_at) || Date.now();
    const tick = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - startMs) / 1000)));
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [isA4JobRunning, liveJob?.created_at]);

  const lessonById = useMemo(() => {
    const map: Record<string, CurriculumLesson> = {};
    for (const m of detail.curriculum_plan?.modules || []) {
      for (const ch of m.chapters || []) {
        for (const les of ch.lessons || []) {
          map[les.lesson_id] = les;
        }
      }
    }
    return map;
  }, [detail.curriculum_plan]);

  if (!audit) {
    return (
      <Card style={{ textAlign: 'center', padding: '48px 24px' }}>
        <div style={{ fontSize: 16, fontWeight: 700, marginBottom: 8 }}>
          尚未生成 A4 独立教学审计报告
        </div>
        <div className="card-sub">
          A4 会在 A3 课程规划通过程序硬闸门后自动执行，独立核查知识遗漏、前置顺序倒置与单课负载问题
        </div>
      </Card>
    );
  }

  const issues = audit.issues || [];
  const blockingCount = issues.filter(
    (i) => i.status !== 'resolved' && i.status !== 'accepted' && (i.severity === 'critical' || i.severity === 'major'),
  ).length;
  const openCount = issues.filter((i) => i.status !== 'resolved' && i.status !== 'accepted').length;

  function severityTone(sev?: string): 'red' | 'amber' | 'blue' | 'gray' {
    if (sev === 'critical') return 'red';
    if (sev === 'major') return 'amber';
    if (sev === 'minor') return 'blue';
    return 'gray';
  }

  function getIssueCandidateKps(iss: AuditIssueItem): string[] {
    const ordered: string[] = [];
    const push = (id: string) => {
      if (id && !ordered.includes(id)) ordered.push(id);
    };
    for (const kid of iss.related_knowledge_ids || []) push(kid);
    for (const tid of iss.target_ids || []) {
      const les = lessonById[tid];
      if (les) {
        for (const kid of les.knowledge_points || []) push(kid);
      }
    }
    return ordered;
  }

  function openReviseModal(iss: AuditIssueItem) {
    const candidates = getIssueCandidateKps(iss);
    const defaultChecked =
      iss.related_knowledge_ids && iss.related_knowledge_ids.length > 0
        ? iss.related_knowledge_ids
        : candidates;
    setActiveIssue(iss);
    setSelectedKps(new Set(defaultChecked));
    setInstruction(iss.recommended_action || iss.description || '');
    setReAuditAfter(false);
  }

  function toggleKp(kid: string) {
    setSelectedKps((prev) => {
      const next = new Set(prev);
      if (next.has(kid)) next.delete(kid);
      else next.add(kid);
      return next;
    });
  }

  function appendQuickHint(text: string) {
    setInstruction((cur) => (cur.trim() ? `${cur.trim()}\n${text}` : text));
  }

  async function updateIssueStatus(issueId: string, status: 'open' | 'resolved' | 'accepted') {
    try {
      await apiRequest(
        `/api/projects/${encodeURIComponent(detail.project_id)}/audit/issues/${encodeURIComponent(issueId)}/status`,
        { method: 'POST', body: JSON.stringify({ status }) },
      );
      toast(
        status === 'accepted'
          ? `已忽略建议 ${issueId}`
          : status === 'open'
            ? `已重新打开建议 ${issueId}`
            : `已标记建议 ${issueId} 为已解决`,
        'success',
      );
      await onReload();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  async function submitSurgicalRevision() {
    if (!activeIssue || !activeIssue.issue_id) return;
    if (!instruction.trim()) {
      toast('请填写具体的修改指令', 'error');
      return;
    }
    setSubmitting(true);
    try {
      const targetLessonIds = (activeIssue.target_ids || []).filter((id) => Boolean(lessonById[id]));
      const job = await apiRequest<JobRecord>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/curriculum/apply-audit-issue`,
        {
          method: 'POST',
          body: JSON.stringify({
            issue_id: activeIssue.issue_id,
            selected_knowledge_ids: Array.from(selectedKps),
            instruction: instruction.trim(),
            target_lesson_ids: targetLessonIds,
            re_audit_after: reAuditAfter,
          }),
        },
      );
      setActiveIssue(null);
      toast(`已提交局部修订任务（仅修改目标课时，下方可查看实时步骤进度）`, 'info');
      onTrackJob(job, () => void onReload());
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setSubmitting(false);
    }
  }

  async function triggerBatchRevise(onlyBlocking: boolean) {
    const count = onlyBlocking ? blockingCount : openCount;
    if (isRunning || count === 0) return;
    setApplyingAll(true);
    try {
      const job = await apiRequest<JobRecord>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/curriculum/apply-all-audit-issues`,
        { method: 'POST', body: JSON.stringify({ only_blocking: onlyBlocking, re_audit_after: false }) },
      );
      toast(
        onlyBlocking
          ? `已启动一键修阻断项（${count} 条，自动合并同课时建议；修完可直接放行）`
          : `已启动修订全部待处理建议（${count} 条，自动合并同课时建议）`,
        'info',
      );
      onTrackJob(job, () => void onReload());
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setApplyingAll(false);
    }
  }

  async function triggerStandaloneReAudit() {
    if (isRunning) return;
    setReAuditing(true);
    try {
      const job = await apiRequest<JobRecord>(
        `/api/projects/${encodeURIComponent(detail.project_id)}/stage1/re-audit`,
        { method: 'POST' },
      );
      toast('已启动新一轮 A4 独立复审（仅复审当前大纲，不重跑提取）', 'info');
      onTrackJob(job, () => void onReload());
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setReAuditing(false);
    }
  }

  const activeCandidates = activeIssue ? getIssueCandidateKps(activeIssue) : [];
  const activeTargetLessons = activeIssue
    ? (activeIssue.target_ids || []).map((tid) => lessonById[tid]).filter(Boolean)
    : [];

  return (
    <>
      <Card>
        <CardHeader
          title={
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
              <ShieldCheck size={17} color={audit.verdict === 'PASS' ? '#059669' : '#D97706'} />
              A4 产物 · 独立教学审计报告（第 {audit.round_index ?? 1} 轮）
            </span>
          }
          subtitle={`共 ${issues.length} 条审计意见 · 待处理 ${openCount} 条（阻断项 ${blockingCount} 条）· 点击任意建议可勾选知识点并局部修订`}
          right={
            <>
              <Badge tone={audit.verdict === 'PASS' ? 'green' : 'amber'}>{audit.verdict}</Badge>
              {blockingCount > 0 && (
                <Button
                  size="sm"
                  variant="primary"
                  loading={applyingAll}
                  disabled={isRunning}
                  icon={<Sparkles size={14} />}
                  onClick={() => void triggerBatchRevise(true)}
                >
                  一键修阻断项 ({blockingCount})
                </Button>
              )}
              {openCount > blockingCount && (
                <Button
                  size="sm"
                  loading={applyingAll}
                  disabled={isRunning}
                  icon={<Sparkles size={14} />}
                  onClick={() => void triggerBatchRevise(false)}
                  title="仅在确实需要精修全部 minor/suggestion 建议时使用；一般清零阻断项即可直接放行"
                >
                  按需全修 ({openCount})
                </Button>
              )}
              <Button
                size="sm"
                loading={reAuditing || (isA4JobRunning && liveJob?.stage === 'a4_reaudit')}
                disabled={isRunning}
                icon={<ShieldCheck size={14} />}
                onClick={() => void triggerStandaloneReAudit()}
              >
                重新独立复审 A4
              </Button>
              <Button size="sm" onClick={() => onJumpToA3()}>
                返回 A3 大纲 →
              </Button>
            </>
          }
        />

        {/* Dedicated Live Step Progress Card while Surgical Revision or Re-Audit is Running */}
        {isA4JobRunning && liveJob && (
          <div
            className="para-card editing"
            style={{ marginBottom: 16, background: 'var(--bg-highlight)' }}
          >
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 10,
                marginBottom: 8,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontWeight: 700, fontSize: 13 }}>
                <Loader2 size={15} className="spin" color="#2563EB" />
                <span>{liveJob.title}</span>
              </div>
              <Badge tone="blue">
                {typeof liveJob.progress === 'number' ? `${liveJob.progress}%` : '处理中'} · 已耗时{' '}
                {elapsedSec}s
              </Badge>
            </div>
            <div style={{ marginBottom: 10 }}>
              <ProgressBar percent={liveJob.progress ?? 35} tone="blue" />
            </div>
            <div
              className="mono"
              style={{
                background: '#1E293B',
                color: '#E2E8F0',
                borderRadius: 8,
                padding: '9px 12px',
                fontSize: 12,
                lineHeight: 1.6,
                maxHeight: 140,
                overflowY: 'auto',
              }}
            >
              {liveJob.logs.map((line, i) => (
                <div key={i}>{line}</div>
              ))}
            </div>
          </div>
        )}

        {audit.summary && (
          <div className="para-card" style={{ marginBottom: 16, lineHeight: 1.65 }}>
            <div className="field-label">审计综述</div>
            <div>{audit.summary}</div>
          </div>
        )}

        {blockingCount === 0 && openCount > 0 && (
          <div
            className="para-card"
            style={{
              marginBottom: 16,
              borderColor: '#A7F3D0',
              background: '#ECFDF5',
              color: '#065F46',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 12,
              flexWrap: 'wrap',
            }}
          >
            <span>
              ✓ 当前已无阻断性问题，可以直接返回 A3 放行生产；下方仅剩 {openCount} 条可选优化建议（minor / suggestion），无需反复修订到清零。
            </span>
            <Button size="sm" variant="success" onClick={() => onJumpToA3()}>
              返回 A3 放行 →
            </Button>
          </div>
        )}

        {issues.length === 0 ? (
          <div
            className="para-card"
            style={{ marginBottom: 0, textAlign: 'center', color: 'var(--accent-green)' }}
          >
            ✓ 独立审计未发现任何结构或知识点遗漏问题，可以直接放行生产！
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            {issues.map((iss, idx) => {
              const isResolved = iss.status === 'resolved';
              const isAccepted = iss.status === 'accepted';
              const isDone = isResolved || isAccepted;
              const isBlocking =
                !isDone && (iss.severity === 'critical' || iss.severity === 'major');
              const primaryTargetLesson = (iss.target_ids || []).find((tid) => Boolean(lessonById[tid]));

              return (
                <div
                  key={iss.issue_id || idx}
                  className={`para-card ${isBlocking ? 'warn' : ''}`.trim()}
                  style={{
                    marginBottom: 0,
                    opacity: isDone ? 0.72 : 1,
                    background: isDone ? 'var(--bg-subtle)' : undefined,
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 10,
                      marginBottom: 8,
                      flexWrap: 'wrap',
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <Badge tone={severityTone(iss.severity)}>{iss.severity || 'note'}</Badge>
                      {iss.issue_id && <span className="mono card-sub">{iss.issue_id}</span>}
                      {iss.issue_type && <Badge tone="gray">{iss.issue_type}</Badge>}
                      {(iss.target_ids || []).map((tid) =>
                        lessonById[tid] ? (
                          <button
                            key={tid}
                            type="button"
                            className="kp-pill"
                            title="点击定位到 A3 大纲中的这节课"
                            onClick={() => onJumpToA3(tid)}
                          >
                            目标：{tid} · {lessonById[tid].lesson_title}
                          </button>
                        ) : (
                          <Badge key={tid} tone="blue">
                            目标：{tid}
                          </Badge>
                        ),
                      )}
                      {isResolved && (
                        <Badge tone="green">
                          <Check size={11} /> 已按建议修订
                        </Badge>
                      )}
                      {isAccepted && <Badge tone="gray">已忽略</Badge>}
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
                      {!isDone ? (
                        <>
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={isRunning}
                            icon={<Sparkles size={13} />}
                            onClick={() => openReviseModal(iss)}
                          >
                            {primaryTargetLesson ? '选择知识点并局部修订' : '修订模块/章节标题'}
                          </Button>
                          {iss.issue_id && (
                            <Button
                              size="sm"
                              variant="ghost"
                              onClick={() => void updateIssueStatus(iss.issue_id!, 'accepted')}
                            >
                              忽略
                            </Button>
                          )}
                        </>
                      ) : (
                        <>
                          {primaryTargetLesson && (
                            <Button
                              size="sm"
                              onClick={() => onJumpToA3(primaryTargetLesson)}
                            >
                              查看修订后的 {primaryTargetLesson} →
                            </Button>
                          )}
                          {iss.issue_id && (
                            <Button
                              size="sm"
                              variant="ghost"
                              icon={<RotateCcw size={12} />}
                              onClick={() => void updateIssueStatus(iss.issue_id!, 'open')}
                            >
                              重新打开
                            </Button>
                          )}
                        </>
                      )}
                    </div>
                  </div>

                  <div style={{ fontSize: 13, lineHeight: 1.65 }}>{iss.description}</div>
                  {iss.recommended_action && (
                    <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginTop: 6 }}>
                      <strong>修改建议：</strong>
                      {iss.recommended_action}
                    </div>
                  )}
                  {(iss.related_knowledge_ids || []).length > 0 && (
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 10 }}>
                      {iss.related_knowledge_ids!.map((kid) => {
                        const kp = kpMap[kid];
                        return kp ? (
                          <button
                            key={kid}
                            type="button"
                            className="kp-pill"
                            title="点击查看该知识点完整原文与教学要求"
                            onClick={() => onSelectKp(kp)}
                          >
                            {kid} · {kp.name}
                          </button>
                        ) : (
                          <Badge key={kid} tone="gray">
                            {kid}
                          </Badge>
                        );
                      })}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </Card>

      {/* Interactive Surgical Audit Revision Modal */}
      <Modal
        open={Boolean(activeIssue)}
        onClose={() => setActiveIssue(null)}
        title={
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Sparkles size={17} color="#2563EB" />
            <span>按建议局部修订 · {activeIssue?.issue_id}</span>
          </div>
        }
        subtitle="仅局部修改受影响的目标课时（不会重跑整本大纲），完成后自动重算覆盖率并标记本条建议为已解决"
        maxWidth={820}
        footer={
          <>
            <Button onClick={() => setActiveIssue(null)}>取消</Button>
            <Button
              variant="primary"
              loading={submitting}
              disabled={isRunning || !instruction.trim()}
              icon={<Sparkles size={14} />}
              onClick={() => void submitSurgicalRevision()}
            >
              AI 仅针对所选知识点局部修订
            </Button>
          </>
        }
      >
        {activeIssue && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            {/* Target Lesson Summary & Issue Description */}
            <div className="para-card" style={{ marginBottom: 0 }}>
              {activeTargetLessons.length > 0 && (
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 8 }}>
                  {activeTargetLessons.map((les) => (
                    <Badge key={les.lesson_id} tone="blue">
                      当前课时：{les.lesson_id} · {les.lesson_title}（{les.duration_minutes} 分钟）
                    </Badge>
                  ))}
                </div>
              )}
              <div style={{ fontSize: 13, color: 'var(--text-secondary)', lineHeight: 1.6 }}>
                {activeIssue.description}
              </div>
            </div>

            {/* Step 1: Select Knowledge Points Checkboxes */}
            <div>
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  marginBottom: 8,
                  gap: 8,
                  flexWrap: 'wrap',
                }}
              >
                <div className="field-label" style={{ marginBottom: 0 }}>
                  1. 勾选需要重点调整/拆分的知识点（已选 {selectedKps.size} / {activeCandidates.length}）
                </div>
                <div style={{ display: 'flex', gap: 6 }}>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setSelectedKps(new Set(activeCandidates))}
                  >
                    全选
                  </Button>
                  {(activeIssue.related_knowledge_ids || []).length > 0 && (
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() =>
                        setSelectedKps(new Set(activeIssue.related_knowledge_ids || []))
                      }
                    >
                      仅选审计提及
                    </Button>
                  )}
                  <Button size="sm" variant="ghost" onClick={() => setSelectedKps(new Set())}>
                    清空
                  </Button>
                </div>
              </div>

              <div
                style={{
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 6,
                  maxHeight: 240,
                  overflowY: 'auto',
                }}
              >
                {activeCandidates.map((kid) => {
                  const kp = kpMap[kid];
                  const checked = selectedKps.has(kid);
                  return (
                    <div
                      key={kid}
                      className="basket-row clickable-row"
                      style={{
                        background: checked ? 'var(--bg-highlight)' : 'var(--bg-canvas)',
                        borderColor: checked ? '#93C5FD' : 'var(--border-subtle)',
                      }}
                      onClick={() => toggleKp(kid)}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onClick={(e) => e.stopPropagation()}
                        onChange={() => toggleKp(kid)}
                      />
                      <Badge tone={kp?.importance === 'core' ? 'blue' : 'amber'}>{kid}</Badge>
                      <span className="basket-row-name">
                        {kp ? kp.name : kid}
                      </span>
                      {kp?.difficulty && <Badge tone="gray">{kp.difficulty}</Badge>}
                      {kp && (
                        <Button
                          size="sm"
                          variant="ghost"
                          icon={<Eye size={12} />}
                          onClick={(e) => {
                            e.stopPropagation();
                            onSelectKp(kp);
                          }}
                        >
                          详情
                        </Button>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>

            {/* Step 2: Revision Instruction + Quick Action Chips */}
            <div>
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  marginBottom: 8,
                  gap: 8,
                  flexWrap: 'wrap',
                }}
              >
                <label className="field-label" style={{ marginBottom: 0 }}>
                  2. 修改指令（已预填审计建议，可直接改写或点快捷指令）
                </label>
              </div>
              <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 8 }}>
                <Button
                  size="sm"
                  onClick={() =>
                    appendQuickHint('请将我勾选的知识点从原课中独立拆分成一节新课，其余知识点保留在原课中。')
                  }
                >
                  + 将选中知识点拆分为新课
                </Button>
                <Button
                  size="sm"
                  onClick={() =>
                    appendQuickHint('保留在同一节课内，但将建议时长延长至 15~18 分钟并明确先后讲授节奏。')
                  }
                >
                  + 延长本课时长
                </Button>
                <Button
                  size="sm"
                  onClick={() =>
                    appendQuickHint('围绕勾选的知识点优化教学顺序、补充对比矩阵白板可视化设计与综合案例。')
                  }
                >
                  + 优化教学顺序与可视化
                </Button>
              </div>
              <textarea
                className="textarea"
                rows={4}
                value={instruction}
                onChange={(e) => setInstruction(e.target.value)}
                placeholder="写明你希望如何修改这些知识点对应的课时安排…"
              />
            </div>

            {/* Optional Auto Re-Audit Toggle */}
            <label
              style={{
                display: 'flex',
                alignItems: 'flex-start',
                gap: 8,
                fontSize: 12,
                color: 'var(--text-secondary)',
                cursor: 'pointer',
                padding: '10px 12px',
                borderRadius: 8,
                background: 'var(--bg-canvas)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              <input
                type="checkbox"
                checked={reAuditAfter}
                style={{ marginTop: 2 }}
                onChange={(e) => setReAuditAfter(e.target.checked)}
              />
              <span>
                <strong>修订完成后立即自动重跑一次 A4 独立复审</strong>
                <div className="card-sub" style={{ marginTop: 2 }}>
                  默认仅重算硬覆盖率与依赖图（更快省 Token）；如果你准备连续改多条建议，建议先不勾选，全部改完后点页面右上角「重新独立复审 A4」统一复审一次。
                </div>
              </span>
            </label>
          </div>
        )}
      </Modal>
    </>
  );
}
