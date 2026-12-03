import { useCallback, useEffect, useRef, useState } from 'react';
import { apiRequest, pollJob } from './api/client';
import { JobBanner, Sidebar, ToastProvider, useToast } from './components';
import type {
  EnvHealth,
  JobRecord,
  ProjectDetail,
  ProjectLessonSummary,
  ProjectSummary,
  ViewKey,
} from './types';
import { CurriculumView } from './views/CurriculumView';
import { ProjectsView } from './views/ProjectsView';
import { SettingsView } from './views/SettingsView';
import { StudioView } from './views/StudioView';

function AppShell() {
  const { toast } = useToast();

  const [currentView, setCurrentView] = useState<ViewKey>('projects');
  const [currentProjectId, setCurrentProjectId] = useState<string | null>(null);
  const [currentLessonId, setCurrentLessonId] = useState<string | null>(null);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [sidebarLessons, setSidebarLessons] = useState<ProjectLessonSummary[]>([]);
  const [env, setEnv] = useState<EnvHealth | null>(null);
  const [activeJob, setActiveJob] = useState<JobRecord | null>(null);

  const stopPollerRef = useRef<(() => void) | null>(null);

  const refreshEnv = useCallback(async (pingLlm = false): Promise<EnvHealth | null> => {
    try {
      const data = await apiRequest<EnvHealth>(`/api/env?ping_llm=${pingLlm ? 'true' : 'false'}`);
      setEnv(data);
      return data;
    } catch {
      // ignore initial env failure quietly
      return null;
    }
  }, []);

  const refreshProjects = useCallback(async () => {
    try {
      const res = await apiRequest<{ projects: ProjectSummary[] }>('/api/projects');
      const list = res.projects || [];
      setProjects(list);
      // Keep selection truthful: never silently pick projects[0] if user hasn't selected a project;
      // only clear selection if the previously selected project no longer exists (e.g. deleted).
      setCurrentProjectId((cur) => {
        if (!cur) return null;
        return list.some((p) => p.project_id === cur) ? cur : null;
      });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }, [toast]);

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
      stopPollerRef.current?.();
      setActiveJob(job);
      stopPollerRef.current = pollJob(job.job_id, {
        onUpdate: (updated) => setActiveJob(updated),
        onDone: (finished) => {
          setActiveJob(finished);
          if (finished.status === 'FAILED') {
            toast(finished.error || '后台任务执行失败', 'error');
          } else if (finished.status === 'CANCELLED') {
            toast('任务已取消（已完成步骤的缓存已保留）', 'amber');
          } else if (finished.status === 'PAUSED_FOR_REVIEW') {
            toast(
              (finished.result?.message as string) || '当前阶段已完成，暂停等待审核放行',
              'amber',
            );
          } else if (finished.status === 'SUCCESS') {
            toast((finished.result?.message as string) || '任务已完成！', 'success');
          }
          void refreshProjects();
          onDone?.();
        },
      });
    },
    [refreshProjects, toast],
  );

  useEffect(() => {
    void refreshProjects();
    void refreshEnv(false);
    // Auto-attach global job banner to any active backend job on page load / refresh
    void (async () => {
      try {
        const res = await apiRequest<{ jobs?: JobRecord[]; active_jobs?: JobRecord[] }>('/api/jobs');
        const activeList =
          res.active_jobs && res.active_jobs.length > 0
            ? res.active_jobs
            : (res.jobs || []).filter(
                (j) =>
                  j.status === 'RUNNING' || j.status === 'PENDING' || j.status === 'WAITING_QUOTA',
              );
        if (activeList.length > 0) {
          trackJob(activeList[0]);
        }
      } catch {
        // ignore initial jobs check failure quietly
      }
    })();
    return () => {
      stopPollerRef.current?.();
    };
  }, [refreshProjects, refreshEnv, trackJob]);

  const cancelJob = useCallback(
    async (jobId: string) => {
      try {
        const res = await apiRequest<JobRecord>(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {
          method: 'POST',
        });
        setActiveJob(res);
        toast('正在取消任务，已完成步骤的缓存将被保留…', 'amber');
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), 'error');
      }
    },
    [toast],
  );

  const handleSelectProject = useCallback((pid: string | null) => {
    setCurrentProjectId(pid);
    setCurrentLessonId(null);
  }, []);

  const handleProjectDeleted = useCallback((deletedId: string) => {
    setCurrentProjectId((cur) => (cur === deletedId ? null : cur));
    setCurrentLessonId((cur) => (currentProjectId === deletedId ? null : cur));
  }, [currentProjectId]);

  const handleSelectTarget = useCallback((pid: string, lid: string) => {
    setCurrentProjectId(pid);
    setCurrentLessonId(lid);
  }, []);

  const handleDismissJob = useCallback(() => {
    setActiveJob(null);
  }, []);

  const handleCancelJob = useCallback(
    (jid: string) => {
      void cancelJob(jid);
    },
    [cancelJob],
  );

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
      />

      <div className="main-column">
        <JobBanner
          job={activeJob}
          onDismiss={handleDismissJob}
          onCancel={handleCancelJob}
        />

        {currentView === 'projects' && (
          <ProjectsView
            projects={projects}
            env={env}
            onRefreshProjects={refreshProjects}
            onRefreshEnv={refreshEnv}
            onNavigate={navigate}
            onTrackJob={trackJob}
            onProjectDeleted={handleProjectDeleted}
          />
        )}

        {currentView === 'curriculum' && (
          <CurriculumView
            projectId={currentProjectId}
            projects={projects}
            activeGlobalJob={activeJob}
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
            activeGlobalJob={activeJob}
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
