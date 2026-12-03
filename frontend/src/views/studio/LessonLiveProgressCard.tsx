import { useEffect, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Loader2,
  Play,
  Square,
  Terminal,
} from 'lucide-react';
import { formatLocalDateTime } from '../../api/client';
import { Badge, Button, Card, ProgressBar } from '../../components';
import type { JobRecord, LessonDetail } from '../../types';

export interface LessonLiveProgressCardProps {
  detail: LessonDetail;
  liveJob: JobRecord | null;
  onCancelJob: (jobId: string) => void;
  onRetryFailed?: () => void;
  disableRetry?: boolean;
}

function StepBadge({ status }: { status: 'done' | 'running' | 'failed' | 'pending' }) {
  if (status === 'done') return <Badge tone="green">✓ 完成</Badge>;
  if (status === 'running') {
    return (
      <Badge tone="blue">
        <Loader2 size={11} className="spin" /> 进行中
      </Badge>
    );
  }
  if (status === 'failed') return <Badge tone="red">✗ 失败</Badge>;
  return <Badge tone="gray">等待中</Badge>;
}

export function LessonLiveProgressCard({
  detail,
  liveJob,
  onCancelJob,
  onRetryFailed,
  disableRetry = false,
}: LessonLiveProgressCardProps) {
  const [elapsedSec, setElapsedSec] = useState(0);
  const [heartbeatAgeSec, setHeartbeatAgeSec] = useState<number | null>(null);

  const isWaitingQuota = Boolean(liveJob && liveJob.status === 'WAITING_QUOTA');
  const isQueued = Boolean(liveJob && liveJob.status === 'QUEUED');
  const isRunning = Boolean(
    liveJob &&
      (liveJob.status === 'RUNNING' ||
        liveJob.status === 'PENDING' ||
        liveJob.status === 'WAITING_QUOTA'),
  );
  const isFailed = Boolean(liveJob && liveJob.status === 'FAILED');
  const isCancelled = Boolean(liveJob && liveJob.status === 'CANCELLED');

  useEffect(() => {
    if (!isRunning || !liveJob?.created_at) {
      setElapsedSec(0);
      setHeartbeatAgeSec(null);
      return;
    }
    const startMs = Date.parse(liveJob.created_at) || Date.now();
    const hbMs = liveJob.heartbeat_at ? Date.parse(liveJob.heartbeat_at) : Date.parse(liveJob.updated_at || liveJob.created_at);
    const tick = () => {
      const now = Date.now();
      setElapsedSec(Math.max(0, Math.floor((now - startMs) / 1000)));
      if (!Number.isNaN(hbMs)) {
        setHeartbeatAgeSec(Math.max(0, Math.floor((now - hbMs) / 1000)));
      }
    };
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [isRunning, liveJob?.created_at, liveJob?.heartbeat_at, liveJob?.updated_at]);

  if (!liveJob || (!isRunning && !isQueued && !isFailed && !isCancelled)) return null;

  if (isQueued) {
    return (
      <Card
        style={{
          marginBottom: 18,
          borderColor: '#F59E0B',
          borderWidth: 1.5,
          background: '#FFFBEB',
        }}
      >
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            flexWrap: 'wrap',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <Clock size={17} color="#D97706" />
            <div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span style={{ fontWeight: 700, fontSize: 14 }}>
                  排队等待中（第 {liveJob.queue_position ?? 1} 位）：{liveJob.title}
                </span>
                <Badge tone="amber">QUEUED</Badge>
              </div>
              <div className="mono card-sub" style={{ marginTop: 2 }}>
                {liveJob.queued_reason || '等待前序任务释放后自动开始执行…'}
              </div>
            </div>
          </div>
          <Button
            size="sm"
            variant="danger"
            icon={<Square size={12} />}
            onClick={() => onCancelJob(liveJob.job_id)}
          >
            取消排队
          </Button>
        </div>
      </Card>
    );
  }

  const la = detail.live_artifacts;
  const curStage = liveJob.stage || detail.lesson_status.current_stage || '';
  const isS2 = curStage.includes('stage2');
  const isS3 = curStage.includes('stage3');
  const isS4 = curStage.includes('stage4');

  // Compute stage-specific sub-steps & real intermediate artifact progress
  type SubStep = {
    code: string;
    title: string;
    detail: string;
    engineTag?: string;
    status: 'done' | 'running' | 'failed' | 'pending';
  };
  const sm = detail.step_models;
  const tagOf = (cfgKey: string, fallback: string, includeConcurrency = false) => {
    const info = sm?.[cfgKey];
    if (!info) return fallback;
    const icon = info.kind === 'local' ? '⚙' : '🤖';
    const base = `${icon} ${info.model}${info.kind === 'llm' && info.role ? ` (${info.role})` : ''}`;
    return includeConcurrency && info.concurrency ? `${base} · ${info.concurrency}` : base;
  };
  const subSteps: SubStep[] = [];
  let computedPct = typeof liveJob.progress === 'number' ? liveJob.progress : 15;

  if (isS2) {
    const s2 = la?.stage2;
    const b1Done = Boolean(s2?.has_spec && s2?.has_material);
    const b2Drafts = s2?.draft_versions?.length || 0;
    const b2Done = Boolean(s2?.has_final);
    subSteps.push(
      {
        code: '2-1',
        title: '教学资料包拼装',
        detail: b1Done ? 'lesson_spec + material_pack 已生成' : '正在抽取知识点与原书页…',
        engineTag: tagOf('B1', '⚙ 本地资料拼装引擎'),
        status: b1Done ? 'done' : isRunning ? 'running' : 'pending',
      },
      {
        code: '2-2',
        title: '口播逐字稿撰写',
        detail: b2Done
          ? 'script_final.json 已定稿'
          : b2Drafts > 0
            ? `已产出初稿 v${b2Drafts}`
            : b1Done
              ? '大模型撰写讲稿中…'
              : '等待资料包',
        engineTag: tagOf('B2_write', '🤖 写稿 LLM'),
        status: b2Done || b2Drafts > 0 ? 'done' : b1Done && isRunning ? 'running' : 'pending',
      },
      {
        code: '2-3',
        title: '技术/教学并行双审',
        detail: s2?.has_audit
          ? '双审报告已生成'
          : b2Drafts > 0
            ? '并行技术审核 & 教学评审中…'
            : '等待讲稿初稿',
        engineTag: tagOf('B2_audit', '🤖 审稿 LLM'),
        status: s2?.has_audit ? 'done' : b2Drafts > 0 && isRunning ? 'running' : 'pending',
      },
    );
  } else if (isS3) {
    const s3 = la?.stage3;
    const c1StepStatus = la?.steps?.['C1_audio_pipeline']?.status;
    const c2StepStatus = la?.steps?.['C2_storyboard_and_timeline']?.status;
    const c1Running = c1StepStatus === 'RUNNING';
    const c2Running = c2StepStatus === 'RUNNING';
    const totalP = s3?.total_paragraphs || detail.stage2.script_final?.paragraphs.length || 0;
    const rawCnt = s3?.raw_wav_pids?.length || 0;
    const alignCnt = s3?.alignment_pids?.length || 0;
    const hasAudio = !c1Running && Boolean(s3?.has_audio_manifest && s3?.has_narration);
    // Ignore stale Fast storyboard/timeline files while C2 is actively regenerating Pro storyboard
    const hasSb = !c2Running && Boolean(s3?.has_storyboard);
    const hasTl = !c2Running && Boolean(s3?.has_timeline);

    if (totalP > 0 && !hasAudio && rawCnt > 0) {
      computedPct = Math.max(computedPct, 10 + Math.round((rawCnt / totalP) * 40));
    }
    if (hasAudio && !hasSb) {
      computedPct = Math.max(computedPct, 65);
    }

    subSteps.push(
      {
        code: '3A-1',
        title: sm?.C1?.kind === 'online' ? '逐段线上配音' : '逐段语音合成',
        detail: hasAudio
          ? `全部 ${totalP} 段 WAV 已合成（已缓存复用）`
          : rawCnt > 0
            ? `已生成 ${rawCnt} / ${totalP} 段 WAV`
            : sm?.C1?.kind === 'online'
              ? '正在调用线上 TTS API 合成语音…'
              : '正在加载 Qwen3-TTS 批量合成语音…',
        engineTag: tagOf('C1', '⚙ 本地 Qwen3-TTS'),
        status: hasAudio || (!c1Running && totalP > 0 && rawCnt >= totalP) ? 'done' : isRunning ? 'running' : 'pending',
      },
      {
        code: '3A-2',
        title: '合并 / 对齐 / ASR',
        detail: hasAudio
          ? `narration.wav + ${alignCnt} 段对齐完成`
          : c1Running && rawCnt >= totalP && totalP > 0
            ? '正在合并音频、时间轴对齐与 ASR 校核…'
            : alignCnt > 0
              ? `已对齐 ${alignCnt} / ${totalP} 段`
              : '等待逐段配音完成',
        engineTag: tagOf('C1_asr', '⚙ 本地 Qwen3-ASR + ForcedAligner'),
        status: hasAudio
          ? 'done'
          : (c1Running && totalP > 0 && rawCnt >= totalP) || (alignCnt > 0 && isRunning)
            ? 'running'
            : 'pending',
      },
      {
        code: '3B-1',
        title: `${detail.lesson_status.storyboard_mode.toUpperCase()} 视觉分镜设计`,
        detail: hasSb
          ? 'storyboard.json + asset_manifest 已生成'
          : hasAudio
            ? `大模型正在规划 ${detail.lesson_status.storyboard_mode.toUpperCase()} 视觉分镜…`
            : '等待 Stage 3A 完成',
        engineTag: tagOf('C2', '🤖 分镜设计 LLM'),
        status: hasSb ? 'done' : hasAudio && isRunning ? 'running' : 'pending',
      },
      {
        code: '3B-2',
        title: '时间轴 & 字幕编译',
        detail: hasTl ? 'timeline.json + lesson.srt 已编译' : hasSb ? '编译时间轴中…' : '等待分镜完成',
        engineTag: tagOf('C3', '⚙ 本地时间轴与字幕编译器'),
        status: hasTl ? 'done' : hasSb && isRunning ? 'running' : 'pending',
      },
    );
  } else if (isS4) {
    const s4 = la?.stage4;
    const jobPct = typeof liveJob.progress === 'number' ? liveJob.progress : 5;
    const d1Running =
      la?.steps?.['D1_render_assets']?.status === 'RUNNING' ||
      (isRunning && jobPct < 78);
    const d2Running =
      !d1Running &&
      (la?.steps?.['D2_compose_and_qa']?.status === 'RUNNING' ||
        (isRunning && jobPct >= 78));
    const totalA = s4?.total_assets || 0;
    const doneA = s4?.rendered_assets || 0;
    const codingA = (s4?.assets || []).filter((a) => a.has_source && !a.is_rendered).length;
    const allAssetsDone = !d1Running && (d2Running || (totalA > 0 && doneA >= totalA));
    const d3Started =
      d2Running &&
      (jobPct >= 90 || liveJob.logs.some((line) => line.includes('[D3]')));

    // Ignore stale Fast lesson.mp4 / media_qa_report.json while D1 or D2 is actively running!
    const s4Mp4FreshDone = (!d1Running && !d2Running && Boolean(s4?.has_mp4)) || d3Started;
    const s4QaFreshDone = !d1Running && !d2Running && Boolean(s4?.has_qa);

    if (d1Running && totalA > 0) {
      computedPct = Math.min(78, Math.max(8, 10 + Math.round((doneA / totalA) * 68)));
    } else if (d2Running && !d3Started) {
      computedPct = Math.max(80, Math.min(90, computedPct));
    } else if (d3Started) {
      computedPct = Math.max(92, Math.min(99, computedPct));
    }

    subSteps.push(
      {
        code: '4-1',
        title: '逐镜视觉资产渲染',
        detail:
          totalA > 0
            ? allAssetsDone
              ? `全部 ${totalA} 个镜头已渲染完成`
              : `已完成 ${doneA} / ${totalA} 镜${codingA > 0 ? ` · ${codingA} 镜渲染中` : ''}（含防穿模质检）`
            : '准备并发生成与渲染镜头资产…',
        engineTag: tagOf('D1', '🤖 视觉代码 LLM', true),
        status: allAssetsDone ? 'done' : isRunning ? 'running' : 'pending',
      },
      {
        code: '4-2',
        title: '本地 FFmpeg 合成 MP4',
        detail: s4Mp4FreshDone
          ? 'lesson.mp4 已合成'
          : d2Running
            ? '正在烧录无底框自适应字幕并压制 1080p MP4…'
            : '等待 4-1 全部镜头渲染完成',
        engineTag: tagOf('D2', '⚙ 本地 FFmpeg'),
        status: s4Mp4FreshDone ? 'done' : d2Running && isRunning ? 'running' : 'pending',
      },
      {
        code: '4-3',
        title: '音画质检与关键帧抽帧',
        detail: s4QaFreshDone
          ? 'media_qa_report.json 已通过'
          : d3Started
            ? '正在执行音画同步质检与关键帧抽帧…'
            : '等待 4-2 MP4 合成完成',
        engineTag: tagOf('D3', '⚙ 本地 FFprobe 音画质检'),
        status: s4QaFreshDone ? 'done' : d3Started && isRunning ? 'running' : 'pending',
      },
    );
  }

  const activeOps = liveJob.active_ops || [];
  const quotaWait = liveJob.quota_wait || null;
  const activeLlmOp = activeOps.find((o) => o.kind === 'llm' && o.model);
  const runningSubStep = subSteps.find((s) => s.status === 'running');
  const liveModelBadge = activeLlmOp?.model
    ? `🤖 当前 LLM：${activeLlmOp.model}`
    : liveJob.current_model && (isS2 || isS4 || (isS3 && runningSubStep?.code === '3B-1'))
      ? `🤖 当前 LLM：${liveJob.current_model}${liveJob.current_role ? ` (${liveJob.current_role})` : ''}`
      : runningSubStep?.engineTag || '';

  return (
    <Card
      style={{
        marginBottom: 18,
        borderColor: isFailed ? '#FCA5A5' : isWaitingQuota ? '#F59E0B' : 'var(--accent-blue)',
        borderWidth: 1.5,
      }}
    >
      {/* Header Row */}
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 12,
          marginBottom: 12,
          flexWrap: 'wrap',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          {isWaitingQuota ? (
            <Clock size={17} color="#D97706" />
          ) : isRunning ? (
            <Loader2 size={17} className="spin" color="#2563EB" />
          ) : (
            <AlertTriangle size={17} color="#DC2626" />
          )}
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span style={{ fontWeight: 700, fontSize: 14 }}>
                {isWaitingQuota
                  ? `额度冷却等待中：${liveJob.title}（已耗时 ${elapsedSec}s）`
                  : isRunning
                    ? `正在执行 ${liveJob.title}（${computedPct}% · 已耗时 ${elapsedSec}s）`
                    : isFailed
                      ? `执行失败：${liveJob.title}`
                      : `已取消：${liveJob.title}`}
              </span>
              {isRunning && liveModelBadge && (
                <Badge tone={liveModelBadge.startsWith('🤖') ? 'blue' : 'gray'}>
                  {liveModelBadge}
                </Badge>
              )}
              {isRunning && heartbeatAgeSec !== null && (
                <Badge tone={heartbeatAgeSec < 30 ? 'green' : 'amber'}>
                  <Activity size={11} /> 后端存活 · 心跳 {heartbeatAgeSec}s 前
                </Badge>
              )}
            </div>
            <div className="mono card-sub">
              {liveJob.error || liveJob.logs[liveJob.logs.length - 1] || '每 4 秒自动刷新中间产物与步骤状态…'}
            </div>
          </div>
        </div>

        {isRunning ? (
          <Button
            size="sm"
            variant="danger"
            icon={<Square size={12} />}
            onClick={() => onCancelJob(liveJob.job_id)}
          >
            取消任务
          </Button>
        ) : (isFailed || isCancelled) && onRetryFailed ? (
          <Button
            size="sm"
            variant="primary"
            disabled={disableRetry}
            icon={<Play size={12} />}
            title={
              disableRetry
                ? '当前项目级批量任务正在运行，请等待完成或先取消批量任务后再重试本课'
                : '从断点续跑本课（已成功渲染的镜头与配音将自动缓存复用，仅重跑失败镜头）'
            }
            onClick={onRetryFailed}
          >
            断点续跑（复用已渲染镜头）
          </Button>
        ) : null}
      </div>

      {/* Quota Cooldown Banner */}
      {isWaitingQuota && quotaWait && (
        <div
          className="para-card"
          style={{
            marginBottom: 12,
            padding: '10px 12px',
            background: '#FFFBEB',
            borderColor: '#FCD34D',
          }}
        >
          <div style={{ fontWeight: 700, fontSize: 13, color: '#92400E', marginBottom: 4 }}>
            ⏸ 模型额度/限流冷却挂机中（窗口恢复后将自动从断点续跑，无需重启）
          </div>
          <div className="mono" style={{ fontSize: 12, color: '#78350F' }}>
            模型：{quotaWait.model || '-'} · 第 {quotaWait.attempt} 次等待（本轮间隔 {quotaWait.wait_seconds}s，下次探活 {formatLocalDateTime(quotaWait.next_probe_at)}）
          </div>
          <div className="card-sub" style={{ marginTop: 2 }}>
            触发原因：{quotaWait.reason}
          </div>
        </div>
      )}

      {/* Live In-Flight Operations Strip (Proof of Life during long LLM/Chrome/Remotion calls) */}
      {isRunning && activeOps.length > 0 && (
        <div className="para-card" style={{ marginBottom: 12, padding: '8px 12px' }}>
          <div className="field-label" style={{ marginBottom: 6 }}>
            实时在途操作（{activeOps.length} 路进行中，超时会自动单镜隔离重试）
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            {activeOps.map((op) => (
              <Badge key={op.op_id} tone={op.kind === 'llm' ? 'blue' : op.kind === 'quota_wait' ? 'amber' : 'green'}>
                <Loader2 size={10} className="spin" />
                {op.label}
                {op.model ? ` · ${op.model}` : ''} · {op.elapsed_seconds}s
              </Badge>
            ))}
          </div>
        </div>
      )}

      {/* Progress Bar */}
      <div style={{ marginBottom: 14 }}>
        <ProgressBar
          percent={computedPct}
          tone={isFailed ? 'amber' : 'blue'}
        />
      </div>

      {/* Sub-Step Breakdown Cards */}
      {subSteps.length > 0 && (
        <div
          className={subSteps.length === 4 ? 'grid-4' : 'grid-2'}
          style={{
            gridTemplateColumns:
              subSteps.length === 3 ? 'repeat(3, minmax(0, 1fr))' : undefined,
            gap: 12,
            marginBottom: 14,
          }}
        >
          {subSteps.map((st) => (
            <div
              key={st.code}
              className={`para-card ${st.status === 'running' ? 'editing' : ''}`.trim()}
              style={{ marginBottom: 0, padding: '10px 12px' }}
            >
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 6,
                  marginBottom: 4,
                }}
              >
                <strong className="mono" style={{ fontSize: 12 }}>
                  {st.code} · {st.title}
                </strong>
                <StepBadge status={st.status} />
              </div>
              <div className="card-sub">{st.detail}</div>
              {st.engineTag && (
                <div
                  className="mono"
                  style={{
                    fontSize: 11,
                    color: st.engineTag.startsWith('🤖') ? '#2563EB' : '#64748B',
                    marginTop: 5,
                    wordBreak: 'break-word',
                  }}
                >
                  {st.engineTag}
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      {/* Stage 3 Live Intermediate Paragraph WAV Pills */}
      {isS3 && la?.stage3 && la.stage3.total_paragraphs > 0 && (
        <div className="para-card" style={{ marginBottom: 14, padding: '10px 12px' }}>
          <div className="field-label" style={{ marginBottom: 6 }}>
            实时已产出配音分段文件（{la.stage3.raw_wav_pids.length} / {la.stage3.total_paragraphs} 段）
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            {(detail.stage2.script_final?.paragraphs || []).map((p) => {
              const hasWav = la.stage3!.raw_wav_pids.includes(p.paragraph_id);
              const hasAlign = la.stage3!.alignment_pids.includes(p.paragraph_id);
              return (
                <Badge
                  key={p.paragraph_id}
                  tone={hasAlign ? 'green' : hasWav ? 'blue' : 'gray'}
                >
                  {hasAlign ? <CheckCircle2 size={11} /> : null}
                  {p.paragraph_id} {hasAlign ? '已对齐' : hasWav ? 'WAV就绪' : '排队'}
                </Badge>
              );
            })}
          </div>
        </div>
      )}

      {/* Stage 4 Live Intermediate Asset Rendering Pills */}
      {isS4 && la?.stage4 && la.stage4.assets.length > 0 && (
        <div className="para-card" style={{ marginBottom: 14, padding: '10px 12px' }}>
          <div className="field-label" style={{ marginBottom: 6 }}>
            实时镜头资产渲染进度（{la.stage4.rendered_assets} / {la.stage4.total_assets} 镜）
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            {la.stage4.assets.map((a) => (
              <Badge
                key={a.asset_id}
                tone={a.is_rendered ? 'green' : a.has_source ? 'blue' : 'gray'}
              >
                {a.is_rendered ? '✓ ' : a.has_source ? '⏳ ' : ''}
                {a.asset_id} ({a.asset_type})
              </Badge>
            ))}
          </div>
        </div>
      )}

      {/* Live Execution Log Console */}
      <div>
        <div
          className="field-label"
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, marginBottom: 6, flexWrap: 'wrap' }}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <Terminal size={13} /> 实时执行日志（{liveJob.logs.length} 条）
          </span>
          {liveJob.log_file && (
            <span className="mono" style={{ fontSize: 11, color: '#64748B' }}>
              落盘路径：{liveJob.log_file}
            </span>
          )}
        </div>
        <div
          className="mono"
          style={{
            background: '#1E293B',
            color: '#E2E8F0',
            borderRadius: 10,
            padding: '10px 13px',
            fontSize: 12,
            lineHeight: 1.6,
            maxHeight: 170,
            overflowY: 'auto',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}
        >
          {liveJob.logs.map((line, i) => (
            <div key={i}>{line}</div>
          ))}
        </div>
      </div>
    </Card>
  );
}
