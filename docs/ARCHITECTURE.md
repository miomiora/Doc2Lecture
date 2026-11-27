# Doc2Lecture 确定性教学视频生产架构规范

## 1. 设计目标与核心原则

**Doc2Lecture** 将「PDF 文档进 → 教学视频出」从多轮人工对话式 Agent Team 改造为**代码强控的确定性有向无环图（DAG）流水线**：

1. **控制流 100% 确定**：阶段推进、依赖检查、失败路由、循环次数上限、断点续跑（基于输入 SHA256）全部由 Python 编排器执行，LLM 无权自评放行。
2. **去 Team 化（19 Agents → 1 套状态机 + 7~8 个无状态认知节点）**：
   - 原 4 个 Team Leader 由 `PipelineEngine` 状态机完全取代。
   - 原 `教学资料分析专家`、`配音制作专家`、`时间轴与字幕工程师` 由确定性编译器（`MaterialBuilder`、`MediaGateway`、`TimelineCompiler`）取代。
   - 原分镜团 5 人串联收敛为单职责 `StoryboardDesigner`（支持 `fast` 静态/SVG 模式与 `pro` 动态模式可插拔切换）。
3. **先音后画（Audio-First）**：讲稿定稿后立即调用 `8020 /audio/pipeline` 获取真实毫秒级段落时长与逐词对齐时间戳，再据此切分镜头、编译 `timeline.json` 与 `lesson.srt`，彻底消除预估时长导致的音画错位与动效循环跳帧。
4. **单资产隔离渲染闭环**：按 `asset_manifest.json` 逐个 `asset_id` 独立生成 SVG（及未来 Pro 模式下的 HTML `renderAt` / `8024` Remotion `scene.tsx`），逐个调用 `8023` 渲染校验、局部自修复，互不污染上下文。

---

## 2. 全链路阶段与产物契约

### 项目目录规范

```text
projects/<project_id>/
├── config.yaml                          # 项目级快照配置（支持覆盖全局配置）
├── project_status.json                  # 全局确定性状态机（唯一推进依据）
├── source/
│   ├── original_book.pdf
│   └── parsed_pages.json                # 确定性解析的逐页文本、字数与异常页标记
├── stage1_curriculum/
│   ├── book_structure.json              # A1: 全书章节与页码区间
│   ├── chapters/
│   │   └── CH-001_knowledge.json        # A2: 单章知识点（KP-CHxxx-xxx）
│   ├── knowledge_master.json            # A3: 去重归并后的全书知识主表
│   ├── knowledge_dependency.json        # A3: 知识点前置依赖 DAG（程序验无环）
│   ├── curriculum_plan.json             # A3: 模块 -> 教学章 -> 课时规划
│   ├── curriculum_outline.md            # A3: 人类可读课程大纲
│   ├── coverage_report.json             # A4: 程序实算的 Core/Important 覆盖率
│   └── curriculum_audit.json            # A4: 独立质量审计与修复记录
└── lessons/
    └── L001/
        ├── lesson_status.json           # 单课任务级状态与输入 Hash 缓存
        ├── stage2_script/
        │   ├── lesson_spec.json         # [Code 派生] 当前课时教学规格
        │   ├── related_knowledge.json   # [Code 派生] 关联 KP 详情切片
        │   ├── material_pack.json       # [Code 拼装] KP + 依赖 + 原书对应页原文
        │   ├── script_draft_v1.json     # [LLM] 讲稿初稿（统一使用 P-001 段落 ID）
        │   ├── script_audit_round1.json # [LLM 并行] 技术准确性 + 教学法双审聚合报告
        │   ├── revision_log.json        # 修复日志
        │   ├── script_final.json        # 定稿结构化讲稿
        │   └── script_final.md          # 定稿可读讲稿
        ├── stage3_audio_storyboard/
        │   ├── audio_manifest.json      # [8020] 真实毫秒时长与段落起止
        │   ├── alignment/               # [8020] P-xxx_alignment.json 逐词对齐
        │   ├── transcript_verify.json   # [8020] ASR 复核报告
        │   ├── storyboard.json          # [Fast/Pro] 绑定真实音频区间的分镜方案
        │   ├── storyboard.md            # 可读分镜表
        │   ├── asset_manifest.json      # 待生成视觉资产清单
        │   ├── timeline.json            # [Code 编译] 零累积误差毫秒时间轴
        │   ├── lesson.srt               # [Code 编译] 精确对齐字幕
        │   └── timeline_validation.json # 时间轴单调性/连续性/转场重叠硬校验报告
        └── stage4_production/
            ├── assets/                  # 生成的 SVG 源码与渲染后的 1080p PNG
            ├── production_assets.json   # 资产渲染状态与校验清单
            └── delivery/
                ├── lesson.mp4           # [8021] 最终合成视频
                ├── lesson.srt           # 交付字幕
                ├── lesson_report.json   # [8021] 合成报告
                ├── media_qa_report.json # [8022] 客观媒体质检报告
                ├── frames/              # [8022] 关键帧抽帧截图 + frames.json
                ├── production_manifest.json
                └── production_report.md
```

---

## 3. 时间轴毫秒编译不变量（TimelineCompiler）

设一节课共有 $N$ 个有序镜头 $S_0, S_1, \dots, S_{N-1}$，每个镜头关联一个连续的真实音频时间区间 $[A_i^{\text{start}}, A_i^{\text{end}}]$（首镜头 $A_0^{\text{start}} = 0$，相邻镜头无缝衔接 $A_{i+1}^{\text{start}} = A_i^{\text{end}}$，段落间 `gap_after_ms` 归入前一段尾部留白）：

- 若镜头 $i$（$i < N-1$）声明转场 `transition_out = {type, duration_ms: T_i}`：
  - 当 `type == "cut"` 时强制 $T_i = 0$；非 `cut` 转场要求 $0 < T_i \le \min(1000, \frac{1}{3}(A_i^{\text{end}} - A_i^{\text{start}}))$。
  - 镜头 $i$ 的时间轴起点：`start_ms` $= A_i^{\text{start}}$
  - 镜头 $i$ 的视觉持续时长：`duration_ms` $= (A_{i+1}^{\text{start}} - A_i^{\text{start}}) + T_i$
- 末尾镜头 $N-1$ 无转场：`start_ms` $= A_{N-1}^{\text{start}}$，`duration_ms` $= A_{N-1}^{\text{end}} - A_{N-1}^{\text{start}}$。

由此严格满足 `8021` 视频合成服务的两条硬约束：
1. 相邻镜头关系恒为 `next.start_ms == prev.start_ms + prev.duration_ms - prev.transition_out.duration_ms`（零空档，重叠恰好等于转场时长）。
2. FFmpeg `xfade` 叠加全部转场后的成片总时长恒等于 $\sum \text{duration\_ms} - \sum T_i = A_{N-1}^{\text{end}}$，**跨任意多镜头零音画漂移**。

---

## 4. Fast 模式与 Pro 动态模式扩展口（`VisualBackend` / `StoryboardStrategy`）

通过配置项 `pipeline.storyboard_mode: "fast" | "pro"` 控制：

- **`fast` 模式（当前默认完整实现）**：
  - `FastStoryboardStrategy`：结合真实音频时长与句子停顿时间戳，若单段配音超过阈值（如 22 秒）则按句子边界智能拆分为多个连续 SVG 教学镜头（如概念卡片 → 架构拓扑 → 步骤流程），生成结构化 `storyboard.json` 与 `asset_manifest.json`（`asset_type="svg"`）。
  - `SvgAssetProducer`：单资产独立调用 LLM 生成符合 `course_style_guide.json` 的 1920×1080 标准 SVG，先做本地 XML 语法、viewBox、外部链接零引用、底部 140px 字幕安全区静态检查，再调用 `8023 /render/svg` 渲染为 PNG，失败自动带报错信息局部重试。
- **`pro` 模式（已预留标准抽象接口与 `MediaGateway` 完整客户端方法）**：
  - `ProStoryboardStrategy` 接口：支持产出 `html_anim`（调用 `8023 /render/frames`，强制校验 `window.renderAt(seconds)`）与 `remotion_motion`（调用 `8024 /motion/projects` → `preview` → `qa` → `render`，内置全局串行互斥锁与 `duration >= scene_duration` 硬校验）。
