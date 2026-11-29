# Doc2Lecture

**文档进，教学视频出** —— 基于确定性 DAG 状态机、结构化产物契约与零端口本地音视频引擎的 AI 教学视频生产引擎（Python + `uv` + React/TSX Web 工坊）。

## 核心特性

- **零端口本地进程内架构**：无需启动任何后台微服务或管理端口；GPU 语音与对齐模型（Qwen3-TTS / Qwen3-ASR / Qwen3-ForcedAligner）按需加载并在 Stage 3 完成后自动卸载释放显存，Playwright 无头 Chrome 在 Stage 4 完成后自动关闭。
- **全自动直出 / 半自动步进 + 运行中途热切换**：
  - **全自动直出（`auto`）**：支持从文档导入或单课工坊一键连续完成 Stage 1 → 自动放行 → Stage 2 → Stage 3A/3B → Stage 4 成片 MP4。
  - **半自动步进（`semi_auto`）**：严格在每个 Stage 完成后暂停，支持人工编辑讲稿/分镜/单段重配音/单镜重绘，随时可切到全自动继续推进。
- **双模型独立接口与 API Key**：支持为**「写稿与规划模型」（Stage 1~3）**与**「视觉画面与动效代码模型」（Stage 4）**分别配置不同厂商的 Base URL、模型 ID 与独立 API Key（密钥仅保存在本地 `.env`，支持在 Web UI 界面直接填写与测试连通性）。
- **护眼浅色白板风格 + 开源字体 + 无底框自适应字幕**：默认采用暖米白纸质白板风格（`#FAF8F5`）与 SIL OFL 1.1 开源字体（`Noto Sans SC` + `Inter` + `JetBrains Mono`），字幕采用无底框主题色自适应烧录（浅色白板配深炭灰墨色，深色画布自动切浅色字），观感干净无版权风险。
- **本地 GPU 批量配音 + 硬件编码加速**：Qwen3-TTS 支持长段落句级切分 + GPU Batch 批量推理（显存不足自动降批回退），Stage 4 支持可调多路并发生成，FFmpeg 自动探测启用 NVIDIA `h264_nvenc` 硬件编码（不可用时自动无缝回退 `libx264`）。
- **Fast / Pro 双分镜模式**：支持 `fast` 极速静态白板 SVG 与 `pro` 动态演示模式（确定性 HTML `window.renderAt` 帧序列 + 本地 `workbuddy` Remotion CLI）。

---

## 新环境首次部署与模型下载指南

### 1. 基础环境要求

- **Python 3.12** 与 [`uv`](https://docs.astral.sh/uv/) 包管理器
- **NVIDIA GPU + CUDA**（推荐 8GB+ 显存，用于本地 Qwen3-TTS / ASR / ForcedAligner 与 NVENC 硬件编码；无 GPU 时自动回退 CPU）
- **FFmpeg & FFprobe**（需含 `libass` 支持，加入 `PATH` 或在 `.env` 指定 `FFMPEG_PATH` / `FFPROBE_PATH`）
- **本机 Chrome / Edge 浏览器**（Playwright 离线渲染与 DOM 防穿模审计复用本机浏览器）
- **Node.js 20+**（Pro 模式 Remotion 动效与前端开发需要）

### 2. 安装依赖与下载本地模型

> **关于「环境体检」是否会自动下载模型**：
> 默认的 `环境体检`（Web UI 与 `d2l check-env`）**只做只读检测、不会擅自下载数 GB 权重**；当检测到 `models/` 缺失权重时，支持以下任意一种方式一键补齐（从 ModelScope 下载约 5GB 的 Qwen3-TTS / ASR / ForcedAligner 权重到仓库内 `models/` 目录）：
> - **方式 A（Web UI 一键下载）**：启动 `uv run d2l ui` 后，在「课程项目」底部运行时状态栏或「画面与声音偏好」页面点击 **「一键下载缺失模型」** 按钮。
> - **方式 B（CLI 一键体检并下载）**：`uv run d2l check-env --download-models`
> - **方式 C（独立下载脚本）**：`uv run python scripts/download_models.py`

```powershell
# 1. 安装 Python 依赖（含本地 Qwen3-TTS / ASR / FastAPI / Playwright）
uv sync --extra dev

# 2. 准备环境变量（也可跳过手改，稍后直接在 Web UI「画面与声音偏好」填写 API Key 自动写入 .env）
Copy-Item .env.example .env

# 3. 首次在新环境下载本地 Qwen3 语音与对齐模型（约 5GB，自动保存到 models/）
uv run python scripts/download_models.py

# 4. 体检全部本地依赖与 LLM 连通性（加 --download-models 可顺带补齐缺失模型）
uv run d2l check-env
```

---

## 快速开始

### 方式一：单进程本地 Web 课程工坊（推荐）

```powershell
uv run d2l ui
# 浏览器自动打开 http://127.0.0.1:8765
# 1. 进入「画面与声音偏好」填写写稿模型 / 视觉模型的 Base URL、模型 ID 与 API Key 并测试连通性
# 2. 在「课程项目」拖入多份 PDF（支持独立页码切片）或 .txt/.md，选择全自动或半自动即可开始出片
```

如需二次开发前端 TSX（React + TypeScript + Vite，位于 `frontend/` 目录）：

```powershell
npm --prefix frontend install
npm --prefix frontend run dev     # 开发热更新（代理 /api 与 /fonts 到 127.0.0.1:8765）
npm --prefix frontend run build   # 编译静态产物到 src/doc2lecture/server/static/
```

### 方式二：纯命令行（CLI）

```powershell
# 1. 初始化项目（支持多个 PDF 切片 + .txt / .md 纯文本组合导入）
uv run d2l init react_demo --source path\to\book.pdf:21-25 --source path\to\notes.md

# 2. 阶段 1：知识提取与课程规划
uv run d2l stage1 react_demo

# 3. 人工确认课程规划闸门
uv run d2l approve react_demo --lessons L001

# 4. 一键跑通单课（Stage 2 讲稿 -> Stage 3 本地配音对齐与分镜 -> Stage 4 渲染合成与质检）
uv run d2l run-lesson react_demo --lesson L001 --mode fast

# 5. 查看全链路执行状态与成片路径
uv run d2l status react_demo
```

---

## 详细文档

- 流水线与状态闸门架构契约：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 零端口本地音视频引擎与模型配置说明：[docs/MEDIA_SERVICES.md](docs/MEDIA_SERVICES.md)
