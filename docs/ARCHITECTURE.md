# Doc2Lecture 确定性教学视频生产架构规范

## 1. 设计目标与核心原则

**Doc2Lecture** 采用**代码强控的确定性有向无环图（DAG）流水线**，实现「PDF 文档进 → 教学视频出」的端到端自动化生产：

1. **控制流 100% 确定**：阶段推进、依赖检查、失败路由、循环次数上限、断点续跑（基于输入 SHA256）全部由 Python 编排器执行，LLM 无权自评放行。
2. **确定性编排与无状态认知节点解耦**：
   - 流程编排与状态流转由 `PipelineEngine` 状态机统一驱动。
   - 资料拼装、音视频调用、时间轴与字幕编译由确定性模块（`MaterialBuilder`、`MediaServiceGateway`、`TimelineCompiler`）执行。
   - 视觉分镜由单职责 `StoryboardDesigner` 负责（支持 `fast` 静态/SVG 模式与 `pro` 动态模式可插拔切换）。
3. **内置 7 个本地音视频微服务底座**：仓库内建 `8016`（Qwen3-TTS GPU）、`8012`（Qwen3-ASR + Qwen3-ForcedAligner GPU）、`8020`（音频流水线）、`8021`（FFmpeg 合成与 ASS 字幕）、`8022`（客观质检与首中尾抽帧）、`8023`（常驻 Chrome 离线渲染池）与 `8024`（Remotion 动效引擎），所有运行数据统一收敛至仓库内 `services_data/`，均基于相对路径自动解析（详见 [MEDIA_SERVICES.md](MEDIA_SERVICES.md)）。
4. **先音后画（Audio-First）**：讲稿定稿后立即调用 `8020 /audio/pipeline`（底层联动 `8016` 语音合成与 `8012` GPU 逐词强制对齐）获取真实毫秒级段落时长与逐词对齐时间戳，再据此切分镜头、编译 `timeline.json` 与 `lesson.srt`，彻底消除预估时长导致的音画错位与动效循环跳帧。
5. **单资产隔离渲染闭环**：按 `asset_manifest.json` 逐个 `asset_id` 独立生成 SVG（及 Pro 模式下的 HTML `renderAt` / `8024` Remotion `scene.tsx`），逐个调用 `8023` 渲染校验（拦截全部外网请求确保 100% 离线自包含）、局部自修复，互不污染上下文。

---

## 2. 本地音视频微服务拓扑

| 服务标识 | 代码目录 | 端口 | 核心职责 |
| :--- | :--- | :--- | :--- |
| `local-tts` | `src/tts_service` | `8016` | 本地 GPU `Qwen3-TTS-12Hz-1.7B-CustomVoice` 语音合成，支持 `teacher_01` 等讲师音色与 `configs/pronunciation_dict.json` 发音替换 |
| `local-asr` | `src/asr_service` | `8012` | 本地 GPU `Qwen3-ASR-0.6B` 转写复核 + `Qwen3-ForcedAligner-0.6B` 逐词毫秒强制对齐 |
| `media-audio` | `src/audio_processing` | `8020` | `POST /audio/pipeline`：分段 TTS → -16 LUFS 响度归一 → 48kHz PCM 采样级精确拼接 → 音频质检 → ASR 术语核对 → 课程绝对时间逐词对齐 |
| `media-video` | `src/video_production` | `8021` | `POST /video/compose`：时间轴硬校验、零漂移 `xfade` 转场合成、`PlayRes 1920x1080` 雅黑 52px ASS 字幕烧录或软字幕封装 |
| `media-qa` | `src/media_qa` | `8022` | `POST /media/validate` & `/media/extract-frames`：流规格与全量解码校验、静帧/静音/削波检测、镜头首/中/尾与定间隔关键帧抽取 |
| `media-render` | `src/visual_render` | `8023` | `POST /render/svg` / `html` / `frames`：Playwright 本机 Chrome 常驻池渲染 1080p PNG，`window.renderAt(seconds)` 确定性帧序列，外网请求零容忍拦截 |
| `media-motion` | `src/motion_render` | `8024` | Pro 模式动效扩展服务（Remotion `workbuddy` 单任务串行建工程、预览拼图、帧检与 MP4 渲染） |

---

## 3. 全链路阶段与产物契约

### 仓库与项目目录规范

```text
Doc2Lecture/
├── configs/                             # 全局配置、深色科技视觉规范、技术术语发音词典
├── models/                              # 本地 Qwen3-TTS / ASR / ForcedAligner 权重
├── services_data/                       # 8020~8024 微服务运行沙箱数据目录
├── logs/                                # 微服务进程日志与 PID 管理文件
└── projects/<project_id>/               # 课程生产项目目录（全套可追溯结构化产物）
    ├── config.yaml                      # 项目级快照配置
    ├── project_status.json              # 全局确定性状态机（唯一推进依据）
    ├── source/
    │   ├── original_book.pdf            # 原始或按页区间裁切后的测试 PDF
    │   └── parsed_pages.json            # 确定性解析的逐页文本、字数与异常页标记
    ├── stage1_curriculum/
    │   ├── book_structure.json          # A1: 全书章节与页码区间
    │   ├── chapters/
    │   │   └── CH-001_knowledge.json    # A2: 单章知识点（KP-CHxxx-xxx）
    │   ├── knowledge_master.json        # A3: 去重归并后的全书知识主表
    │   ├── knowledge_dependency.json    # A3: 知识点前置依赖 DAG（程序验无环）
    │   ├── curriculum_plan.json         # A3: 模块 -> 教学章 -> 课时规划
    │   ├── curriculum_outline.md        # A3: 人类可读课程大纲
    │   ├── coverage_report.json         # A4: 程序实算的 Core/Important 覆盖率
    │   └── curriculum_audit.json        # A4: 独立质量审计与修复记录
    └── lessons/
        └── L001/
            ├── lesson_status.json       # 单课任务级状态与输入 Hash 缓存
            ├── stage2_script/
            │   ├── lesson_spec.json     # [Code 派生] 当前课时教学规格（含前后课衔接上下文）
            │   ├── related_knowledge.json
            │   ├── material_pack.json   # [Code 拼装] KP + 依赖 + 原书对应页原文
            │   ├── script_final.json    # 定稿结构化口播讲稿（P-001 统一段落 ID）
            │   └── script_final.md      # 定稿可读讲稿
            ├── stage3_audio_storyboard/
            │   ├── narration.wav        # [8020] 48kHz 采样级拼接完整配音
            │   ├── audio_manifest.json  # [8020] 真实毫秒时长与段落起止
            │   ├── alignment/           # [8020/8012] P-xxx_alignment.json 逐词绝对时间戳
            │   ├── transcript_verify.json
            │   ├── storyboard.json      # [Fast/Pro] 绑定真实音频区间的分镜方案
            │   ├── storyboard.md
            │   ├── asset_manifest.json  # 待生成视觉资产清单
            │   ├── timeline.json        # [Code 编译] 零累积误差毫秒时间轴
            │   ├── lesson.srt           # [Code 编译] 精确对齐字幕
            │   └── timeline_validation.json
            └── stage4_production/
                ├── assets/              # 生成的 SVG 源码与 8023 渲染后的 1080p PNG
                ├── production_assets.json
                └── delivery/
                    ├── lesson.mp4       # [8021] 最终合成教学视频
                    ├── lesson.srt       # 交付字幕
                    ├── lesson_report.json
                    ├── media_qa_report.json
                    ├── frames/          # [8022] 镜头首/中/尾关键帧截图 + frames.json
                    ├── production_manifest.json
                    └── production_report.md
```

---

## 4. 时间轴毫秒编译不变量（TimelineCompiler）

设一节课共有 $N$ 个有序镜头 $S_0, S_1, \dots, S_{N-1}$，每个镜头关联一个连续的真实音频时间区间 $[A_i^{\text{start}}, A_i^{\text{end}}]$（首镜头 $A_0^{\text{start}} = 0$，相邻镜头无缝衔接 $A_{i+1}^{\text{start}} = A_i^{\text{end}}$，段落间 `gap_after_ms` 归入前一段尾部留白）：

- 若镜头 $i$（$i < N-1$）声明转场 `transition_out = {type, duration_ms: T_i}`：
  - 当 `type == "cut"` 时强制 $T_i = 0$；非 `cut` 转场要求 $0 < T_i \le \min(1000, \frac{1}{3}(A_i^{\text{end}} - A_i^{\text{start}}), \frac{1}{3}(A_{i+1}^{\text{end}} - A_{i+1}^{\text{start}}))$。
  - 镜头 $i$ 的时间轴起点：`start_ms` $= A_i^{\text{start}}$
  - 镜头 $i$ 的视觉持续时长：`duration_ms` $= (A_{i+1}^{\text{start}} - A_i^{\text{start}}) + T_i$
- 末尾镜头 $N-1$ 无转场：`start_ms` $= A_{N-1}^{\text{start}}$，`duration_ms` $= A_{N-1}^{\text{end}} - A_{N-1}^{\text{start}}$。

由此严格满足 `8021` 视频合成服务的两条硬约束：
1. 相邻镜头关系恒为 `next.start_ms == prev.start_ms + prev.duration_ms - prev.transition_out.duration_ms`（零空档，重叠恰好等于转场时长）。
2. FFmpeg `xfade` 叠加全部转场后的成片总时长恒等于 $\sum \text{duration\_ms} - \sum T_i = A_{N-1}^{\text{end}}$，**跨任意多镜头零音画漂移**。

---

## 5. Fast 模式与 Pro 动态模式扩展口（`StoryboardStrategy`）

通过配置项 `pipeline.storyboard_mode: "fast" | "pro"` 或命令行 `--mode fast|pro` 控制：

- **`fast` 模式（当前默认完整实现）**：
  - `FastSvgStoryboardStrategy`：结合真实音频时长与 `8012` 词级时间戳，若单段配音超过阈值（默认 24 秒）则按句子边界拆分为多个连续 SVG 教学镜头，生成结构化 `storyboard.json` 与 `asset_manifest.json`（`asset_type="svg"`）。
  - 单资产隔离 SVG 生成：逐个调用 LLM 生成符合 `course_style_guide.json` 的 1920×1080 标准 SVG，先过本地 XML 语法、`viewBox`、外部链接零引用静态闸门，再调 `8023 /render/svg` 渲染 PNG，失败自动带报错信息局部自修复。
- **`pro` 模式（已预留标准抽象接口与 `MediaServiceGateway` 完整客户端方法）**：
  - `ProDynamicStoryboardStrategy` 接口：支持产出 `html_anim`（调用 `8023 /render/frames`，强制校验 `window.renderAt(seconds)`）与 `remotion_motion`（调用 `8024 /motion/projects` → `render` → `qa`，内置全局串行互斥锁与 `duration >= scene_duration` 硬校验）。
