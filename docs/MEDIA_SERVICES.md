# Doc2Lecture 本地音视频微服务链说明（无 Hub 架构）

本仓库已在 `src/` 下完整实现并集成全部 7 个本地音视频微服务，直接复用项目 `.venv`（Python 3.12 + CUDA）与本机 Node.js / FFmpeg / Chrome，**不再依赖外部 8900 Hub**。

## 服务拓扑与端口

| 服务 | 目录 | 端口 | 健康检查 | 接口文档 | 说明 |
| --- | --- | --- | --- | --- | --- |
| 本地 TTS (GPU) | `src/tts_service` | `8016` | `/health` | `/docs` | ModelScope `Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice`，支持 `teacher_01` 等音色映射与 `pronunciation_dict.json` |
| 本地 ASR & 对齐 (GPU) | `src/asr_service` | `8012` | `/health` | `/docs` | ModelScope `Qwen/Qwen3-ASR-0.6B` + `Qwen/Qwen3-ForcedAligner-0.6B` 逐词毫秒对齐 |
| 音频处理 | `src/audio_processing` | `8020` | `/audio/health` | `/docs` | `POST /audio/pipeline`：TTS → FFmpeg 响度归一(-16 LUFS) → 采样级精确拼接 → 音频质检 → ASR 复核 → 逐词对齐 |
| 视频合成 | `src/video_production` | `8021` | `/video/health` | `/docs` | `POST /video/compose`：时间轴硬校验、image/frames/video 混编、零漂移 `xfade` 转场、雅黑 52px 硬/软字幕 |
| 媒体质检 | `src/media_qa` | `8022` | `/media/health` | `/docs` | `POST /media/validate` / `extract-frames` / `inspect`：规格与解码验收、冻结/静音检测、镜头首中尾抽帧 |
| 画面渲染 | `src/visual_render` | `8023` | `/render/health` | `/docs` | `POST /render/svg` / `html` / `frames`：Playwright + 本机 Chrome 常驻池、`window.renderAt(seconds)`、零外网请求拦截 |
| 动效渲染 | `src/motion_render` | `8024` | `/motion/health` | `/docs` | 基于 `fourzkw/dsh-drawai` 的 `workbuddy` (Remotion) 引擎封装，支持单任务串行建工程/预览/渲片/帧检 |

## 数据与模型目录

所有运行时产物统一收敛在仓库本地（已加入 `.gitignore`）：
- 模型权重：`models/`（`Qwen3-TTS-12Hz-1.7B-CustomVoice`、`Qwen3-ASR-0.6B`、`Qwen3-ForcedAligner-0.6B`）
- 服务运行数据：`services_data/{audio-processing,visual-render,video-production,media-qa,motion-render}/`
- 服务日志：`logs/*.log`

## 常用运维命令

```powershell
# 1. 下载/补齐 ModelScope Qwen3 权重
uv run python scripts/download_models.py

# 2. 一键启动全部 7 个服务（无 Hub）
uv run d2l services start
# 或仅启动 Fast 模式必需的 6 个服务（不含 8024 动效）
uv run d2l services start --only tts,asr,audio,video,qa,render

# 3. 检查全部服务与 LLM 健康状态
uv run d2l services status
uv run d2l check-env --no-ping-llm

# 4. 停止全部托管服务
uv run d2l services stop
```

## 针对 Doc2Lecture 的专项优化

1. **去 Hub 化与零路径硬编码**：所有服务数据路径默认相对当前仓库 `services_data/` 解析，不再硬编码 `C:/WorkSpace/...`。
2. **GPU 强制对齐升级**：利用本机 GPU 部署 `Qwen3-ForcedAligner-0.6B`，替代旧版弱对齐方案，显著提升中英混排技术术语（如 ReAct、RAG、MCP、DAG）的词级时间戳精度。
3. **采样级零漂移音频拼接**：`8020` 在 48kHz PCM 上按精确采样点拼接段落与 `gap_ms`，保证 `audio_manifest.json` 与 `narration.wav` 毫秒级一致。
4. **像素精确 1080p 字幕烧录**：`8021` 将 UTF-8 SRT 编译为 `PlayRes 1920x1080` 的 ASS 样式（Microsoft YaHei 52px、底部居中、安全区 MarginV=44），避免 FFmpeg 默认 SRT 缩放漂移。
5. **常驻 Chrome 渲染池与零外链拦截**：`8023` 复用单个本机 Chrome 进程 + 隔离 Context，且通过路由钩子拦截并计数全部 `http(s)` 请求，硬保证离线安全。
