# Doc2Lecture 音视频引擎说明（支持本地零端口 GPU 与线上云端混编）

本仓库默认采用**零端口进程内本地媒体运行时（`LocalMediaRuntime`）**：无需启动或维护任何后台 HTTP 微服务端口，所有音视频与渲染模块均在 `src/` 下原生实现，由 `d2l` CLI 或 `d2l ui` 在同一进程内按需调用。

同时，针对**本地无独立显卡或显存不足**的环境，Stage 3A 的 **TTS 语音合成**与 **ASR 校核/对齐**均已支持无缝切换至**线上云端服务**（以及关闭 ASR 免显存/零额外费用模式），用户可在 Web UI「画面与声音偏好」或 `.env` 中自由混编：

- **TTS (`tts.provider`)**：`local`（本地 `Qwen3-TTS-12Hz-1.7B-CustomVoice`）| `openai_compat`（OpenAI / 硅基流动 SiliconFlow / OneAPI 等 `/audio/speech`）| `dashscope`（阿里云百炼 `qwen3-tts-flash`）| `minimax`（MiniMax `t2a_v2`）
- **ASR (`asr.provider`)**：`local`（本地 `Qwen3-ASR-0.6B` + `Qwen3-ForcedAligner-0.6B`）| `openai_compat`（OpenAI Whisper / Groq / 硅基流动 SenseVoice 等 `/audio/transcriptions`，支持 `verbose_json` 词/句级时间戳提取与自动降级）| `dashscope`（阿里云百炼 `qwen3-asr-flash`）| `disabled`（跳过 ASR 与强制对齐，由 FFmpeg 48kHz 采样拼接精确锁定段落时长并比例切分字幕）

当 TTS/ASR 均未选择 `local` 时，系统**不会加载 PyTorch / Qwen3 本地权重**，也**无需下载约 5GB 的本地语音模型**，普通核显/CPU 电脑即可完整出片。

---

## 1. 本地引擎模块总览

| 模块标识 | 代码目录 | 依赖运行时 | 核心职责 |
| :--- | :--- | :--- | :--- |
| `tts` | `src/tts_service` | Python + CUDA | ModelScope `Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice` 语音合成，支持 `teacher_01` 等 5 种内置讲师音色与 `configs/pronunciation_dict.json` 发音纠偏 |
| `asr` / `align` | `src/asr_service` | Python + CUDA | ModelScope `Qwen/Qwen3-ASR-0.6B` 转写校核 + `Qwen/Qwen3-ForcedAligner-0.6B` 逐词毫秒绝对时间对齐 |
| `audio` | `src/audio_processing` | `tts` + `asr` + `ffmpeg` | `run_local_audio_pipeline`：分段 TTS → `-16 LUFS` 响度归一 → 48kHz PCM 采样级精确拼接 → 削波/静音检测 → ASR 术语校核 → 词级强制对齐 |
| `render` | `src/visual_render` | Playwright + 本机 Chrome | `render_svg_to_png` / `render_html_to_frames`：复用无头 Chrome、拦截全部外网请求、执行 DOM 6 项防穿模布局审计、`window.renderAt(seconds)` 确定性抽帧 |
| `motion` | `src/motion_render` | Node.js + 原生 Remotion 4.x (`runner.mjs`) | Pro 模式复杂交互动效渲染，通过全局串行锁调用 `node src/motion_render/runner.mjs`，支持 esbuild 预检、共享 `_studio` 缓存、本地字体挂载、渲染前 DOM 6 项碰撞与字幕安全区预审 |
| `video` | `src/video_production` | `ffmpeg` + `libass` | `compose_video_sync`：时间轴硬校验、image/frames/video 混编、零漂移 `xfade` 转场、开源字体主题自适应无底框 ASS 字幕烧录或软字幕封装 |
| `qa` | `src/media_qa` | `ffprobe` + `ffmpeg` | `validate_media_sync` / `extract_frames_sync`：分辨率/帧率/编码验收、全量解码检查、静帧/静音/削波检测、镜头首中尾与定间隔抽帧 |

---

## 2. 模型、字体与运行数据目录

所有运行时资产统一收敛在仓库本地（均由 `src/media_common/env.py` 按相对路径自动解析，无硬编码路径）：

- **GPU 语音与对齐权重**：`models/`
  - `Qwen3-TTS-12Hz-1.7B-CustomVoice`
  - `Qwen3-ASR-0.6B`
  - `Qwen3-ForcedAligner-0.6B`
- **离线开源商用字体（SIL OFL 1.1）**：`services_data/fonts/`
  - `NotoSansSC-VF.ttf`（画面排版主字体）
  - `NotoSansSC-Subtitle-Medium.ttf`（专供 Windows `libass` 的静态 Medium 500 字重字体，家族名 `Noto Sans SC Subtitle`，避免 Variable Font 在 `libass` 中退化为 Thin 100 细体）
  - `Inter` / `JetBrains Mono`（英文字体与代码等宽字体）
- **原生 Remotion 共享打包缓存**：`services_data/motion-render/_studio/`

---

## 3. 常用环境准备与体检命令

```powershell
# 1. 下载/补齐 ModelScope Qwen3 语音与对齐权重到 models/
uv run python scripts/download_models.py

# 2. 检查全部本地运行时依赖（FFmpeg / Chrome / 开源字体 / Qwen3 权重 / Node & Remotion / LLM）
uv run d2l check-env
# 如仅检查本地媒体环境（跳过远程 LLM 连通性测试）：
uv run d2l check-env --no-ping-llm

# 3. 启动单进程本地 Web 课程工坊（默认 http://127.0.0.1:8765）
uv run d2l ui
```

> 说明：如本机未将 `ffmpeg` / `ffprobe` / `chrome` 加入系统 `PATH`，可通过 `.env` 中的 `FFMPEG_PATH`、`FFPROBE_PATH`、`CHROME_PATH` 或 `D2L_FONTS_DIR` 显式指定路径；`media_common/env.py` 也会自动探测常见安装位置。

---

## 4. 核心工程特性

1. **按需加载与显存自动释放**：
   - 仅在 Stage 3A 配音对齐阶段加载 Qwen3-TTS 与 Qwen3-ASR / ForcedAligner 到 GPU，每个子引擎执行完毕后立即调用 `unload()` 并清理 CUDA 显存，避免长期占用显卡。
   - 仅在 Stage 4 渲染阶段启动本机 Chrome，任务结束后自动关闭浏览器池。
2. **采样级零漂移音频拼接与单段纠偏重配**：
   - `audio_processing` 在 48kHz 单声道 PCM16 上按精确采样点拼接各段 WAV 与 `gap_ms`，保证 `audio_manifest.json` 与 `narration.wav` 毫秒级完全一致。
   - 支持在 Web UI Stage 3A 针对单个发音偏差段落修改口播文本或添加 `pronunciation_dict.json` 发音映射后**仅重配该段**，其余段落直接复用缓存 WAV。
3. **无底框主题自适应开源字幕**：
   - `video_production` 将 UTF-8 SRT 编译为 `PlayRes 1920x1080` 的 ASS 字幕，使用 `Noto Sans SC Subtitle` 44px、`BorderStyle=1`、`BackColour=&HFF000000`（完全透明、无矩形黑框）、`Shadow=0`，位于底部安全区（`MarginV=40`、`MarginL/R=88`）。
   - 字幕文字颜色自动读取 `configs/course_style_guide.json` 的 `palette.background_primary` 与 `palette.text_primary` 计算画布感知亮度：浅色白板自动配深炭灰墨色（如 `#1E293B`），深色画布自动切亮色文字（`#F8FAFC`），并配 2px 同画布底色防串色描边。
4. **离线安全与 DOM 6 项防穿模质检**：
   - `visual_render` 通过 Playwright 路由拦截全部 `http(s)` 外网请求，硬保证所有 SVG / HTML 视觉资产 100% 离线自包含。
   - 渲染前自动在真实浏览器 DOM 中检测文本溢出、节点重叠、底部字幕安全区侵入、小字号、高对比度与越界裁切，触发违规即反馈给视觉编码模型自动局部修复。
