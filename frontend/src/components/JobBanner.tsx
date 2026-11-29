import { useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Loader2,
  PauseCircle,
  Square,
  X,
} from 'lucide-react';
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

  const isRunning = job.status === 'RUNNING' || job.status === 'PENDING';
  const isPaused = job.status === 'PAUSED_FOR_REVIEW';
  const isFailed = job.status === 'FAILED' || job.status === 'CANCELLED';
  const cls = isPaused ? 'paused' : isFailed ? 'failed' : job.status === 'SUCCESS' ? 'success' : '';
  const latestLog = job.logs.length > 0 ? job.logs[job.logs.length - 1] : '';
  const summaryMsg =
    (job.result && typeof job.result.message === 'string' && job.result.message) ||
    job.error ||
    latestLog ||
    '正在处理任务…';

  return (
    <div>
      <div className={`job-banner ${cls}`.trim()}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0, flex: 1 }}>
          {isRunning && <Loader2 size={16} className="spin" style={{ flexShrink: 0 }} />}
          {isPaused && <PauseCircle size={16} style={{ flexShrink: 0 }} />}
          {isFailed && <AlertTriangle size={16} style={{ flexShrink: 0 }} />}
          {job.status === 'SUCCESS' && <CheckCircle2 size={16} style={{ flexShrink: 0 }} />}
          <strong style={{ whiteSpace: 'nowrap' }}>{job.title}</strong>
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
            maxHeight: 200,
            overflowY: 'auto',
            borderBottom: '1px solid #334155',
          }}
        >
          {job.logs.map((line, idx) => (
            <div key={idx}>{line}</div>
          ))}
        </div>
      )}
    </div>
  );
}
