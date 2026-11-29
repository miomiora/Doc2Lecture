import { useEffect, useState } from 'react';
import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock,
  FileText,
  Loader2,
  Play,
  ShieldCheck,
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
  useToast,
} from '../../components';
import type { ChapterProgressItem, JobRecord, KnowledgePoint, ProjectDetail } from '../../types';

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
 * A4 · Independent Pedagogical Audit (curriculum_audit.json)
 * -------------------------------------------------------------------------*/
export function A4AuditPanel({
  detail,
  kpMap,
  onSelectKp,
  onJumpToA3,
}: {
  detail: ProjectDetail;
  kpMap: Record<string, KnowledgePoint>;
  onSelectKp: (kp: KnowledgePoint) => void;
  onJumpToA3: () => void;
}) {
  const audit = detail.curriculum_audit;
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
    (i) => i.severity === 'critical' || i.severity === 'major',
  ).length;

  function severityTone(sev?: string): 'red' | 'amber' | 'blue' | 'gray' {
    if (sev === 'critical') return 'red';
    if (sev === 'major') return 'amber';
    if (sev === 'minor') return 'blue';
    return 'gray';
  }

  return (
    <Card>
      <CardHeader
        title={
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <ShieldCheck size={17} color={audit.verdict === 'PASS' ? '#059669' : '#D97706'} />
            A4 产物 · 独立教学审计报告（第 {audit.round_index ?? 1} 轮）
          </span>
        }
        subtitle={`共 ${issues.length} 条审计意见（其中阻断项 ${blockingCount} 条）`}
        right={
          <>
            <Badge tone={audit.verdict === 'PASS' ? 'green' : 'amber'}>{audit.verdict}</Badge>
            <Button size="sm" variant="primary" onClick={onJumpToA3}>
              返回 A3 审校与放行大纲 →
            </Button>
          </>
        }
      />

      {audit.summary && (
        <div className="para-card" style={{ marginBottom: 16, lineHeight: 1.65 }}>
          <div className="field-label">审计综述</div>
          <div>{audit.summary}</div>
        </div>
      )}

      {issues.length === 0 ? (
        <div className="para-card" style={{ marginBottom: 0, textAlign: 'center', color: 'var(--accent-green)' }}>
          ✓ 独立审计未发现任何结构或知识点遗漏问题，可以直接放行生产！
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          {issues.map((iss, idx) => (
            <div
              key={iss.issue_id || idx}
              className={`para-card ${iss.severity === 'critical' || iss.severity === 'major' ? 'warn' : ''}`.trim()}
              style={{ marginBottom: 0 }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6, flexWrap: 'wrap' }}>
                <Badge tone={severityTone(iss.severity)}>{iss.severity || 'note'}</Badge>
                {iss.issue_id && <span className="mono card-sub">{iss.issue_id}</span>}
                {iss.issue_type && <Badge tone="gray">{iss.issue_type}</Badge>}
                {(iss.target_ids || []).map((tid) => (
                  <Badge key={tid} tone="blue">
                    目标：{tid}
                  </Badge>
                ))}
              </div>
              <div style={{ fontSize: 13, lineHeight: 1.6 }}>{iss.description}</div>
              {iss.recommended_action && (
                <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginTop: 6 }}>
                  <strong>修改建议：</strong>
                  {iss.recommended_action}
                </div>
              )}
              {(iss.related_knowledge_ids || []).length > 0 && (
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 8 }}>
                  {iss.related_knowledge_ids!.map((kid) => {
                    const kp = kpMap[kid];
                    return kp ? (
                      <button
                        key={kid}
                        type="button"
                        className="kp-pill"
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
          ))}
        </div>
      )}
    </Card>
  );
}
