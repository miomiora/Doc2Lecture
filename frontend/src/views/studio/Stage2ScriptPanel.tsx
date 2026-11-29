import { useEffect, useState } from 'react';
import { Check, Play, Plus, Save, Sparkles, Trash2 } from 'lucide-react';
import { apiRequest } from '../../api/client';
import { ApprovalGateBar, Badge, Button, Card, CardHeader, useToast } from '../../components';
import type { JobRecord, LessonDetail, LessonScript, ScriptParagraph } from '../../types';

export interface Stage2ScriptPanelProps {
  detail: LessonDetail;
  isRunning?: boolean;
  onReload: () => Promise<void>;
  onRunAction: (
    action: 'run_stage2' | 'approve_and_next' | 'run_all',
    force?: boolean,
    acceptAudioReview?: boolean,
  ) => Promise<void>;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
}

export function Stage2ScriptPanel({
  detail,
  isRunning = false,
  onReload,
  onRunAction,
  onTrackJob,
}: Stage2ScriptPanelProps) {
  const { toast } = useToast();
  const baseUrl = `/api/projects/${encodeURIComponent(detail.project_id)}/lessons/${encodeURIComponent(detail.lesson_id)}`;

  const [draftScript, setDraftScript] = useState<LessonScript | null>(null);
  const [editingPid, setEditingPid] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [aiFeedback, setAiFeedback] = useState('');
  const [revising, setRevising] = useState(false);

  useEffect(() => {
    setDraftScript(
      detail.stage2.script_final ? structuredClone(detail.stage2.script_final) : null,
    );
    setDirty(false);
    setEditingPid(null);
  }, [detail.stage2.script_final]);

  if (!draftScript) {
    if (isRunning) return null;
    return (
      <Card style={{ textAlign: 'center', padding: '48px 24px' }}>
        <div style={{ fontSize: 17, fontWeight: 700, marginBottom: 8 }}>
          尚未生成 Stage 2 讲稿与双审报告
        </div>
        <div className="card-sub" style={{ marginBottom: 18 }}>
          将自动拼装目标知识点原文、撰写口播逐字稿，并完成技术与教学双重审计
        </div>
        <Button
          variant="primary"
          icon={<Play size={15} />}
          onClick={() => void onRunAction('run_stage2', false)}
        >
          开始生成 Stage 2 讲稿
        </Button>
      </Card>
    );
  }

  function updateParagraph(idx: number, patch: Partial<ScriptParagraph>) {
    setDraftScript((prev) => {
      if (!prev) return prev;
      const next = structuredClone(prev);
      next.paragraphs[idx] = { ...next.paragraphs[idx], ...patch };
      return next;
    });
    setDirty(true);
  }

  function addParagraphAfter(idx: number) {
    setDraftScript((prev) => {
      if (!prev) return prev;
      const next = structuredClone(prev);
      const maxNum = next.paragraphs.reduce((m, p) => {
        const match = /(\d+)$/.exec(p.paragraph_id);
        return Math.max(m, match ? Number(match[1]) : 0);
      }, next.paragraphs.length);
      const newId = `P-${String(maxNum + 1).padStart(3, '0')}`;
      next.paragraphs.splice(idx + 1, 0, {
        paragraph_id: newId,
        segment_title: '新增讲解段落',
        related_knowledge_ids: [],
        narration: '',
        teaching_purpose: '补充讲解说明',
        visual_hint: '白板重点说明卡片',
      });
      setEditingPid(newId);
      return next;
    });
    setDirty(true);
  }

  function deleteParagraph(idx: number) {
    if (!draftScript || draftScript.paragraphs.length <= 1) {
      toast('讲稿至少需要保留 1 个段落', 'error');
      return;
    }
    setDraftScript((prev) => {
      if (!prev) return prev;
      const next = structuredClone(prev);
      next.paragraphs.splice(idx, 1);
      return next;
    });
    setDirty(true);
  }

  async function saveScript(): Promise<boolean> {
    if (!draftScript) return false;
    setSaving(true);
    try {
      const res = await apiRequest<{ version: number; warnings?: string[] }>(`${baseUrl}/script`, {
        method: 'PUT',
        body: JSON.stringify({ script: draftScript }),
      });
      setDirty(false);
      toast(
        res.warnings?.length
          ? `讲稿已保存为 v${res.version}（提示：${res.warnings[0]}）`
          : `讲稿手动修改已保存（v${res.version}）`,
        res.warnings?.length ? 'amber' : 'success',
      );
      await onReload();
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
      return false;
    } finally {
      setSaving(false);
    }
  }

  async function handleAiRevise() {
    if (!aiFeedback.trim()) {
      toast('请先填写需要 AI 局部修订的具体意见', 'error');
      return;
    }
    setRevising(true);
    try {
      if (dirty) {
        const ok = await saveScript();
        if (!ok) return;
      }
      const job = await apiRequest<JobRecord>(`${baseUrl}/script/ai-revise`, {
        method: 'POST',
        body: JSON.stringify({
          feedback: aiFeedback.trim(),
          target_paragraph_ids: editingPid ? [editingPid] : [],
        }),
      });
      setAiFeedback('');
      toast('已提交 AI 局部修订讲稿任务', 'info');
      onTrackJob(job, () => void onReload());
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setRevising(false);
    }
  }

  const execMode = detail.lesson_status.execution_mode || 'semi_auto';

  async function handleApproveAndNext() {
    if (dirty) {
      const ok = await saveScript();
      if (!ok) return;
    }
    if (execMode === 'auto') {
      await onRunAction('run_all', false, true);
    } else {
      await onRunAction('approve_and_next', false);
    }
  }

  const audit = detail.stage2.script_audit;
  const totalChars = draftScript.paragraphs.reduce((acc, p) => acc + (p.narration || '').length, 0);
  const estMin = (totalChars / 220).toFixed(1);
  const isApproved = detail.stage_flags.stage2_approved;

  return (
    <>
      {/* Mode-Aware Gate / Auto Action Bar (Top for immediate visibility) */}
      <ApprovalGateBar
        approved={isApproved}
        title={
          execMode === 'auto'
            ? isApproved
              ? '⚡ 全自动直出模式 · Stage 2 讲稿已就绪（修改后可一键全自动重新出片）'
              : '⚡ 全自动直出模式 · 讲稿已就绪，点击右侧按钮将一键连续完成配音、分镜与 MP4 成片'
            : isApproved
              ? 'Stage 2 讲稿已放行（您仍可随时修改后重新配音）'
              : '⏸ 半自动审核闸门 · 请确认讲稿无误后放行进入配音与分镜'
        }
        description={
          execMode === 'auto'
            ? '全自动模式下将自动跳过轻微英文术语 ASR 提醒，直接完成 Stage 3A → 3B → Stage 4 渲染出片（过程中随时可切回半自动暂停）。'
            : '放行后将按当前讲稿启动本地 GPU Qwen3-TTS 配音、强制对齐与视觉分镜规划，并在 Stage 3 结束后暂停等待审核。'
        }
        actions={
          <>
            <Button
              loading={saving}
              disabled={isRunning}
              icon={<Save size={14} />}
              onClick={() => void saveScript()}
            >
              仅保存草稿
            </Button>
            <Button
              variant={execMode === 'auto' ? 'primary' : 'success'}
              disabled={isRunning}
              icon={<Check size={15} />}
              onClick={() => void handleApproveAndNext()}
            >
              {execMode === 'auto' ? '⚡ 保存并全自动出片' : '审核通过 → 开始配音与分镜'}
            </Button>
          </>
        }
      />

      <div className="split-main-aside">
        {/* Left: Editable Paragraph Cards */}
        <Card>
          <CardHeader
            title={`讲稿逐段审校与手动编辑（v${draftScript.version}）`}
            subtitle={`共 ${draftScript.paragraphs.length} 段 · ${totalChars} 字 · 预计口播约 ${estMin} 分钟`}
            right={
              <>
                {dirty && <Badge tone="amber">有未保存修改</Badge>}
                <Button
                  size="sm"
                  variant={dirty ? 'primary' : 'secondary'}
                  loading={saving}
                  icon={<Save size={13} />}
                  onClick={() => void saveScript()}
                >
                  保存讲稿
                </Button>
              </>
            }
          />

          {draftScript.paragraphs.map((para, idx) => {
            const isEditing = editingPid === para.paragraph_id;
            const charCount = (para.narration || '').length;
            const secEst = Math.max(2, Math.round(charCount / 3.8));
            return (
              <div
                key={para.paragraph_id}
                className={`para-card ${isEditing ? 'editing' : ''}`.trim()}
                onClick={() => setEditingPid(para.paragraph_id)}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                    marginBottom: 8,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <Badge tone="blue">{para.paragraph_id}</Badge>
                    {para.segment_title && (
                      <strong style={{ fontSize: 13 }}>{para.segment_title}</strong>
                    )}
                    <span className="card-sub">
                      {charCount} 字 · 约 {secEst}s
                    </span>
                  </div>
                  <div style={{ display: 'flex', gap: 4 }}>
                    <Button
                      size="sm"
                      variant="ghost"
                      title="在下方插入段落"
                      onClick={(e) => {
                        e.stopPropagation();
                        addParagraphAfter(idx);
                      }}
                    >
                      <Plus size={13} />
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      title="删除段落"
                      onClick={(e) => {
                        e.stopPropagation();
                        deleteParagraph(idx);
                      }}
                    >
                      <Trash2 size={13} />
                    </Button>
                  </div>
                </div>

                <label className="field-label">口播正文（支持直接编辑）</label>
                <textarea
                  className="textarea"
                  rows={isEditing ? 5 : 3}
                  value={para.narration}
                  onChange={(e) => updateParagraph(idx, { narration: e.target.value })}
                />

                <div style={{ marginTop: 8 }}>
                  <label className="field-label">白板视觉提示（visual_hint）</label>
                  <input
                    className="input"
                    value={para.visual_hint || ''}
                    placeholder="描述这一段希望在白板上呈现的图示或代码对比..."
                    onChange={(e) => updateParagraph(idx, { visual_hint: e.target.value })}
                  />
                </div>
              </div>
            );
          })}
        </Card>

        {/* Right: Dual Audit & AI Surgical Revision */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
          <Card>
            <CardHeader
              title="技术 & 教学双审报告"
              right={
                <Badge
                  tone={
                    audit?.verdict === 'PASS' ? 'green' : audit?.verdict ? 'amber' : 'gray'
                  }
                >
                  {audit?.verdict || '已生成'}
                </Badge>
              }
            />
            {audit ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                <div className="grid-2" style={{ gap: 10 }}>
                  <div className="para-card" style={{ marginBottom: 0 }}>
                    <div className="card-sub">技术准确性</div>
                    <div style={{ fontSize: 20, fontWeight: 700, color: 'var(--accent-green)' }}>
                      {audit.technical_verdict || audit.overall_verdict || audit.verdict || 'PASS'}
                    </div>
                  </div>
                  <div className="para-card" style={{ marginBottom: 0 }}>
                    <div className="card-sub">教学通俗度</div>
                    <div style={{ fontSize: 20, fontWeight: 700, color: 'var(--accent-blue)' }}>
                      {audit.pedagogical_verdict || audit.overall_verdict || audit.verdict || 'PASS'}
                    </div>
                  </div>
                </div>
                {audit.summary && (
                  <div style={{ fontSize: 13, color: 'var(--text-secondary)' }}>{audit.summary}</div>
                )}
                {(audit.issues || []).length > 0 && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {audit.issues!.slice(0, 6).map((iss, i) => (
                      <div key={i} className="para-card warn" style={{ marginBottom: 0, padding: '8px 10px' }}>
                        <div style={{ fontSize: 12, fontWeight: 700 }}>
                          {iss.paragraph_id ? `[${iss.paragraph_id}] ` : ''}
                          {iss.category || iss.severity || '建议'}
                        </div>
                        <div style={{ fontSize: 12, marginTop: 2 }}>
                          {iss.description || iss.suggestion}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ) : (
              <div className="card-sub">当前讲稿暂无双审报告详情。</div>
            )}
          </Card>

          <Card>
            <CardHeader
              title="AI 按意见局部修订讲稿"
              subtitle={
                editingPid
                  ? `当前聚焦段落：${editingPid}（仅改必要段落，其余保持稳定）`
                  : '输入自然语言意见，AI 将最小改动修订讲稿'
              }
            />
            <textarea
              className="textarea"
              rows={4}
              placeholder="例如：P02 的比喻不够直观，请换成一个贴近前端日常开发的例子；口语再精炼一点..."
              value={aiFeedback}
              onChange={(e) => setAiFeedback(e.target.value)}
            />
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: 12 }}>
              <Button
                size="sm"
                onClick={() => void onRunAction('run_stage2', true)}
              >
                全量重跑 Stage 2
              </Button>
              <Button
                variant="primary"
                size="sm"
                loading={revising}
                icon={<Sparkles size={14} />}
                onClick={() => void handleAiRevise()}
              >
                按意见局部修订
              </Button>
            </div>
          </Card>
        </div>
      </div>
    </>
  );
}
