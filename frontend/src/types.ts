export type ViewKey = 'projects' | 'curriculum' | 'studio' | 'settings';
export type ExecutionMode = 'auto' | 'semi_auto';
export type StoryboardMode = 'fast' | 'pro';
export type AssetType = 'svg' | 'html_anim' | 'remotion_motion';
export type TTSProvider = 'local' | 'openai_compat' | 'dashscope' | 'minimax';
export type ASRProvider = 'local' | 'openai_compat' | 'dashscope' | 'disabled';
export type ReasoningEffort = 'auto' | 'none' | 'low' | 'medium' | 'high' | 'max';
export type JobStatus =
  | 'QUEUED'
  | 'PENDING'
  | 'RUNNING'
  | 'WAITING_QUOTA'
  | 'PAUSED_FOR_REVIEW'
  | 'SUCCESS'
  | 'FAILED'
  | 'CANCELLED';

export interface InFlightOp {
  op_id: string;
  kind: 'llm' | 'render' | 'audio' | 'compose' | 'quota_wait' | string;
  label: string;
  scope_key?: string;
  model?: string;
  started_at?: string;
  elapsed_seconds: number;
}

export interface QuotaWaitInfo {
  reason: string;
  model?: string;
  base_url?: string;
  attempt: number;
  wait_seconds: number;
  since: string;
  next_probe_at: string;
}

export interface StepModelBinding {
  kind: 'llm' | 'local' | string;
  role: string;
  model: string;
  base_url?: string;
  concurrency?: string;
}

export interface StepFingerprint {
  engines: string[];
  roles?: string[];
  base_urls?: string[];
  llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cached_tokens?: number;
  latency_ms?: number;
  note?: string;
}

export interface AuditBucket {
  calls: number;
  success_calls: number;
  failed_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  reasoning_tokens?: number;
  total_tokens: number;
  cached_tokens: number;
  cache_hit_rate?: number;
  reasoning_ratio?: number;
  estimated_cost_rmb_offpeak?: number | null;
  estimated_cost_rmb_peak?: number | null;
  latency_ms: number;
  models: string[];
}

export interface ProjectAuditSummary {
  project_id: string;
  ledger_path: string;
  summary_file_path?: string;
  totals: AuditBucket;
  by_stage: Record<string, AuditBucket>;
  by_model: Record<string, AuditBucket>;
  by_lesson: Record<
    string,
    AuditBucket & {
      by_stage?: Record<string, AuditBucket>;
      by_step?: Record<string, AuditBucket>;
    }
  >;
  stage1?: {
    totals: AuditBucket;
    steps: Record<string, AuditBucket & { status?: string; engines?: string[]; note?: string }>;
  };
  recent_calls?: Array<Record<string, unknown>>;
}

export interface LessonUsageStageDetail extends AuditBucket {
  roles?: string[];
  base_urls?: string[];
  steps: Record<
    string,
    AuditBucket & {
      status?: string;
      engines?: string[];
      note?: string;
      start_time?: string | null;
      end_time?: string | null;
    }
  >;
  assets?: Record<string, AuditBucket>;
}

export interface LessonUsageReport {
  schema_version: string;
  updated_at: string;
  project_id: string;
  lesson_id: string;
  lesson_title: string;
  usage_file_path: string;
  totals: AuditBucket;
  stages: Record<string, LessonUsageStageDetail>;
  calls?: Array<Record<string, unknown>>;
}

export interface ExportedFileRecord {
  lesson_id: string;
  lesson_title: string;
  module_id?: string;
  module_title?: string;
  chapter_id?: string;
  chapter_title?: string;
  filename: string;
  file_path: string;
  file_size_bytes: number;
  video_sha256: string;
  duration_ms: number;
  storyboard_mode?: string;
  scene_count?: number;
  asset_count?: number;
  qa_status?: string;
  source_video_path: string;
  source_srt_path?: string;
  exported_srt_filename?: string | null;
  lesson_usage_json_path: string;
  llm_totals: AuditBucket;
  stages: Record<string, LessonUsageStageDetail>;
}

export interface ProjectExportManifest {
  schema_version: string;
  exported_at: string;
  project_id: string;
  course_title: string;
  export_dir: string;
  manifest_path: string;
  total_planned_lessons: number;
  exported_lesson_count: number;
  copied_count: number;
  reused_count: number;
  missing_lessons: string[];
  project_stage1_audit?: {
    totals: AuditBucket;
    steps: Record<string, AuditBucket & { status?: string; engines?: string[]; note?: string }>;
  };
  project_totals: AuditBucket & {
    by_model?: Record<string, AuditBucket>;
    by_stage?: Record<string, AuditBucket>;
  };
  project_usage_summary_path?: string;
  files: ExportedFileRecord[];
}

export interface BatchLessonFailure {
  lesson_id: string;
  attempts: number;
  last_error: string;
  last_attempt_at: string;
}

export interface BatchQueueState {
  queue_id: string;
  project_id: string;
  status: string;
  storyboard_mode?: string | null;
  force: boolean;
  lesson_ids: string[];
  completed_lessons: string[];
  skipped_lessons: string[];
  failed_lessons: Record<string, BatchLessonFailure>;
  current_lesson_id?: string | null;
  auto_resume: boolean;
  halt_reason?: string;
  crash_restart_count?: number;
  updated_at?: string;
}

export interface EnvComponent {
  id: string;
  ok: boolean;
  detail: string;
}

export interface EnvHealth {
  llm: { ok: boolean; detail: string };
  audio_mode?: {
    tts_provider: TTSProvider;
    asr_provider: ASRProvider;
  };
  audio_ping?: {
    tts?: { ok: boolean; detail: string };
    asr?: { ok: boolean; detail: string };
  } | null;
  missing_models?: string[];
  missing_runtime_components?: string[];
  components: EnvComponent[];
}

export interface JobRecord {
  job_id: string;
  scope_key: string;
  title: string;
  status: JobStatus;
  kind?: string;
  project_id?: string;
  lesson_id?: string;
  active_lesson_id?: string;
  priority?: number;
  queued_reason?: string;
  queue_position?: number | null;
  stage?: string;
  progress?: number | null;
  message?: string;
  created_at?: string;
  updated_at?: string;
  heartbeat_at?: string;
  started_at?: string;
  ended_at?: string;
  finished_at?: string | null;
  log_file?: string | null;
  quota_wait?: QuotaWaitInfo | null;
  current_model?: string;
  current_role?: string;
  active_ops?: InFlightOp[];
  logs: string[];
  result?: Record<string, unknown> | null;
  error?: string | null;
}

export interface ResumableBatchSummary {
  project_id: string;
  course_title: string;
  status: string;
  total_count: number;
  completed_count: number;
  skipped_count: number;
  failed_count: number;
  remaining_count: number;
  current_lesson_id?: string | null;
  halt_reason?: string;
  updated_at?: string;
}

export interface JobsSnapshotResponse {
  jobs: JobRecord[];
  active_jobs: JobRecord[];
  queued_jobs: JobRecord[];
  resumable_batches: ResumableBatchSummary[];
}

export interface SourceFileSummary {
  doc_id?: string;
  filename: string;
  doc_type: 'pdf' | 'text' | string;
  page_count?: number;
  start_page?: number;
  end_page?: number;
}

export interface ProjectLessonSummary {
  lesson_id: string;
  lesson_title: string;
  module_id: string;
  chapter_id: string;
  duration_minutes: number;
  current_stage: string;
  execution_mode: ExecutionMode;
  is_delivered: boolean;
  actual_duration_ms?: number | null;
}

export interface ProjectSummary {
  project_id: string;
  course_title: string;
  current_stage: string;
  execution_mode: ExecutionMode;
  curriculum_approved: boolean;
  approved_lessons: string[];
  updated_at: string;
  total_pages: number;
  source_files: SourceFileSummary[];
  suspect_pages: number[];
  lesson_count: number;
  delivered_count: number;
  core_coverage?: number | null;
  lessons: ProjectLessonSummary[];
  active_job?: JobRecord | null;
  active_lesson_jobs?: JobRecord[];
  queued_jobs?: JobRecord[];
  batch_queue?: BatchQueueState | null;
  latest_job?: JobRecord | null;
}

export interface CurriculumLesson {
  lesson_id: string;
  lesson_title: string;
  duration_minutes: number;
  is_optional?: boolean;
  learning_objectives: string[];
  knowledge_points: string[];
  prerequisites?: string[];
  teaching_sequence?: string[];
  teaching_method?: string[];
  visualization_requirements?: string[];
  practical_examples?: string[];
  [key: string]: unknown;
}

export interface CurriculumChapter {
  chapter_id: string;
  chapter_title: string;
  lessons: CurriculumLesson[];
}

export interface CurriculumModule {
  module_id: string;
  module_title: string;
  chapters: CurriculumChapter[];
}

export interface CurriculumPlan {
  course_title: string;
  target_audience?: string;
  modules: CurriculumModule[];
  [key: string]: unknown;
}

export interface CoverageReport {
  core?: { coverage_rate: number; covered?: number; covered_count?: number; total: number };
  important?: { coverage_rate: number; covered?: number; covered_count?: number; total: number };
  extended?: { coverage_rate: number; covered?: number; covered_count?: number; total: number };
}

export interface AuditIssueItem {
  issue_id?: string;
  severity?: 'critical' | 'major' | 'minor' | 'suggestion' | string;
  issue_type?: string;
  description?: string;
  target_ids?: string[];
  related_knowledge_ids?: string[];
  evidence?: string;
  recommended_action?: string;
  status?: string;
}

export interface CurriculumAudit {
  stage?: string;
  target_id?: string;
  round_index?: number;
  verdict: string;
  summary?: string;
  issues?: AuditIssueItem[];
}

export interface KnowledgeSource {
  pdf_pages?: number[];
  printed_pages?: number[];
  source_section?: string;
  evidence?: string;
}

export interface TeachingRequirements {
  recommended_duration?: number;
  visualization?: string[];
  examples?: string[];
  must_explain?: string[];
}

export interface KnowledgePoint {
  knowledge_id: string;
  name: string;
  chapter_id?: string;
  importance?: string;
  difficulty?: string;
  knowledge_type?: string;
  description?: string;
  prerequisites?: string[];
  source?: KnowledgeSource;
  teaching_requirements?: TeachingRequirements;
  extraction_status?: string;
}

export interface StepRecordSummary {
  task_id: string;
  status: string;
  start_time?: string | null;
  end_time?: string | null;
  error_message?: string;
  retry_count?: number;
  fingerprint?: StepFingerprint | null;
}

export interface BookStructureSummary {
  book_title?: string;
  core_thread?: string;
  total_pages?: number;
  chapters?: Array<{
    chapter_id: string;
    title: string;
    start_pdf_page: number;
    end_pdf_page: number;
  }>;
}

export interface ChapterProgressItem {
  chapter_id: string;
  title: string;
  start_pdf_page?: number;
  end_pdf_page?: number;
  status: string;
  kp_count: number;
  error_message?: string;
}

export interface ProjectDetail extends ProjectSummary {
  steps?: Record<string, StepRecordSummary>;
  step_models?: Record<string, StepModelBinding>;
  unresolved_issues?: string[];
  book_structure?: BookStructureSummary | null;
  chapter_progress?: ChapterProgressItem[];
  latest_job?: JobRecord | null;
  batch_queue?: BatchQueueState | null;
  audit_summary?: ProjectAuditSummary | null;
  toc: Array<Record<string, unknown>>;
  curriculum_plan: CurriculumPlan | null;
  coverage_report: CoverageReport | null;
  curriculum_audit: CurriculumAudit | null;
  knowledge_master: { knowledge_points?: KnowledgePoint[] } | null;
  dependency_graph: { edges?: Array<Record<string, unknown>> } | null;
}

export interface ScriptParagraph {
  paragraph_id: string;
  segment_title: string;
  related_knowledge_ids: string[];
  narration: string;
  teaching_purpose: string;
  estimated_duration_seconds?: number;
  visual_hint?: string;
  [key: string]: unknown;
}

export interface LessonScript {
  lesson_id: string;
  title: string;
  version: number;
  paragraphs: ScriptParagraph[];
  [key: string]: unknown;
}

export interface ScriptAudit {
  verdict?: string;
  technical_verdict?: string;
  pedagogical_verdict?: string;
  overall_verdict?: string;
  summary?: string;
  issues?: Array<{
    severity?: string;
    category?: string;
    paragraph_id?: string;
    description?: string;
    suggestion?: string;
  }>;
}

export interface AudioParagraph {
  paragraph_id: string;
  narration?: string;
  status?: string;
  audio_path?: string;
  playback_url?: string;
  duration_ms: number;
  start_ms?: number;
  end_ms?: number;
}

export interface TranscriptMismatch {
  paragraph_id?: string;
  expected_term?: string;
  expected?: string;
  recognized?: string;
  asr_snippet?: string;
  note?: string;
  term?: string;
  severity?: string;
  detail?: string;
}

export interface TranscriptVerify {
  lesson_id?: string;
  transcript_recommendation?: 'accept' | 'manual_review' | 'regenerate';
  term_mismatches?: TranscriptMismatch[];
  summary?: string;
}

export interface StoryboardScene {
  scene_id: string;
  sequence: number;
  paragraph_ids: string[];
  knowledge_ids?: string[];
  narration: string;
  audio_start_ms: number;
  audio_end_ms: number;
  visual_type?: string;
  visual_purpose: string;
  visual_description: string;
  composition: string;
  on_screen_text?: string[];
  asset_ids: string[];
  [key: string]: unknown;
}

export interface Storyboard {
  lesson_id: string;
  mode?: string;
  total_audio_ms: number;
  scenes: StoryboardScene[];
  [key: string]: unknown;
}

export interface AssetSpec {
  asset_id: string;
  scene_ids: string[];
  asset_type: AssetType;
  visual_type?: string;
  title: string;
  description: string;
  composition?: string;
  on_screen_text?: string[];
  width: number;
  height: number;
  duration_ms: number;
  remotion_style?: string | null;
  [key: string]: unknown;
}

export interface AssetManifest {
  lesson_id: string;
  assets: AssetSpec[];
  [key: string]: unknown;
}

export interface ProducedAsset {
  asset_id: string;
  scene_ids?: string[];
  asset_type: AssetType;
  render_status: string;
  rendered_path?: string;
  source_code_path?: string;
  preview_url?: string | null;
  has_source?: boolean;
  repair_attempts?: number;
  error_message?: string;
  [key: string]: unknown;
}

export interface TimelineSceneSegment {
  scene_id: string;
  start_ms: number;
  duration_ms: number;
}

export interface LessonLiveArtifacts {
  steps?: Record<string, StepRecordSummary>;
  stage2?: {
    has_spec: boolean;
    has_material: boolean;
    draft_versions: string[];
    has_final: boolean;
    has_audit: boolean;
  };
  stage3?: {
    total_paragraphs: number;
    raw_wav_pids: string[];
    norm_wav_pids: string[];
    alignment_pids: string[];
    has_narration: boolean;
    has_audio_manifest: boolean;
    has_verify: boolean;
    has_storyboard: boolean;
    has_timeline: boolean;
  };
  stage4?: {
    total_assets: number;
    rendered_assets: number;
    assets: Array<{
      asset_id: string;
      asset_type: AssetType;
      title: string;
      has_source: boolean;
      is_rendered: boolean;
    }>;
    has_mp4: boolean;
    has_qa: boolean;
  };
}

export interface LessonDetail {
  project_id: string;
  lesson_id: string;
  lesson_meta: Partial<CurriculumLesson> & { lesson_id: string; lesson_title: string };
  lesson_status: {
    project_id: string;
    lesson_id: string;
    current_stage: string;
    execution_mode: ExecutionMode;
    storyboard_mode: StoryboardMode;
    approved_stages: string[];
    audio_review_accepted?: boolean;
    unresolved_issues?: string[];
  };
  stage_flags: {
    stage2_done: boolean;
    stage2_approved: boolean;
    stage3a_done?: boolean;
    stage3_done: boolean;
    stage3_approved: boolean;
    stage4_done: boolean;
  };
  live_artifacts?: LessonLiveArtifacts;
  stage2: {
    lesson_spec: Record<string, unknown> | null;
    script_final: LessonScript | null;
    script_audit: ScriptAudit | null;
  };
  stage3: {
    audio_manifest: { paragraphs?: AudioParagraph[]; total_duration_ms?: number } | null;
    transcript_verify: TranscriptVerify | null;
    storyboard: Storyboard | null;
    asset_manifest: AssetManifest | null;
    timeline: {
      profile?: string;
      scenes?: TimelineSceneSegment[];
    } | null;
    timeline_validation: { is_valid?: boolean; drift_ms?: number; errors?: string[]; warnings?: string[] } | null;
    narration_url: string | null;
  };
  stage4: {
    production_assets: { assets?: ProducedAsset[] } | null;
    production_manifest: {
      total_duration_ms?: number;
      video_path?: string;
      storyboard_mode?: string;
      scene_count?: number;
      asset_count?: number;
      qa_status?: string;
      [key: string]: unknown;
    } | null;
    media_qa_report: {
      overall_status?: string;
      anomalies?: Array<Record<string, unknown>>;
      warning_assessment?: string[];
      [key: string]: unknown;
    } | null;
    frames_manifest: Record<string, unknown> | null;
    video_url: string | null;
    srt_text: string;
  };
  active_job?: JobRecord | null;
  queued_jobs?: JobRecord[];
  latest_job?: JobRecord | null;
  project_active_job?: JobRecord | null;
  batch_queue?: BatchQueueState | null;
  lesson_audit?: (AuditBucket & { by_step?: Record<string, AuditBucket> }) | null;
  step_models?: Record<string, StepModelBinding>;
}

export interface ThemePreset {
  style_id: string;
  style_name: string;
  palette: {
    background_primary: string;
    background_card: string;
    border_subtle: string;
    text_primary: string;
    accent_primary: string;
    [key: string]: string;
  };
}

export interface VoiceOption {
  id: string;
  name: string;
  desc: string;
}

export interface LlmSecretsStatus {
  primary_key_configured: boolean;
  primary_key_masked: string;
  primary_key_env: string;
  visual_key_configured: boolean;
  visual_key_masked: string;
  visual_key_env: string;
  visual_uses_primary_key: boolean;
}

export interface LLMPresetItem {
  id: string;
  name: string;
  description?: string;
  base_url: string;
  default_model: string;
  auxiliary_model?: string | null;
  visual_base_url?: string | null;
  visual_model?: string | null;
  reasoning_effort: ReasoningEffort;
  visual_reasoning_effort: ReasoningEffort;
  context_window?: number;
  max_tokens: number;
  enable_vision_qa?: boolean | null;
  has_api_key: boolean;
  api_key_masked: string;
  has_visual_api_key: boolean;
  visual_api_key_masked: string;
  created_at?: string;
  updated_at?: string;
}

export interface AudioSecretsStatus {
  tts_key_configured: boolean;
  tts_key_masked: string;
  tts_key_env: string;
  tts_uses_shared_key: boolean;
  tts_effective_key_ready: boolean;
  asr_key_configured: boolean;
  asr_key_masked: string;
  asr_key_env: string;
  asr_uses_shared_key: boolean;
  asr_effective_key_ready: boolean;
}

export interface SettingsResponse {
  config: {
    video?: { subtitle_mode?: string; max_subtitle_chars_per_line?: number };
    tts?: {
      provider?: TTSProvider;
      voice_id?: string;
      gap_ms?: number;
      base_url?: string | null;
      model?: string | null;
      online_voice?: string | null;
      speed?: number;
      resolved_base_url?: string;
      resolved_model?: string;
      resolved_voice?: string;
    };
    asr?: {
      provider?: ASRProvider;
      base_url?: string | null;
      model?: string | null;
      language?: string | null;
      resolved_base_url?: string;
      resolved_model?: string;
    };
    pipeline?: {
      storyboard_mode?: StoryboardMode;
      max_scene_seconds_pro?: number;
      asset_concurrency?: number;
      stage4_llm_concurrency?: number;
      enable_vision_qa?: boolean;
      unified_script_audit?: boolean;
      enable_deterministic_card_templates?: boolean;
      stage4_cache_warmup?: boolean;
    };
    llm?: {
      base_url?: string;
      default_model?: string;
      auxiliary_model?: string | null;
      visual_base_url?: string | null;
      role_models?: Record<string, string>;
      reasoning_effort?: ReasoningEffort;
      role_reasoning_effort?: Record<string, ReasoningEffort | null>;
      context_window?: number;
      max_tokens?: number;
    };
  };
  llm_presets?: LLMPresetItem[];
  active_llm_preset_id?: string | null;
  llm_secrets?: LlmSecretsStatus;
  audio_secrets?: AudioSecretsStatus;
  style_guide: { style_id?: string; style_name?: string; palette?: Record<string, string> };
  theme_presets: ThemePreset[];
  pronunciation_terms: Record<string, string>;
  voices: VoiceOption[];
}
