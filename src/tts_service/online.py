"""Online cloud TTS providers (zero local GPU VRAM required).

Supports:
- `openai_compat`: OpenAI / SiliconFlow / OneAPI / NewAPI / StepFun / Kokoro-FastAPI (`POST /audio/speech`)
- `dashscope`: Alibaba Cloud Model Studio Qwen3-TTS (`qwen3-tts-flash` / `qwen-tts`)
- `minimax`: MiniMax T2A v2 (`speech-2.8-hd` / `speech-02-hd` / `speech-02-turbo`)
"""

from __future__ import annotations

import asyncio
import base64
import io
import random
import tempfile
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import soundfile as sf

from doc2lecture.config import LLMConfig, TTSConfig
from media_common.ffmpeg_utils import run_ffmpeg
from tts_service.app import (
    _apply_pronunciation,
    _detect_language,
    _load_pronunciation_dict,
    _split_tts_chunks,
)

_RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}


def _decode_audio_bytes_sync(raw_bytes: bytes, suffix_hint: str = ".wav", target_sr: int = 24000) -> tuple[np.ndarray, int]:
    """Decode WAV/MP3/FLAC/Opus bytes into mono float32 PCM samples (falling back to FFmpeg for compressed audio)."""
    if not raw_bytes or len(raw_bytes) < 32:
        raise RuntimeError("线上 TTS 返回空音频或无效字节流。")

    # Fast path for standard RIFF WAV in memory
    if raw_bytes[:4] == b"RIFF":
        try:
            data, sr = sf.read(io.BytesIO(raw_bytes), dtype="float32")
            if data.ndim > 1:
                data = data.mean(axis=1)
            if sr == target_sr:
                return np.asarray(data, dtype=np.float32), int(sr)
        except Exception:
            pass

    suffix = suffix_hint if suffix_hint.startswith(".") else f".{suffix_hint}"
    with tempfile.TemporaryDirectory(prefix="d2l_tts_") as tmpdir:
        in_file = Path(tmpdir) / f"in{suffix}"
        out_wav = Path(tmpdir) / "out.wav"
        in_file.write_bytes(raw_bytes)
        code, _, err = run_ffmpeg(
            [
                "-y",
                "-i",
                str(in_file),
                "-ar",
                str(target_sr),
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(out_wav),
            ],
            timeout=60.0,
        )
        if code != 0 or not out_wav.exists() or out_wav.stat().st_size <= 44:
            raise RuntimeError(f"FFmpeg 解码线上 TTS 音频失败 (exit={code}): {err[-300:]}")
        data, sr = sf.read(str(out_wav), dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        return np.asarray(data, dtype=np.float32), int(sr)


def _extract_error_snippet(resp: httpx.Response) -> str:
    try:
        j = resp.json()
        if isinstance(j, dict):
            err = j.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err)[:260]
            if j.get("message"):
                return str(j["message"])[:260]
            if isinstance(j.get("base_resp"), dict):
                return str(j["base_resp"])[:260]
    except Exception:
        pass
    return (resp.text or "")[:260]


class OnlineTTSEngine:
    """Async cloud TTS engine with chunking, retries, concurrency cap, and PCM16 WAV normalization."""

    def __init__(
        self,
        tts_config: TTSConfig,
        llm_config: LLMConfig | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = tts_config
        self.llm_config = llm_config
        self._external_client = http_client

    def _require_api_key(self) -> str:
        key = self.config.resolve_api_key(self.llm_config)
        if not key:
            raise RuntimeError(
                f"线上 TTS ({self.config.provider}) 尚未配置 API Key，"
                f"请在 Web UI「画面与声音偏好」填写或在 .env 设置 {self.config.api_key_env}。"
            )
        return key

    def _endpoint_for(self) -> str:
        base = self.config.resolve_base_url().rstrip("/")
        if self.config.provider == "openai_compat":
            return base if base.endswith("/audio/speech") else f"{base}/audio/speech"
        if self.config.provider == "dashscope":
            if base.endswith("/generation"):
                return base
            return f"{base}/services/aigc/multimodal-generation/generation"
        if self.config.provider == "minimax":
            return base if base.endswith("/t2a_v2") else f"{base}/t2a_v2"
        raise ValueError(f"Unsupported online TTS provider: {self.config.provider}")

    async def _post_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any],
        max_retries: int = 3,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                resp = await client.post(url, headers=headers, json=json_body)
                if resp.status_code in (401, 403):
                    raise RuntimeError(
                        f"线上 TTS ({self.config.provider}) 鉴权失败 (HTTP {resp.status_code}): {_extract_error_snippet(resp)}"
                    )
                if resp.status_code in _RETRYABLE_STATUS and attempt < max_retries:
                    backoff = min(20.0, 1.5 * (2**attempt) + random.uniform(0.1, 0.6))
                    await asyncio.sleep(backoff)
                    continue
                return resp
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt >= max_retries:
                    raise RuntimeError(f"线上 TTS ({self.config.provider}) 网络/超时异常: {exc}") from exc
                backoff = min(20.0, 1.5 * (2**attempt) + random.uniform(0.1, 0.6))
                await asyncio.sleep(backoff)
        raise RuntimeError(f"线上 TTS 请求失败: {last_exc}")

    async def _synthesize_chunk_bytes(
        self,
        client: httpx.AsyncClient,
        text: str,
        voice: str,
        language: str | None,
    ) -> tuple[bytes, str]:
        api_key = self._require_api_key()
        url = self._endpoint_for()
        model = self.config.resolve_model()
        speed = max(0.5, min(2.0, float(self.config.speed or 1.0)))
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        if self.config.provider == "openai_compat":
            fmt = (self.config.response_format or "wav").strip().lower()
            payload: dict[str, Any] = {
                "model": model,
                "input": text,
                "voice": voice,
                "response_format": fmt,
            }
            if abs(speed - 1.0) > 1e-3:
                payload["speed"] = speed
            resp = await self._post_with_retry(client, url, headers=headers, json_body=payload)
            if resp.status_code in (400, 422) and fmt != "mp3":
                # Some OpenAI-compatible gateways only accept mp3 response_format
                payload["response_format"] = "mp3"
                fmt = "mp3"
                resp = await self._post_with_retry(client, url, headers=headers, json_body=payload)
            if resp.status_code != 200:
                raise RuntimeError(
                    f"线上 TTS (openai_compat/{model}) 返回 HTTP {resp.status_code}: {_extract_error_snippet(resp)}"
                )
            ctype = (resp.headers.get("content-type") or "").lower()
            if "application/json" in ctype:
                raise RuntimeError(f"线上 TTS 返回 JSON 而非音频流: {_extract_error_snippet(resp)}")
            ext = ".mp3" if ("mpeg" in ctype or fmt == "mp3") else f".{fmt}"
            return resp.content, ext

        if self.config.provider == "dashscope":
            lang = language or _detect_language(text)
            payload = {
                "model": model,
                "input": {
                    "text": text,
                    "voice": voice,
                    "language_type": lang,
                },
            }
            resp = await self._post_with_retry(client, url, headers=headers, json_body=payload)
            if resp.status_code != 200:
                raise RuntimeError(
                    f"阿里云百炼 TTS ({model}) 返回 HTTP {resp.status_code}: {_extract_error_snippet(resp)}"
                )
            data = resp.json()
            audio_obj = (data.get("output") or {}).get("audio") or {}
            b64_data = str(audio_obj.get("data") or "").strip()
            audio_url = str(audio_obj.get("url") or "").strip()
            if b64_data:
                return base64.b64decode(b64_data), ".wav"
            if audio_url:
                dl = await client.get(audio_url)
                if dl.status_code != 200 or not dl.content:
                    raise RuntimeError(f"阿里云百炼 TTS 音频下载失败 (HTTP {dl.status_code})")
                ext = ".mp3" if ".mp3" in audio_url.lower() else ".wav"
                return dl.content, ext
            raise RuntimeError(f"阿里云百炼 TTS 响应未包含 audio.url 或 audio.data: {str(data)[:260]}")

        if self.config.provider == "minimax":
            payload = {
                "model": model,
                "text": text,
                "stream": False,
                "voice_setting": {
                    "voice_id": voice,
                    "speed": speed,
                    "vol": 1.0,
                    "pitch": 0,
                },
                "audio_setting": {
                    "sample_rate": 32000,
                    "bitrate": 128000,
                    "format": "mp3",
                    "channel": 1,
                },
                "output_format": "hex",
            }
            resp = await self._post_with_retry(client, url, headers=headers, json_body=payload)
            if resp.status_code != 200:
                raise RuntimeError(
                    f"MiniMax TTS ({model}) 返回 HTTP {resp.status_code}: {_extract_error_snippet(resp)}"
                )
            body = resp.json()
            base_resp = body.get("base_resp") or {}
            if base_resp.get("status_code", 0) != 0:
                raise RuntimeError(
                    f"MiniMax TTS 业务错误 (code={base_resp.get('status_code')}): {base_resp.get('status_msg', '')}"
                )
            audio_val = str((body.get("data") or {}).get("audio") or "").strip()
            if not audio_val:
                raise RuntimeError(f"MiniMax TTS 响应未包含 data.audio: {str(body)[:260]}")
            if audio_val.startswith("http://") or audio_val.startswith("https://"):
                dl = await client.get(audio_val)
                if dl.status_code != 200 or not dl.content:
                    raise RuntimeError(f"MiniMax TTS 音频下载失败 (HTTP {dl.status_code})")
                return dl.content, ".mp3"
            try:
                return bytes.fromhex(audio_val), ".mp3"
            except ValueError as exc:
                raise RuntimeError(f"MiniMax TTS 返回的 hex 音频解码失败: {exc}") from exc

        raise ValueError(f"Unsupported online TTS provider: {self.config.provider}")

    def _max_chunk_chars(self) -> int:
        if self.config.provider == "dashscope":
            return 260
        if self.config.provider == "minimax":
            return 350
        return 420

    async def synthesize_batch(
        self,
        items: list[tuple[str, Path]],
        voice_id: str | None = None,
        language: str | None = None,
        apply_pronunciation_dict: bool = True,
    ) -> dict[Path, int]:
        """Synthesize paragraphs concurrently via cloud TTS API and save normalized 24kHz PCM16 WAVs."""
        if not items:
            return {}

        self._require_api_key()
        voice = (voice_id or "").strip() or self.config.resolve_voice()
        pdict = _load_pronunciation_dict() if apply_pronunciation_dict else {}
        max_chars = self._max_chunk_chars()
        sem = asyncio.Semaphore(max(1, min(8, int(self.config.concurrency or 4))))
        timeout = httpx.Timeout(float(self.config.timeout_seconds or 120.0), connect=20.0)

        async def _synth_one_paragraph(client: httpx.AsyncClient, raw_text: str, out_path: Path) -> tuple[Path, int]:
            synth_text = _apply_pronunciation(raw_text, pdict) if pdict else raw_text
            synth_text = synth_text.strip()
            if not synth_text:
                raise ValueError("Input text is empty after stripping.")
            chunks = _split_tts_chunks(synth_text, max_chars=max_chars)
            parts: list[np.ndarray] = []
            target_sr = 24000
            gap_samples = round(target_sr * 0.14)
            silence = np.zeros(gap_samples, dtype=np.float32)

            for idx, chunk in enumerate(chunks):
                async with sem:
                    raw_bytes, ext = await self._synthesize_chunk_bytes(client, chunk, voice, language)
                arr, _sr = await asyncio.to_thread(_decode_audio_bytes_sync, raw_bytes, ext, target_sr)
                parts.append(arr)
                if idx < len(chunks) - 1 and gap_samples > 0:
                    parts.append(silence)

            full_audio = np.concatenate(parts, axis=0) if len(parts) > 1 else parts[0]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(sf.write, str(out_path), full_audio, target_sr, "PCM_16")
            dur_ms = round(len(full_audio) / max(target_sr, 1) * 1000)
            return out_path, dur_ms

        if self._external_client is not None:
            results = await asyncio.gather(*[_synth_one_paragraph(self._external_client, t, p) for t, p in items])
        else:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                results = await asyncio.gather(*[_synth_one_paragraph(client, t, p) for t, p in items])

        return dict(results)

    async def ping(self) -> tuple[bool, str]:
        """Run a short real synthesis request to verify online TTS endpoint, model, voice, and key."""
        try:
            self._require_api_key()
            voice = self.config.resolve_voice()
            model = self.config.resolve_model()
            base_url = self.config.resolve_base_url()
            timeout = httpx.Timeout(30.0, connect=15.0)
            if self._external_client is not None:
                raw_bytes, ext = await self._synthesize_chunk_bytes(self._external_client, "你好", voice, "Chinese")
            else:
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                    raw_bytes, ext = await self._synthesize_chunk_bytes(client, "你好", voice, "Chinese")
            if not raw_bytes or len(raw_bytes) < 32:
                return False, f"线上 TTS 返回内容过短 ({len(raw_bytes)}B)"
            return (
                True,
                f"线上 TTS OK ({self.config.provider} | {model} | voice={voice} | {base_url} | {len(raw_bytes)}B {ext})",
            )
        except Exception as exc:
            return False, f"线上 TTS 连通失败: {exc}"
