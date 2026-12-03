import { useEffect, useState } from 'react';
import {
  Check,
  Code2,
  Copy,
  Download,
  FolderOpen,
  RefreshCw,
} from 'lucide-react';
import { apiRequest, formatDurationMs, formatLocalDateTime } from '../api/client';
import type {
  LessonUsageReport,
  ProjectAuditSummary,
  ProjectExportManifest,
} from '../types';
import { Badge } from './Badge';
import { Button } from './Button';
import { Modal } from './Modal';
import { useToast } from './ToastStack';

function fmtTok(n?: number | null): string {
  return Number(n || 0).toLocaleString();
}

function fmtPct(rate?: number | null): string {
  return `${(Number(rate || 0) * 100).toFixed(1)}%`;
}

function fmtCostRange(off?: number | null, peak?: number | null): string {
  if (off == null || peak == null) return '';
  if (Math.abs(off - peak) < 0.0005) return `≈ ¥${off.toFixed(2)}`;
  return `空闲 ¥${off.toFixed(2)} / 高峰 ¥${peak.toFixed(2)}`;
}

function fmtMb(bytes?: number | null): string {
  if (!bytes || bytes <= 0) return '-';
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function LessonAuditModal({
  open,
  onClose,
  projectId,
  lessonId,
}: {
  open: boolean;
  onClose: () => void;
  projectId: string;
  lessonId: string;
}) {
  const { toast } = useToast();
  const [data, setData] = useState<LessonUsageReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [showRawJson, setShowRawJson] = useState(false);

  const load = async () => {
    setLoading(true);
    try {
      const res = await apiRequest<LessonUsageReport>(
        `/api/projects/${encodeURIComponent(projectId)}/lessons/${encodeURIComponent(lessonId)}/audit`,
      );
      setData(res);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      setShowRawJson(false);
      void load();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, projectId, lessonId]);

  const copyJson = async () => {
    if (!data) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(data, null, 2));
      toast('已复制本课模型与 Token 审计 JSON', 'success');
    } catch {
      toast('复制失败，请手动查看 JSON 文件', 'error');
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={`${lessonId} · 模型指纹与 Token 消耗审计`}
      subtitle={data?.usage_file_path ? `落盘文件：${data.usage_file_path}` : '正在读取本课审计记录…'}
      maxWidth={880}
      footer={
        <>
          <Button
            size="sm"
            icon={<Code2 size={13} />}
            onClick={() => setShowRawJson((v) => !v)}
            disabled={!data}
          >
            {showRawJson ? '切换表格视图' : '查看原始 JSON'}
          </Button>
          <Button size="sm" icon={<Copy size={13} />} onClick={() => void copyJson()} disabled={!data}>
            复制 JSON
          </Button>
          <Button size="sm" icon={<RefreshCw size={13} />} onClick={() => void load()} loading={loading}>
            刷新
          </Button>
          <Button variant="primary" size="sm" onClick={onClose}>
            关闭
          </Button>
        </>
      }
    >
      {loading && !data ? (
        <div className="card-sub">正在读取并聚合本课各阶段 LLM 与 Token 数据…</div>
      ) : !data ? (
        <div className="card-sub">暂无本课审计数据。</div>
      ) : showRawJson ? (
        <pre
          className="mono"
          style={{
            background: '#0F172A',
            color: '#E2E8F0',
            padding: 14,
            borderRadius: 10,
            fontSize: 12,
            maxHeight: 460,
            overflow: 'auto',
            margin: 0,
          }}
        >
          {JSON.stringify(data, null, 2)}
        </pre>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, maxHeight: 500, overflowY: 'auto' }}>
          {/* Summary Totals */}
          <div className="grid-4" style={{ gap: 10 }}>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 12px' }}>
              <div className="card-sub">总调用次数</div>
              <div className="mono" style={{ fontSize: 18, fontWeight: 700, marginTop: 2 }}>
                {data.totals.calls}{' '}
                <span style={{ fontSize: 11, fontWeight: 400, color: '#64748B' }}>
                  (成功 {data.totals.success_calls} / 失败 {data.totals.failed_calls})
                </span>
              </div>
            </div>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 12px' }}>
              <div className="card-sub">总 Token</div>
              <div className="mono" style={{ fontSize: 18, fontWeight: 700, color: '#2563EB', marginTop: 2 }}>
                {fmtTok(data.totals.total_tokens)}
              </div>
            </div>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 12px' }}>
              <div className="card-sub">输入 / 输出（含思考）</div>
              <div className="mono" style={{ fontSize: 13, fontWeight: 700, marginTop: 6 }}>
                {fmtTok(data.totals.prompt_tokens)} / {fmtTok(data.totals.completion_tokens)}
              </div>
              <div className="mono" style={{ fontSize: 11, color: '#64748B', marginTop: 2 }}>
                缓存 {fmtPct(data.totals.cache_hit_rate)} · 思考 {fmtTok(data.totals.reasoning_tokens)} ({fmtPct(data.totals.reasoning_ratio)})
              </div>
            </div>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 12px' }}>
              <div className="card-sub">使用模型{data.totals.estimated_cost_rmb_offpeak != null ? ' · 估算费用' : ''}</div>
              <div className="mono" style={{ fontSize: 12, fontWeight: 600, marginTop: 6, wordBreak: 'break-all' }}>
                {data.totals.models.join(', ') || '暂无 LLM 调用'}
              </div>
              {data.totals.estimated_cost_rmb_offpeak != null && (
                <div className="mono" style={{ fontSize: 11, color: '#059669', fontWeight: 600, marginTop: 2 }}>
                  {fmtCostRange(data.totals.estimated_cost_rmb_offpeak, data.totals.estimated_cost_rmb_peak)}
                </div>
              )}
            </div>
          </div>

          {/* Per-Stage & Per-Step Breakdown */}
          {Object.keys(data.stages || {}).length === 0 ? (
            <div className="card-sub">本课尚无已落盘的阶段审计记录（新运行阶段后将自动写入 `llm_usage.json`）。</div>
          ) : (
            Object.entries(data.stages).map(([stKey, stVal]) => (
              <div key={stKey} className="para-card" style={{ marginBottom: 0, padding: '12px 14px' }}>
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                    flexWrap: 'wrap',
                    marginBottom: 8,
                  }}
                >
                  <strong className="mono" style={{ fontSize: 13 }}>
                    {stKey}
                  </strong>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    {stVal.models.map((m) => (
                      <Badge key={m} tone="blue">
                        🤖 {m}
                      </Badge>
                    ))}
                    <span className="mono" style={{ fontSize: 12, color: '#334155' }}>
                      {stVal.calls} 次 · 总 {fmtTok(stVal.total_tokens)} tok（入 {fmtTok(stVal.prompt_tokens)} / 出{' '}
                      {fmtTok(stVal.completion_tokens)}）
                    </span>
                  </div>
                </div>

                {Object.keys(stVal.steps || {}).length > 0 && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
                    {Object.entries(stVal.steps).map(([sid, srec]) => (
                      <div
                        key={sid}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 8,
                          fontSize: 12,
                          padding: '6px 8px',
                          background: '#F8FAFC',
                          borderRadius: 6,
                          flexWrap: 'wrap',
                        }}
                      >
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                          <span className="mono" style={{ fontWeight: 600 }}>
                            {sid}
                          </span>
                          <span className="mono" style={{ color: '#475569' }}>
                            {(srec.engines && srec.engines.length ? srec.engines : srec.models).join(' + ') || '-'}
                          </span>
                          {srec.note && <span className="card-sub">({srec.note})</span>}
                        </div>
                        <span className="mono" style={{ color: '#1E293B' }}>
                          {srec.calls > 0
                            ? `${srec.calls} 次 · ${fmtTok(srec.total_tokens)} tok (${fmtTok(srec.prompt_tokens)} / ${fmtTok(srec.completion_tokens)})`
                            : '本地执行（0 token）'}
                        </span>
                      </div>
                    ))}
                  </div>
                )}

                {stVal.assets && Object.keys(stVal.assets).length > 0 && (
                  <div style={{ marginTop: 8 }}>
                    <div className="card-sub" style={{ marginBottom: 4 }}>
                      单镜资产明细（{Object.keys(stVal.assets).length} 镜）：
                    </div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                      {Object.entries(stVal.assets).map(([aid, ab]) => (
                        <Badge key={aid} tone="gray">
                          {aid}: {ab.models.join('/')} · {fmtTok(ab.total_tokens)} tok ({ab.calls}次)
                        </Badge>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      )}
    </Modal>
  );
}

export function ProjectAuditModal({
  open,
  onClose,
  projectId,
}: {
  open: boolean;
  onClose: () => void;
  projectId: string;
}) {
  const { toast } = useToast();
  const [data, setData] = useState<ProjectAuditSummary | null>(null);
  const [loading, setLoading] = useState(false);
  const [showRawJson, setShowRawJson] = useState(false);

  const load = async () => {
    setLoading(true);
    try {
      const res = await apiRequest<ProjectAuditSummary>(
        `/api/projects/${encodeURIComponent(projectId)}/audit?recent_limit=30`,
      );
      setData(res);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      setShowRawJson(false);
      void load();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, projectId]);

  const copyJson = async () => {
    if (!data) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(data, null, 2));
      toast('已复制项目 LLM 审计 JSON', 'success');
    } catch {
      toast('复制失败', 'error');
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={`${projectId} · 全项目 LLM 与 Token 消耗审计`}
      subtitle={data?.summary_file_path ? `汇总文件：${data.summary_file_path} · 流水账本：${data.ledger_path}` : '正在读取全项目审计数据…'}
      maxWidth={920}
      footer={
        <>
          <Button
            size="sm"
            icon={<Code2 size={13} />}
            onClick={() => setShowRawJson((v) => !v)}
            disabled={!data}
          >
            {showRawJson ? '切换汇总视图' : '查看原始 JSON'}
          </Button>
          <Button size="sm" icon={<Copy size={13} />} onClick={() => void copyJson()} disabled={!data}>
            复制 JSON
          </Button>
          <Button size="sm" icon={<RefreshCw size={13} />} onClick={() => void load()} loading={loading}>
            刷新
          </Button>
          <Button variant="primary" size="sm" onClick={onClose}>
            关闭
          </Button>
        </>
      }
    >
      {loading && !data ? (
        <div className="card-sub">正在聚合项目 Token 账单…</div>
      ) : !data ? (
        <div className="card-sub">暂无审计数据。</div>
      ) : showRawJson ? (
        <pre
          className="mono"
          style={{
            background: '#0F172A',
            color: '#E2E8F0',
            padding: 14,
            borderRadius: 10,
            fontSize: 12,
            maxHeight: 460,
            overflow: 'auto',
            margin: 0,
          }}
        >
          {JSON.stringify(data, null, 2)}
        </pre>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, maxHeight: 500, overflowY: 'auto' }}>
          {/* Totals */}
          <div className="grid-4" style={{ gap: 10 }}>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 12px' }}>
              <div className="card-sub">项目总调用</div>
              <div className="mono" style={{ fontSize: 18, fontWeight: 700, marginTop: 2 }}>
                {data.totals.calls}{' '}
                <span style={{ fontSize: 11, fontWeight: 400, color: '#64748B' }}>
                  (成功 {data.totals.success_calls} / 失败 {data.totals.failed_calls})
                </span>
              </div>
            </div>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 12px' }}>
              <div className="card-sub">项目总 Token</div>
              <div className="mono" style={{ fontSize: 18, fontWeight: 700, color: '#2563EB', marginTop: 2 }}>
                {fmtTok(data.totals.total_tokens)}
              </div>
            </div>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 12px' }}>
              <div className="card-sub">总输入 / 总输出</div>
              <div className="mono" style={{ fontSize: 13, fontWeight: 700, marginTop: 6 }}>
                {fmtTok(data.totals.prompt_tokens)} / {fmtTok(data.totals.completion_tokens)}
              </div>
              <div className="mono" style={{ fontSize: 11, color: '#64748B', marginTop: 2 }}>
                思考 {fmtTok(data.totals.reasoning_tokens)} ({fmtPct(data.totals.reasoning_ratio)})
              </div>
            </div>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 12px' }}>
              <div className="card-sub">缓存命中{data.totals.estimated_cost_rmb_offpeak != null ? ' · 估算费用' : ''}</div>
              <div className="mono" style={{ fontSize: 15, fontWeight: 700, color: '#059669', marginTop: 4 }}>
                {fmtTok(data.totals.cached_tokens)}{' '}
                <span style={{ fontSize: 11, fontWeight: 600 }}>({fmtPct(data.totals.cache_hit_rate)})</span>
              </div>
              {data.totals.estimated_cost_rmb_offpeak != null && (
                <div className="mono" style={{ fontSize: 11, color: '#2563EB', fontWeight: 600, marginTop: 2 }}>
                  {fmtCostRange(data.totals.estimated_cost_rmb_offpeak, data.totals.estimated_cost_rmb_peak)}
                </div>
              )}
            </div>
          </div>

          {/* By Model */}
          <div className="para-card" style={{ marginBottom: 0, padding: '12px 14px' }}>
            <div style={{ fontWeight: 700, fontSize: 13, marginBottom: 8 }}>按模型汇总 (By Model)</div>
            {Object.keys(data.by_model || {}).length === 0 ? (
              <div className="card-sub">暂无模型调用记录。</div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {Object.entries(data.by_model).map(([mod, b]) => (
                  <div
                    key={mod}
                    className="mono"
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      gap: 10,
                      fontSize: 12,
                      padding: '6px 8px',
                      background: '#F8FAFC',
                      borderRadius: 6,
                      flexWrap: 'wrap',
                    }}
                  >
                    <strong>🤖 {mod}</strong>
                    <span>
                      {b.calls} 次 · 总 {fmtTok(b.total_tokens)} tok（入 {fmtTok(b.prompt_tokens)} / 出{' '}
                      {fmtTok(b.completion_tokens)} / 思考 {fmtTok(b.reasoning_tokens)} / 缓存 {fmtTok(b.cached_tokens)}{' '}
                      [{fmtPct(b.cache_hit_rate)}]）
                      {b.estimated_cost_rmb_offpeak != null
                        ? ` · ${fmtCostRange(b.estimated_cost_rmb_offpeak, b.estimated_cost_rmb_peak)}`
                        : ''}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* By Stage */}
          <div className="para-card" style={{ marginBottom: 0, padding: '12px 14px' }}>
            <div style={{ fontWeight: 700, fontSize: 13, marginBottom: 8 }}>按阶段汇总 (By Stage)</div>
            {Object.keys(data.by_stage || {}).length === 0 ? (
              <div className="card-sub">暂无阶段调用记录。</div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {Object.entries(data.by_stage).map(([st, b]) => (
                  <div
                    key={st}
                    className="mono"
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      gap: 10,
                      fontSize: 12,
                      padding: '6px 8px',
                      background: '#F8FAFC',
                      borderRadius: 6,
                      flexWrap: 'wrap',
                    }}
                  >
                    <span>
                      <strong>{st}</strong> · {b.models.join(', ') || '-'}
                    </span>
                    <span>
                      {b.calls} 次 · 总 {fmtTok(b.total_tokens)} tok（入 {fmtTok(b.prompt_tokens)} / 出{' '}
                      {fmtTok(b.completion_tokens)}）
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* By Lesson */}
          {Object.keys(data.by_lesson || {}).length > 0 && (
            <div className="para-card" style={{ marginBottom: 0, padding: '12px 14px' }}>
              <div style={{ fontWeight: 700, fontSize: 13, marginBottom: 8 }}>
                按课时明细（每课同时已落盘至 `lessons/&lt;ID&gt;/llm_usage.json`）
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {Object.entries(data.by_lesson)
                  .sort(([a], [b]) => a.localeCompare(b))
                  .map(([lid, lb]) => (
                    <div
                      key={lid}
                      style={{
                        padding: '7px 10px',
                        background: '#F8FAFC',
                        borderRadius: 6,
                        fontSize: 12,
                      }}
                    >
                      <div
                        className="mono"
                        style={{ display: 'flex', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}
                      >
                        <strong>
                          {lid} · {lb.models.join(', ') || '-'}
                        </strong>
                        <span>
                          {lb.calls} 次 · 总 {fmtTok(lb.total_tokens)} tok（入 {fmtTok(lb.prompt_tokens)} / 出{' '}
                          {fmtTok(lb.completion_tokens)}）
                        </span>
                      </div>
                      {lb.by_stage && Object.keys(lb.by_stage).length > 0 && (
                        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 5 }}>
                          {Object.entries(lb.by_stage).map(([sk, sb]) => (
                            <Badge key={sk} tone="gray">
                              {sk}: {sb.models.join('/')} · {fmtTok(sb.total_tokens)} tok
                            </Badge>
                          ))}
                        </div>
                      )}
                    </div>
                  ))}
              </div>
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}

export function ProjectExportModal({
  open,
  onClose,
  projectId,
}: {
  open: boolean;
  onClose: () => void;
  projectId: string;
}) {
  const { toast } = useToast();
  const [manifest, setManifest] = useState<ProjectExportManifest | null>(null);
  const [loading, setLoading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [includeSrt, setIncludeSrt] = useState(false);

  const loadExisting = async () => {
    setLoading(true);
    try {
      const res = await apiRequest<{ exported: boolean; manifest: ProjectExportManifest | null }>(
        `/api/projects/${encodeURIComponent(projectId)}/export`,
      );
      setManifest(res.manifest);
    } catch {
      setManifest(null);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      void loadExisting();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, projectId]);

  const runExport = async () => {
    setExporting(true);
    try {
      const res = await apiRequest<ProjectExportManifest>(
        `/api/projects/${encodeURIComponent(projectId)}/export?include_srt=${includeSrt ? 'true' : 'false'}`,
        { method: 'POST' },
      );
      setManifest(res);
      toast(
        `导出完成：共 ${res.exported_lesson_count} 节成片已整理至 production/ 并生成审计清单！`,
        'success',
      );
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setExporting(false);
    }
  };

  const openProdFolder = async () => {
    try {
      await apiRequest(`/api/projects/${encodeURIComponent(projectId)}/production/open-folder`, {
        method: 'POST',
      });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={`${projectId} · 一键导出整套课程成片`}
      subtitle="将所有已交付的 lesson.mp4 按 `L001·课名.mp4` 整理到 `projects/<项目>/production/`，并生成包含每文件各阶段 LLM 与 Token 的 `production_export.json`"
      maxWidth={880}
      footer={
        <>
          <Button size="sm" icon={<FolderOpen size={14} />} onClick={() => void openProdFolder()}>
            打开 production 目录
          </Button>
          <Button
            size="sm"
            variant="primary"
            icon={<Download size={14} />}
            loading={exporting}
            onClick={() => void runExport()}
          >
            {manifest ? '重新同步导出' : '立即一键导出'}
          </Button>
          <Button size="sm" onClick={onClose}>
            关闭
          </Button>
        </>
      }
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
        <div
          className="para-card"
          style={{
            marginBottom: 0,
            padding: '10px 14px',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            flexWrap: 'wrap',
          }}
        >
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13, cursor: 'pointer' }}>
            <input
              type="checkbox"
              checked={includeSrt}
              onChange={(e) => setIncludeSrt(e.target.checked)}
            />
            同时导出同名 `.srt` 字幕文件（默认仅导出 `.mp4` 与 `production_export.json`）
          </label>
          {manifest && (
            <Badge tone="green">
              <Check size={11} /> 已导出 {manifest.exported_lesson_count} / {manifest.total_planned_lessons} 节
            </Badge>
          )}
        </div>

        {loading && !manifest ? (
          <div className="card-sub">正在检查已有导出记录…</div>
        ) : !manifest ? (
          <div className="card-sub" style={{ padding: '12px 4px' }}>
            尚未执行过一键导出。点击右下角「立即一键导出」，系统将把本项目所有已交付课程按{' '}
            <span className="mono">L001·课程标题.mp4</span> 归档至{' '}
            <span className="mono">projects/{projectId}/production/</span>，并附带{' '}
            <span className="mono">production_export.json</span> 审计清单。
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10, maxHeight: 430, overflowY: 'auto' }}>
            <div className="para-card" style={{ marginBottom: 0, padding: '10px 14px' }}>
              <div className="mono" style={{ fontSize: 12, lineHeight: 1.7 }}>
                <div>
                  <strong>导出目录：</strong>
                  {manifest.export_dir}
                </div>
                <div>
                  <strong>审计清单：</strong>
                  {manifest.manifest_path}
                </div>
                <div>
                  <strong>导出时间：</strong>
                  {formatLocalDateTime(manifest.exported_at)} · 新复制 {manifest.copied_count} 节 / 复用未变 {manifest.reused_count} 节 ·
                  项目总计 {fmtTok(manifest.project_totals.total_tokens)} tokens（{manifest.project_totals.calls} 次调用）
                </div>
              </div>
            </div>

            {manifest.files.length === 0 ? (
              <div className="card-sub">该项目当前还没有已完成 Stage 4 交付的 lesson.mp4。</div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {manifest.files.map((f) => (
                  <div
                    key={f.lesson_id}
                    className="para-card"
                    style={{ marginBottom: 0, padding: '9px 12px', fontSize: 12 }}
                  >
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        flexWrap: 'wrap',
                      }}
                    >
                      <strong className="mono">{f.filename}</strong>
                      <span className="mono" style={{ color: '#475569' }}>
                        {formatDurationMs(f.duration_ms)} · {fmtMb(f.file_size_bytes)} · 总{' '}
                        {fmtTok(f.llm_totals.total_tokens)} tok
                      </span>
                    </div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5, marginTop: 6 }}>
                      {Object.entries(f.stages || {}).map(([sk, sv]) => (
                        <Badge key={sk} tone={sv.calls > 0 ? 'blue' : 'gray'}>
                          {sk}: {sv.models.join('/') || '本地'} · {fmtTok(sv.total_tokens)} tok
                        </Badge>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </Modal>
  );
}
