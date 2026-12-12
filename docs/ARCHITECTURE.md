# Doc2Lecture 确定性教学视频生产架构规范

## 1. 设计目标与核心原则

**Doc2Lecture** 采用**代码强控的确定性有向无环图（DAG）流水线**，实现「多源技术文档进（PDF 切片 / Markdown / 纯文本）→ 1080p 教学视频出」的端到端自动化与可控精修生产：

1. **控制流 100% 确定**：阶段推进、依赖检查、失败路由、修订循环上限、断点续跑（基于输入文件 SHA256 幂等缓存）全部由 Python 编排器与状态机执行，LLM 无权自评放行。
2. **零端口进程内本地音视频运行时**：已彻底淘汰旧版多端口后台微服务，所有本地媒体能力通过 `LocalMediaRuntime`（[media_gateway.py](../src/doc2lecture/gateways/media_gateway.py)）以**同进程 Python 直调 + 按需 CLI 子进程**方式执行，无需管理任何后台常驻端口；GPU 权重在配音对齐后自动卸载释放显存，Playwright 无头浏览器在渲染完成后自动关闭。
3. **双节奏执行模式 + 运行中途热切换**：
   - **全自动直出（`auto`）**：支持从文档导入（Stage 1）或任意单课进度一键连续执行 **Stage 1 → 自动放行 → Stage 2 → Stage 3A/3B → Stage 4 成片 MP4**；英文术语轻微 ASR 差异提醒（`manual_review`）会记录到报告与日志中但自动放行，仅严重语音合成失败或高错读率（`CER > 40%`）才阻断。
   - **半自动步进（`semi_auto`）**：严格在 **Stage 1 大纲审批 → Stage 2 讲稿审校 → Stage 3A 配音术语试听（如有）→ Stage 3B 分镜审校 → Stage 4 交付** 每个阶段边界暂停，支持人工手动编辑与 AI 局部微调。
   - **实时模式切换**：后端在每个 Stage 结束边界动态重读磁盘状态，任务运行中途也可随时在「全自动」与「半自动」之间无缝切换。
4. **先音后画（Audio-First）**：讲稿定稿后立即调用本地音频流水线（Qwen3-TTS + Qwen3-ASR + Qwen3-ForcedAligner）获取真实毫秒级段落时长与逐词绝对时间戳，再据此切分镜头、编译 `timeline.json` 与 `lesson.srt`，彻底消除预估时长导致的音画漂移。
5. **护眼浅色白板风格 + 100% 开源字体 + 无底框自适应字幕**：
   - 视觉规范定义在 [configs/course_style_guide.json](../configs/course_style_guide.json)（默认暖米白纸质白板 `#FAF8F5` + 纯白卡片 `#FFFFFF` + 深炭灰正文 `#1E293B`，内置冷白 `#F8FAFC` / 柔绿 `#F2F6F3` 预设）。
   - 全链路强制使用开源免费商用字体（`Noto Sans SC` / `Inter` / `JetBrains Mono`），严禁使用微软雅黑、苹方或 Consolas。
   - 字幕烧录采用静态 Medium 字重 `Noto Sans SC Subtitle` 44px、`BorderStyle=1` **无背景底框**样式，自动依据 `course_style_guide.json` 画布亮度适配深色/浅色字体。
6. **单资产隔离渲染闭环与防穿模质检**：按 `asset_manifest.json` 逐个 `asset_id` 隔离生成 `svg` / `html_anim` / `remotion_motion` 资产，先过静态语法与外链零引用闸门，再经 Playwright Chrome 渲染与 **DOM 6 项防穿模布局审计**（含可选多模态 Vision QA）局部自修复，上下文互不污染。

---

## 2. 系统模块与进程内引擎拓扑

| 模块 / 引擎 | 代码路径 | 运行方式 | 核心职责 |
| :--- | :--- | :--- | :--- |
| **Web 课程工坊后端** | `src/doc2lecture/server/` | 单进程 FastAPI（`uv run d2l ui`，默认 `127.0.0.1:8765`） | 项目导入/删除、Stage 1~4 全/半自动编排、实时任务队列与取消、人工编辑与 AI 局部修订 API |
| **Web 课程工坊前端** | `frontend/` → `src/doc2lecture/server/static/` | React 19 + TypeScript (TSX) + Vite 静态打包 | 多资料导入篮、A0~A4 课程大纲与审计修订台、单课生产工坊、实时进度条、样式与声音偏好 |
| **本地 TTS (GPU)** | `src/tts_service/` | 进程内直调（用完即卸载显存） | `Qwen3-TTS-12Hz-1.7B-CustomVoice` 分段语音合成，内置多讲师音色与 `pronunciation_dict.json` 发音替换 |
| **本地 ASR & 强制对齐 (GPU)** | `src/asr_service/` | 进程内直调（用完即卸载显存） | `Qwen3-ASR-0.6B` 转写校核 + `Qwen3-ForcedAligner-0.6B` 逐词毫秒绝对时间戳对齐 |
| **音频流水线** | `src/audio_processing/` | 进程内直调 + `ffmpeg` | 分段 TTS → `-16 LUFS` 响度归一 → 48kHz PCM 采样级精确拼接 → 削波/静音检测 → ASR 术语核对 → 逐词对齐 |
| **静态与帧序列渲染** | `src/visual_render/` | Playwright 本机 Chrome 复用池（任务后关闭） | SVG → 1080p PNG、HTML `window.renderAt(seconds)` → PNG 帧序列、零外链拦截、DOM 6 项防穿模检测 |
| **Remotion 动效引擎** | `src/motion_render/` | 原生 Node 渲染器 `node src/motion_render/runner.mjs`（串行锁 + 共享打包缓存） | Pro 模式复杂交互动效（时序泳道/代码追踪/管线/曲线等）esbuild 预检、DOM 6 项防碰撞预审与 BT.709 MP4 渲染 |
| **视频合成与字幕烧录** | `src/video_production/` | 进程内直调 + `ffmpeg` | 时间轴硬校验、image/frames/video 混编、零漂移 `xfade` 转场、主题自适应无底框开源字体 ASS 字幕 |
| **客观质检与抽帧** | `src/media_qa/` | 进程内直调 + `ffprobe` / `ffmpeg` | 流规格与解码验证、静帧/静音/削波检测、镜头首/中/尾与定间隔关键帧抽取 |

详细本地引擎、模型权重与字体说明见 [MEDIA_SERVICES.md](MEDIA_SERVICES.md)。

---

## 3. 仓库与项目目录产物契约

```text
Doc2Lecture/
├── configs/
│   ├── default_config.yaml              # 全局默认配置（LLM、流水线、TTS、视频参数）
│   ├── course_style_guide.json          # 护眼白板视觉风格与调色板（字幕自动读取适配）
│   └── pronunciation_dict.json          # 中英技术术语发音纠偏词典
├── frontend/                            # React + TypeScript + Vite 前端源码
├── models/                              # 本地 Qwen3-TTS / Qwen3-ASR / Qwen3-ForcedAligner 权重
├── services_data/
│   ├── fonts/                           # 离线开源字体（Noto Sans SC / Subtitle Medium / Inter / JetBrains Mono）
│   └── motion-render/                   # 原生 Remotion 共享打包缓存 (_studio/)
├── src/
│   ├── doc2lecture/                     # 核心编排、CLI (`d2l`)、Stage 1~4、编译器、Web 后端 (`server/`)
│   ├── tts_service/                     # 本地 GPU TTS 引擎
│   ├── asr_service/                     # 本地 GPU ASR & ForcedAligner 引擎
│   ├── audio_processing/                # 音频流水线与核验
│   ├── visual_render/                   # Playwright 渲染与 DOM 防穿模审计
│   ├── motion_render/                   # 原生 Remotion 4.x 渲染器与 DOM 防碰撞预审
│   ├── video_production/                # FFmpeg 合成与主题自适应 ASS 字幕
│   ├── media_qa/                        # 客观质检与关键帧抽取
│   └── media_common/                    # 路径沙箱、FFmpeg/Chrome/字体发现与主题色读取
└── projects/<project_id>/               # 课程项目目录（全套可追溯产物，支持 Web UI 一键删除）
    ├── config.yaml                      # 项目级配置快照
    ├── project_status.json              # 项目级确定性状态机（含 execution_mode 与放行列表）
    ├── source/
    │   ├── source_01_*.pdf / *.md       # 导入的多份资料（PDF 支持独立页码切片 + 纯文本）
    │   └── parsed_pages.json            # A0: 合并逻辑页逐页文本、目录书签与异常页标记
    ├── stage1_curriculum/
    │   ├── book_structure.json          # A1: 全书章节结构与页码区间
    │   ├── chapters/
    │   │   └── CH-001_knowledge.json    # A2: 单章知识点（自动规范化去重 KP-CHxxx-xxx）
    │   ├── knowledge_master.json        # A2/A3: 归并后的全书知识主表
    │   ├── knowledge_dependency.json    # A3: 知识点前置依赖 DAG（程序校验无环）
    │   ├── curriculum_plan.json         # A3: 模块 -> 教学章 -> 课时规划（支持手改与定向修订）
    │   ├── curriculum_outline.md        # A3: 人类可读课程大纲
    │   ├── coverage_report.json         # A3/A4: 程序实算的 Core / Important / Supplementary 覆盖率
    │   └── curriculum_audit.json        # A4: 独立教学审计报告（支持逐条采纳修订、一键修订+复审）
    └── lessons/
        └── L001/
            ├── lesson_status.json       # 单课状态机（execution_mode、storyboard_mode、放行阶段与 Hash 缓存）
            ├── stage2_script/
            │   ├── lesson_spec.json     # [Code 派生] 课时规格与前后课衔接上下文
            │   ├── related_knowledge.json
            │   ├── material_pack.json   # [Code 拼装] 目标知识点 + 前置依赖 + 原文切片
            │   ├── script_final.json    # 定稿口播讲稿（P-001 统一段落 ID，支持手改与 AI 局部修订）
            │   ├── script_final.md
            │   └── script_audit_final.json
            ├── stage3_audio_storyboard/
            │   ├── narration.wav        # 48kHz 采样级拼接完整配音
            │   ├── audio_manifest.json  # 真实毫秒时长与段落起止
            │   ├── audio_work/          # 分段 raw / norm WAV（支持单段纠偏重配，其余段复用缓存）
            │   ├── alignment/           # P-xxx_alignment.json 逐词绝对时间戳
            │   ├── transcript_verify.json
            │   ├── storyboard.json      # [Fast/Pro] 绑定真实音频区间的分镜方案
            │   ├── storyboard.md
            │   ├── asset_manifest.json  # 待生成视觉资产规格清单
            │   ├── timeline.json        # [Code 编译] 零累积误差毫秒时间轴
            │   ├── lesson.srt           # [Code 编译] 词级对齐字幕
            │   └── timeline_validation.json
            └── stage4_production/
                ├── assets/              # SVG/HTML/TSX 源码与渲染产物（PNG / 帧序列 / MP4）
                ├── production_assets.json
                └── delivery/
                    ├── lesson.mp4       # 最终合成 1080p MP4（含无底框主题自适应烧录字幕）
                    ├── lesson.srt       # 交付字幕
                    ├── lesson_report.json
                    ├── media_qa_report.json
                    ├── frames/          # 镜头首/中/尾与定间隔质检抽帧 + frames.json
                    ├── production_manifest.json
                    └── production_report.md
```

---

## 4. 时间轴毫秒编译不变量（TimelineCompiler）

设一节课共有 $N$ 个有序镜头 $S_0, S_1, \dots, S_{N-1}$，每个镜头关联连续的真实音频时间区间 $[A_i^{\text{start}}, A_i^{\text{end}}]$（首镜头 $A_0^{\text{start}} = 0$，相邻镜头无缝衔接 $A_{i+1}^{\text{start}} = A_i^{\text{end}}$，段落间 `gap_after_ms` 归入前一段尾部留白）：

- 若镜头 $i$（$i < N-1$）声明转场 `transition_out = {type, duration_ms: T_i}`：
  - 当 `type == "cut"` 时强制 $T_i = 0$；非 `cut` 转场要求 $0 < T_i \le \min(1000, \frac{1}{3}(A_i^{\text{end}} - A_i^{\text{start}}), \frac{1}{3}(A_{i+1}^{\text{end}} - A_{i+1}^{\text{start}}))$。
  - 镜头 $i$ 的时间轴起点：`start_ms` $= A_i^{\text{start}}$
  - 镜头 $i$ 的视觉持续时长：`duration_ms` $= (A_{i+1}^{\text{start}} - A_i^{\text{start}}) + T_i$
- 末尾镜头 $N-1$ 无转场：`start_ms` $= A_{N-1}^{\text{start}}$，`duration_ms` $= A_{N-1}^{\text{end}} - A_{N-1}^{\text{start}}$。

由此严格满足视频合成引擎的两条硬约束：
1. 相邻镜头恒满足 `next.start_ms == prev.start_ms + prev.duration_ms - prev.transition_out.duration_ms`（零空档，重叠恰好等于转场时长）。
2. FFmpeg `xfade` 叠加全部转场后的成片总时长恒等于 $\sum \text{duration\_ms} - \sum T_i = A_{N-1}^{\text{end}}$，**跨任意多镜头零音画漂移**。

---

## 5. Fast 模式与 Pro 动效模式（`StoryboardStrategy`）

通过项目/单课开关或命令行 `--mode fast|pro` 随时切换：

- **`fast` 极速模式**：
  - 结合真实音频时长与词级时间戳，按句子边界切分镜头，产出全静态 SVG 规格（`asset_type="svg"`）。
  - 逐资产生成 1920×1080 护眼白板 SVG → 静态语法与开源字体校验 → Playwright 离线渲染 PNG + DOM 6 项防穿模检测 → 失败自动带报错信息局部自修复。
- **`pro` 动效模式（已完整实现）**：
  - 在同一节课内按镜头教学语义混编 `svg`、`html_anim`（确定性 `window.renderAt(seconds)` 30fps PNG 帧序列）与 `remotion_motion`（直接调用原生 `src/motion_render/runner.mjs` 与 `d2l-kit` 渲染复杂交互动效 MP4）。
  - 所有动态镜头均绑定强制对齐的口播关键时间锚点（秒级节奏节拍），确保画面元素出现时机与老师口播内容精确同步，并在 Stage 4 支持单镜头查看源码、手动编辑重渲或 AI 定向重绘。
