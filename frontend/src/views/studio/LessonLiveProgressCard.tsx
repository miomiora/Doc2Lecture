import { useEffect, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  Square,
  Terminal,
} from 'lucide-react';
import { Badge, Button, Card, ProgressBar } from '../../components';
import type { JobRecord, LessonDetail } from '../../types';

export interface LessonLiveProgressCardProps {
  detail: LessonDetail;
  liveJob: JobRecord | null;
  onCancelJob: (jobId: string) => void;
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
}: LessonLiveProgressCardProps) {
  const [elapsedSec, setElapsedSec] = useState(0);

  const isRunning = Boolean(
    liveJob && (liveJob.status === 'RUNNING' || liveJob.status === 'PENDING'),
  );
  const isFailed = Boolean(liveJob && liveJob.status === 'FAILED');
  const isCancelled = Boolean(liveJob && liveJob.status === 'CANCELLED');

  useEffect(() => {
    if (!isRunning || !liveJob?.created_at) {
      setElapsedSec(0);
      return;
    }
    const startMs = Date.parse(liveJob.created_at) || Date.now();
    const tick = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - startMs) / 1000)));
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [isRunning, liveJob?.created_at]);

  if (!liveJob || (!isRunning && !isFailed && !isCancelled)) return null;

  const la = detail.live_artifacts;
  const curStage = liveJob.stage || detail.lesson_status.current_stage || '';
  const isS2 = curStage.includes('stage2');
  const isS3 = curStage.includes('stage3');
  const isS4 = curStage.includes('stage4');

  // Compute stage-specific sub-steps & real intermediate artifact progress
  type SubStep = { code: string; title: string; detail: string; status: 'done' | 'running' | 'failed' | 'pending' };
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
        title: '逐段 GPU 配音',
        detail: hasAudio
          ? `全部 ${totalP} 段 WAV 已合成（已缓存复用）`
          : rawCnt > 0
            ? `已生成 ${rawCnt} / ${totalP} 段 WAV`
            : '正在加载 Qwen3-TTS 批量合成语音…',
        status: hasAudio || (!c1Running && totalP > 0 && rawCnt >= totalP) ? 'done' : isRunning ? 'running' : 'pending',
      },
      {
        code: '3A-2',
        title: '合并 / 对齐 / ASR',
        detail: hasAudio
          ? `narration.wav + ${alignCnt} 段词级对齐完成`
          : c1Running && rawCnt >= totalP && totalP > 0
            ? '正在合并音频、词级对齐与 ASR 校核…'
            : alignCnt > 0
              ? `已对齐 ${alignCnt} / ${totalP} 段`
              : '等待逐段配音完成',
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
        status: hasSb ? 'done' : hasAudio && isRunning ? 'running' : 'pending',
      },
      {
        code: '3B-2',
        title: '时间轴 & 字幕编译',
        detail: hasTl ? 'timeline.json + lesson.srt 已编译' : hasSb ? '编译时间轴中…' : '等待分镜完成',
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
        status: s4QaFreshDone ? 'done' : d3Started && isRunning ? 'running' : 'pending',
      },
    );
  }

  return (
    <Card
      style={{
        marginBottom: 18,
        borderColor: isFailed ? '#FCA5A5' : 'var(--accent-blue)',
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
          {isRunning ? (
            <Loader2 size={17} className="spin" color="#2563EB" />
          ) : (
            <AlertTriangle size={17} color="#DC2626" />
          )}
          <div>
            <div style={{ fontWeight: 700, fontSize: 14 }}>
              {isRunning
                ? `正在执行 ${liveJob.title}（${computedPct}% · 已耗时 ${elapsedSec}s）`
                : isFailed
                  ? `执行失败：${liveJob.title}`
                  : `已取消：${liveJob.title}`}
            </div>
            <div className="mono card-sub">
              {liveJob.error || liveJob.logs[liveJob.logs.length - 1] || '每 4 秒自动刷新中间产物与步骤状态…'}
            </div>
          </div>
        </div>

        {isRunning && (
          <Button
            size="sm"
            variant="danger"
            icon={<Square size={12} />}
            onClick={() => onCancelJob(liveJob.job_id)}
          >
            取消任务
          </Button>
        )}
      </div>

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
          style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 6 }}
        >
          <Terminal size={13} /> 实时执行日志（{liveJob.logs.length} 条）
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
