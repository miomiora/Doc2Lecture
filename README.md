# Doc2Lecture

> **文档进，教学视频出** —— 基于确定性 DAG 状态机、先音后画（Audio-First）时间轴编译与零端口本地音视频引擎的开源 AI 教学视频生产工坊。

Doc2Lecture 将整本技术电子书（PDF 切片）、Markdown 讲义或纯文本笔记，自动转化为**逻辑严密、音画毫秒级对齐、护眼白板风格、无版权风险**的 1080p 课程教学视频。内置单进程本地 Web 工坊（React + TypeScript + FastAPI）与完整 CLI，支持**全自动无人值守直出**与**半自动逐阶段人工精修**随时切换。

---

## 效果与界面预览

### 1080p 实拍成片画面（护眼暖白板 + 开源字体 + 无底框自适应字幕）

| 开放任务动效分镜（Remotion + 无底框深炭灰字幕） | 数据对比与追踪图示（HTML 动效 + 无底框字幕） |
| :---: | :---: |
| ![1080p 成片样例 1](docs/screenshots/demo_slide_01.png) | ![1080p 成片样例 2](docs/screenshots/demo_slide_02.png) |

### 单进程本地 Web 课程工坊（`uv run d2l ui`）

| 1. 多资料导入篮与项目看板（支持多 PDF 切片 + 纯文本） | 2. Stage 1 · 课程大纲规划、A0~A4 产物与独立审计 |
| :---: | :---: |
| ![课程项目看板](docs/screenshots/ui_01_projects.png) | ![Stage 1 课程大纲审批](docs/screenshots/ui_02_curriculum.png) |

| 3. Stage 4 · 单课成片预览、单镜手改源码与 AI 重绘 | 4. 护眼白板主题、本地 Qwen3-TTS 音色与双模型设置 |
| :---: | :---: |
| ![单课生产工坊 Stage 4](docs/screenshots/ui_03_studio_stage4.png) | ![画面与声音偏好设置](docs/screenshots/ui_04_settings.png) |

---

## 核心特性

### 1. 确定性 4 阶段流水线（代码强控，非黑盒 Agent）
- **Stage 1 · 知识提取与课程大纲（A0~A4）**：支持多份 PDF（每份可独立设置起止页码切片）+ `.txt` / `.md` + 粘贴文本合并解析 → 全书章节识别 → 逐章知识点抽取与规范化 → 前置依赖 DAG 建图与课程大纲规划 → 独立教学审计（支持逐条采纳定向修订与一键全部修订 + 复审）。
- **Stage 2 · 讲稿撰写与双审**：确定性拼装目标知识点、前置依赖与原书页原文 → 撰写结构化口播逐字稿 → 技术准确性与教学表达并行双审（支持手动逐段编辑与 AI 局部修订）。
- **Stage 3 · 先音后画（Audio-First）配音对齐与分镜**：
  - **Stage 3A（支持本地 GPU / 线上云端自由切换的配音与对齐）**：
    - **本地模式（默认）**：调用本地 `Qwen3-TTS-12Hz-1.7B-CustomVoice`（长段句级切分 + GPU Batch 加速 + 显存防爆降批）与 `Qwen3-ASR-0.6B` / `Qwen3-ForcedAligner-0.6B` 逐词毫秒对齐，跑完自动释放显存；
    - **线上免显存模式**：本地无 GPU 或显存不足时，可在 Web UI「画面与声音偏好」或 `.env` 中一键切换 TTS（支持 **OpenAI 兼容 `/audio/speech`** 如 OpenAI / 硅基流动 SiliconFlow / OneAPI、**阿里云百炼 `qwen3-tts-flash`**、**MiniMax `t2a_v2`**）与 ASR（支持 **OpenAI 兼容 `/audio/transcriptions`** 如 Whisper / Groq / SenseVoice、**阿里云百炼 `qwen3-asr-flash`**，或直接 **关闭 ASR** 零额外费用按段落精确时间轴切分字幕），无需下载本地 5GB 模型权重；
    - 无论本地还是线上语音，均统一经过 FFmpeg `-16 LUFS` 响度归一与 48kHz PCM 采样级精确拼接，并支持 `pronunciation_dict.json` 发音纠偏与 Stage 3A **单段纠偏重配音**。
  - **Stage 3B（Fast / Pro 双模式分镜与零漂移编译）**：基于真实语速与词级时间锚点规划镜头，由确定性 `TimelineCompiler` 编译零累积误差 `timeline.json` 与 `lesson.srt`。
- **Stage 4 · 隔离渲染、防穿模质检与合片交付**：
  - 按 `asset_manifest.json` 并发隔离生成每个镜头的视觉代码（`svg` / `html_anim` / `remotion_motion`），渲染期自动拦截视觉页面内的全部外网请求（CDN、外链资源等），保证生成的画面资产 100% 离线自包含；
  - 内置 Playwright 浏览器 **DOM 6 项防穿模几何审计**（文字溢出、卡片碰撞、线条穿字、字幕安全区侵入等）+ 可选多模态 Vision QA，违规自动局部自修复；
  - FFmpeg 自动探测启用 NVIDIA `h264_nvenc` 硬件编码（不可用自动回退 `libx264`），输出 1080p30 MP4 及首/中/尾关键帧质检报告；支持在 Web 工坊中查看/编辑单镜源码、AI 单镜重绘并增量合片。

### 2. 全自动直出 / 半自动步进 + 随时热切换 + 一键 Fast 升级 Pro
- **全自动直出（`auto`）**：从文档导入或任意单课进度一键直达 MP4 成片；英文术语轻微 ASR 拼写差异自动记录日志并放行，不中断流水线。
- **半自动步进（`semi_auto`）**：严格在 Stage 1 / Stage 2 / Stage 3A / Stage 3B 每个闸门暂停供审校精修；**任务运行中途也可随时切换全自动/半自动**，当前 Stage 结束后实时生效。
- **0 秒复用配音一键 Fast ↔ Pro 切换**：先用 Fast 静态白板快速审课出片，满意后在 Stage 4 点「复用配音 → 升级 Pro 动效重出」，0 秒复用 Stage 2 讲稿与 Stage 3A 全部配音和对齐缓存，仅重跑 Pro 动效分镜与视觉渲染。

### 3. 零端口本地进程内架构 & 双模型独立 API Key
- **零端口直调**：无需启动或维护任何后台音视频微服务端口；GPU 模型用完即卸载释放显存，Playwright 无头 Chrome 任务结束后自动关闭。
- **云端 / 本地自由混编架构**：课程规划、讲稿撰写与视觉代码生成默认调用外部 OpenAI 兼容 LLM API（也支持 Ollama / vLLM 等本地服务）；支持为 **「写稿与课程规划模型」（Stage 1~3）** 与 **「视觉画面与动效代码模型」（Stage 4）** 分别配置不同厂商接口与独立 API Key。**语音合成（TTS）与校核对齐（ASR）支持本地 Qwen3 GPU 与线上云端 API（OpenAI 兼容 / 阿里云百炼 / MiniMax / 关闭 ASR）按需切换**（所有密钥均仅保存在本地 `.env`，绝不写入 YAML 配置文件）。浏览器渲染与 FFmpeg 合片始终在本地执行（无 NVIDIA 显卡自动回退 CPU `libx264`）。
- **护眼浅色白板 + 100% 开源字体 + 无底框自适应字幕**：内置暖米白（`#FAF8F5`）/ 冷白（`#F8FAFC`）/ 柔绿（`#F2F6F3`）护眼白板预设与 SIL OFL 开源字体（`Noto Sans SC` + 静态 Medium 字幕专版 + `Inter` + `JetBrains Mono`），字幕彻底去除黑底框（`BorderStyle=1`），按画布亮度自动适配深/浅墨色。

---

## 整体流程

```text
多份 PDF(支持页码切片) / Markdown / 纯文本
        │
        ▼
[Stage 1] A0 文档解析 → A1 章节结构 → A2 逐章知识点 → A3 课程大纲 & DAG → A4 独立审计与定向修订
        │  (半自动人工审批放行 / 全自动直通)
        ▼
[Stage 2] 教学资料包拼装 → 口播逐字稿撰写 → 技术/教学并行双审 (支持手改 & AI 局部修订)
        │
        ▼
[Stage 3] 3A 本地 GPU Batch Qwen3-TTS 配音 + Qwen3-ASR 校核 + 逐词强制对齐 (Audio-First)
          → 3B Fast(SVG) / Pro(HTML 动效 + Remotion 动效) 分镜 → 零漂移时间轴 & SRT 编译
        │
        ▼
[Stage 4] 并发资产生成 + Playwright DOM 6项防穿模质检 → FFmpeg(NVENC/x264) 无底框自适应字幕合片 → QA 抽帧交付
```

---

## 新环境首次部署与模型下载指南

### 1. 基础环境要求

- **Python 3.12** 与 [`uv`](https://docs.astral.sh/uv/) 包管理器
- **NVIDIA GPU + CUDA（可选）**：仅在使用**本地** Qwen3-TTS / ASR / ForcedAligner 或 NVENC 硬件编码时建议 8GB+ 显存；**无独显/显存不足可直接切换为线上 TTS/ASR（或关闭 ASR）+ CPU `libx264` 压片，无需下载本地语音模型**
- **FFmpeg & FFprobe**（需含 `libass` 支持，加入 `PATH` 或在 `.env` 指定 `FFMPEG_PATH` / `FFPROBE_PATH`）
- **本机 Chrome / Edge 浏览器**（Playwright 渲染与 DOM 防穿模审计直接复用本机浏览器）
- **Node.js 20+**（Pro 模式 Remotion 动效渲染与前端二次开发需要）

### 2. 安装依赖与下载本地语音/对齐模型

> **提示**：Web UI 和 `d2l check-env` 默认只做只读体检、不会擅自下载数 GB 模型；首次部署新环境检测到 `models/` 缺失权重时，可通过以下任意方式从 ModelScope 一键下载（约 5GB）：
> - **方式 A（Web UI 一键下载）**：启动 `uv run d2l ui` 后，在「课程项目」底部状态栏或「画面与声音偏好」页面点击 **「一键下载缺失模型」**。
> - **方式 B（CLI 体检并下载）**：`uv run d2l check-env --download-models`
> - **方式 C（独立脚本下载）**：`uv run python scripts/download_models.py`

```powershell
# 1. 克隆仓库并安装 Python 依赖
git clone https://github.com/miomiora/Doc2Lecture.git
cd Doc2Lecture
uv sync --extra dev

# 2. 准备环境变量（也可跳过，稍后直接在 Web UI「画面与声音偏好」中填写并自动写入 .env）
Copy-Item .env.example .env

# 3. 下载本地 Qwen3-TTS / Qwen3-ASR / Qwen3-ForcedAligner 权重到 models/（若全部使用线上 TTS/ASR 可跳过）
uv run python scripts/download_models.py

# 4. 体检并一键补齐缺失的基础运行组件（FFmpeg / 浏览器 / 开源字体 / Pro 模式原生 Remotion 依赖）
uv run d2l check-env --install-runtime
# 也可手动安装 Pro 模式原生 Remotion 引擎依赖：
# npm --prefix src/motion_render install --omit=dev
```

---

## 快速开始

### 方式一：本地 Web 课程工坊（推荐）

```powershell
uv run d2l ui
# 浏览器自动打开 http://127.0.0.1:8765
```

1. 打开左侧 **「画面与声音偏好」**，分别填写写稿模型与视觉代码模型的 Base URL、模型 ID 与 API Key，点击「测试连通性」验证通过；
2. 打开 **「课程项目」**，拖入多份 PDF（可对每份 PDF 单独指定页码切片）或 `.txt`/`.md` 资料，选择 **全自动直出** 或 **半自动步进** 与 **Fast / Pro** 模式即可开始生产。

如需修改或二次开发前端（React + TypeScript + Vite，源码位于 `frontend/`）：

```powershell
npm --prefix frontend install
npm --prefix frontend run dev     # 开发热更新（自动代理 /api 与 /fonts 到 127.0.0.1:8765）
npm --prefix frontend run build   # 编译静态资源到 src/doc2lecture/server/static/
```

### 方式二：命令行（CLI）

```powershell
# 1. 初始化项目（支持多个 PDF 切片 + .txt / .md 纯文本组合导入）
uv run d2l init react_demo --source path\to\book.pdf:21-25 --source path\to\notes.md

# 2. 阶段 1：知识提取与课程大纲规划
uv run d2l stage1 react_demo

# 3. 人工确认课程规划闸门
uv run d2l approve react_demo --lessons L001

# 4. 一键生产单课（Stage 2 讲稿 -> Stage 3 本地配音对齐与分镜 -> Stage 4 渲染合片与质检）
uv run d2l run-lesson react_demo --lesson L001 --mode pro

# 5. 查看全链路执行状态与成片路径
uv run d2l status react_demo
```

---

## 致谢（Acknowledgements）

- **原生 Remotion 交互动效引擎与历史致谢**：Pro 模式的复杂交互式教学动效现基于官方 [Remotion](https://www.remotion.dev/) SDK（`@remotion/bundler`、`@remotion/renderer`、`@remotion/paths`、`@remotion/layout-utils`，遵循 Remotion License，个人及 ≤3 人团队免费商用，≥4 人企业商用请参见 Remotion 官方授权条款）与 Doc2Lecture 自研 `d2l-kit` 八大交互教学动效组件库原生构建，内置共享打包缓存与渲染前 DOM 6 项防碰撞审计。项目早期版本的 Remotion 动效工程思路曾受开源项目 **[fourzkw/dsh-drawai](https://github.com/fourzkw/dsh-drawai)**（MIT License）启发，现已全面重构去耦并移除其 vendored 源码，仍谨向原作者表示诚挚感谢！
- **本地语音合成与词级对齐**：基于通义千问开源模型 [Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS)、[Qwen3-ASR 与 Qwen3-ForcedAligner](https://github.com/QwenLM/Qwen3-ASR)。
- **开源字体**：全链路画面排版与无底框字幕采用 SIL Open Font License 1.1 开源字体 `Noto Sans SC`、`Inter` 与 `JetBrains Mono`。

---

## 详细技术文档

- 全链路架构、状态机与产物契约：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 零端口本地音视频引擎、模型权重与字幕规范：[docs/MEDIA_SERVICES.md](docs/MEDIA_SERVICES.md)
