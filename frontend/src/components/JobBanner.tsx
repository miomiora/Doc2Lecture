import { useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Loader2,
  PauseCircle,
  Square,
  X,
} from 'lucide-react';
import { formatLocalTime } from '../api/client';
import type { JobRecord } from '../types';
import { Button } from './Button';

export interface JobBannerProps {
  job: JobRecord | null;
  onDismiss: () => void;
  onCancel?: (jobId: string) => void;
}

export function JobBanner({ job, onDismiss, onCancel }: JobBannerProps) {
  const [expanded, setExpanded] = useState(false);

  if (!job) return null;

  const isWaitingQuota = job.status === 'WAITING_QUOTA';
  const isRunning = job.status === 'RUNNING' || job.status === 'PENDING' || isWaitingQuota;
  const isPaused = job.status === 'PAUSED_FOR_REVIEW';
  const isFailed = job.status === 'FAILED' || job.status === 'CANCELLED';
  const cls =
    isPaused || isWaitingQuota
      ? 'paused'
      : isFailed
        ? 'failed'
        : job.status === 'SUCCESS'
          ? 'success'
          : '';
  const latestLog = job.logs.length > 0 ? job.logs[job.logs.length - 1] : '';
  const activeOps = job.active_ops || [];
  const activeLlmOp = activeOps.find((o) => o.kind === 'llm' && o.model);
  const liveModelName = activeLlmOp?.model || job.current_model || activeOps[0]?.model || '';
  const liveModelPrefix =
    liveModelName.startsWith('local:') ? '⚙ 本地' : liveModelName ? '🤖 LLM' : '';
  const summaryMsg = isWaitingQuota && job.quota_wait
    ? `额度冷却等待中（第 ${job.quota_wait.attempt} 次探活 · 预计 ${formatLocalTime(job.quota_wait.next_probe_at)} 探测恢复）`
    : (job.result && typeof job.result.message === 'string' && job.result.message) ||
      job.error ||
      latestLog ||
      '正在处理任务…';

  return (
    <div>
      <div className={`job-banner ${cls}`.trim()}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0, flex: 1 }}>
          {isWaitingQuota && <Clock size={16} style={{ flexShrink: 0 }} />}
          {isRunning && !isWaitingQuota && <Loader2 size={16} className="spin" style={{ flexShrink: 0 }} />}
          {isPaused && <PauseCircle size={16} style={{ flexShrink: 0 }} />}
          {isFailed && <AlertTriangle size={16} style={{ flexShrink: 0 }} />}
          {job.status === 'SUCCESS' && <CheckCircle2 size={16} style={{ flexShrink: 0 }} />}
          <strong style={{ whiteSpace: 'nowrap' }}>{job.title}</strong>
          {isRunning && liveModelName && (
            <span
              className="mono"
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 4,
                fontSize: 11,
                fontWeight: 600,
                padding: '2px 8px',
                borderRadius: 999,
                background: 'rgba(255,255,255,0.24)',
                whiteSpace: 'nowrap',
              }}
              title={`当前操作模型：${liveModelName}${job.current_role ? ` (${job.current_role})` : ''}`}
            >
              {liveModelPrefix}: {liveModelName}
            </span>
          )}
          {isRunning && activeOps.length > 0 && (
            <span
              className="mono"
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 4,
                fontSize: 11,
                padding: '2px 7px',
                borderRadius: 999,
                background: 'rgba(255,255,255,0.2)',
                whiteSpace: 'nowrap',
              }}
              title={activeOps.map((o) => `${o.label} (${o.model || o.kind} · ${o.elapsed_seconds}s)`).join('\n')}
            >
              <Activity size={11} />
              {activeOps.length} 路在途 ({activeOps[0].label} · {activeOps[0].elapsed_seconds}s)
            </span>
          )}
          <span
            className="mono"
            style={{
              fontSize: 12,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
            title={summaryMsg}
          >
            {summaryMsg}
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
          {job.logs.length > 0 && (
            <Button
              variant="ghost"
              size="sm"
              icon={expanded ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
              onClick={() => setExpanded((v) => !v)}
            >
              日志 ({job.logs.length})
            </Button>
          )}
          {isRunning && onCancel && (
            <Button
              variant="danger"
              size="sm"
              icon={<Square size={12} />}
              onClick={() => onCancel(job.job_id)}
            >
              取消任务
            </Button>
          )}
          {!isRunning && (
            <Button variant="ghost" size="sm" onClick={onDismiss} aria-label="关闭任务提示">
              <X size={14} />
            </Button>
          )}
        </div>
      </div>

      {expanded && job.logs.length > 0 && (
        <div
          className="mono"
          style={{
            background: '#1E293B',
            color: '#E2E8F0',
            padding: '10px 32px',
            fontSize: 12,
            lineHeight: 1.6,
            maxHeight: 220,
            overflowY: 'auto',
            borderBottom: '1px solid #334155',
          }}
        >
          {job.log_file && (
            <div style={{ color: '#94A3B8', fontSize: 11, marginBottom: 6 }}>
              持久化日志文件：{job.log_file}
            </div>
          )}
          {job.logs.map((line, idx) => (
            <div key={idx}>{line}</div>
          ))}
        </div>
      )}
    </div>
  );
}
