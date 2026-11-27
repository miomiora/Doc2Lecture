"""FastAPI Visual Render Service (port 8023).

Renders local SVG / HTML / deterministic window.renderAt(seconds) animations
into crisp 1080p PNGs or PNG frame sequences using headless Chrome via Playwright.
Strictly blocks & audits external network requests (must be 0) and sandboxes output paths.

Endpoints:
  GET  /render/health
  POST /render/svg
  POST /render/html
  POST /render/frames
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from media_common.env import find_chrome, get_services_data_root, safe_resolve_under

DEFAULT_PORT = int(os.environ.get("VISUAL_RENDER_PORT", "8023"))
DEFAULT_HOST = os.environ.get("VISUAL_RENDER_HOST", "127.0.0.1")


def _visual_render_root() -> Path:
    env_dir = os.environ.get("VISUAL_RENDER_ROOT")
    root = Path(env_dir).resolve() if env_dir else (get_services_data_root() / "visual-render")
    (root / "assets").mkdir(parents=True, exist_ok=True)
    (root / "output").mkdir(parents=True, exist_ok=True)
    return root


class _BrowserPool:
    """Manages a persistent headless Chrome instance with per-render isolated contexts."""

    def __init__(self) -> None:
        self._playwright: Any = None
        self._browser: Any = None
        self._browser_path: str | None = None
        self._init_lock = asyncio.Lock()

    async def get_browser(self) -> Any:
        if self._browser is not None and self._browser.is_connected():
            return self._browser
        async with self._init_lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            from playwright.async_api import async_playwright

            if self._playwright is None:
                self._playwright = await async_playwright().start()

            chrome_path = find_chrome()
            self._browser_path = chrome_path
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": [
                    "--disable-gpu-sandbox",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--font-render-hinting=none",
                    "--allow-file-access-from-files",
                ],
            }
            if chrome_path:
                launch_kwargs["executable_path"] = chrome_path
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
            return self._browser

    async def shutdown(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None


pool = _BrowserPool()
app = FastAPI(title="Doc2Lecture Visual Render Service (8023)", version="1.0.0")


class RenderSvgRequest(BaseModel):
    svg_path: str = Field(..., min_length=1)
    output_path: str = Field(..., min_length=1)
    width: int = Field(default=1920, ge=64, le=3840)
    height: int = Field(default=1080, ge=64, le=2160)
    background: str = "#0F172A"


class RenderHtmlRequest(BaseModel):
    html_path: str = Field(..., min_length=1)
    output_path: str = Field(..., min_length=1)
    width: int = Field(default=1920, ge=64, le=3840)
    height: int = Field(default=1080, ge=64, le=2160)
    at_seconds: float | None = None


class RenderFramesRequest(BaseModel):
    html_path: str = Field(..., min_length=1)
    output_dir: str = Field(..., min_length=1)
    duration_ms: int = Field(..., gt=0, le=600_000)
    fps: int = Field(default=30, ge=1, le=60)
    width: int = Field(default=1920, ge=64, le=3840)
    height: int = Field(default=1080, ge=64, le=2160)


def _resolve_input_file(rel_or_abs: str) -> Path:
    root = _visual_render_root()
    p = Path(rel_or_abs)
    if p.is_absolute():
        if not p.exists():
            raise HTTPException(status_code=422, detail=f"Input file not found: {p}")
        return p.resolve()
    try:
        resolved = safe_resolve_under(root, rel_or_abs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not resolved.exists():
        raise HTTPException(status_code=422, detail=f"Input file not found under {root}: {rel_or_abs}")
    return resolved


def _resolve_output_path(rel_path: str) -> Path:
    output_root = _visual_render_root() / "output"
    try:
        return safe_resolve_under(output_root, rel_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Output path must stay under output/: {exc}") from exc


async def _attach_offline_guard(page: Any) -> list[str]:
    blocked_urls: list[str] = []

    async def _route_handler(route: Any) -> None:
        url: str = route.request.url
        if url.startswith(("file://", "data:", "blob:", "about:")):
            await route.continue_()
        else:
            blocked_urls.append(url)
            await route.abort("blockedbyclient")

    await page.route("**/*", _route_handler)
    return blocked_urls


@app.on_event("shutdown")
async def _shutdown() -> None:
    await pool.shutdown()


@app.get("/render/health")
async def render_health() -> dict[str, Any]:
    root = _visual_render_root()
    chrome = find_chrome()
    return {
        "status": "ok",
        "service": "visual-render",
        "visual_render_root": str(root),
        "output_root": str(root / "output"),
        "browser_path": chrome,
        "browser_connected": bool(pool._browser and pool._browser.is_connected()),
    }


@app.post("/render/svg")
async def render_svg(req: RenderSvgRequest) -> dict[str, Any]:
    t0 = time.perf_counter()
    svg_file = _resolve_input_file(req.svg_path)
    out_png = _resolve_output_path(req.output_path)
    out_png.parent.mkdir(parents=True, exist_ok=True)

    svg_text = svg_file.read_text(encoding="utf-8")
    html_doc = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><style>"
        f"html,body{{margin:0;padding:0;width:{req.width}px;height:{req.height}px;"
        f"overflow:hidden;background:{req.background};}}"
        f"svg{{display:block;width:{req.width}px;height:{req.height}px;}}"
        "</style></head><body>"
        f"{svg_text}"
        "</body></html>"
    )

    browser = await pool.get_browser()
    context = await browser.new_context(
        viewport={"width": req.width, "height": req.height},
        device_scale_factor=1,
    )
    try:
        page = await context.new_page()
        external_reqs = await _attach_offline_guard(page)
        await page.set_content(html_doc, wait_until="load")
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")

        if external_reqs:
            raise HTTPException(
                status_code=422,
                detail=f"SVG attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}",
            )

        await page.screenshot(path=str(out_png), type="png", full_page=False)
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_path": str(out_png),
        "width": req.width,
        "height": req.height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


@app.post("/render/html")
async def render_html(req: RenderHtmlRequest) -> dict[str, Any]:
    t0 = time.perf_counter()
    html_file = _resolve_input_file(req.html_path)
    out_png = _resolve_output_path(req.output_path)
    out_png.parent.mkdir(parents=True, exist_ok=True)

    browser = await pool.get_browser()
    context = await browser.new_context(
        viewport={"width": req.width, "height": req.height},
        device_scale_factor=1,
    )
    try:
        page = await context.new_page()
        external_reqs = await _attach_offline_guard(page)
        await page.goto(html_file.as_uri(), wait_until="load")
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")

        if req.at_seconds is not None:
            has_fn = await page.evaluate("() => typeof window.renderAt === 'function'")
            if not has_fn:
                raise HTTPException(
                    status_code=422,
                    detail="at_seconds was specified, but HTML page does not define window.renderAt(seconds).",
                )
            await page.evaluate("(t) => window.renderAt(t)", float(req.at_seconds))

        if external_reqs:
            raise HTTPException(
                status_code=422,
                detail=f"HTML attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}",
            )

        await page.screenshot(path=str(out_png), type="png", full_page=False)
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_path": str(out_png),
        "width": req.width,
        "height": req.height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


@app.post("/render/frames")
async def render_frames(req: RenderFramesRequest) -> dict[str, Any]:
    t0 = time.perf_counter()
    html_file = _resolve_input_file(req.html_path)
    out_dir = _resolve_output_path(req.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    total_frames = max(1, round((req.duration_ms / 1000.0) * req.fps))
    browser = await pool.get_browser()
    context = await browser.new_context(
        viewport={"width": req.width, "height": req.height},
        device_scale_factor=1,
    )
    try:
        page = await context.new_page()
        external_reqs = await _attach_offline_guard(page)
        await page.goto(html_file.as_uri(), wait_until="load")
        await page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")

        has_render_at = await page.evaluate("() => typeof window.renderAt === 'function'")
        if not has_render_at:
            raise HTTPException(
                status_code=422,
                detail="HTML animation MUST implement window.renderAt(seconds) for deterministic frame rendering.",
            )

        for idx in range(total_frames):
            t_sec = idx / float(req.fps)
            await page.evaluate(
                "async (t) => { await window.renderAt(t); await new Promise(r => requestAnimationFrame(() => r())); }",
                t_sec,
            )
            frame_file = out_dir / f"frame_{idx + 1:05d}.png"
            await page.screenshot(path=str(frame_file), type="png", full_page=False)

        if external_reqs:
            raise HTTPException(
                status_code=422,
                detail=f"HTML animation attempted {len(external_reqs)} forbidden external network request(s): {external_reqs[:5]}",
            )
    finally:
        await context.close()

    return {
        "status": "ok",
        "output_dir": str(out_dir),
        "frame_pattern": str(out_dir / "frame_%05d.png"),
        "frame_count": total_frames,
        "fps": req.fps,
        "width": req.width,
        "height": req.height,
        "external_requests": 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


def main() -> None:
    uvicorn.run(app, host=DEFAULT_HOST, port=DEFAULT_PORT, log_level="info")


if __name__ == "__main__":
    main()
