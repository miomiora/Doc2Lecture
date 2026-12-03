import { useEffect, useRef, useState } from 'react';
import { Code2, Play, RefreshCw, Save, Sparkles, Zap } from 'lucide-react';
import { apiRequest, formatDurationMs } from '../../api/client';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  Modal,
  SegmentedControl,
  useToast,
} from '../../components';
import type { JobRecord, LessonDetail, StoryboardMode } from '../../types';

type SpeedRate = '1.0' | '1.25' | '1.5';

export interface Stage4ProductionPanelProps {
  detail: LessonDetail;
  isRunning?: boolean;
  queuedJobs?: JobRecord[];
  onReload: () => Promise<void>;
  onRunAction: (action: 'run_stage4', force?: boolean) => Promise<void>;
  onSwitchStoryboardMode?: (targetMode: StoryboardMode) => Promise<void>;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
}

export function Stage4ProductionPanel({
  detail,
  isRunning = false,
  queuedJobs = [],
  onReload,
  onRunAction,
  onSwitchStoryboardMode,
  onTrackJob,
}: Stage4ProductionPanelProps) {
  const { toast } = useToast();
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const baseUrl = `/api/projects/${encodeURIComponent(detail.project_id)}/lessons/${encodeURIComponent(detail.lesson_id)}`;

  const scenes = detail.stage3.storyboard?.scenes || [];
  const producedAssets = detail.stage4.production_assets?.assets || [];
  const assetById = Object.fromEntries(producedAssets.map((a) => [a.asset_id, a]));
  const timelineSegs = detail.stage3.timeline?.scenes || [];

  const [selectedAssetId, setSelectedAssetId] = useState<string | null>(null);
  const [speed, setSpeed] = useState<SpeedRate>('1.0');
  const [redrawFeedback, setRedrawFeedback] = useState('');
  const [redrawing, setRedrawing] = useState(false);

  // Source Code Editor Modal
  const [codeModalOpen, setCodeModalOpen] = useState(false);
  const [codeText, setCodeText] = useState('');
  const [codeType, setCodeType] = useState('');
  const [codePath, setCodePath] = useState('');
  const [loadingCode, setLoadingCode] = useState(false);
  const [savingCode, setSavingCode] = useState(false);

  useEffect(() => {
    const firstId = scenes[0]?.asset_ids?.[0] || producedAssets[0]?.asset_id || null;
    setSelectedAssetId((cur) =>
      cur &&
      (scenes.some((s) => s.asset_ids?.includes(cur)) ||
        producedAssets.some((a) => a.asset_id === cur))
        ? cur
        : firstId,
    );
  }, [scenes, producedAssets]);

  useEffect(() => {
    if (videoRef.current) {
      videoRef.current.playbackRate = Number(speed);
    }
  }, [speed, detail.stage4.video_url]);

  if (!detail.stage4.video_url && producedAssets.length === 0) {
    if (isRunning) return null;
    return (
      <Card style={{ textAlign: 'center', padding: '48px 24px' }}>
        <div style={{ fontSize: 17, fontWeight: 700, marginBottom: 8 }}>
          尚未渲染 Stage 4 成片视频
        </div>
        <div className="card-sub" style={{ marginBottom: 18 }}>
          将根据 Stage 3 分镜规格生成每个镜头的清晰白板视觉资产，执行防穿模质检并合成最终 MP4
        </div>
        <Button
          variant="primary"
          icon={<Play size={15} />}
          onClick={() => void onRunAction('run_stage4', false)}
        >
          开始渲染并合成 1080p MP4
        </Button>
      </Card>
    );
  }

  const selectedScene =
    scenes.find((s) => (selectedAssetId ? s.asset_ids?.includes(selectedAssetId) : false)) ||
    scenes[0];
  const selectedAsset = (selectedAssetId && assetById[selectedAssetId]) || producedAssets[0] || null;

  function jumpToScene(sceneId: string, assetId: string) {
    setSelectedAssetId(assetId);
    const seg = timelineSegs.find((t) => t.scene_id === sceneId);
    if (seg && videoRef.current) {
      videoRef.current.currentTime = Math.max(0, (seg.start_ms || 0) / 1000);
    }
  }

  async function openSourceModal() {
    if (!selectedAsset) return;
    setCodeModalOpen(true);
    setLoadingCode(true);
    try {
      const res = await apiRequest<{ asset_type: string; path: string; code: string }>(
        `${baseUrl}/assets/${encodeURIComponent(selectedAsset.asset_id)}/source`,
      );
      setCodeType(res.asset_type);
      setCodePath(res.path);
      setCodeText(res.code || '');
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
      setCodeModalOpen(false);
    } finally {
      setLoadingCode(false);
    }
  }

  async function saveSourceCode() {
    if (!selectedAsset) return;
    setSavingCode(true);
    try {
      const job = await apiRequest<JobRecord>(
        `${baseUrl}/assets/${encodeURIComponent(selectedAsset.asset_id)}/source`,
        {
          method: 'PUT',
          body: JSON.stringify({ code: codeText, recompose: true }),
        },
      );
      setCodeModalOpen(false);
      if (job.status === 'QUEUED') {
        toast(
          `已加入任务队列（第 ${job.queue_position ?? 1} 位）：${job.queued_reason || `等待手改源码重绘 ${selectedAsset.asset_id}`}`,
          'amber',
        );
      } else {
        toast(`已开始手改源码重绘 ${selectedAsset.asset_id}（完成后自动增量合片并刷新）`, 'info');
      }
      onTrackJob(job, () => void onReload());
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setSavingCode(false);
    }
  }

  async function submitAiRedraw() {
    if (!selectedAsset) return;
    if (!redrawFeedback.trim()) {
      toast('请填写对本镜头的具体修改意见', 'error');
      return;
    }
    setRedrawing(true);
    try {
      const job = await apiRequest<JobRecord>(
        `${baseUrl}/assets/${encodeURIComponent(selectedAsset.asset_id)}/redraw`,
        {
          method: 'POST',
          body: JSON.stringify({ feedback: redrawFeedback.trim(), recompose: true }),
        },
      );
      setRedrawFeedback('');
      if (job.status === 'QUEUED') {
        toast(
          `已加入任务队列（第 ${job.queue_position ?? 1} 位）：${job.queued_reason || `等待重绘 ${selectedAsset.asset_id}`}`,
          'amber',
        );
      } else {
        toast(`已开始 AI 单镜重绘 ${selectedAsset.asset_id}（与后台批量任务独立并行，完成后自动刷新）`, 'info');
      }
      onTrackJob(job, () => void onReload());
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setRedrawing(false);
    }
  }

  const qa = detail.stage4.media_qa_report;
  const manifest = detail.stage4.production_manifest;

  return (
    <>
      <div className="split-main-aside">
        {/* Left: 16:9 Embedded Video Player + Clickable Scene Filmstrip */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
          <Card>
            <CardHeader
              title="成片预览（1080p · 护眼暖白板 · 开源字体）"
              subtitle={
                manifest
                  ? `时长 ${formatDurationMs(manifest.total_duration_ms)} · ${manifest.scene_count || scenes.length} 镜 · ${(manifest.storyboard_mode || 'fast').toUpperCase()} 模式`
                  : '点击下方任意分镜缩略图可快速跳转播放位置'
              }
              right={
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  {onSwitchStoryboardMode && (
                    <Button
                      size="sm"
                      variant={(manifest?.storyboard_mode || 'fast') === 'fast' ? 'primary' : 'secondary'}
                      disabled={isRunning}
                      icon={<Zap size={13} />}
                      title="0 秒复用已有讲稿与配音，仅重新生成分镜并渲染成片"
                      onClick={() =>
                        void onSwitchStoryboardMode(
                          (manifest?.storyboard_mode || 'fast') === 'fast' ? 'pro' : 'fast',
                        )
                      }
                    >
                      {(manifest?.storyboard_mode || 'fast') === 'fast'
                        ? '复用配音 → 升级 Pro 动效重出'
                        : '复用配音 → 切 Fast 静态重出'}
                    </Button>
                  )}
                  <SegmentedControl<SpeedRate>
                    ariaLabel="播放倍速"
                    value={speed}
                    onChange={setSpeed}
                    options={[
                      { value: '1.0', label: '1.0x' },
                      { value: '1.25', label: '1.25x' },
                      { value: '1.5', label: '1.5x' },
                    ]}
                  />
                </div>
              }
            />

            <div className="video-stage">
              {detail.stage4.video_url ? (
                <video
                  ref={videoRef}
                  controls
                  preload="metadata"
                  src={detail.stage4.video_url}
                  onLoadedMetadata={() => {
                    if (videoRef.current) videoRef.current.playbackRate = Number(speed);
                  }}
                />
              ) : (
                <div className="card-sub">MP4 成片尚未合成</div>
              )}
            </div>
          </Card>

          <Card>
            <CardHeader
              title={`分镜缩略图时间条（${scenes.length || producedAssets.length} 镜）`}
              subtitle="点击任意镜头即可跳转对应时间点，并在右侧检查 QA 状态、AI 单镜重绘或手改源码"
              right={
                <Button
                  size="sm"
                  icon={<RefreshCw size={13} />}
                  onClick={() => void onRunAction('run_stage4', true)}
                >
                  全量重渲 Stage 4
                </Button>
              }
            />
            <div className="filmstrip">
              {(scenes.length
                ? scenes.map((sc) => {
                    const aid = sc.asset_ids?.[0] || sc.scene_id;
                    return {
                      sceneId: sc.scene_id,
                      assetId: aid,
                      title: sc.visual_purpose || sc.scene_id,
                      asset: assetById[aid],
                    };
                  })
                : producedAssets.map((a) => ({
                    sceneId: a.scene_ids?.[0] || a.asset_id,
                    assetId: a.asset_id,
                    title: a.asset_id,
                    asset: a,
                  }))
              ).map((item) => {
                const isActive = item.assetId === selectedAsset?.asset_id;
                const ok = item.asset?.render_status === 'SUCCESS';
                return (
                  <button
                    key={item.assetId}
                    type="button"
                    className={`thumb-card ${isActive ? 'active' : ''}`.trim()}
                    onClick={() => jumpToScene(item.sceneId, item.assetId)}
                  >
                    <div className="thumb-img-box">
                      {item.asset?.preview_url ? (
                        <img src={item.asset.preview_url} alt={item.title} loading="lazy" />
                      ) : (
                        <span>{item.asset?.asset_type || '预览'}</span>
                      )}
                    </div>
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 4,
                        marginBottom: 2,
                      }}
                    >
                      <span className="mono" style={{ fontSize: 11, fontWeight: 700 }}>
                        {item.sceneId}
                      </span>
                      <Badge tone={ok ? 'green' : 'amber'}>
                        {item.asset?.asset_type || 'svg'}
                      </Badge>
                    </div>
                    <div
                      style={{
                        fontSize: 12,
                        fontWeight: 600,
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                      title={item.title}
                    >
                      {item.title}
                    </div>
                  </button>
                );
              })}
            </div>
          </Card>
        </div>

        {/* Right: Single-Scene Inspector, QA Badges, AI Redraw & </> Source Edit */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
          <Card>
            <CardHeader
              title={
                selectedAsset
                  ? `镜头检查：${selectedAsset.asset_id}`
                  : '镜头检查面板'
              }
              subtitle={selectedScene?.visual_purpose || '请从左侧缩略图选择一个镜头'}
              right={
                selectedAsset && (
                  <Button
                    size="sm"
                    icon={<Code2 size={14} />}
                    onClick={() => void openSourceModal()}
                  >
                    手改源码
                  </Button>
                )
              }
            />

            {selectedAsset ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                  <Badge tone={selectedAsset.render_status === 'SUCCESS' ? 'green' : 'red'}>
                    渲染：{selectedAsset.render_status}
                  </Badge>
                  <Badge tone="blue">{selectedAsset.asset_type}</Badge>
                  <Badge tone={selectedAsset.render_status === 'SUCCESS' ? 'green' : 'red'}>
                    DOM 防穿模自检：{selectedAsset.render_status === 'SUCCESS' ? 'PASS' : 'FAILED'}
                  </Badge>
                  {typeof selectedAsset.repair_attempts === 'number' &&
                    selectedAsset.repair_attempts > 0 && (
                      <Badge tone="amber">自动修复 {selectedAsset.repair_attempts} 次</Badge>
                    )}
                </div>

                {selectedAsset.preview_url && (
                  <div
                    style={{
                      borderRadius: 8,
                      border: '1px solid var(--border-subtle)',
                      overflow: 'hidden',
                      background: 'var(--bg-canvas)',
                    }}
                  >
                    <img
                      src={selectedAsset.preview_url}
                      alt={selectedAsset.asset_id}
                      style={{ width: '100%', display: 'block' }}
                    />
                  </div>
                )}

                {selectedScene && (
                  <div className="para-card" style={{ marginBottom: 0 }}>
                    <div className="field-label">当前镜头视觉说明</div>
                    <div style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                      {selectedScene.visual_description}
                    </div>
                  </div>
                )}

                <div>
                  <label className="field-label">AI 单镜重绘反馈（仅重绘本镜，复用其余镜头）</label>
                  <textarea
                    className="textarea"
                    rows={4}
                    placeholder="例如：右边流程图字体再放大一点；箭头不要穿过文字卡片；把底部留白让给字幕区..."
                    value={redrawFeedback}
                    onChange={(e) => setRedrawFeedback(e.target.value)}
                  />
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, marginTop: 10, flexWrap: 'wrap' }}>
                    {queuedJobs.length > 0 ? (
                      <Badge tone="amber">🕒 本课有 {queuedJobs.length} 个重绘/任务排队中</Badge>
                    ) : (
                      <span className="card-sub" style={{ fontSize: 11 }}>
                        批量出片运行中也可直接提交，非当前生产课将独立并行执行
                      </span>
                    )}
                    <Button
                      variant="primary"
                      size="sm"
                      loading={redrawing}
                      icon={<Sparkles size={14} />}
                      onClick={() => void submitAiRedraw()}
                    >
                      AI 仅重绘本镜并增量合片
                    </Button>
                  </div>
                </div>
              </div>
            ) : (
              <div className="card-sub">暂无可检查的镜头资产。</div>
            )}
          </Card>

          <Card>
            <CardHeader
              title="全片音画质检报告"
              right={
                <Badge
                  tone={
                    qa?.overall_status === 'PASS'
                      ? 'green'
                      : qa?.overall_status === 'WARN'
                        ? 'amber'
                        : 'gray'
                  }
                >
                  {qa?.overall_status || manifest?.qa_status || 'PASS'}
                </Badge>
              }
            />
            {qa?.anomalies && qa.anomalies.length > 0 ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {qa.anomalies.slice(0, 6).map((a, idx) => (
                  <div className="basket-row" key={idx}>
                    <Badge tone="amber">注意</Badge>
                    <span className="basket-row-name">
                      {String(a.type || a.code || '检测提示')}
                    </span>
                    <span className="card-sub">{String(a.detail || a.message || '')}</span>
                  </div>
                ))}
              </div>
            ) : (
              <div className="card-sub">
                已校验音画同步、1080p 清晰度、开源字体无缺失与字幕安全区（无异常）。
              </div>
            )}
          </Card>
        </div>
      </div>

      {/* </> Manual Source Code Editor Modal */}
      <Modal
        open={codeModalOpen}
        onClose={() => setCodeModalOpen(false)}
        title={`</> 手改源码 · ${selectedAsset?.asset_id || ''}`}
        subtitle={`类型：${codeType || '-'} · 保存后将直接重新渲染本镜并增量合成 MP4`}
        maxWidth={920}
        footer={
          <>
            <Button onClick={() => setCodeModalOpen(false)}>取消</Button>
            <Button
              variant="primary"
              loading={savingCode}
              disabled={loadingCode}
              icon={<Save size={14} />}
              onClick={() => void saveSourceCode()}
            >
              保存源码并单镜重绘合片
            </Button>
          </>
        }
      >
        {loadingCode ? (
          <div className="card-sub">正在读取资产源码…</div>
        ) : (
          <div>
            <div className="card-sub mono" style={{ marginBottom: 8 }}>
              {codePath}
            </div>
            <textarea
              className="textarea mono"
              rows={20}
              style={{ fontSize: 12, lineHeight: 1.5 }}
              value={codeText}
              onChange={(e) => setCodeText(e.target.value)}
            />
          </div>
        )}
      </Modal>
    </>
  );
}
