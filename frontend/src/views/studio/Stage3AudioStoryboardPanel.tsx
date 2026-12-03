import { useEffect, useState } from 'react';
import { AlertTriangle, Check, Play, RefreshCw, Save, Volume2 } from 'lucide-react';
import { apiRequest, formatDurationMs } from '../../api/client';
import {
  ApprovalGateBar,
  Badge,
  Button,
  Card,
  CardHeader,
  SegmentedControl,
  useToast,
} from '../../components';
import type {
  AssetManifest,
  AssetType,
  JobRecord,
  LessonDetail,
  Storyboard,
} from '../../types';

export interface Stage3AudioStoryboardPanelProps {
  detail: LessonDetail;
  focusTab: 'stage3a' | 'stage3b';
  isRunning?: boolean;
  onReload: () => Promise<void>;
  onRunAction: (
    action: 'run_stage3' | 'approve_and_next' | 'run_all',
    force?: boolean,
    acceptAudioReview?: boolean,
    opts?: { forceStoryboard?: boolean },
  ) => Promise<void>;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
}

export function Stage3AudioStoryboardPanel({
  detail,
  focusTab,
  isRunning = false,
  onReload,
  onRunAction,
  onTrackJob,
}: Stage3AudioStoryboardPanelProps) {
  const { toast } = useToast();
  const baseUrl = `/api/projects/${encodeURIComponent(detail.project_id)}/lessons/${encodeURIComponent(detail.lesson_id)}`;

  const [draftSb, setDraftSb] = useState<Storyboard | null>(null);
  const [draftManifest, setDraftManifest] = useState<AssetManifest | null>(null);
  const [sbDirty, setSbDirty] = useState(false);
  const [savingSb, setSavingSb] = useState(false);

  // Per-paragraph re-TTS inline state
  const [reTtsPid, setReTtsPid] = useState<string | null>(null);
  const [reTtsTerm, setReTtsTerm] = useState('');
  const [reTtsReplace, setReTtsReplace] = useState('');
  const [reTtsText, setReTtsText] = useState('');
  const [submittingReTts, setSubmittingReTts] = useState(false);

  useEffect(() => {
    setDraftSb(detail.stage3.storyboard ? structuredClone(detail.stage3.storyboard) : null);
    setDraftManifest(
      detail.stage3.asset_manifest ? structuredClone(detail.stage3.asset_manifest) : null,
    );
    setSbDirty(false);
  }, [detail.stage3.storyboard, detail.stage3.asset_manifest]);

  const audioParas = detail.stage3.audio_manifest?.paragraphs || [];
  const hasStage3 = Boolean(audioParas.length || draftSb);

  if (!hasStage3) {
    if (isRunning) return null;
    return (
      <Card style={{ textAlign: 'center', padding: '48px 24px' }}>
        <div style={{ fontSize: 17, fontWeight: 700, marginBottom: 8 }}>
          尚未运行 Stage 3 配音对齐与视觉分镜
        </div>
        <div className="card-sub" style={{ marginBottom: 18 }}>
          将按讲稿调用当前配置的语音引擎（{detail.step_models?.C1?.model || 'TTS'}）与校核对齐引擎（
          {detail.step_models?.C1_asr?.model || 'ASR'}）生成真实配音并设计视觉分镜
        </div>
        <Button
          variant="primary"
          icon={<Play size={15} />}
          onClick={() => void onRunAction('run_stage3', false)}
        >
          运行 Stage 3 配音与分镜
        </Button>
      </Card>
    );
  }

  const scriptParaMap = Object.fromEntries(
    (detail.stage2.script_final?.paragraphs || []).map((p) => [p.paragraph_id, p.narration]),
  );

  const verify = detail.stage3.transcript_verify;
  const needsReview =
    verify?.transcript_recommendation === 'manual_review' ||
    verify?.transcript_recommendation === 'regenerate';
  const mismatchTermsByPid: Record<string, string[]> = {};
  const mismatchByPid: Record<string, string[]> = {};
  for (const m of verify?.term_mismatches || []) {
    if (m.paragraph_id) {
      mismatchByPid[m.paragraph_id] = mismatchByPid[m.paragraph_id] || [];
      mismatchTermsByPid[m.paragraph_id] = mismatchTermsByPid[m.paragraph_id] || [];
      const term = m.expected_term || m.expected || m.term || '术语';
      mismatchTermsByPid[m.paragraph_id].push(term);
      mismatchByPid[m.paragraph_id].push(
        m.detail ||
          (m.recognized
            ? `「${term}」→ ASR 识别为 ${m.recognized}`
            : `「${term}」未被 ASR 完整识别（建议试听确认）`),
      );
    }
  }

  function openReTtsEditor(pid: string) {
    setReTtsPid(pid);
    setReTtsTerm(mismatchTermsByPid[pid]?.[0] || '');
    setReTtsReplace('');
    setReTtsText(scriptParaMap[pid] || '');
  }

  async function submitSingleReTts(pid: string) {
    setSubmittingReTts(true);
    try {
      const job = await apiRequest<JobRecord>(`${baseUrl}/audio/re-tts`, {
        method: 'POST',
        body: JSON.stringify({
          paragraph_id: pid,
          narration: reTtsText.trim() || undefined,
          pronunciation_term: reTtsTerm.trim() || undefined,
          pronunciation_replacement: reTtsReplace.trim() || undefined,
        }),
      });
      setReTtsPid(null);
      toast(`已提交仅重配 ${pid}（其余段落复用缓存）`, 'info');
      onTrackJob(job, () => void onReload());
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setSubmittingReTts(false);
    }
  }

  const execMode = detail.lesson_status.execution_mode || 'semi_auto';

  async function acceptAudioReviewAndContinue() {
    try {
      await apiRequest(`${baseUrl}/audio/accept-review`, { method: 'POST' });
      if (execMode === 'auto') {
        toast('已确认音频听感无问题，全自动模式将继续完成分镜设计并直接渲染出片！', 'success');
        await onRunAction('run_all', false, true);
      } else {
        toast('已确认音频听感无问题，正在直接复用已合成配音继续生成分镜与时间轴…', 'success');
        await onRunAction('run_stage3', false, true);
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  function updateSceneAndAsset(
    sceneIdx: number,
    scenePatch: Record<string, unknown>,
    assetTypeOverride?: AssetType,
  ) {
    if (!draftSb || !draftManifest) return;
    const nextSb = structuredClone(draftSb);
    const sc = nextSb.scenes[sceneIdx];
    Object.assign(sc, scenePatch);

    const nextMan = structuredClone(draftManifest);
    const primaryAssetId = sc.asset_ids?.[0];
    const asset = nextMan.assets.find(
      (a) => a.asset_id === primaryAssetId || a.scene_ids.includes(sc.scene_id),
    );
    if (asset) {
      if (typeof scenePatch.visual_purpose === 'string') asset.title = scenePatch.visual_purpose;
      if (typeof scenePatch.visual_description === 'string') {
        asset.description = scenePatch.visual_description;
      }
      if (typeof scenePatch.composition === 'string') asset.composition = scenePatch.composition;
      if (Array.isArray(scenePatch.on_screen_text)) {
        asset.on_screen_text = scenePatch.on_screen_text as string[];
      }
      if (assetTypeOverride) asset.asset_type = assetTypeOverride;
    }

    setDraftSb(nextSb);
    setDraftManifest(nextMan);
    setSbDirty(true);
  }

  async function saveStoryboard(): Promise<boolean> {
    if (!draftSb || !draftManifest) return false;
    setSavingSb(true);
    try {
      await apiRequest(`${baseUrl}/storyboard`, {
        method: 'PUT',
        body: JSON.stringify({
          storyboard: draftSb,
          asset_manifest: draftManifest,
        }),
      });
      setSbDirty(false);
      toast('分镜与资产规格已保存，并重新编译时间轴与字幕！', 'success');
      await onReload();
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
      return false;
    } finally {
      setSavingSb(false);
    }
  }

  async function approveAndRender() {
    if (sbDirty) {
      const ok = await saveStoryboard();
      if (!ok) return;
    }
    await onRunAction('approve_and_next', false);
  }

  const isApproved = detail.stage_flags.stage3_approved;
  const waitingAudioConfirm = Boolean(audioParas.length > 0 && !draftSb);
  const totalMs =
    detail.stage3.audio_manifest?.total_duration_ms || detail.stage3.storyboard?.total_audio_ms;

  return (
    <>
      {/* Mode-Aware Gate / Auto Action Bar (Top for immediate visibility) */}
      {waitingAudioConfirm ? (
        <ApprovalGateBar
          approved={false}
          title={`⏸ Stage 3A 配音已完成 · ASR 提示 ${(verify?.term_mismatches || []).length} 处英文术语建议试听确认（全部音频已缓存，无需重配）`}
          description="英文技术词常被 ASR 误听（如 Bash→Batch、Git→get），实际听感通常正常。请试听下方标黄段落：听感没问题请直接点右侧按钮继续；若某段确实读歪，点该段「纠偏 / 仅重配本段」。"
          actions={
            <Button
              variant={execMode === 'auto' ? 'primary' : 'success'}
              disabled={isRunning}
              icon={<Check size={15} />}
              onClick={() => void acceptAudioReviewAndContinue()}
            >
              {execMode === 'auto' ? '⚡ 听感无误 → 全自动分镜并出片' : '听感无误 → 直接继续生成分镜'}
            </Button>
          }
        />
      ) : (
        <ApprovalGateBar
          approved={isApproved}
          title={
            execMode === 'auto'
              ? isApproved
                ? '⚡ 全自动直出模式 · Stage 3 配音与分镜已就绪'
                : '⚡ 全自动直出模式 · 分镜已就绪，点击右侧按钮直接渲染并合成 1080p MP4'
              : isApproved
                ? 'Stage 3 配音与分镜已放行'
                : '⏸ 半自动审核闸门 · 试听配音并核对分镜后，放行进入视觉渲染与合成成片'
          }
          description="放行后将逐镜生成开源字体白板画面、执行 DOM 6项防穿模 + Vision QA 审图，并由 FFmpeg 合成 1080p MP4。"
          actions={
            <>
              <Button
                loading={savingSb}
                disabled={isRunning}
                icon={<Save size={14} />}
                onClick={() => void saveStoryboard()}
              >
                仅保存分镜与时间轴
              </Button>
              <Button
                variant={execMode === 'auto' ? 'primary' : 'success'}
                disabled={isRunning}
                icon={<Check size={15} />}
                onClick={() => void approveAndRender()}
              >
                {execMode === 'auto' ? '⚡ 全自动渲染出片' : '审核通过 → 开始渲染出片'}
              </Button>
            </>
          }
        />
      )}

      <div className="split-equal">
        {/* Left Column: Stage 3A Audio Playback & Single-Paragraph Re-TTS */}
        <Card
          style={
            focusTab === 'stage3a'
              ? { borderColor: 'var(--accent-blue)', borderWidth: 1.5 }
              : undefined
          }
        >
          <CardHeader
            title="Stage 3A · 逐段配音试听与 ASR 校核"
            subtitle={`共 ${audioParas.length} 段 · 总时长 ${formatDurationMs(totalMs)}`}
            right={
              <>
                {needsReview && !detail.lesson_status.audio_review_accepted && (
                  <Button
                    size="sm"
                    variant="amber"
                    disabled={isRunning}
                    onClick={() => void acceptAudioReviewAndContinue()}
                  >
                    听感无误，继续分镜
                  </Button>
                )}
                <Button
                  size="sm"
                  disabled={isRunning}
                  icon={<RefreshCw size={13} />}
                  title="0 秒复用当前配音与对齐，仅按当前 Fast/Pro 模式重新生成分镜"
                  onClick={() => void onRunAction('run_stage3', false, true, { forceStoryboard: true })}
                >
                  仅重跑分镜（复用配音）
                </Button>
              </>
            }
          />

          {detail.stage3.narration_url && (
            <div className="para-card" style={{ marginBottom: 14 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, fontWeight: 700, marginBottom: 6 }}>
                <Volume2 size={14} color="#2563EB" /> 全课合成旁白预览
              </div>
              <audio controls src={detail.stage3.narration_url} style={{ width: '100%', height: 34 }} />
            </div>
          )}

          {audioParas.map((ap) => {
            const warnings = mismatchByPid[ap.paragraph_id] || [];
            const isEditing = reTtsPid === ap.paragraph_id;
            return (
              <div
                key={ap.paragraph_id}
                className={`para-card ${warnings.length ? 'warn' : ''}`.trim()}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                    marginBottom: 6,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <Badge tone={warnings.length ? 'amber' : 'blue'}>{ap.paragraph_id}</Badge>
                    <span className="mono card-sub">{formatDurationMs(ap.duration_ms)}</span>
                    {warnings.length > 0 && (
                      <Badge tone="amber">
                        <AlertTriangle size={11} /> 读音待确认
                      </Badge>
                    )}
                  </div>
                  <Button
                    size="sm"
                    onClick={() =>
                      isEditing ? setReTtsPid(null) : openReTtsEditor(ap.paragraph_id)
                    }
                  >
                    {isEditing ? '收起' : '纠偏 / 仅重配本段'}
                  </Button>
                </div>

                {ap.playback_url && (
                  <audio controls src={ap.playback_url} style={{ width: '100%', height: 32, marginBottom: 6 }} />
                )}

                <div style={{ fontSize: 12, color: 'var(--text-secondary)', lineHeight: 1.5 }}>
                  {scriptParaMap[ap.paragraph_id] || ap.narration || ''}
                </div>

                {warnings.length > 0 && (
                  <div style={{ fontSize: 12, color: '#92400E', marginTop: 6 }}>
                    ASR 校核提示：{warnings.join('；')}
                  </div>
                )}

                {isEditing && (
                  <div
                    style={{
                      marginTop: 10,
                      paddingTop: 10,
                      borderTop: '1px solid var(--border-subtle)',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 8,
                    }}
                  >
                    <div className="grid-2" style={{ gap: 8 }}>
                      <input
                        className="input"
                        placeholder="误读术语（可选，写入词典）"
                        value={reTtsTerm}
                        onChange={(e) => setReTtsTerm(e.target.value)}
                      />
                      <input
                        className="input"
                        placeholder="目标读法（如 use Effect）"
                        value={reTtsReplace}
                        onChange={(e) => setReTtsReplace(e.target.value)}
                      />
                    </div>
                    <textarea
                      className="textarea"
                      rows={3}
                      value={reTtsText}
                      onChange={(e) => setReTtsText(e.target.value)}
                    />
                    <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                      <Button size="sm" onClick={() => setReTtsPid(null)}>
                        取消
                      </Button>
                      <Button
                        size="sm"
                        variant="primary"
                        loading={submittingReTts}
                        onClick={() => void submitSingleReTts(ap.paragraph_id)}
                      >
                        保存读音并仅重配本段
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </Card>

        {/* Right Column: Stage 3B Storyboard & AssetSpec Editor */}
        <Card
          style={
            focusTab === 'stage3b'
              ? { borderColor: 'var(--accent-blue)', borderWidth: 1.5 }
              : undefined
          }
        >
          <CardHeader
            title="Stage 3B · 分镜与视觉资产规格编辑"
            subtitle={
              draftSb
                ? `共 ${draftSb.scenes.length} 个镜头 · 修改后点击保存即可秒级重编时间轴与字幕`
                : '尚未生成分镜'
            }
            right={
              <>
                {sbDirty && <Badge tone="amber">未保存</Badge>}
                <Button
                  size="sm"
                  variant={sbDirty ? 'primary' : 'secondary'}
                  loading={savingSb}
                  disabled={!draftSb}
                  icon={<Save size={13} />}
                  onClick={() => void saveStoryboard()}
                >
                  保存并重编时间轴
                </Button>
              </>
            }
          />

          {draftSb && draftManifest ? (
            draftSb.scenes.map((sc, idx) => {
              const primaryAssetId = sc.asset_ids?.[0];
              const asset = draftManifest.assets.find(
                (a) => a.asset_id === primaryAssetId || a.scene_ids.includes(sc.scene_id),
              );
              const assetType: AssetType = asset?.asset_type || 'svg';
              return (
                <div className="para-card" key={sc.scene_id}>
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 8,
                      marginBottom: 8,
                      flexWrap: 'wrap',
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <Badge tone="blue">{sc.scene_id}</Badge>
                      <span className="mono card-sub">{primaryAssetId || asset?.asset_id || '-'}</span>
                      <span className="card-sub">
                        段落：{sc.paragraph_ids.join(', ')} ·{' '}
                        {formatDurationMs(sc.audio_end_ms - sc.audio_start_ms)}
                      </span>
                    </div>
                    <SegmentedControl<AssetType>
                      value={assetType}
                      onChange={(nextType) => updateSceneAndAsset(idx, {}, nextType)}
                      options={[
                        { value: 'svg', label: 'SVG 图板' },
                        { value: 'html_anim', label: 'HTML 动效' },
                        { value: 'remotion_motion', label: 'Remotion' },
                      ]}
                    />
                  </div>

                  <div style={{ marginBottom: 8 }}>
                    <label className="field-label">镜头教学目的（visual_purpose）</label>
                    <input
                      className="input"
                      value={sc.visual_purpose}
                      onChange={(e) => updateSceneAndAsset(idx, { visual_purpose: e.target.value })}
                    />
                  </div>

                  <div style={{ marginBottom: 8 }}>
                    <label className="field-label">画面设计说明（visual_description）</label>
                    <textarea
                      className="textarea"
                      rows={3}
                      value={sc.visual_description}
                      onChange={(e) =>
                        updateSceneAndAsset(idx, { visual_description: e.target.value })
                      }
                    />
                  </div>

                  <div className="grid-2" style={{ gap: 8 }}>
                    <div>
                      <label className="field-label">构图布局（composition）</label>
                      <input
                        className="input"
                        value={sc.composition || ''}
                        onChange={(e) => updateSceneAndAsset(idx, { composition: e.target.value })}
                      />
                    </div>
                    <div>
                      <label className="field-label">画面关键词（逗号分隔）</label>
                      <input
                        className="input"
                        value={(sc.on_screen_text || []).join('，')}
                        onChange={(e) =>
                          updateSceneAndAsset(idx, {
                            on_screen_text: e.target.value
                              .split(/[，,]/)
                              .map((s) => s.trim())
                              .filter(Boolean),
                          })
                        }
                      />
                    </div>
                  </div>
                </div>
              );
            })
          ) : (
            <div className="card-sub">尚未生成分镜数据。</div>
          )}
        </Card>
      </div>
    </>
  );
}
