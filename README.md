# Doc2Lecture

**文档进，教学视频出** —— 基于确定性 DAG 状态机、结构化产物契约与本地 GPU 音视频微服务链的 AI 教学视频生产引擎（Python + `uv`）。

## 核心特性

- **确定性 DAG 编排与质量闸门**：通过代码级 DAG 状态机、输入 SHA256 幂等缓存与多层硬闸门（覆盖率实算、DAG 无环检测、SVG 离线安全与 XML 校验、毫秒时间轴零漂移校验）严格管控全链路生产。
- **内建 7 个本地音视频微服务**：仓库原生集成 `8016`（Qwen3-TTS GPU）、`8012`（Qwen3-ASR + ForcedAligner GPU）、`8020`（音频处理）、`8021`（FFmpeg 合成与 1080p Noto Sans SC 开源字体 44px ASS 字幕）、`8022`（客观媒体质检与首中尾抽帧）、`8023`（常驻 Chrome 离线渲染池与布局防穿模审计）与 `8024`（Remotion 动效渲染），运行数据统一收敛至本地 `services_data/`。
- **先音后画（Audio-First）**：讲稿定稿后立即调用 `8020` 获取真实毫秒级时长与 GPU 逐词强制对齐时间戳，再切分镜头并由算法零误差编译 `timeline.json` 与 `lesson.srt`。
- **Fast / Pro 双分镜模式开关**：默认启用 `fast`（静态/SVG 高可靠出片），并预留 `pro` 动态模式扩展口（`8023` HTML `window.renderAt` 帧序列与 `8024` Remotion 动效渲染锁）。
- **大体积 PDF 极速切片试产**：支持 `d2l slice-pdf` 或 `d2l init --start-page/--end-page` 按页码区间无损提取小块 PDF（自动重映射目录书签），几分钟即可低成本跑通端到端试生产。

## 快速开始

```powershell
# 1. 安装依赖并准备环境变量（支持 DeepSeek 等任意 OpenAI 兼容接口）
uv sync --extra dev
Copy-Item .env.example .env

# 2. 一键启动 Fast 模式所需的本地 6 个音视频微服务（8016/8012/8020~8023）并探活
uv run d2l services start --only tts,asr,audio,video,qa,render
uv run d2l check-env

# 3. 初始化项目（支持直接用 --start-page / --end-page 截取大 PDF 的指定小节试产）
uv run d2l init react_demo --pdf path\to\book.pdf --start-page 21 --end-page 25

# 4. 阶段 1：知识提取与课程规划
uv run d2l stage1 react_demo

# 5. 人工确认课程规划闸门
uv run d2l approve react_demo --lessons L001

# 6. 一键跑通单课（Stage 2 讲稿 -> Stage 3 配音对齐与分镜 -> Stage 4 SVG渲染合成与质检）
uv run d2l run-lesson react_demo --lesson L001 --mode fast

# 7. 查看全链路执行状态与成片路径
uv run d2l status react_demo
```

详细文档：
- 流水线与状态闸门架构契约：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 本地 7 个音视频微服务部署与接口说明：[docs/MEDIA_SERVICES.md](docs/MEDIA_SERVICES.md)
