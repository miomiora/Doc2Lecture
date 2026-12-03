import { useState } from 'react';
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Layers,
  ListOrdered,
  Loader2,
  PauseCircle,
  Play,
  Square,
  WifiOff,
  X,
} from 'lucide-react';
import { formatLocalTime } from '../api/client';
import type { JobRecord, ResumableBatchSummary, ViewKey } from '../types';
import { Badge } from './Badge';
import { Button } from './Button';

export interface JobBannerProps {
  job: JobRecord | null;
  activeJobs: JobRecord[];
  queuedJobs: JobRecord[];
  recentJobs: JobRecord[];
  resumableBatches: ResumableBatchSummary[];
  backendOnline: boolean;
  taskCenterOpen: boolean;
  onToggleTaskCenter: (open?: boolean) => void;
  onSelectJob?: (jobId: string) => void;
  onDismiss: () => void;
  onCancel?: (jobId: string) => void;
  onResumeBatch?: (projectId: string) => void;
  onNavigate?: (view: ViewKey, opts?: { projectId?: string; lessonId?: string }) => void;
}

function isRunningStatus(status: JobRecord['status']): boolean {
  return status === 'RUNNING' || status === 'PENDING' || status === 'WAITING_QUOTA';
}

function kindLabel(job: JobRecord): string {
  if (job.kind === 'batch') return '批量出片';
  if (job.kind === 'redraw') return '单镜重绘';
  if (job.kind === 'stage1') return 'Stage 1';
  if (job.kind === 'lesson') return '单课任务';
  if (job.kind === 'system') return '系统';
  return job.scope_key.startsWith('lesson:') ? '单课' : '项目';
}

export function JobBanner({
  job,
  activeJobs,
  queuedJobs,
  recentJobs,
  resumableBatches,
  backendOnline,
  taskCenterOpen,
  onToggleTaskCenter,
  onSelectJob,
  onDismiss,
  onCancel,
  onResumeBatch,
  onNavigate,
}: JobBannerProps) {
  const [expandedLogs, setExpandedLogs] = useState(false);
  const [expandedTaskLogId, setExpandedTaskLogId] = useState<string | null>(null);
  const [dismissedResumableKey, setDismissedResumableKey] = useState<string | null>(null);

  const primaryJob = job || activeJobs[0] || queuedJobs[0] || null;
  const totalLiveCount = activeJobs.length + queuedJobs.length;
  const resumableKey = resumableBatches.map((b) => `${b.project_id}:${b.status}:${b.remaining_count}`).join('|');
  const showResumableStrip =
    !primaryJob &&
    resumableBatches.length > 0 &&
    dismissedResumableKey !== resumableKey;

  const jumpToJob = (target: JobRecord) => {
    if (!onNavigate) return;
    const pid = target.project_id || '';
    if (!pid) return;
    const lid = target.lesson_id || target.active_lesson_id || '';
    if (lid) {
      onNavigate('studio', { projectId: pid, lessonId: lid });
    } else {
      onNavigate('curriculum', { projectId: pid });
    }
  };

  if (!backendOnline && !primaryJob && !taskCenterOpen) {
    return (
      <div className="job-banner paused">
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0, flex: 1 }}>
          <WifiOff size={16} style={{ flexShrink: 0 }} />
          <strong>正在重连本地后端服务…</strong>
          <span className="mono" style={{ fontSize: 12 }}>
            若正在重启应用，服务恢复后将自动续跑未完成的批量队列并同步页面进度
          </span>
        </div>
      </div>
    );
  }

  if (!primaryJob && !showResumableStrip && !taskCenterOpen) {
    return null;
  }

  const isWaitingQuota = primaryJob?.status === 'WAITING_QUOTA';
  const isQueued = primaryJob?.status === 'QUEUED';
  const isRunning = primaryJob ? isRunningStatus(primaryJob.status) : false;
  const isPaused = primaryJob?.status === 'PAUSED_FOR_REVIEW';
  const isFailed = primaryJob?.status === 'FAILED' || primaryJob?.status === 'CANCELLED';
  const cls =
    !backendOnline || isPaused || isWaitingQuota || isQueued
      ? 'paused'
      : isFailed
        ? 'failed'
        : primaryJob?.status === 'SUCCESS'
          ? 'success'
          : '';

  const latestLog =
    primaryJob && primaryJob.logs.length > 0
      ? primaryJob.logs[primaryJob.logs.length - 1]
      : '';
  const activeOps = primaryJob?.active_ops || [];
  const activeLlmOp = activeOps.find((o) => o.kind === 'llm' && o.model);
  const liveModelName =
    activeLlmOp?.model || primaryJob?.current_model || activeOps[0]?.model || '';
  const liveModelPrefix = liveModelName.startsWith('local:')
    ? '⚙ 本地'
    : liveModelName
      ? '🤖 LLM'
      : '';

  const summaryMsg = !primaryJob
    ? ''
    : isQueued
      ? `排队第 ${primaryJob.queue_position ?? 1} 位 · ${primaryJob.queued_reason || '等待前序任务完成'}`
      : isWaitingQuota && primaryJob.quota_wait
        ? `额度冷却等待中（第 ${primaryJob.quota_wait.attempt} 次探活 · 预计 ${formatLocalTime(primaryJob.quota_wait.next_probe_at)} 探测恢复）`
        : (primaryJob.result &&
            typeof primaryJob.result.message === 'string' &&
            primaryJob.result.message) ||
          primaryJob.error ||
          latestLog ||
          primaryJob.message ||
          '正在处理任务…';

  const finishedRecent = recentJobs
    .filter((j) => !isRunningStatus(j.status) && j.status !== 'QUEUED')
    .slice(0, 10);

  return (
    <div>
      {!backendOnline && (
        <div className="job-banner paused" style={{ paddingTop: 7, paddingBottom: 7 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12 }}>
            <WifiOff size={14} />
            <strong>后端连接暂时中断，正在自动重连…</strong>
            <span className="mono">服务恢复后会自动接管活跃任务并刷新进度</span>
          </div>
        </div>
      )}

      {primaryJob ? (
        <div className={`job-banner ${cls}`.trim()}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0, flex: 1 }}>
            {isQueued && <ListOrdered size={16} style={{ flexShrink: 0 }} />}
            {isWaitingQuota && <Clock size={16} style={{ flexShrink: 0 }} />}
            {isRunning && !isWaitingQuota && (
              <Loader2 size={16} className="spin" style={{ flexShrink: 0 }} />
            )}
            {isPaused && <PauseCircle size={16} style={{ flexShrink: 0 }} />}
            {isFailed && <AlertTriangle size={16} style={{ flexShrink: 0 }} />}
            {primaryJob.status === 'SUCCESS' && (
              <CheckCircle2 size={16} style={{ flexShrink: 0 }} />
            )}
            <strong style={{ whiteSpace: 'nowrap' }}>{primaryJob.title}</strong>
            {primaryJob.active_lesson_id && isRunning && (
              <span
                className="mono"
                style={{
                  fontSize: 11,
                  fontWeight: 700,
                  padding: '2px 7px',
                  borderRadius: 999,
                  background: 'rgba(37,99,235,0.14)',
                  whiteSpace: 'nowrap',
                }}
              >
                当前 {primaryJob.active_lesson_id}
              </span>
            )}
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
                  background: 'rgba(255,255,255,0.28)',
                  whiteSpace: 'nowrap',
                }}
                title={`当前操作模型：${liveModelName}${primaryJob.current_role ? ` (${primaryJob.current_role})` : ''}`}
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
                  background: 'rgba(255,255,255,0.22)',
                  whiteSpace: 'nowrap',
                }}
                title={activeOps
                  .map((o) => `${o.label} (${o.model || o.kind} · ${o.elapsed_seconds}s)`)
                  .join('\n')}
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
            {(activeJobs.length > 1 || queuedJobs.length > 0) && (
              <span
                className="mono"
                style={{
                  fontSize: 11,
                  fontWeight: 700,
                  padding: '2px 8px',
                  borderRadius: 999,
                  background: 'rgba(15,23,42,0.08)',
                  whiteSpace: 'nowrap',
                }}
              >
                ⚡ {activeJobs.length} 并行{queuedJobs.length > 0 ? ` · 🕒 ${queuedJobs.length} 排队` : ''}
              </span>
            )}
            <Button
              variant={taskCenterOpen ? 'primary' : 'ghost'}
              size="sm"
              icon={<Layers size={13} />}
              onClick={() => onToggleTaskCenter()}
            >
              任务列表{totalLiveCount > 0 ? ` (${totalLiveCount})` : ''}
            </Button>
            {primaryJob.logs.length > 0 && (
              <Button
                variant="ghost"
                size="sm"
                icon={expandedLogs ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
                onClick={() => setExpandedLogs((v) => !v)}
              >
                日志 ({primaryJob.logs.length})
              </Button>
            )}
            {(isRunning || isQueued) && onCancel && (
              <Button
                variant="danger"
                size="sm"
                icon={<Square size={12} />}
                onClick={() => onCancel(primaryJob.job_id)}
              >
                {isQueued ? '取消排队' : '取消任务'}
              </Button>
            )}
            {!isRunning && !isQueued && (
              <Button variant="ghost" size="sm" onClick={onDismiss} aria-label="关闭任务提示">
                <X size={14} />
              </Button>
            )}
          </div>
        </div>
      ) : showResumableStrip ? (
        <div className="job-banner paused">
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0, flex: 1 }}>
            <PauseCircle size={16} style={{ flexShrink: 0 }} />
            <strong style={{ whiteSpace: 'nowrap' }}>
              发现 {resumableBatches.length} 个未完成的批量队列
            </strong>
            <span className="mono" style={{ fontSize: 12, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {resumableBatches[0].course_title}（状态：{resumableBatches[0].status} · 剩余{' '}
              {resumableBatches[0].remaining_count} 课
              {resumableBatches[0].failed_count > 0
                ? ` · 含 ${resumableBatches[0].failed_count} 节失败待重试`
                : ''}
              ）
            </span>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
            {onResumeBatch && (
              <Button
                size="sm"
                variant="primary"
                icon={<Play size={12} />}
                onClick={() => onResumeBatch(resumableBatches[0].project_id)}
              >
                继续批量出片
              </Button>
            )}
            <Button
              variant={taskCenterOpen ? 'primary' : 'ghost'}
              size="sm"
              icon={<Layers size={13} />}
              onClick={() => onToggleTaskCenter()}
            >
              任务列表
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setDismissedResumableKey(resumableKey)}
              aria-label="隐藏待续队列提示"
            >
              <X size={14} />
            </Button>
          </div>
        </div>
      ) : null}

      {/* Expandable Single-Job Log Strip */}
      {expandedLogs && primaryJob && primaryJob.logs.length > 0 && (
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
          {primaryJob.log_file && (
            <div style={{ color: '#94A3B8', fontSize: 11, marginBottom: 6 }}>
              持久化日志文件：{primaryJob.log_file}
            </div>
          )}
          {primaryJob.logs.map((line, idx) => (
            <div key={idx}>{line}</div>
          ))}
        </div>
      )}

      {/* Expandable Global Task Center Drawer */}
      {taskCenterOpen && (
        <div className="task-center-drawer">
          <div className="task-center-header">
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
              <Layers size={15} color="#2563EB" />
              <strong style={{ fontSize: 13 }}>全局后台任务中心</strong>
              <Badge tone={activeJobs.length > 0 ? 'blue' : 'gray'}>
                运行中 {activeJobs.length}
              </Badge>
              <Badge tone={queuedJobs.length > 0 ? 'amber' : 'gray'}>
                排队中 {queuedJobs.length}
              </Badge>
              {resumableBatches.length > 0 && (
                <Badge tone="amber">待续批量 {resumableBatches.length}</Badge>
              )}
              <span className="card-sub">
                非当前生产课时的单镜重绘自动独立并行；冲突任务自动排队依次执行
              </span>
            </div>
            <Button size="sm" variant="ghost" onClick={() => onToggleTaskCenter(false)}>
              <X size={14} />
            </Button>
          </div>

          <div className="task-center-body">
            {/* Running Jobs */}
            {activeJobs.length > 0 && (
              <div className="task-center-section">
                <div className="task-center-section-title">运行中（{activeJobs.length}）</div>
                <div className="task-center-list">
                  {activeJobs.map((aj) => {
                    const isPinned = primaryJob?.job_id === aj.job_id;
                    const showLog = expandedTaskLogId === aj.job_id;
                    return (
                      <div key={aj.job_id} className={`task-row ${isPinned ? 'pinned' : ''}`.trim()}>
                        <div className="task-row-main">
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                            <Loader2 size={13} className="spin" color="#2563EB" />
                            <strong
                              style={{ fontSize: 13, cursor: onSelectJob ? 'pointer' : 'default' }}
                              onClick={() => onSelectJob?.(aj.job_id)}
                            >
                              {aj.title}
                            </strong>
                            <Badge tone={aj.kind === 'redraw' ? 'green' : 'blue'}>
                              {kindLabel(aj)}
                            </Badge>
                            {aj.active_lesson_id && (
                              <Badge tone="gray">当前 {aj.active_lesson_id}</Badge>
                            )}
                            {aj.status === 'WAITING_QUOTA' && (
                              <Badge tone="amber">额度冷却等待</Badge>
                            )}
                            <span className="mono card-sub">{aj.job_id}</span>
                          </div>
                          <div className="mono card-sub" style={{ marginTop: 3 }}>
                            {aj.logs[aj.logs.length - 1] || aj.message || '执行中…'}
                          </div>
                        </div>
                        <div className="task-row-actions">
                          {aj.project_id && onNavigate && (
                            <Button
                              size="sm"
                              variant="ghost"
                              icon={<ArrowUpRight size={12} />}
                              onClick={() => jumpToJob(aj)}
                            >
                              定位
                            </Button>
                          )}
                          {aj.logs.length > 0 && (
                            <Button
                              size="sm"
                              variant="ghost"
                              onClick={() =>
                                setExpandedTaskLogId((cur) => (cur === aj.job_id ? null : aj.job_id))
                              }
                            >
                              {showLog ? '收起日志' : `日志 (${aj.logs.length})`}
                            </Button>
                          )}
                          {onCancel && (
                            <Button
                              size="sm"
                              variant="danger"
                              icon={<Square size={11} />}
                              onClick={() => onCancel(aj.job_id)}
                            >
                              取消
                            </Button>
                          )}
                        </div>
                        {showLog && aj.logs.length > 0 && (
                          <div className="task-row-log mono">
                            {aj.logs.slice(-25).map((line, i) => (
                              <div key={i}>{line}</div>
                            ))}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Queued Jobs */}
            {queuedJobs.length > 0 && (
              <div className="task-center-section">
                <div className="task-center-section-title">排队等待中（{queuedJobs.length}）</div>
                <div className="task-center-list">
                  {queuedJobs.map((qj) => (
                    <div key={qj.job_id} className="task-row">
                      <div className="task-row-main">
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                          <Badge tone="amber">#{qj.queue_position ?? '-'}</Badge>
                          <strong style={{ fontSize: 13 }}>{qj.title}</strong>
                          <Badge tone="gray">{kindLabel(qj)}</Badge>
                          <span className="mono card-sub">{qj.job_id}</span>
                        </div>
                        <div className="mono card-sub" style={{ marginTop: 3 }}>
                          等待原因：{qj.queued_reason || '等待前序任务释放'}
                        </div>
                      </div>
                      <div className="task-row-actions">
                        {qj.project_id && onNavigate && (
                          <Button
                            size="sm"
                            variant="ghost"
                            icon={<ArrowUpRight size={12} />}
                            onClick={() => jumpToJob(qj)}
                          >
                            定位
                          </Button>
                        )}
                        {onCancel && (
                          <Button
                            size="sm"
                            variant="danger"
                            onClick={() => onCancel(qj.job_id)}
                          >
                            移出队列
                          </Button>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {/* Paused / Interrupted Resumable Batches */}
            {resumableBatches.length > 0 && (
              <div className="task-center-section">
                <div className="task-center-section-title">
                  暂停 / 待续批量队列（{resumableBatches.length}）
                </div>
                <div className="task-center-list">
                  {resumableBatches.map((rb) => (
                    <div key={rb.project_id} className="task-row">
                      <div className="task-row-main">
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                          <PauseCircle size={13} color="#D97706" />
                          <strong style={{ fontSize: 13 }}>{rb.course_title}</strong>
                          <Badge tone="amber">{rb.status}</Badge>
                          <span className="mono card-sub">
                            已交付 {rb.completed_count}/{rb.total_count} · 剩余 {rb.remaining_count} 课
                            {rb.failed_count > 0 ? ` · 失败隔离 ${rb.failed_count}` : ''}
                          </span>
                        </div>
                        {rb.halt_reason && (
                          <div className="card-sub" style={{ color: '#DC2626', marginTop: 2 }}>
                            {rb.halt_reason}
                          </div>
                        )}
                      </div>
                      <div className="task-row-actions">
                        {onResumeBatch && (
                          <Button
                            size="sm"
                            variant="primary"
                            icon={<Play size={12} />}
                            onClick={() => onResumeBatch(rb.project_id)}
                          >
                            断点续跑
                          </Button>
                        )}
                        {onNavigate && (
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => onNavigate('curriculum', { projectId: rb.project_id })}
                          >
                            打开项目
                          </Button>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {/* Recent Completed / Failed Jobs */}
            {finishedRecent.length > 0 && (
              <div className="task-center-section">
                <div className="task-center-section-title">最近任务记录（{finishedRecent.length}）</div>
                <div className="task-center-list">
                  {finishedRecent.map((rj) => {
                    const showLog = expandedTaskLogId === rj.job_id;
                    const tone =
                      rj.status === 'SUCCESS'
                        ? 'green'
                        : rj.status === 'PAUSED_FOR_REVIEW'
                          ? 'amber'
                          : rj.status === 'FAILED'
                            ? 'red'
                            : 'gray';
                    return (
                      <div key={rj.job_id} className="task-row">
                        <div className="task-row-main">
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                            <Badge tone={tone}>{rj.status}</Badge>
                            <span style={{ fontSize: 12, fontWeight: 600 }}>{rj.title}</span>
                            <span className="mono card-sub">
                              {formatLocalTime(rj.finished_at || rj.updated_at)}
                            </span>
                          </div>
                          <div className="mono card-sub" style={{ marginTop: 2 }}>
                            {rj.error ||
                              (typeof rj.result?.message === 'string' && rj.result.message) ||
                              rj.message ||
                              ''}
                          </div>
                        </div>
                        <div className="task-row-actions">
                          {rj.project_id && onNavigate && (
                            <Button
                              size="sm"
                              variant="ghost"
                              icon={<ArrowUpRight size={12} />}
                              onClick={() => jumpToJob(rj)}
                            >
                              查看
                            </Button>
                          )}
                          {rj.logs.length > 0 && (
                            <Button
                              size="sm"
                              variant="ghost"
                              onClick={() =>
                                setExpandedTaskLogId((cur) => (cur === rj.job_id ? null : rj.job_id))
                              }
                            >
                              {showLog ? '收起' : '日志'}
                            </Button>
                          )}
                        </div>
                        {showLog && rj.logs.length > 0 && (
                          <div className="task-row-log mono">
                            {rj.logs.slice(-20).map((line, i) => (
                              <div key={i}>{line}</div>
                            ))}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {activeJobs.length === 0 &&
              queuedJobs.length === 0 &&
              resumableBatches.length === 0 &&
              finishedRecent.length === 0 && (
                <div className="card-sub" style={{ padding: '12px 0' }}>
                  当前暂无后台运行或排队的任务。
                </div>
              )}
          </div>
        </div>
      )}
    </div>
  );
}
