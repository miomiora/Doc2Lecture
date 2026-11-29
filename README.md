# Doc2Lecture

**文档进，教学视频出** —— 基于确定性 DAG 状态机、结构化产物契约与零端口本地音视频引擎的 AI 教学视频生产引擎（Python + `uv`）。

## 核心特性

- **零端口本地进程内架构**：无需启动任何后台微服务或管理端口，一条 CLI 命令直接完成全链路生产；GPU 语音模型（Qwen3-TTS / Qwen3-ASR / Qwen3-ForcedAligner）按需加载并在 Stage 3 完成后自动卸载释放显存，Playwright 无头 Chrome 在 Stage 4 完成后自动关闭。
- **确定性 DAG 编排与质量闸门**：通过代码级 DAG 状态机、输入 SHA256 幂等缓存与多层硬闸门（覆盖率实算、DAG 无环检测、开源字体与离线安全校验、浏览器 DOM 布局防穿模检测、毫秒时间轴零漂移校验）严格管控全链路生产。
- **护眼浅色白板风格 + 开源字体 + 无底框自适应字幕**：默认采用暖米白纸质白板风格（`#FAF8F5`）与 SIL OFL 1.1 开源字体（`Noto Sans SC` + `Inter` + `JetBrains Mono`），字幕采用无底框主题色自适应烧录（浅色白板配深炭灰墨色，深色画布自动切浅色字），观感干净无版权风险。
- **先音后画（Audio-First）**：讲稿定稿后立即在本地完成配音、响度标准化与 GPU 逐词强制对齐，再切分镜头并由算法零误差编译 `timeline.json` 与 `lesson.srt`。
- **Fast / Pro 双分镜模式开关**：默认启用 `fast`（静态 SVG 高可靠出片），支持切换 `pro` 动态模式（确定性 HTML `window.renderAt` 帧序列 + 直接调用本地 `workbuddy` Remotion CLI）。
- **大体积 PDF 极速切片试产**：支持 `d2l slice-pdf` 或 `d2l init --start-page/--end-page` 按页码区间无损提取小块 PDF（自动重映射目录书签），几分钟即可低成本跑通端到端试生产。

## 快速开始

```powershell
# 1. 安装依赖并准备环境变量（支持 DeepSeek 等任意 OpenAI 兼容接口）
uv sync --extra dev
Copy-Item .env.example .env

# 2. 启动单进程本地 Web 课程工坊（推荐：支持多 PDF / 纯文本拖入、每阶段审核/手改、全自动/半自动步进）
uv run d2l ui

# 如需开发前端 TSX（React + TypeScript + Vite，位于 frontend/ 目录）：
# npm --prefix frontend run dev     # 开发热更新（代理 /api 与 /fonts 到 127.0.0.1:8765）
# npm --prefix frontend run build   # 编译静态产物到 src/doc2lecture/server/static/

# 3. 或者使用纯命令行：一键体检本地运行环境（LLM / FFmpeg / Chrome / 开源字体 / Qwen3 权重 / Remotion）
uv run d2l check-env

# 4. 初始化项目（支持多个 PDF 切片 + .txt / .md 纯文本组合导入）
uv run d2l init react_demo --source path\to\book.pdf:21-25 --source path\to\notes.md

# 5. 阶段 1：知识提取与课程规划
uv run d2l stage1 react_demo

# 6. 人工确认课程规划闸门
uv run d2l approve react_demo --lessons L001

# 7. 一键跑通单课（Stage 2 讲稿 -> Stage 3 本地配音对齐与分镜 -> Stage 4 渲染合成与质检）
uv run d2l run-lesson react_demo --lesson L001 --mode fast

# 8. 查看全链路执行状态与成片路径
uv run d2l status react_demo
```

详细文档：
- 流水线与状态闸门架构契约：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 本地音视频引擎与模型配置说明：[docs/MEDIA_SERVICES.md](docs/MEDIA_SERVICES.md)
