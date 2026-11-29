import { AlertTriangle, CheckCircle2, Loader2, PauseCircle, X } from 'lucide-react';
import type { JobRecord } from '../types';
import { Button } from './Button';

export function JobBanner({ job, onDismiss }: { job: JobRecord | null; onDismiss: () => void }) {
  if (!job) return null;

  const isRunning = job.status === 'RUNNING' || job.status === 'PENDING';
  const isPaused = job.status === 'PAUSED_FOR_REVIEW';
  const isFailed = job.status === 'FAILED';
  const cls = isPaused ? 'paused' : isFailed ? 'failed' : job.status === 'SUCCESS' ? 'success' : '';
  const latestLog = job.logs.length > 0 ? job.logs[job.logs.length - 1] : '';
  const summaryMsg =
    (job.result && typeof job.result.message === 'string' && job.result.message) ||
    job.error ||
    latestLog ||
    '正在处理任务…';

  return (
    <div className={`job-banner ${cls}`.trim()}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0, flex: 1 }}>
        {isRunning && <Loader2 size={16} className="spin" />}
        {isPaused && <PauseCircle size={16} />}
        {isFailed && <AlertTriangle size={16} />}
        {job.status === 'SUCCESS' && <CheckCircle2 size={16} />}
        <strong style={{ whiteSpace: 'nowrap' }}>{job.title}</strong>
        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {summaryMsg}
        </span>
      </div>
      {!isRunning && (
        <Button variant="ghost" size="sm" onClick={onDismiss} aria-label="关闭任务提示">
          <X size={14} />
        </Button>
      )}
    </div>
  );
}
