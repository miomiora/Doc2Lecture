"""Typer CLI entrypoint (`d2l` / `doc2lecture`) for the deterministic pipeline."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from doc2lecture.compilers.pdf_parser import parse_pdf_book, slice_pdf_book
from doc2lecture.config import AppConfig, get_repo_root, load_app_config
from doc2lecture.engine.state import LessonStatus, ProjectStatus, StepRecord, TaskStatus, compute_inputs_hash, utc_now_iso
from doc2lecture.gateways.llm_client import OpenAICompatClient
from doc2lecture.gateways.media_gateway import MediaServiceGateway
from doc2lecture.schemas.stage1 import CurriculumPlan
from doc2lecture.stages import (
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


def _build_gateways(cfg: AppConfig) -> tuple[OpenAICompatClient, MediaServiceGateway]:
    return OpenAICompatClient(cfg.llm), MediaServiceGateway(cfg.media_services)


@app.command("services")
def cmd_services(
    action: Annotated[str, typer.Argument(help="操作：start | stop | status")],
    only: Annotated[str | None, typer.Option("--only", help="仅操作指定服务，逗号分隔如 tts,asr,audio,video,qa,render,motion")] = None,
    wait: Annotated[int, typer.Option("--wait", help="start 时等待健康检查的秒数")] = 25,
) -> None:
    """管理本机音视频微服务链（8016 TTS / 8012 ASR / 8020~8024）。"""
    import subprocess
    import sys

    script = get_repo_root() / "scripts" / "services.py"
    if not script.exists():
        console.print(f"[red]未找到服务管理脚本：{script}[/red]")
        raise typer.Exit(code=1)

    cmd = [sys.executable, str(script), action]
    if action == "start":
        cmd.extend(["--wait", str(wait)])
    if only:
        names = [x.strip() for x in only.split(",") if x.strip()]
        if names:
            cmd.append("--only")
            cmd.extend(names)

    res = subprocess.run(cmd, check=False)
    raise typer.Exit(code=res.returncode)


@app.command("check-env")
def check_env(
    config_path: Annotated[Path | None, typer.Option("--config", "-c", help="显式 YAML 配置文件路径")] = None,
    ping_llm: Annotated[bool, typer.Option("--ping-llm/--no-ping-llm", help="是否向 LLM 发送探活请求")] = True,
) -> None:
    """检查 OpenAI 兼容接口与本地 7 个音视频微服务（8016/8012/8020~8024）健康状态。"""
    cfg = load_app_config(explicit_config_path=config_path)
    llm, media = _build_gateways(cfg)

    async def _probe() -> tuple[tuple[bool, str], dict[str, tuple[bool, str]]]:
        llm_res = await llm.ping() if ping_llm else (bool(cfg.llm.resolve_api_key()), f"Base URL: {cfg.llm.resolve_base_url()} | Model: {cfg.llm.model_for_role('default')}")
        media_res = await media.check_all_health()
        return llm_res, media_res

    llm_status, media_status = asyncio.run(_probe())

    table = Table(title="Doc2Lecture 运行环境探活报告")
    table.add_column("组件", style="cyan", no_wrap=True)
    table.add_column("状态", no_wrap=True)
    table.add_column("详情")

    table.add_row(
        "OpenAI 兼容 LLM",
        "[green]READY[/green]" if llm_status[0] else "[red]ERROR[/red]",
        llm_status[1],
    )
    for service_id, (ok, detail) in media_status.items():
        mark = "[green]UP[/green]" if ok else "[yellow]DOWN[/yellow]"
        if service_id == "media-motion" and cfg.pipeline.storyboard_mode == "fast":
            detail += " （Fast 模式下可选）"
        table.add_row(service_id, mark, detail)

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


@app.command("init")
def init_project(
    project_id: Annotated[str, typer.Argument(help="项目唯一标识，例如 agent_book_01")],
    pdf: Annotated[Path, typer.Option("--pdf", exists=True, readable=True, help="原始 PDF 文件路径")],
    start_page: Annotated[int | None, typer.Option("--start-page", min=1, help="可选：仅截取原书起始页码（1-based）")] = None,
    end_page: Annotated[int | None, typer.Option("--end-page", min=1, help="可选：仅截取原书结束页码（1-based）")] = None,
    projects_root: Annotated[Path, typer.Option("--projects-root", help="项目存储根目录")] = Path("projects"),
    overwrite: Annotated[bool, typer.Option("--overwrite", help="若项目已存在是否允许重新初始化状态")] = False,
) -> None:
    """初始化课程项目目录，复制（或按页码区间裁切）原始 PDF 并完成确定性逐页解析诊断。"""
    pdir = projects_root / project_id
    if (pdir / "project_status.json").exists() and not overwrite:
        console.print(f"[red]项目已存在：{pdir}（如需重置请加 --overwrite）[/red]")
        raise typer.Exit(code=1)

    source_dir = pdir / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    dst_pdf = source_dir / "original_book.pdf"
    if start_page is not None or end_page is not None:
        if start_page is None or end_page is None:
            raise typer.BadParameter("--start-page 与 --end-page 必须同时指定。")
        slice_pdf_book(pdf, dst_pdf, start_page, end_page)
    else:
        shutil.copy2(pdf, dst_pdf)

    default_cfg_file = get_repo_root() / "configs" / "default_config.yaml"
    if default_cfg_file.exists() and not (pdir / "config.yaml").exists():
        shutil.copy2(default_cfg_file, pdir / "config.yaml")

    parsed = parse_pdf_book(dst_pdf)
    parsed_out = source_dir / "parsed_pages.json"
    parsed_out.write_text(parsed.model_dump_json(indent=2), encoding="utf-8")

    a0_hash = compute_inputs_hash([dst_pdf])
    status = ProjectStatus(
        project_id=project_id,
        source_pdf="source/original_book.pdf",
        current_stage="initialized",
        steps={
            "A0_parse_pdf": StepRecord(
                task_id="A0_parse_pdf",
                status=TaskStatus.SUCCESS,
                input_hash=a0_hash,
                input_files=[str(dst_pdf)],
                output_files=[str(parsed_out)],
                start_time=utc_now_iso(),
                end_time=utc_now_iso(),
            )
        },
    )
    status.save(pdir)

    console.print(
        Panel(
            f"项目目录：[bold]{pdir}[/bold]\n"
            f"总页数：[cyan]{parsed.total_pages}[/cyan] 页 | 内嵌目录项：[cyan]{len(parsed.toc)}[/cyan] 条\n"
            f"疑似扫描/异常页：[yellow]{parsed.suspect_pages or '无'}[/yellow]\n\n"
            f"下一步运行：[green]uv run d2l stage1 {project_id}[/green]",
            title=f"项目初始化完成 ({project_id})",
        )
    )


@app.command("stage1")
def cmd_stage1(
    project_id: Annotated[str, typer.Argument(help="项目 ID")],
    chapters: Annotated[str | None, typer.Option("--chapters", help="仅提取指定章节，逗号分隔如 CH-001,CH-002")] = None,
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    force: Annotated[bool, typer.Option("--force", help="忽略 SHA256 缓存强制重跑")] = False,
) -> None:
    """阶段 1：全书结构识别 -> 逐章知识点提取 -> 课程体系与依赖图规划 -> 独立质量审计。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, _ = _build_gateways(cfg)
    ch_filter = {c.strip() for c in chapters.split(",") if c.strip()} if chapters else None

    plan, coverage, audit = asyncio.run(
        run_stage1_curriculum(pdir, cfg, llm, chapter_filter=ch_filter, force=force)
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
    llm, _ = _build_gateways(cfg)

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
    accept_audio_review: Annotated[bool, typer.Option("--accept-audio-review", help="人工复核通过 8020 manual_review 音频")] = False,
    projects_root: Annotated[Path, typer.Option("--projects-root")] = Path("projects"),
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """阶段 3（先音后画）：调用 8020 生成配音与词级对齐 -> 分镜设计 -> 编译毫秒时间轴与 SRT。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, media = _build_gateways(cfg)

    audio_m, storyboard, manifest, _, tl_val = asyncio.run(
        run_stage3_audio_and_storyboard(
            project_dir=pdir,
            lesson_id=lesson,
            config=cfg,
            llm=llm,
            media=media,
            mode_override=mode,
            accept_audio_review=accept_audio_review,
            force=force,
        )
    )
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
    """阶段 4：单资产隔离生成 SVG 并调 8023 渲染 -> 8021 合成 MP4 -> 8022 质检与关键帧抽帧交付。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, media = _build_gateways(cfg)

    prod_manifest = asyncio.run(run_stage4_production(pdir, lesson, cfg, llm, media, force=force))
    console.print(
        Panel(
            f"成片路径：[bold green]{prod_manifest.video_path}[/bold green]\n"
            f"字幕路径：{prod_manifest.srt_path}\n"
            f"成片时长：{prod_manifest.total_duration_ms / 1000:.2f}s | 镜头数：{prod_manifest.scene_count}\n"
            f"8022 媒体质检：[bold]{prod_manifest.qa_status}[/bold]\n"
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
    """串联执行单节课完整流水线（Stage 2 -> Stage 3 -> Stage 4），自动跳过输入未变的已完成步骤。"""
    pdir = _resolve_project_dir(project_id, projects_root)
    cfg = load_app_config(project_dir=pdir)
    llm, media = _build_gateways(cfg)

    async def _run_all() -> None:
        console.print(f"[cyan]>>> [1/3] 正在执行 {lesson} Stage 2（资料拼装 + 讲稿生成与双审）...[/cyan]")
        await run_stage2_script(pdir, lesson, cfg, llm, force=force)
        console.print(f"[cyan]>>> [2/3] 正在执行 {lesson} Stage 3（8020 配音对齐 + 分镜与时间轴编译）...[/cyan]")
        await run_stage3_audio_and_storyboard(
            pdir, lesson, cfg, llm, media, mode_override=mode, accept_audio_review=accept_audio_review, force=force
        )
        console.print(f"[cyan]>>> [3/3] 正在执行 {lesson} Stage 4（单资产 SVG 渲染 + 8021 合成 + 8022 质检）...[/cyan]")
        pm = await run_stage4_production(pdir, lesson, cfg, llm, media, force=force)
        console.print(
            Panel(
                f"交付视频：[bold green]{pm.video_path}[/bold green]\n"
                f"交付字幕：{pm.srt_path}\n"
                f"质检状态：{pm.qa_status} | 时长：{pm.total_duration_ms / 1000:.2f}s",
                title=f"单课全链路生产成功 ({lesson})",
            )
        )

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


if __name__ == "__main__":
    app()
