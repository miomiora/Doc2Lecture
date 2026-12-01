import type { JobRecord } from '../types';

export async function apiRequest<T = unknown>(url: string, options: RequestInit = {}): Promise<T> {
  const isFormData = typeof FormData !== 'undefined' && options.body instanceof FormData;
  const resp = await fetch(url, {
    ...options,
    headers: isFormData
      ? options.headers
      : { 'Content-Type': 'application/json', ...(options.headers || {}) },
  });

  const text = await resp.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }

  if (!resp.ok) {
    const errObj = data as { detail?: unknown; error?: unknown } | null;
    const msg = (errObj && (errObj.detail || errObj.error)) || `请求失败 (HTTP ${resp.status})`;
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
  }

  return data as T;
}

export function formatDurationMs(ms?: number | null): string {
  if (!ms || ms <= 0) return '00:00';
  const totalSec = Math.round(ms / 1000);
  const m = Math.floor(totalSec / 60);
  const s = totalSec % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export function inferProjectId(name: string): string {
  const base = String(name || 'course')
    .replace(/\.[^.]+$/, '')
    .replace(/[^A-Za-z0-9_-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 32);
  return base || `course_${Date.now().toString().slice(-4)}`;
}

export function pollJob(
  jobId: string,
  callbacks: {
    onUpdate?: (job: JobRecord) => void;
    onDone?: (job: JobRecord) => void;
  },
): () => void {
  let stopped = false;
  let timer: number | undefined;
  let consecutiveErrors = 0;

  async function tick() {
    if (stopped) return;
    try {
      const job = await apiRequest<JobRecord>(`/api/jobs/${encodeURIComponent(jobId)}`);
      if (stopped) return;
      consecutiveErrors = 0;
      callbacks.onUpdate?.(job);
      if (
        job.status === 'SUCCESS' ||
        job.status === 'PAUSED_FOR_REVIEW' ||
        job.status === 'FAILED' ||
        job.status === 'CANCELLED'
      ) {
        stopped = true;
        callbacks.onDone?.(job);
        return;
      }
    } catch (err) {
      if (stopped) return;
      consecutiveErrors += 1;
      // Tolerate up to 12 transient polling errors (e.g. server briefly busy during FFmpeg/Playwright or watchdog restart)
      if (consecutiveErrors < 12) {
        timer = window.setTimeout(tick, Math.min(8000, 2500 + consecutiveErrors * 500));
        return;
      }
      stopped = true;
      callbacks.onDone?.({
        job_id: jobId,
        scope_key: '',
        title: jobId,
        status: 'FAILED',
        logs: [],
        error: `轮询后端连续 ${consecutiveErrors} 次失联（若启用了 d2l watch 将自动重启续跑）：${err instanceof Error ? err.message : String(err)}`,
      });
      return;
    }
    timer = window.setTimeout(tick, 2500);
  }

  void tick();
  return () => {
    stopped = true;
    if (timer !== undefined) window.clearTimeout(timer);
  };
}
