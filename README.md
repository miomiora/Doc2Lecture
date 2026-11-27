# Doc2Lecture

**文档进，教学视频出** —— 基于确定性 DAG 状态机与结构化产物契约的 AI 教学视频生产引擎（Python + `uv`）。

## 核心特性

- **去对话化确定性编排**：用代码级 DAG 状态机、输入 SHA256 幂等缓存与硬闸门（覆盖率实算、DAG 无环检测、SVG 离线安全与 XML 校验、毫秒时间轴零漂移校验）替代原 4 个对话型 Agent Team Leader。
- **先音后画（Audio-First）**：讲稿定稿后立即调用 `8020` 配音与词级对齐服务获取真实毫秒级时长，再生成分镜并由算法零误差编译 `timeline.json` 与 `lesson.srt`。
- **Fast / Pro 双分镜模式开关**：默认启用 `fast`（静态/SVG 高可靠出片），并预留 `pro` 动态模式扩展口（`8023` HTML `window.renderAt` 帧序列与 `8024` Remotion 动效渲染锁）。
- **OpenAI 兼容接口即插即用**：支持任意 OpenAI 兼容模型服务（OpenAI / DeepSeek / Qwen / OneAPI / vLLM），内置结构化 JSON 提取与校验错误自修复重试。

## 快速开始

```powershell
# 1. 安装依赖
uv sync --extra dev

# 2. 配置环境变量（复制 .env.example 为 .env 并填入 API Key）
Copy-Item .env.example .env

# 3. 一键启动本地音视频微服务链（8016/8012/8020~8024，无需 Hub）并探活
uv run d2l services start
uv run d2l check-env

# 4. 初始化课程项目并解析 PDF
uv run d2l init demo_course --pdf path\to\book.pdf

# 5. 执行阶段 1：知识提取与课程规划（支持 --chapters 仅试跑指定章节）
uv run d2l stage1 demo_course --chapters CH-001

# 6. 人工确认课程规划闸门
uv run d2l approve demo_course --lessons L001

# 7. 一键跑通单课（Stage 2 讲稿 -> Stage 3 配音对齐与分镜 -> Stage 4 SVG渲染合成与质检）
uv run d2l run-lesson demo_course --lesson L001 --mode fast
```

架构契约详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，本地音视频微服务链部署与运维详见 [docs/MEDIA_SERVICES.md](docs/MEDIA_SERVICES.md)。
