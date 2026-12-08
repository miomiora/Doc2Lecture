"""Unit tests for Windows runtime component detection, installer, and Web API endpoints."""

from __future__ import annotations

import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from media_common import env as env_mod
from media_common import runtime_installer as ri_mod


def test_find_ffmpeg_prefers_managed_services_data_bin(tmp_path: Path, monkeypatch) -> None:
    services_root = tmp_path / "services_data"
    bin_dir = services_root / "bin"
    bin_dir.mkdir(parents=True)
    fake_ff = bin_dir / "ffmpeg.exe"
    fake_ff.write_bytes(b"fake-ffmpeg-binary")

    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.setenv("D2L_SERVICES_DATA_ROOT", str(services_root))

    resolved = env_mod.find_ffmpeg()
    assert Path(resolved).resolve() == fake_ff.resolve()


def test_find_playwright_chromium_detects_installed_binary(tmp_path: Path, monkeypatch) -> None:
    pw_root = tmp_path / "ms-playwright"
    chrome_bin = pw_root / "chromium-1200" / "chrome-win64" / "chrome.exe"
    chrome_bin.parent.mkdir(parents=True)
    chrome_bin.write_bytes(b"fake-chrome")

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(pw_root))
    found = env_mod.find_playwright_chromium()
    assert found is not None
    assert Path(found).resolve() == chrome_bin.resolve()


def test_extract_ffmpeg_from_zip_writes_both_binaries(tmp_path: Path) -> None:
    zip_path = tmp_path / "ffmpeg-release-essentials.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("ffmpeg-7.1-essentials_build/bin/ffmpeg.exe", b"FFMPEG-PAYLOAD")
        zf.writestr("ffmpeg-7.1-essentials_build/bin/ffprobe.exe", b"FFPROBE-PAYLOAD")
        zf.writestr("ffmpeg-7.1-essentials_build/README.txt", b"ignored")

    out_bin = tmp_path / "services_data" / "bin"
    ff_exe, fp_exe = ri_mod._extract_ffmpeg_from_zip(zip_path, out_bin)
    assert ff_exe == out_bin / "ffmpeg.exe"
    assert fp_exe == out_bin / "ffprobe.exe"
    assert ff_exe.read_bytes() == b"FFMPEG-PAYLOAD"
    assert fp_exe.read_bytes() == b"FFPROBE-PAYLOAD"


def test_install_open_source_fonts_downloads_and_validates(tmp_path: Path, monkeypatch) -> None:
    fake_ttf = b"\x00\x01\x00\x00" + (b"0" * 16_000)
    downloaded_names: list[str] = []

    def _fake_download(urls, dest_path: Path, *, label: str, timeout: float = 180.0, on_bytes=None) -> str:
        downloaded_names.append(dest_path.name)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(fake_ttf)
        return urls[0]

    monkeypatch.setattr(ri_mod, "_download_with_mirrors", _fake_download)
    monkeypatch.setattr(ri_mod, "build_static_subtitle_font", lambda vf, out: (out.write_bytes(fake_ttf), True)[1])

    fonts_dir = tmp_path / "fonts"
    logs: list[tuple[str, int]] = []
    res = ri_mod.install_open_source_fonts(fonts_dir=fonts_dir, on_progress=lambda m, p: logs.append((m, p)))

    assert len(downloaded_names) == len(ri_mod.REQUIRED_FONT_SPECS)
    assert res["static_subtitle_font_ready"] is True
    assert (fonts_dir / "NotoSansSC-VF.ttf").exists()
    assert (fonts_dir / ri_mod.SUBTITLE_STATIC_FONT_NAME).exists()

    # Second run reuses all existing fonts without re-downloading
    downloaded_names.clear()
    res2 = ri_mod.install_open_source_fonts(fonts_dir=fonts_dir)
    assert downloaded_names == []
    assert len(res2["reused"]) == len(ri_mod.REQUIRED_FONT_SPECS)


def test_detect_missing_runtime_components_and_web_api(tmp_path: Path, monkeypatch) -> None:
    import doc2lecture.config as cfg_mod
    import doc2lecture.server.app as server_app_mod

    fake_repo = tmp_path / "repo"
    (fake_repo / "configs").mkdir(parents=True)
    monkeypatch.setenv("D2L_DISABLE_AUTO_RESUME", "1")
    monkeypatch.setenv("D2L_SERVICES_DATA_ROOT", str(tmp_path / "empty_services_data"))
    monkeypatch.setenv("D2L_MODELS_ROOT", str(tmp_path / "empty_models"))
    monkeypatch.setattr(cfg_mod, "get_repo_root", lambda: fake_repo)
    monkeypatch.setattr(server_app_mod, "get_repo_root", lambda: fake_repo)

    monkeypatch.setattr(ri_mod, "detect_missing_runtime_components", lambda: ["ffmpeg", "fonts"])

    called_targets: list[list[str]] = []

    async def _fake_install(targets=None, *, on_progress=None):
        called_targets.append(list(targets or []))
        if on_progress:
            on_progress("mock installing...", 50)
            on_progress("mock done", 100)
        return {
            "installed": list(targets or []),
            "details": {},
            "missing_runtime_components": [],
            "message": "done",
        }

    monkeypatch.setattr(ri_mod, "install_runtime_components", _fake_install)

    app = server_app_mod.create_web_app(projects_root=fake_repo / "projects")
    with TestClient(app) as client:
        env_resp = client.get("/api/env")
        assert env_resp.status_code == 200
        env_data = env_resp.json()
        assert env_data["missing_runtime_components"] == ["ffmpeg", "fonts"]

        inst_resp = client.post("/api/env/install-runtime", json={"components": ["ffmpeg", "fonts"]})
        assert inst_resp.status_code == 200
        job_id = inst_resp.json()["job_id"]

        deadline = time.monotonic() + 5.0
        final_job = None
        while time.monotonic() < deadline:
            jr = client.get(f"/api/jobs/{job_id}").json()
            if jr["status"] in ("SUCCESS", "FAILED", "CANCELLED"):
                final_job = jr
                break
            time.sleep(0.05)

        assert final_job is not None
        assert final_job["status"] == "SUCCESS"
        assert called_targets == [["ffmpeg", "fonts"]]
