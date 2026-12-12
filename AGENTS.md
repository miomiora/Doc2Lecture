# AGENTS.md — Doc2Lecture Agent Onboarding Guide

> Concise architecture map, commands, and invariants for coding agents working on **Doc2Lecture**.
> For full artifact schemas and timeline math, read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/MEDIA_SERVICES.md](docs/MEDIA_SERVICES.md).
> Keep machine-local or private run notes in `AGENTS.local.md` (gitignored).

## 1. What This Project Is

**Doc2Lecture** is a deterministic DAG pipeline that converts technical books/docs (PDF, Markdown, plain text) into 1080p teaching videos (`Stage 1 → Stage 2 → Stage 3 → Stage 4`), served through a single-process FastAPI Web Studio (`d2l ui`, default `127.0.0.1:8765`) and Typer CLI (`d2l`).

All local media engines (Qwen3-TTS, Qwen3-ASR/ForcedAligner, Playwright Chrome, native Remotion runner, FFmpeg) run **in-process or via on-demand subprocesses** through `LocalMediaRuntime` — there are **no background media microservices or extra ports**.

## 2. Development & Verification Commands

- **Python runtime (Windows)**: Prefer `.venv\Scripts\python.exe` (global `python.exe` may hit the Windows Store stub) or `uv run`.
- **Run full backend test suite**:
  ```bash
  .venv/Scripts/python.exe -m pytest -q
  ```
  - **Windows sandbox note**: `tests/conftest.py` probes loopback `socketpair` with a 200ms timeout and automatically switches `ProactorEventLoop` to socketless Win32 IOCP wakeup when loopback is blocked, so `pytest` **never hangs** inside restricted Windows sandboxes (and stays completely untouched outside sandboxes). Pure unit tests pass 100% inside the sandbox; the 2 integration tests that execute external `ffmpeg.exe` outside the workspace (`test_local_media_runtime_svg_compose_and_qa_end_to_end`, `test_audio_pipeline_online_tts_disabled_asr_and_pronunciation_cache_invalidation`) need access to the external `ffmpeg` binary (`WinError 5` inside a strict workspace sandbox).
- **Targeted tests** (fast feedback by area):
  - `tests/test_resilience_and_audit.py` — LLM retries, hot-reload, quota cooldown wake-up, batch queue, CUDA OOM guard, job concurrency, single-instance lock, audit/export
  - `tests/test_cost_and_cache_optimizations.py` — per-role reasoning effort, token caps, KV prefix ordering, Stage 4 deterministic templates, DeepSeek cost estimator
  - `tests/test_online_audio_and_settings.py` — online TTS/ASR providers, `/api/settings` propagation
  - `tests/test_gates_and_compilers.py` — DAG/coverage gates, `TimelineCompiler`, static SVG/HTML/TSX validators
  - `tests/test_web_ui.py` / `tests/test_e2e_pipeline_mock.py` / `tests/test_media_services.py`
- **Start Web Studio**: `uv run d2l ui` (use `--replace` to gracefully replace an existing instance guarded by `instance_lock.py`).
- **Frontend (React + TypeScript + Vite)**:
  ```bash
  cd frontend && npm run typecheck
  cd frontend && npm run build   # outputs directly to src/doc2lecture/server/static/
  ```

## 3. Codebase Map

### Core Orchestration (`src/doc2lecture/`)
- `config.py` — `AppConfig` / `LLMConfig` / `PipelineConfig` / `TTSConfig` / `ASRConfig`, `.env` + YAML loader, `config_write_lock()`, `notify_config_changed()`, `watch_config_changes()`, `make_live_llm_config_loader()`
- `gateways/llm_client.py` — `OpenAICompatClient`: structured JSON/code/vision calls, per-call live config hot-reload with `(base_url, key_hash, timeout)` client pool reuse, 402/429 quota cooldown with instant wake-up on config change, token & reasoning audit logging
- `gateways/media_gateway.py` — `LocalMediaRuntime`: unified async facade for local/online audio, Playwright SVG/HTML rendering, Remotion CLI (serialized via global motion lock), FFmpeg composition, Media QA
- `stages/` — deterministic 4-stage pipeline:
  - `stage1_curriculum.py` (A0 parse → A1 structure → A2 parallel chapter KPs → A3 curriculum & DAG → A4 audit)
  - `stage2_script.py` (B1 material pack → B2 script writer → B3 unified/dual audit & revision loop)
  - `stage3_audio_storyboard.py` (C1 audio-first TTS/ASR/alignment → C2 `fast`/`pro` storyboard → C3 timeline + SRT compile)
  - `stage4_production.py` (D1 per-asset SVG/HTML/Remotion generation + deterministic title/summary card templates + repair & static SVG fallback → D2 FFmpeg compose → D3 Media QA & probe frames)
- `compilers/` — `pdf_parser.py`, `material_builder.py`, `timeline_compiler.py`, `visual_templates.py` (0-token whiteboard templates + `inject_d2l_stage_runtime`), `remotion_kit/` (clean-room `d2l-kit` core + 8 interactive teaching motion cards)
- `engine/` — `state.py` (`ProjectStatus`, `LessonStatus`, SHA256 cache, local-tz ISO timestamps), `gates.py` (hard validators), `batch_queue.py` (`BatchQueueState`, disk check, `is_cuda_oom_or_gpu_fatal_error`), `observability.py` (`llm_audit.jsonl`, `llm_usage.json`, `runtime_heartbeat.json`, `incidents.jsonl`, RMB cost estimator), `watchdog.py`, `exporter.py`
- `prompts.py` & `schemas/stage1..4.py` — all LLM prompts and Pydantic I/O contracts
- `server/app.py` — FastAPI routes, `/api/settings` global sync, `_run_project_lessons_auto` batch runner, auto-resume lifespan
- `server/jobs.py` — `JobManager` priority queue, parallel single-lesson redraw lane vs. batch coordination, clean shutdown vs. user cancel
- `server/instance_lock.py` — OS-level single-instance lock for `d2l ui`
- `cli.py` — Typer CLI (`d2l init|stage1|approve|stage2|stage3|stage4|run-lesson|ui|check-env`)

### In-Process Media Engines (`src/`)
- `tts_service/` (`app.py`, `online.py`) — local Qwen3-TTS (unloads VRAM after run) + OpenAI-compat / DashScope / MiniMax online TTS
- `asr_service/` (`app.py`, `online.py`) — local Qwen3-ASR + ForcedAligner (unloads VRAM after run) + online/disabled ASR
- `audio_processing/app.py` — per-paragraph TTS caching, `-16 LUFS` loudness norm, 48kHz PCM concat, ASR verify & alignment
- `visual_render/` — Playwright local Chrome pool, zero-external-URL interception, DOM 6-item anti-collision/overflow/contrast audit
- `motion_render/` — lean native Remotion 4.x runner (`node src/motion_render/runner.mjs`, shared `_studio` webpack cache, direct local `services_data/fonts/` mount, pre-render DOM 6-item layout audit)
- `video_production/` — FFmpeg image/frames/video composition, zero-drift `xfade`, theme-adaptive borderless ASS subtitles
- `media_qa/` & `media_common/` — ffprobe QA, frame extraction, sandboxed path resolution, font/Chrome/FFmpeg discovery

### Frontend (`frontend/src/`)
- `App.tsx`, `api/client.ts`, `types.ts` — global task center, auto-reconnect job sync, API client
- `views/` — `ProjectsView.tsx`, `CurriculumView.tsx`, `StudioView.tsx`, `SettingsView.tsx`
- `views/studio/` — `Stage2ScriptPanel.tsx`, `Stage3AudioStoryboardPanel.tsx`, `Stage4ProductionPanel.tsx`, `LessonLiveProgressCard.tsx`
- `components/` — `JobBanner.tsx`, `AuditExportModals.tsx`, `ApprovalGateBar.tsx`, etc.

### Shared Configs (`configs/`)
- `default_config.yaml` — global default LLM/pipeline/TTS/ASR/video config
- `course_style_guide.json` — light whiteboard theme palette & layout rules (also read by ASS subtitle burner)
- `pronunciation_dict.json` — technical term pronunciation overrides for TTS

## 4. Key Invariants & Gotchas

1. **Config Precedence & Live Hot-Reload**:
   - Priority: `.env` / process env (`D2L_LLM_*`, `D2L_TTS_*`, `D2L_ASR_*`) > `projects/<id>/config.yaml` > `configs/default_config.yaml`.
   - `PUT /api/settings` writes `.env`, `configs/default_config.yaml`, and all `projects/*/config.yaml` atomically under `config_write_lock()`, then calls `notify_config_changed()`.
   - API keys are stored **only in `.env`** (never in YAML).
   - Web & CLI `OpenAICompatClient` instances receive `make_live_llm_config_loader(project_dir=...)`, so LLM changes take effect on the **next LLM call** and immediately wake any active `402/429` cooldown loop.
2. **Dual-LLM Routing & Reasoning Token Budgets**:
   - Visual roles (`visual_coder`, `visual_qa`) optionally route to `visual_base_url` + `D2L_VISUAL_LLM_API_KEY`.
   - `DEFAULT_ROLE_MAX_TOKENS` in `config.py` caps total `completion_tokens` (`reasoning_tokens + visible output`). On thinking models (e.g., DeepSeek with `thinking: enabled`), if `max_tokens` is too small for `reasoning + full HTML/TSX`, the response truncates and returns empty/incomplete code — check `llm_audit.jsonl` (`reasoning_tokens` vs `completion_tokens`) before tuning caps or reasoning effort.
3. **Audio-First & Zero-Drift Timeline**:
   - Stage 3 always runs audio synthesis & forced alignment *before* storyboard generation; `TimelineCompiler` enforces exact `xfade` overlap math so total video duration equals `narration.wav` with 0ms drift.
4. **Batch Queue Failure Isolation vs. System Circuit Breakers**:
   - Per-lesson content errors (layout collision, syntax errors) are isolated into `failed_lessons` so the batch continues.
   - System-level faults — disk `< 2 GB`, `FatalLLMAuthError` (401/403), and `is_cuda_oom_or_gpu_fatal_error` (CUDA OOM / `CUBLAS_STATUS_*` / poisoned CUDA runtime) — **immediately HALT the queue (`status="HALTED"`, `auto_resume=False`)** and preserve `current_lesson_id` without marking it failed, preventing runaway LLM spend across remaining lessons.
5. **Visual & Font Constraints**:
   - Only offline open-source fonts (`Noto Sans SC`, `Inter`, `JetBrains Mono` in `services_data/fonts`); never reference external CDNs or proprietary system fonts in generated SVG/HTML/TSX.
6. **Test & Git Hygiene**:
   - Never commit `projects/`, `.env`, `logs/`, `models/`, `services_data/`, or `AGENTS.local.md`.
   - In pytest suites touching `config.py` or `observability.py`, monkeypatch `get_repo_root` / `get_logs_dir` and clear `D2L_LLM_*` env vars so local `.env` does not leak into tests. Set `D2L_DISABLE_AUTO_RESUME=1` when instantiating `create_web_app` in tests.
