import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiRequest } from './api/client';
import { JobBanner, Sidebar, ToastProvider, useToast } from './components';
import type {
  EnvHealth,
  JobRecord,
  JobsSnapshotResponse,
  ProjectDetail,
  ProjectLessonSummary,
  ProjectSummary,
  ResumableBatchSummary,
  ViewKey,
} from './types';
import { CurriculumView } from './views/CurriculumView';
import { ProjectsView } from './views/ProjectsView';
import { SettingsView } from './views/SettingsView';
import { StudioView } from './views/StudioView';

function isRunningJob(job: JobRecord | null | undefined): boolean {
  return Boolean(
    job &&
      (job.status === 'RUNNING' || job.status === 'PENDING' || job.status === 'WAITING_QUOTA'),
  );
}

function isTerminalJob(job: JobRecord | null | undefined): boolean {
  return Boolean(
    job &&
      (job.status === 'SUCCESS' ||
        job.status === 'FAILED' ||
        job.status === 'CANCELLED' ||
        job.status === 'PAUSED_FOR_REVIEW'),
  );
}

function AppShell() {
  const { toast } = useToast();

  const [currentView, setCurrentView] = useState<ViewKey>('projects');
  const [currentProjectId, setCurrentProjectId] = useState<string | null>(null);
  const [currentLessonId, setCurrentLessonId] = useState<string | null>(null);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [sidebarLessons, setSidebarLessons] = useState<ProjectLessonSummary[]>([]);
  const [env, setEnv] = useState<EnvHealth | null>(null);

  const [activeJobs, setActiveJobs] = useState<JobRecord[]>([]);
  const [queuedJobs, setQueuedJobs] = useState<JobRecord[]>([]);
  const [recentJobs, setRecentJobs] = useState<JobRecord[]>([]);
  const [resumableBatches, setResumableBatches] = useState<ResumableBatchSummary[]>([]);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [bannerJob, setBannerJob] = useState<JobRecord | null>(null);
  const [taskCenterOpen, setTaskCenterOpen] = useState(false);
  const [backendOnline, setBackendOnline] = useState(true);
  const [jobEventTick, setJobEventTick] = useState(0);

  const onDoneMapRef = useRef<Map<string, () => void>>(new Map());
  const prevStatusByIdRef = useRef<Map<string, JobRecord['status']>>(new Map());
  const notifiedTerminalRef = useRef<Set<string>>(new Set());
  const consecutiveErrorsRef = useRef(0);
  const wasOfflineRef = useRef(false);
  const hasLiveOrOfflineRef = useRef(false);
  const syncInFlightRef = useRef(false);
  const syncTriggerRef = useRef<(() => void) | null>(null);

  hasLiveOrOfflineRef.current =
    activeJobs.length > 0 || queuedJobs.length > 0 || !backendOnline;

  const refreshEnv = useCallback(async (pingLlm = false): Promise<EnvHealth | null> => {
    try {
      const data = await apiRequest<EnvHealth>(`/api/env?ping_llm=${pingLlm ? 'true' : 'false'}`);
      setEnv(data);
      return data;
    } catch {
      return null;
    }
  }, []);

  const refreshProjects = useCallback(async () => {
    try {
      const res = await apiRequest<{ projects: ProjectSummary[] }>('/api/projects');
      const list = res.projects || [];
      setProjects(list);
      setCurrentProjectId((cur) => {
        if (!cur) return null;
        return list.some((p) => p.project_id === cur) ? cur : null;
      });
    } catch (err) {
      if (!wasOfflineRef.current) {
        toast(err instanceof Error ? err.message : String(err), 'error');
      }
    }
  }, [toast]);

  const syncJobs = useCallback(async () => {
    if (syncInFlightRef.current) return;
    syncInFlightRef.current = true;
    try {
      const res = await apiRequest<JobsSnapshotResponse>('/api/jobs');
      const nextRecent = res.jobs || [];
      const nextActive =
        res.active_jobs || nextRecent.filter((j) => isRunningJob(j));
      const nextQueued =
        res.queued_jobs || nextRecent.filter((j) => j.status === 'QUEUED');
      const nextResumable = res.resumable_batches || [];

      const recovered = wasOfflineRef.current;
      consecutiveErrorsRef.current = 0;
      wasOfflineRef.current = false;
      setBackendOnline(true);

      const byId = new Map<string, JobRecord>();
      for (const j of nextRecent) byId.set(j.job_id, j);
      for (const j of nextQueued) byId.set(j.job_id, j);
      for (const j of nextActive) byId.set(j.job_id, j);

      let anyFinished = false;
      let latestFinished: JobRecord | null = null;

      // Detect status transitions (QUEUED -> RUNNING, active -> terminal) across ALL jobs
      for (const [jid, j] of byId.entries()) {
        const prevStatus = prevStatusByIdRef.current.get(jid);
        const hasCallback = onDoneMapRef.current.has(jid);

        if (prevStatus === 'QUEUED' && isRunningJob(j)) {
          toast(`排队任务已开始执行：${j.title}`, 'info');
          setJobEventTick((t) => t + 1);
        }

        const justTerminated =
          isTerminalJob(j) &&
          !notifiedTerminalRef.current.has(jid) &&
          (hasCallback ||
            prevStatus === 'PENDING' ||
            prevStatus === 'RUNNING' ||
            prevStatus === 'WAITING_QUOTA' ||
            prevStatus === 'QUEUED');

        if (justTerminated) {
          notifiedTerminalRef.current.add(jid);
          anyFinished = true;
          latestFinished = j;

          if (j.status === 'FAILED') {
            toast(`${j.title} 失败：${j.error || '后台任务执行失败'}`, 'error');
          } else if (j.status === 'CANCELLED') {
            toast(`${j.title} 已取消（已完成步骤的缓存已保留）`, 'amber');
          } else if (j.status === 'PAUSED_FOR_REVIEW') {
            toast(
              (j.result?.message as string) || `${j.title} 已完成当前阶段，等待审核放行`,
              'amber',
            );
          } else if (j.status === 'SUCCESS') {
            toast((j.result?.message as string) || `${j.title} 已完成！`, 'success');
          }

          const cb = onDoneMapRef.current.get(jid);
          if (cb) {
            onDoneMapRef.current.delete(jid);
            try {
              cb();
            } catch {
              // ignore callback error
            }
          }
        }
      }

      // If backend restarted, old tracked job IDs disappeared from memory — clean up callbacks
      if (recovered) {
        onDoneMapRef.current.clear();
        void refreshProjects();
        void refreshEnv(false);
        if (nextActive.length > 0) {
          toast(`已重新连接后端，正在执行：${nextActive[0].title}`, 'info');
        } else if (nextResumable.length > 0) {
          toast(
            `已重新连接后端，发现 ${nextResumable.length} 个未完成的批量队列可一键续跑`,
            'amber',
          );
        } else {
          toast('已重新连接本地后端服务', 'success');
        }
        setJobEventTick((t) => t + 1);
      }

      const nextStatusMap = new Map<string, JobRecord['status']>();
      for (const [jid, j] of byId.entries()) {
        nextStatusMap.set(jid, j.status);
      }
      prevStatusByIdRef.current = nextStatusMap;

      setActiveJobs(nextActive);
      setQueuedJobs(nextQueued);
      setRecentJobs(nextRecent);
      setResumableBatches(nextResumable);

      if (anyFinished) {
        if (latestFinished && nextActive.length === 0 && nextQueued.length === 0) {
          setBannerJob(latestFinished);
        }
        void refreshProjects();
        setJobEventTick((t) => t + 1);
      } else if (nextActive.length > 0 || nextQueued.length > 0) {
        setBannerJob(null);
      }
    } catch {
      consecutiveErrorsRef.current += 1;
      if (consecutiveErrorsRef.current >= 2) {
        wasOfflineRef.current = true;
        setBackendOnline(false);
      }
    } finally {
      syncInFlightRef.current = false;
    }
  }, [refreshEnv, refreshProjects, toast]);

  // Continuous background sync + immediate focus/visibility re-sync (auto-discovers restarted/resumed jobs!)
  useEffect(() => {
    void refreshProjects();
    void refreshEnv(false);

    let cancelled = false;
    let timer: number | undefined;

    const scheduleNext = () => {
      if (cancelled) return;
      const delay = hasLiveOrOfflineRef.current ? 2500 : 5000;
      timer = window.setTimeout(() => {
        void runTick();
      }, delay);
    };

    const runTick = async () => {
      if (cancelled) return;
      if (!document.hidden || hasLiveOrOfflineRef.current) {
        await syncJobs();
      }
      scheduleNext();
    };

    syncTriggerRef.current = () => {
      if (timer !== undefined) window.clearTimeout(timer);
      void runTick();
    };

    const handleWake = () => {
      if (!document.hidden) {
        syncTriggerRef.current?.();
      }
    };

    window.addEventListener('focus', handleWake);
    document.addEventListener('visibilitychange', handleWake);
    void runTick();

    return () => {
      cancelled = true;
      syncTriggerRef.current = null;
      if (timer !== undefined) window.clearTimeout(timer);
      window.removeEventListener('focus', handleWake);
      document.removeEventListener('visibilitychange', handleWake);
    };
  }, [refreshEnv, refreshProjects, syncJobs]);

  // Refresh projects list periodically while a batch/project job is actively producing so delivered counts stay live
  useEffect(() => {
    if (activeJobs.length === 0) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) {
        void refreshProjects();
      }
    }, 10000);
    return () => window.clearInterval(timer);
  }, [activeJobs.length, refreshProjects]);

  // Keep sidebar lessons synced with selected project
  useEffect(() => {
    if (!currentProjectId) {
      setSidebarLessons([]);
      return;
    }
    const found = projects.find((p) => p.project_id === currentProjectId);
    if (found) {
      setSidebarLessons(found.lessons || []);
    }
  }, [currentProjectId, projects]);

  const handleProjectDetailLoaded = useCallback((detail: ProjectDetail) => {
    setSidebarLessons(detail.lessons || []);
  }, []);

  const navigate = useCallback(
    (view: ViewKey, opts?: { projectId?: string; lessonId?: string }) => {
      if (opts?.projectId !== undefined) setCurrentProjectId(opts.projectId);
      if (opts?.lessonId !== undefined) setCurrentLessonId(opts.lessonId);
      setCurrentView(view);
    },
    [],
  );

  const trackJob = useCallback(
    (job: JobRecord, onDone?: () => void) => {
      if (onDone) {
        onDoneMapRef.current.set(job.job_id, onDone);
      }
      prevStatusByIdRef.current.set(job.job_id, job.status);
      setSelectedJobId(job.job_id);
      if (job.status === 'QUEUED') {
        setQueuedJobs((prev) => [
          ...prev.filter((j) => j.job_id !== job.job_id),
          job,
        ]);
      } else if (isRunningJob(job)) {
        setBannerJob(null);
        setActiveJobs((prev) => [
          job,
          ...prev.filter((j) => j.job_id !== job.job_id),
        ]);
      } else {
        setBannerJob(job);
      }
      syncTriggerRef.current?.();
    },
    [],
  );

  const cancelJob = useCallback(
    async (jobId: string) => {
      try {
        const res = await apiRequest<JobRecord>(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {
          method: 'POST',
        });
        if (res.status === 'CANCELLED') {
          toast(`已取消任务：${res.title}`, 'amber');
        } else {
          toast('正在取消任务，已完成步骤的缓存将被保留…', 'amber');
        }
        syncTriggerRef.current?.();
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), 'error');
      }
    },
    [toast],
  );

  const resumeBatch = useCallback(
    async (projectId: string) => {
      try {
        const job = await apiRequest<JobRecord>(
          `/api/projects/${encodeURIComponent(projectId)}/batch-queue/resume?retry_failed=true`,
          { method: 'POST' },
        );
        toast(`已启动断点续跑批量队列：${job.title}`, 'info');
        trackJob(job, () => void refreshProjects());
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), 'error');
      }
    },
    [refreshProjects, toast, trackJob],
  );

  const primaryBannerJob = useMemo<JobRecord | null>(() => {
    if (selectedJobId) {
      const pinnedActive = activeJobs.find((j) => j.job_id === selectedJobId);
      if (pinnedActive) return pinnedActive;
      const pinnedQueued = queuedJobs.find((j) => j.job_id === selectedJobId);
      if (pinnedQueued) return pinnedQueued;
    }
    if (activeJobs.length > 0) {
      // Prefer displaying a parallel redraw/lesson job if one is running alongside a batch, else batch job
      const redrawJob = activeJobs.find((j) => j.kind === 'redraw' || j.scope_key.startsWith('lesson:'));
      return redrawJob || activeJobs[0];
    }
    if (queuedJobs.length > 0) return queuedJobs[0];
    return bannerJob;
  }, [activeJobs, bannerJob, queuedJobs, selectedJobId]);

  const handleSelectProject = useCallback((pid: string | null) => {
    setCurrentProjectId(pid);
    setCurrentLessonId(null);
  }, []);

  const handleProjectDeleted = useCallback(
    (deletedId: string) => {
      setCurrentProjectId((cur) => (cur === deletedId ? null : cur));
      setCurrentLessonId((cur) => (currentProjectId === deletedId ? null : cur));
    },
    [currentProjectId],
  );

  const handleSelectTarget = useCallback((pid: string, lid: string) => {
    setCurrentProjectId(pid);
    setCurrentLessonId(lid);
  }, []);

  const handleDismissJob = useCallback(() => {
    setBannerJob(null);
    setSelectedJobId(null);
  }, []);

  const handleCancelJob = useCallback(
    (jid: string) => {
      void cancelJob(jid);
    },
    [cancelJob],
  );

  const handleToggleTaskCenter = useCallback((open?: boolean) => {
    setTaskCenterOpen((cur) => (typeof open === 'boolean' ? open : !cur));
  }, []);

  return (
    <div className="app-shell">
      <Sidebar
        currentView={currentView}
        onNavigate={navigate}
        projects={projects}
        activeProjectId={currentProjectId}
        activeLessonId={currentLessonId}
        onSelectProject={handleSelectProject}
        lessons={sidebarLessons}
        env={env}
        activeJobCount={activeJobs.length}
        queuedJobCount={queuedJobs.length}
        resumableBatchCount={resumableBatches.length}
        taskCenterOpen={taskCenterOpen}
        onToggleTaskCenter={() => handleToggleTaskCenter()}
      />

      <div className="main-column">
        <JobBanner
          job={primaryBannerJob}
          activeJobs={activeJobs}
          queuedJobs={queuedJobs}
          recentJobs={recentJobs}
          resumableBatches={resumableBatches}
          backendOnline={backendOnline}
          taskCenterOpen={taskCenterOpen}
          onToggleTaskCenter={handleToggleTaskCenter}
          onSelectJob={setSelectedJobId}
          onDismiss={handleDismissJob}
          onCancel={handleCancelJob}
          onResumeBatch={(pid) => void resumeBatch(pid)}
          onNavigate={navigate}
        />

        {currentView === 'projects' && (
          <ProjectsView
            projects={projects}
            env={env}
            onRefreshProjects={refreshProjects}
            onRefreshEnv={refreshEnv}
            onNavigate={navigate}
            onTrackJob={trackJob}
            onResumeBatch={(pid) => void resumeBatch(pid)}
            onProjectDeleted={handleProjectDeleted}
          />
        )}

        {currentView === 'curriculum' && (
          <CurriculumView
            projectId={currentProjectId}
            projects={projects}
            activeGlobalJob={primaryBannerJob}
            activeJobs={activeJobs}
            queuedJobs={queuedJobs}
            jobEventTick={jobEventTick}
            onSelectProject={handleSelectProject}
            onProjectDetailLoaded={handleProjectDetailLoaded}
            onNavigate={navigate}
            onTrackJob={trackJob}
            onCancelJob={handleCancelJob}
          />
        )}

        {currentView === 'studio' && (
          <StudioView
            projectId={currentProjectId}
            lessonId={currentLessonId}
            projects={projects}
            activeGlobalJob={primaryBannerJob}
            activeJobs={activeJobs}
            queuedJobs={queuedJobs}
            jobEventTick={jobEventTick}
            onSelectProject={handleSelectProject}
            onSelectTarget={handleSelectTarget}
            onProjectDetailLoaded={handleProjectDetailLoaded}
            onNavigate={navigate}
            onTrackJob={trackJob}
            onCancelJob={handleCancelJob}
          />
        )}

        {currentView === 'settings' && (
          <SettingsView env={env} onRefreshEnv={refreshEnv} onTrackJob={trackJob} />
        )}
      </div>
    </div>
  );
}

export function App() {
  return (
    <ToastProvider>
      <AppShell />
    </ToastProvider>
  );
}
