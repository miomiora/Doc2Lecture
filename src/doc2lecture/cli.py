"""Typer CLI entrypoint (`d2l` / `doc2lecture`) for the deterministic pipeline."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from doc2lecture.compilers.pdf_parser import (
    SUPPORTED_SOURCE_EXTS,
    parse_source_documents,
    slice_pdf_book,
)
from doc2lecture.config import (
    AppConfig,
    get_repo_root,
    load_app_config,
    make_live_llm_config_loader,
)
from doc2lecture.engine.state import LessonStatus, ProjectStatus, StepRecord, TaskStatus, compute_inputs_hash, local_now_iso
from doc2lecture.gateways.llm_client import OpenAICompatClient
from doc2lecture.gateways.media_gateway import MediaServiceGateway
from doc2lecture.schemas.stage1 import CurriculumPlan
from doc2lecture.stages import (
    append_project_sources,
    run_stage1_curriculum,
    run_stage2_script,
    run_stage3_audio_and_storyboard,
    run_stage4_production,
)

app = typer.Typer(
    name="d2l",
    help="Doc2Lecture: 文档进，教学视频出 — 确定性教学视频流水线 CLI",
    no_args_is_help=True,
)
console = Console()


def _resolve_project_dir(project_id: str, projects_root: Path) -> Path:
    pdir = projects_root / project_id
    if not (pdir / "project_status.json").exists():
        raise typer.BadParameter(f"Project '{project_id}' not initialized at {pdir}. Run `d2l init` first.")
    return pdir


def _build_gateways(
    cfg: AppConfig,
    *,
    project_dir: Path | None = None,
    explicit_config_path: Path | None = None,
) -> tuple[OpenAICompatClient, MediaServiceGateway]:
    return (
        OpenAICompatClient(
            cfg.llm,
            config_loader=make_live_llm_config_loader(
                project_dir=project_dir,
                explicit_config_path=explicit_config_path,
            ),
        ),
        MediaServiceGateway(
            cfg.media_services,
            tts_config=cfg.tts,
            asr_config=cfg.asr,
            llm_config=cfg.llm,
        ),
    )


@app.command("check-env")
def check_env(
    config_path: Annotated[Path | None, typer.Option("--config", "-c", help="显式 YAML 配置文件路径")] = None,
    ping_llm: Annotated[bool, typer.Option("--ping-llm/--no-ping-llm", help="是否向 LLM 发送探活请求")] = True,
    download_models: Annotated[
        bool,
        typer.Option("--download-models", help="若检测到缺失 Qwen3 语音/对齐权重，自动从 ModelScope 下载"),
    ] = False,
    install_runtime: Annotated[
        bool,
        typer.Option(
            "--install-runtime",
            help="若检测到缺失基础运行组件（FFmpeg / 浏览器 / 开源字体 / Remotion 依赖），自动补齐安装",
        ),
    ] = False,
) -> None:
    """检查 OpenAI 兼容接口与本地音视频运行环境（FFmpeg / Chrome / 开源字体 / Qwen3 模型 / Remotion）。"""
    if install_runtime:
        from media_common.runtime_installer import install_runtime_components

        console.print("[cyan]正在检查并自动补齐缺失的基础运行组件（FFmpeg / 浏览器 / 开源字体 / Remotion 依赖）...[/cyan]")
        asyncio.run(
            install_runtime_components(
                on_progress=lambda msg, pct: console.print(f"[dim][{pct:3d}%][/dim] {msg}")
            )
        )
    if download_models:
        from media_common.env import get_models_root
        from modelscope import snapshot_download

        models_root = get_models_root()
        models_root.mkdir(parents=True, exist_ok=True)
        for model_id, folder in (
            ("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", "Qwen3-TTS-12Hz-1.7B-CustomVoice"),
            ("Qwen/Qwen3-ASR-0.6B", "Qwen3-ASR-0.6B"),
            ("Qwen/Qwen3-ForcedAligner-0.6B", "Qwen3-ForcedAligner-0.6B"),
        ):
            target = models_root / folder
            if not target.exists() or not any(target.iterdir()):
                console.print(f"[cyan]正在下载缺失模型 {model_id} -> {target} ...[/cyan]")
                snapshot_download(model_id=model_id, local_dir=str(target))
                console.print(f"[green]✓ {model_id} 下载完成[/green]")

    cfg = load_app_config(explicit_config_path=config_path)
    llm, media = _build_gateways(cfg, explicit_config_path=config_path)

    async def _probe() -> tuple[tuple[bool, str], dict[str, tuple[bool, str]]]:
        llm_res = await llm.ping() if ping_llm else (bool(cfg.llm.resolve_api_key()), f"Base URL: {cfg.llm.resolve_base_url()} | Model: {cfg.llm.model_for_role('default')}")
        media_res = await media.check_all_health()
        return llm_res, media_res

    llm_status, media_status = asyncio.run(_probe())

    table = Table(title="Doc2Lecture 本地运行环境体检报告（零端口直调架构）")
    table.add_column("组件", style="cyan", no_wrap=True)
    table.add_column("状态", no_wrap=True)
    table.add_column("详情")

    table.add_row(
        "OpenAI 兼容 LLM",
        "[green]READY[/green]" if llm_status[0] else "[red]ERROR[/red]",
        llm_status[1],
    )
    for comp_id, (ok, detail) in media_status.items():
        mark = "[green]READY[/green]" if ok else "[yellow]MISSING[/yellow]"
        if comp_id == "remotion-workbuddy" and cfg.pipeline.storyboard_mode == "fast":
            detail += " （Fast 模式下可选）"
        table.add_row(comp_id, mark, detail)

    console.print(table)


@app.command("slice-pdf")
def cmd_slice_pdf(
    pdf: Annotated[Path, typer.Option("--pdf", exists=True, readable=True, help="原始大型 PDF 路径")],
    out: Annotated[Path, typer.Option("--out", help="裁切后输出的小型 PDF 路径")],
    start_page: Annotated[int, typer.Option("--start-page", min=1, help="起始 PDF 页码（1-based，含）")],
    end_page: Annotated[int, typer.Option("--end-page", min=1, help="结束 PDF 页码（1-based，含）")],
) -> None:
    """将大型 PDF 按页码区间无损拆分为独立小块 PDF（自动重映射目录书签），便于快速试生产。"""
    count = slice_pdf_book(pdf, out, start_page, end_page)
    console.print(
        f"[green]PDF 裁切完成：[/green]{out}（原书第 {start_page}~{end_page} 页 -> 共 {count} 页）"
    )


def _parse_source_spec(raw: str) -> tuple[Path, int | None, int | None]:
    """Parse `path/to/file.pdf` or `path/to/file.pdf:21-25` (handling Windows drive colons safely)."""
    import re

    m = re.match(r"^(.*):(\d+)-(\d+)$", raw.strip())
    if m:
        return Path(m.group(1)), int(m.group(2)), int(m.group(3))
    return Path(raw.strip()), None, None


@app.command("init")
def init_project(
    project_id: Annotated[str, typer.Argument(help="项目唯一标识，例如 agent_book_01")],
    pdf: Annotated[Path | None, typer.Option("--pdf", exists=True, readable=True, help="单个 PDF 文件路径（兼容选项）")] = None,
    source: Annotated[
        list[str] | None,
        typer.Option(
            "--source",
            "-s",
            help="输入资料路径（可多次指定，支持多 PDF 与 .txt/.md；PDF 可用 `book.pdf:21-25` 指定切片）",
        ),
    ] = None,
    start_page: Annotated[int | None, typer.Option("--start-page", min=1, help="可选：配合 --pdf 截取起始页码（1-based）")] = None,
    end_page: Annotated[int | None, typer.Option("--end-page", min=1, help="可选：配合 --pdf 截取结束页码（1-based）")] = None,
    projects_root: Annotated[Path, typer.Option("--projects-root", help="项目存储根目录")] = Path("projects"),
    overwrite: Annotated[bool, typer.Option("--overwrite", help="若项目已存在是否允许重新初始化状态")] = False,
) -> None:
    """初始化课程项目目录，支持单个/多个 PDF（按页切片）与纯文本（.txt/.md）合并解析。"""
    pdir = projects_root / project_id
    if (pdir / "project_status.json").exists() and not overwrite:
        console.print(f"[red]项目已存在：{pdir}（如需重置请加 --overwrite）[/red]")
        raise typer.Exit(code=1)

    input_specs: list[tuple[Path, int | None, int | None]] = []
    if pdf is not None:
        if (start_page is not None) != (end_page is not None):
            raise typer.BadParameter("--start-page 与 --end-page 必须同时指定。")
        input_specs.append((pdf, start_page, end_page))
    if source:
        for item in source:
            sp, s_p, e_p = _parse_source_spec(item)
            if not sp.exists():
                raise typer.BadParameter(f"输入资料文件不存在：{sp}")
            input_specs.append((sp, s_p, e_p))

    if not input_specs:
        raise typer.BadParameter("请至少通过 --pdf 或 --source/-s 提供一份输入资料（PDF / TXT / MD）。")

    source_dir = pdir / "source"
    source_dir.mkdir(parents=True, exist_ok=True)

    staged_paths: list[Path] = []
    staged_rels: list[str] = []
    is_legacy_single_pdf = len(input_specs) == 1 and input_specs[0][0].suffix.lower() == ".pdf" and not source

    for idx, (src_path, s_p, e_p) in enumerate(input_specs, start=1):
        ext = src_path.suffix.lower()
        if ext not in SUPPORTED_SOURCE_EXTS:
            raise typer.BadParameter(
                f"暂不支持的文件格式：{src_path.name}（目前支持 PDF 与纯文本 {', '.join(sorted(SUPPORTED_SOURCE_EXTS))}）"
            )
        dst_name = "original_book.pdf" if is_legacy_single_pdf else f"{idx:02d}_{src_path.name}"
        dst_file = source_dir / dst_name
        if ext == ".pdf" and s_p is not None and e_p is not None:
            slice_pdf_book(src_path, dst_file, s_p, e_p)
        else:
            shutil.copy2(src_path, dst_file)
        staged_paths.append(dst_file)
        staged_rels.append(f"source/{dst_name}")

    # Store only explicit project-level overrides in projects/<id>/config.yaml so global Settings
    # (LLM, TTS/ASR, subtitles, Vision QA, concurrency) propagate cleanly without shadowing.
    if not (pdir / "config.yaml").exists():
        import yaml

        base_cfg = load_app_config()
        (pdir / "config.yaml").write_text(
            yaml.safe_dump({"pipeline": {"storyboard_mode": base_cfg.pipeline.storyboard_mode}}, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

    parsed = parse_source_documents(staged_paths, cache_dir=source_dir / "parsed_docs")
    parsed_out = source_dir / "parsed_pages.json"
    parsed_out.write_text(parsed.model_dump_json(indent=2), encoding="utf-8")

    a0_hash = compute_inputs_hash(staged_paths)
    status = ProjectStatus(
        project_id=project_id,
        source_pdf=staged_rels[0],
        source_files=staged_rels,
        current_stage="initialized",
        steps={
            "A0_parse_pdf": StepRecord(
                task_id="A0_parse_pdf",
                status=TaskStatus.SUCCESS,
                input_hash=a0_hash,
                input_files=[str(p) for p in staged_paths],
                output_files=[str(parsed_out)],
                start_time=local_now_iso(),
                end_time=local_now_iso(),
            )
        },
    )
    status.save(pdir)

    src_summary = " + ".join(f"{sf.filename}({sf.page_count}页)" for sf in parsed.source_files) or parsed.source_filename
    console.print(
        Panel(
            f"项目目录：[bold]{pdir}[/bold]\n"
            f"输入资料：[cyan]{len(staged_paths)}[/cyan] 份（{src_summary}）\n"
            f"合并逻辑页：[cyan]{parsed.total_pages}[/cyan] 页 | 目录项：[cyan]{len(parsed.toc)}[/cyan] 条\n"
            f"疑似扫描/异常页：[yellow]{parsed.suspect_pages or '无'}[/yellow]\n\n"
            f"下一步运行：[green]uv run d2l stage1 {project_id}[/green]",
            title=f"项目初始化完成 ({project_id})",
        )
    )


@app.command("add-sources")
def cmd_add_sources(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    source: Annotated[
        list[str],
        typer.Option(
            "--source",
            "-s",
            help="要追加的资料路径（可多次指定，支持 PDF / TXT / MD；PDF 可用 `book.pdf:21-25` 指定切片）",
        ),
    ],
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    run_stage1: Annotated[bool, typer.Option("--run-stage1", help="追加资料后立即执行增量 Stage 1 拆课")] = False,
) -> None:
    """向现有项目增量追加新资料（不重跑已有文档解析与已提取章节）。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    input_specs: list[tuple[Path, int | None, int | None]] = []
    for item in source:
        sp, s_p, e_p = _parse_source_spec(item)
        if not sp.exists():
            raise typer.BadParameter(f"输入资料文件不存在：{sp}")
        input_specs.append((sp, s_p, e_p))

    parsed, new_rels = append_project_sources(pdir, input_specs)
    console.print(
        Panel(
            f"新增资料：[green]{len(new_rels)}[/green] 份（{', '.join(new_rels)}）\n"
            f"当前总资料数：[cyan]{len(parsed.source_files)}[/cyan] 份 | 总逻辑页：[cyan]{parsed.total_pages}[/cyan] 页\n\n"
            f"运行增量拆课：[green]uv run d2l stage1 {project_id} --incremental[/green]",
            title=f"资料增量追加完成 ({project_id})",
        )
    )
    if run_stage1:
        cfg = load_app_config(project_dir=pdir)
        llm, _ = _build_gateways(cfg, project_dir=pdir)
        plan, coverage, audit = asyncio.run(run_stage1_curriculum(pdir, cfg, llm, incremental=True))
        console.print(
            f"[green]增量 Stage 1 完成：[/green]共 {len(plan.iter_lessons())} 节课 | "
            f"Core 覆盖率 {coverage.core.coverage_rate * 100:.1f}% | 审计 {audit.verdict}"
        )


@app.command("stage1")
def cmd_stage1(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    chapters: Annotated[str | None, typer.Option("--chapters", help="仅提取指定章节，逗号分隔如 CH-001,CH-002")] = None,
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    force: Annotated[bool, typer.Option("--force", help="忽略 SHA256 缓存强制重跑")] = False,
    incremental: Annotated[bool, typer.Option("--incremental", help="增量模式：保留已有模块与课时 ID，仅规划新增资料/章节")] = False,
) -> None:
    """阶段 1：全书结构识别 -> 逐章知识点提取 -> 课程体系与依赖图规划 -> 独立质量审计。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, _ = _build_gateways(cfg, project_dir=pdir)
    ch_filter = {c.strip() for c in chapters.split(",") if c.strip()} if chapters else None

    plan, coverage, audit = asyncio.run(
        run_stage1_curriculum(pdir, cfg, llm, chapter_filter=ch_filter, force=force, incremental=incremental)
    )
    lessons = plan.iter_lessons()
    outline_file = pdir / "stage1_curriculum" / "curriculum_outline.md"

    console.print(
        Panel(
            f"课程名称：[bold]{plan.course_title}[/bold]（共 {len(lessons)} 节课）\n"
            f"Core 覆盖率：[green]{coverage.core.coverage_rate * 100:.1f}%[/green] ({coverage.core.mapped}/{coverage.core.total})\n"
            f"Important 覆盖率：[cyan]{coverage.important.coverage_rate * 100:.1f}%[/cyan] ({coverage.important.mapped}/{coverage.important.total})\n"
            f"DAG 无环校验：{'[green]PASS[/green]' if coverage.dag_is_acyclic else '[red]FAIL[/red]'}\n"
            f"审计结论：[bold]{audit.verdict}[/bold]（轮次 {audit.round_index}）\n"
            f"大纲文件：{outline_file}\n\n"
            f"【人工确认闸门】确认无误后执行：[green]uv run d2l approve {project_id}[/green]",
            title="Stage 1 课程规划产出摘要",
        )
    )


@app.command("approve")
def cmd_approve(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    lessons: Annotated[str | None, typer.Option("--lessons", help="可选：仅放行指定课时，逗号分隔如 L001,L002")] = None,
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
) -> None:
    """人工闸门放行：确认课程规划通过，允许进入单课生产（Stage 2~4）。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    plan_path = pdir / "stage1_curriculum" / "curriculum_plan.json"
    if not plan_path.exists():
        console.print("[red]未找到 curriculum_plan.json，请先执行 stage1。[/red]")
        raise typer.Exit(code=1)

    plan = CurriculumPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    valid_ids = {item.lesson_id for _, _, item in plan.iter_lessons()}
    selected = [s.strip() for s in lessons.split(",") if s.strip()] if lessons else []
    unknown = [s for s in selected if s not in valid_ids]
    if unknown:
        console.print(f"[red]未知的 lesson_id：{unknown}（可选：{sorted(valid_ids)}）[/red]")
        raise typer.Exit(code=1)

    status = ProjectStatus.load(pdir)
    status.curriculum_approved = True
    status.approved_lessons = selected
    status.current_stage = "curriculum_approved"
    status.save(pdir)

    scope_desc = ", ".join(selected) if selected else f"全部 {len(valid_ids)} 节课程"
    first_lid = selected[0] if selected else sorted(valid_ids)[0]
    console.print(
        f"[green]已确认放行课程规划（范围：{scope_desc}）！[/green]\n"
        f"可执行单课全自动生产：[cyan]uv run d2l run-lesson {project_id} --lesson {first_lid}[/cyan]"
    )


@app.command("stage2")
def cmd_stage2(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    lesson: Annotated[str, typer.Option("--lesson", "-l", help="课时 ID，如 L001")],
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """阶段 2：确定性拼装资料包 -> 编写承上启下口播讲稿 -> 技术/教学双审并行校验与局部修订。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, _ = _build_gateways(cfg, project_dir=pdir)

    _, script, audit = asyncio.run(run_stage2_script(pdir, lesson, cfg, llm, force=force))
    script_md = pdir / "lessons" / lesson / "stage2_script" / "script_final.md"
    console.print(
        Panel(
            f"课时：[bold]{lesson} - {script.title}[/bold]\n"
            f"段落数：{len(script.paragraphs)} 段 | 修订版本：v{script.version} | 审核：{audit.verdict}\n"
            f"可读讲稿：{script_md}",
            title="Stage 2 教学讲稿定稿",
        )
    )


@app.command("stage3")
def cmd_stage3(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    lesson: Annotated[str, typer.Option("--lesson", "-l", help="课时 ID，如 L001")],
    mode: Annotated[str | None, typer.Option("--mode", help="分镜模式覆盖：fast | pro")] = None,
    accept_audio_review: Annotated[bool, typer.Option("--accept-audio-review", help="人工复核通过 ASR manual_review 音频")] = False,
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """阶段 3（先音后画）：本地 GPU 配音与词级对齐 -> 分镜设计 -> 编译毫秒时间轴与 SRT。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, media = _build_gateways(cfg, project_dir=pdir)

    async def _run() -> Any:
        try:
            return await run_stage3_audio_and_storyboard(
                project_dir=pdir,
                lesson_id=lesson,
                config=cfg,
                llm=llm,
                media=media,
                mode_override=mode,
                accept_audio_review=accept_audio_review,
                force=force,
            )
        finally:
            await media.close()

    audio_m, storyboard, manifest, _, tl_val = asyncio.run(_run())
    console.print(
        Panel(
            f"真实配音总长：[cyan]{audio_m.total_duration_ms / 1000:.2f}s[/cyan]\n"
            f"分镜镜头数：{len(storyboard.scenes)} 镜（模式：{storyboard.mode}） | 待制资产：{len(manifest.assets)} 项\n"
            f"时间轴漂移误差：[green]{tl_val.drift_ms}ms[/green] | 字幕条数：{tl_val.subtitle_count} 条",
            title=f"Stage 3 配音对齐与分镜时间轴完成 ({lesson})",
        )
    )


@app.command("stage4")
def cmd_stage4(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    lesson: Annotated[str, typer.Option("--lesson", "-l", help="课时 ID，如 L001")],
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """阶段 4：单资产渲染与防穿模质检 -> 本地 FFmpeg 合成 MP4 -> 媒体质检与关键帧抽帧交付。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, media = _build_gateways(cfg, project_dir=pdir)

    async def _run() -> Any:
        try:
            return await run_stage4_production(pdir, lesson, cfg, llm, media, force=force)
        finally:
            await media.close()

    prod_manifest = asyncio.run(_run())
    console.print(
        Panel(
            f"成片路径：[bold green]{prod_manifest.video_path}[/bold green]\n"
            f"字幕路径：{prod_manifest.srt_path}\n"
            f"成片时长：{prod_manifest.total_duration_ms / 1000:.2f}s | 镜头数：{prod_manifest.scene_count}\n"
            f"媒体质检：[bold]{prod_manifest.qa_status}[/bold]\n"
            f"SHA256：{prod_manifest.video_sha256[:24]}...",
            title=f"Stage 4 教学视频交付完成 ({lesson})",
        )
    )


@app.command("run-lesson")
def cmd_run_lesson(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    lesson: Annotated[str, typer.Option("--lesson", "-l", help="课时 ID，如 L001")],
    mode: Annotated[str | None, typer.Option("--mode", help="分镜模式：fast | pro")] = None,
    accept_audio_review: Annotated[bool, typer.Option("--accept-audio-review")] = False,
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """串联执行单节课完整流水线（Stage 2 -> Stage 3 -> Stage 4），零端口进程内直调，跑完自动释放显存与浏览器。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, media = _build_gateways(cfg, project_dir=pdir)

    async def _run_all() -> None:
        try:
            console.print(f"[cyan]>>> [1/3] 正在执行 {lesson} Stage 2（资料拼装 + 讲稿生成与双审）...[/cyan]")
            await run_stage2_script(pdir, lesson, cfg, llm, force=force)
            console.print(f"[cyan]>>> [2/3] 正在执行 {lesson} Stage 3（本地配音对齐 + 分镜与时间轴编译）...[/cyan]")
            await run_stage3_audio_and_storyboard(
                pdir, lesson, cfg, llm, media, mode_override=mode, accept_audio_review=accept_audio_review, force=force
            )
            console.print(f"[cyan]>>> [3/3] 正在执行 {lesson} Stage 4（单资产渲染与防穿模质检 + FFmpeg 合成）...[/cyan]")
            pm = await run_stage4_production(pdir, lesson, cfg, llm, media, force=force)
            console.print(
                Panel(
                    f"交付视频：[bold green]{pm.video_path}[/bold green]\n"
                    f"交付字幕：{pm.srt_path}\n"
                    f"质检状态：{pm.qa_status} | 时长：{pm.total_duration_ms / 1000:.2f}s",
                    title=f"单课全链路生产成功 ({lesson})",
                )
            )
        finally:
            await media.close()

    asyncio.run(_run_all())


@app.command("status")
def cmd_status(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
) -> None:
    """查看项目全局状态、Stage 1 步骤进度及各课时（Stage 2~4）生产状态。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    p_status = ProjectStatus.load(pdir)

    proj_table = Table(title=f"项目全局状态：{project_id}（阶段：{p_status.current_stage} | 大纲已批：{p_status.curriculum_approved}）")
    proj_table.add_column("步骤 ID", style="cyan")
    proj_table.add_column("状态")
    proj_table.add_column("重试")
    proj_table.add_column("结束时间")
    proj_table.add_column("错误信息")

    for k, step in p_status.steps.items():
        proj_table.add_row(
            k,
            step.status.value,
            str(step.retry_count),
            step.end_time or "-",
            step.error_message[:60],
        )
    console.print(proj_table)

    lessons_root = pdir / "lessons"
    if lessons_root.exists():
        ltable = Table(title="单课生产进度")
        ltable.add_column("课时 ID", style="cyan")
        ltable.add_column("当前阶段")
        ltable.add_column("步骤概况")
        ltable.add_column("未决问题")
        for ldir in sorted(lessons_root.iterdir()):
            if (ldir / "lesson_status.json").exists():
                ls = LessonStatus.load_or_create(project_id, ldir.name, ldir)
                summary = ", ".join(f"{sk}:{sv.status.value}" for sk, sv in ls.steps.items())
                ltable.add_row(
                    ls.lesson_id,
                    ls.current_stage,
                    summary or "-",
                    "; ".join(ls.unresolved_issues)[:60] or "-",
                )
        console.print(ltable)


@app.command("ui")
def cmd_ui(
    host: Annotated[str, typer.Option("--host", help="监听地址（仅建议本机回环地址）")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="本地 Web 界面端口")] = 8765,
    projects_root: Annotated[Path, typer.Option("--projects-root", help="课程项目根目录")] = Path("projects"),
    open_browser: Annotated[bool, typer.Option("--open/--no-open", help="启动后自动打开默认浏览器")] = True,
    replace: Annotated[
        bool,
        typer.Option("--replace", help="若检测到已有实例在运行，自动优雅关闭旧实例并接管端口（批量进度将自动续跑）"),
    ] = False,
) -> None:
    """启动单进程本地 Web 课程生产工坊（React TSX 界面 + 零端口进程内本地引擎）。"""
    import os
    import socket
    import threading
    import time
    import webbrowser

    import uvicorn

    from doc2lecture.server.app import create_web_app
    from doc2lecture.server.instance_lock import (
        EXIT_CODE_ALREADY_RUNNING,
        InstanceAlreadyRunningError,
        SingleInstanceLock,
    )

    instance_lock = SingleInstanceLock(projects_root, host=host, port=port)
    try:
        instance_lock.acquire(replace=replace, check_port=True)
    except InstanceAlreadyRunningError as exc:
        console.print(Panel(f"[red]{exc}[/red]", title="阻止重复启动 Doc2Lecture Web 服务"))
        raise typer.Exit(code=EXIT_CODE_ALREADY_RUNNING)

    url = f"http://{host}:{port}"
    console.print(
        Panel(
            f"本地 Web 工坊地址：[bold cyan]{url}[/bold cyan]\n"
            f"项目目录：{projects_root.resolve()}\n"
            f"进程 PID：[bold]{os.getpid()}[/bold]（已启用单实例独占锁，重启后将自动续跑未完成批量队列）\n"
            "架构模式：单进程 Web + 零端口进程内音视频引擎（按 Ctrl+C 优雅停止）",
            title="Doc2Lecture 本地知识网课工坊",
        )
    )

    if open_browser:
        def _open_soon() -> None:
            time.sleep(0.9)
            try:
                webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=_open_soon, daemon=True).start()

    bound_sock: socket.socket | None = None
    try:
        web_app = create_web_app(projects_root=projects_root)
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE") and ":" not in host:
            # Enforce kernel-level exclusive port ownership on Windows (overrides uvicorn's SO_REUSEADDR)
            bound_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            bound_sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                bound_sock.bind((host, port))
                bound_sock.listen(128)
            except OSError as exc:
                bound_sock.close()
                bound_sock = None
                console.print(
                    Panel(
                        f"[red]端口 {host}:{port} 独占绑定失败（可能已有旧进程占用）：{exc}[/red]",
                        title="端口冲突",
                    )
                )
                raise typer.Exit(code=EXIT_CODE_ALREADY_RUNNING)
            config = uvicorn.Config(web_app, host=host, port=port, log_level="info")
            server = uvicorn.Server(config)
            server.run(sockets=[bound_sock])
        else:
            uvicorn.run(web_app, host=host, port=port, log_level="info")
    finally:
        if bound_sock is not None:
            try:
                bound_sock.close()
            except OSError:
                pass
        instance_lock.release()


@app.command("watch")
def cmd_watch(
    host: Annotated[str, typer.Option("--host", help="监听地址（仅建议本机回环地址）")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="本地 Web 界面端口")] = 8765,
    projects_root: Annotated[Path, typer.Option("--projects-root", help="课程项目根目录")] = Path("projects"),
    open_browser: Annotated[bool, typer.Option("--open/--no-open", help="首次启动时自动打开浏览器")] = True,
    stall_seconds: Annotated[float, typer.Option("--stall-seconds", help="心跳停滞判定阈值（秒）")] = 600.0,
    progress_stall_seconds: Annotated[float, typer.Option("--progress-stall-seconds", help="非冷却状态活跃任务无进展超时阈值（秒）")] = 1800.0,
    max_restarts_per_hour: Annotated[int, typer.Option("--max-restarts-per-hour", help="1 小时内最大自动重启次数（超过熔断）")] = 5,
) -> None:
    """启动纯 Python 确定性守护进程（零 LLM 依赖）：崩溃/僵死自动重启 `d2l ui` 并断点续跑批量队列。"""
    from doc2lecture.engine.observability import get_logs_dir
    from doc2lecture.engine.watchdog import WatchdogConfig, run_watchdog_loop

    logs_dir = get_logs_dir()
    console.print(
        Panel(
            f"守护目标：[bold cyan]http://{host}:{port}[/bold cyan]\n"
            f"项目目录：{projects_root.resolve()}\n"
            f"持久化日志：{logs_dir / 'server.log'}\n"
            f"事故账本：{logs_dir / 'incidents.jsonl'}\n"
            f"心跳阈值：{int(stall_seconds)}s | 无进展阈值：{int(progress_stall_seconds)}s | 熔断上限：{max_restarts_per_hour} 次/小时\n"
            "提示：触发 429 额度冷却等待（WAITING_QUOTA）时不会被误杀，窗口恢复后将自动续跑。",
            title="Doc2Lecture 无人值守自愈守护 (Watchdog)",
        )
    )
    cfg = WatchdogConfig(
        host=host,
        port=port,
        projects_root=projects_root,
        open_browser=open_browser,
        heartbeat_stall_seconds=stall_seconds,
        progress_stall_seconds=progress_stall_seconds,
        max_restarts_per_hour=max_restarts_per_hour,
    )
    code = run_watchdog_loop(cfg, on_event=lambda msg: console.print(f"[cyan]{msg}[/cyan]"))
    raise typer.Exit(code=code)


@app.command("audit")
def cmd_audit(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
) -> None:
    """审计项目的全链路 LLM 模型指纹与 Token 消耗（按阶段、模型与课时汇总）。"""
    from doc2lecture.engine.observability import summarize_project_audit

    pdir = _resolve_project_dir(project_id, projects_root)
    summary = summarize_project_audit(pdir, recent_limit=20)
    totals = summary["totals"]

    hit_pct = float(totals.get("cache_hit_rate") or 0.0) * 100.0
    reason_t = int(totals.get("reasoning_tokens") or 0)
    cost_line = ""
    if totals.get("estimated_cost_rmb_offpeak") is not None:
        cost_line = (
            f"\n估算费用（DeepSeek 官方价）：空闲 5 折约 ¥{totals['estimated_cost_rmb_offpeak']:.2f} "
            f"/ 高峰约 ¥{totals['estimated_cost_rmb_peak']:.2f}"
        )

    console.print(
        Panel(
            f"账本文件：{summary['ledger_path']}\n"
            f"总调用次数：{totals['calls']}（成功 {totals['success_calls']} / 失败 {totals['failed_calls']}）\n"
            f"总 Token：{totals['total_tokens']:,}（输入 {totals['prompt_tokens']:,} / 输出 {totals['completion_tokens']:,}"
            f" / 思考 {reason_t:,} / 缓存命中 {totals['cached_tokens']:,} [{hit_pct:.1f}%]）{cost_line}\n"
            f"使用模型：{', '.join(totals['models']) or '暂无记录'}",
            title=f"LLM 消耗与模型指纹审计 · {project_id}",
        )
    )

    if summary["by_stage"]:
        st_table = Table(title="按阶段汇总 (By Stage)")
        st_table.add_column("阶段", style="cyan")
        st_table.add_column("模型指纹")
        st_table.add_column("调用", justify="right")
        st_table.add_column("输入 Token", justify="right")
        st_table.add_column("输出 Token", justify="right")
        st_table.add_column("总 Token", justify="right", style="bold")
        for st_name, b in sorted(summary["by_stage"].items()):
            st_table.add_row(
                st_name,
                ", ".join(b["models"]) or "-",
                str(b["calls"]),
                f"{b['prompt_tokens']:,}",
                f"{b['completion_tokens']:,}",
                f"{b['total_tokens']:,}",
            )
        console.print(st_table)

    if summary["by_model"]:
        m_table = Table(title="按模型汇总 (By Model)")
        m_table.add_column("模型名称", style="green")
        m_table.add_column("调用", justify="right")
        m_table.add_column("输入 Token", justify="right")
        m_table.add_column("输出 Token", justify="right")
        m_table.add_column("总 Token", justify="right", style="bold")
        for mod_name, b in sorted(summary["by_model"].items()):
            m_table.add_row(
                mod_name,
                str(b["calls"]),
                f"{b['prompt_tokens']:,}",
                f"{b['completion_tokens']:,}",
                f"{b['total_tokens']:,}",
            )
        console.print(m_table)


@app.command("export")
def cmd_export(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    include_srt: Annotated[bool, typer.Option("--include-srt/--no-srt", help="是否同时导出同名 .srt 字幕文件")] = False,
) -> None:
    """一键导出项目所有已交付成片到 `projects/<project_id>/production/L001·<课名>.mp4` 及全链路 LLM/Token 审计清单。"""
    from doc2lecture.engine.exporter import export_project_production

    pdir = _resolve_project_dir(project_id, projects_root)
    manifest = export_project_production(pdir, include_srt=include_srt, clean_stale=True)

    console.print(
        Panel(
            f"导出目录：[bold green]{manifest['export_dir']}[/bold green]\n"
            f"审计清单：[bold cyan]{manifest['manifest_path']}[/bold cyan]\n"
            f"已导出成片：{manifest['exported_lesson_count']} / {manifest['total_planned_lessons']} 节"
            f"（新复制 {manifest['copied_count']} · 复用未变更 {manifest['reused_count']}）\n"
            f"项目总 Token：{manifest['project_totals']['total_tokens']:,} "
            f"（调用 {manifest['project_totals']['calls']} 次）",
            title=f"项目一键导出完成 · {project_id}",
        )
    )

    if manifest["files"]:
        ftable = Table(title="已导出视频与各阶段 Token 汇总")
        ftable.add_column("文件名", style="cyan")
        ftable.add_column("时长", justify="right")
        ftable.add_column("使用模型")
        ftable.add_column("本课总 Token", justify="right", style="bold")
        for item in manifest["files"]:
            dur_s = round(int(item.get("duration_ms") or 0) / 1000)
            dur_str = f"{dur_s // 60:02d}:{dur_s % 60:02d}" if dur_s > 0 else "-"
            tot = item.get("llm_totals") or {}
            ftable.add_row(
                item["filename"],
                dur_str,
                ", ".join(tot.get("models") or []) or "-",
                f"{int(tot.get('total_tokens') or 0):,}",
            )
        console.print(ftable)


if __name__ == "__main__":
    app()
