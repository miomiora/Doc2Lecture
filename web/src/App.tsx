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

  const refreshEnv = useCallback(async (pingLlm = false) => {
    try {
      const data = await apiRequest<EnvHealth>(`/api/env?ping_llm=${pingLlm ? 'true' : 'false'}`);
      setEnv(data);
    } catch {
      // ignore initial env failure quietly
    }
  }, []);

  const refreshProjects = useCallback(async () => {
    try {
      const res = await apiRequest<{ projects: ProjectSummary[] }>('/api/projects');
      const list = res.projects || [];
      setProjects(list);
      setCurrentProjectId((cur) => cur || list[0]?.project_id || null);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }, [toast]);

  useEffect(() => {
    void refreshProjects();
    void refreshEnv(false);
    return () => {
      stopPollerRef.current?.();
    };
  }, [refreshProjects, refreshEnv]);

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

  return (
    <div className="app-shell">
      <Sidebar
        currentView={currentView}
        onNavigate={navigate}
        activeProjectId={currentProjectId}
        activeLessonId={currentLessonId}
        lessons={sidebarLessons}
        env={env}
      />

      <div className="main-column">
        <JobBanner job={activeJob} onDismiss={() => setActiveJob(null)} />

        {currentView === 'projects' && (
          <ProjectsView
            projects={projects}
            env={env}
            onRefreshProjects={refreshProjects}
            onRefreshEnv={refreshEnv}
            onNavigate={navigate}
            onTrackJob={trackJob}
          />
        )}

        {currentView === 'curriculum' && (
          <CurriculumView
            projectId={currentProjectId}
            projects={projects}
            onSelectProject={(pid) => setCurrentProjectId(pid)}
            onProjectDetailLoaded={handleProjectDetailLoaded}
            onNavigate={navigate}
            onTrackJob={trackJob}
          />
        )}

        {currentView === 'studio' && (
          <StudioView
            projectId={currentProjectId}
            lessonId={currentLessonId}
            projects={projects}
            onSelectTarget={(pid, lid) => {
              setCurrentProjectId(pid);
              setCurrentLessonId(lid);
            }}
            onProjectDetailLoaded={handleProjectDetailLoaded}
            onTrackJob={trackJob}
          />
        )}

        {currentView === 'settings' && <SettingsView onRefreshEnv={refreshEnv} />}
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
