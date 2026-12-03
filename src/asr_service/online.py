"""Online cloud ASR & word/segment timestamp extraction (zero local GPU VRAM required).

Supports:
- `openai_compat`: OpenAI Whisper / Groq / SiliconFlow SenseVoice / Faster-Whisper-Server (`POST /audio/transcriptions`)
- `dashscope`: Alibaba Cloud Model Studio `qwen3-asr-flash` (OpenAI-compatible multimodal `input_audio`)
- `disabled`: Skip ASR & forced alignment completely (paragraph-exact proportional timing fallback)
"""

from __future__ import annotations

import asyncio
import base64
import io
import random
import re
import tempfile
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import soundfile as sf

from doc2lecture.config import ASRConfig, LLMConfig, TTSConfig
from media_common.ffmpeg_utils import run_ffmpeg

_RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}
_TOKEN_RE = re.compile(r"[A-Za-z0-9_+\-]+|[\u4e00-\u9fff]")


def _audio_duration_ms(audio_path: Path) -> int:
    try:
        info = sf.info(str(audio_path))
        return max(0, round(info.duration * 1000))
    except Exception:
        return 0


def _normalize_iso_language(lang: str | None) -> str | None:
    if not lang:
        return None
    low = lang.strip().lower()
    if low in ("chinese", "zh", "zh-cn", "zh-tw"):
        return "zh"
    if low in ("english", "en", "en-us", "en-gb"):
        return "en"
    if len(low) == 2 and low.isalpha():
        return low
    return None


def _prepare_compact_wav_bytes_sync(audio_path: Path, max_bytes: int = 18 * 1024 * 1024) -> bytes:
    """Return WAV bytes directly when small, or downmix to 16kHz mono PCM16 WAV for fast cloud upload."""
    if audio_path.exists() and audio_path.stat().st_size <= max_bytes:
        # Downsample large 48kHz files > 2MB to 16kHz mono to speed up cloud ASR upload significantly
        if audio_path.stat().st_size <= 2 * 1024 * 1024:
            return audio_path.read_bytes()
    with tempfile.TemporaryDirectory(prefix="d2l_asr_") as tmpdir:
        out_wav = Path(tmpdir) / "asr_16k.wav"
        code, _, err = run_ffmpeg(
            [
                "-y",
                "-i",
                str(audio_path),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(out_wav),
            ],
            timeout=60.0,
        )
        if code == 0 and out_wav.exists() and out_wav.stat().st_size > 44:
            return out_wav.read_bytes()
    return audio_path.read_bytes()


def _extract_error_snippet(resp: httpx.Response) -> str:
    try:
        j = resp.json()
        if isinstance(j, dict):
            err = j.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err)[:260]
            if j.get("message"):
                return str(j["message"])[:260]
    except Exception:
        pass
    return (resp.text or "")[:260]


def _build_alignment_from_verbose_json(payload: dict[str, Any], dur_ms: int) -> dict[str, Any]:
    """Convert OpenAI verbose_json words or segments into Doc2Lecture ParagraphAlignment format."""
    raw_words = payload.get("words")
    words_out: list[dict[str, Any]] = []
    last_end = 0

    if isinstance(raw_words, list) and raw_words:
        for item in raw_words:
            if not isinstance(item, dict):
                continue
            w_text = str(item.get("word") or item.get("text") or "").strip()
            s_val = item.get("start")
            e_val = item.get("end")
            if not w_text or s_val is None or e_val is None:
                continue
            s_ms = max(last_end, round(float(s_val) * 1000))
            e_ms = round(float(e_val) * 1000)
            if dur_ms > 0:
                s_ms = min(s_ms, dur_ms)
                e_ms = min(e_ms, dur_ms)
            if e_ms <= s_ms:
                e_ms = min(dur_ms, s_ms + 20) if dur_ms > 0 else s_ms + 20
            if e_ms > s_ms:
                last_end = e_ms
                words_out.append(
                    {
                        "word": w_text,
                        "start_ms": s_ms,
                        "end_ms": e_ms,
                        "confidence": 0.9,
                        "aligned": True,
                    }
                )
        if words_out:
            return {
                "alignment_status": "FULL",
                "duration_ms": dur_ms,
                "words": words_out,
            }

    # Fallback: expand segment timestamps into token anchors so subtitles remain segment-accurate
    raw_segments = payload.get("segments")
    if isinstance(raw_segments, list) and raw_segments:
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            seg_text = str(seg.get("text") or "").strip()
            s_val = seg.get("start")
            e_val = seg.get("end")
            if not seg_text or s_val is None or e_val is None:
                continue
            seg_s = max(last_end, round(float(s_val) * 1000))
            seg_e = round(float(e_val) * 1000)
            if dur_ms > 0:
                seg_s = min(seg_s, dur_ms)
                seg_e = min(seg_e, dur_ms)
            if seg_e <= seg_s:
                continue
            tokens = _TOKEN_RE.findall(seg_text)
            if not tokens:
                continue
            span = seg_e - seg_s
            total_weight = sum(max(1, len(tok)) for tok in tokens)
            cursor = seg_s
            rem_weight = total_weight
            for idx, tok in enumerate(tokens):
                w_len = max(1, len(tok))
                if idx == len(tokens) - 1:
                    t_end = seg_e
                else:
                    step = max(20, round((seg_e - cursor) * (w_len / max(rem_weight, 1))))
                    t_end = min(seg_e, cursor + step)
                if t_end > cursor:
                    words_out.append(
                        {
                            "word": tok,
                            "start_ms": cursor,
                            "end_ms": t_end,
                            "confidence": 0.75,
                            "aligned": True,
                        }
                    )
                    cursor = t_end
                    last_end = t_end
                rem_weight -= w_len
        if words_out:
            return {
                "alignment_status": "PARTIAL",
                "duration_ms": dur_ms,
                "words": words_out,
            }

    return {
        "alignment_status": "SKIPPED",
        "duration_ms": dur_ms,
        "words": [],
    }


class OnlineASREngine:
    """Async cloud ASR & timestamp alignment engine (single-pass transcribe + align when supported)."""

    def __init__(
        self,
        asr_config: ASRConfig,
        tts_config: TTSConfig | None = None,
        llm_config: LLMConfig | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = asr_config
        self.tts_config = tts_config
        self.llm_config = llm_config
        self._external_client = http_client
        self._supports_verbose_json: bool = True

    def _require_api_key(self) -> str:
        key = self.config.resolve_api_key(tts_cfg=self.tts_config, llm_cfg=self.llm_config)
        if not key:
            raise RuntimeError(
                f"线上 ASR ({self.config.provider}) 尚未配置 API Key，"
                f"请在 Web UI「画面与声音偏好」填写或在 .env 设置 {self.config.api_key_env}。"
            )
        return key

    def _endpoint_for(self) -> str:
        base = self.config.resolve_base_url().rstrip("/")
        if self.config.provider == "openai_compat":
            return base if base.endswith("/audio/transcriptions") else f"{base}/audio/transcriptions"
        if self.config.provider == "dashscope":
            return base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        raise ValueError(f"Unsupported online ASR provider: {self.config.provider}")

    async def _post_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        data: Any = None,
        files: Any = None,
        max_retries: int = 3,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                resp = await client.post(url, headers=headers, json=json_body, data=data, files=files)
                if resp.status_code in (401, 403):
                    raise RuntimeError(
                        f"线上 ASR ({self.config.provider}) 鉴权失败 (HTTP {resp.status_code}): {_extract_error_snippet(resp)}"
                    )
                if resp.status_code in _RETRYABLE_STATUS and attempt < max_retries:
                    backoff = min(20.0, 1.5 * (2**attempt) + random.uniform(0.1, 0.6))
                    await asyncio.sleep(backoff)
                    continue
                return resp
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt >= max_retries:
                    raise RuntimeError(f"线上 ASR ({self.config.provider}) 网络/超时异常: {exc}") from exc
                backoff = min(20.0, 1.5 * (2**attempt) + random.uniform(0.1, 0.6))
                await asyncio.sleep(backoff)
        raise RuntimeError(f"线上 ASR 请求失败: {last_exc}")

    async def transcribe_and_align(
        self,
        audio_path: Path,
        reference_text: str,
        language: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return (asr_result, alignment_result) in a single cloud API call whenever possible."""
        dur_ms = _audio_duration_ms(audio_path)
        if self.config.is_disabled():
            return (
                {"text": "", "language": language or "", "duration_ms": dur_ms, "skipped": True},
                {"alignment_status": "SKIPPED", "duration_ms": dur_ms, "words": []},
            )

        api_key = self._require_api_key()
        url = self._endpoint_for()
        model = self.config.resolve_model()
        wav_bytes = await asyncio.to_thread(_prepare_compact_wav_bytes_sync, audio_path)
        iso_lang = _normalize_iso_language(language or self.config.language)
        timeout = httpx.Timeout(float(self.config.timeout_seconds or 120.0), connect=20.0)

        async def _call(client: httpx.AsyncClient) -> tuple[dict[str, Any], dict[str, Any]]:
            if self.config.provider == "openai_compat":
                headers = {"Authorization": f"Bearer {api_key}"}

                def _build_multipart(verbose: bool) -> list[tuple[str, Any]]:
                    parts: list[tuple[str, Any]] = [
                        ("model", (None, model)),
                        ("response_format", (None, "verbose_json" if verbose else "json")),
                    ]
                    if iso_lang:
                        parts.append(("language", (None, iso_lang)))
                    if verbose:
                        parts.append(("timestamp_granularities[]", (None, "word")))
                        parts.append(("timestamp_granularities[]", (None, "segment")))
                    parts.append(("file", (audio_path.name or "audio.wav", wav_bytes, "audio/wav")))
                    return parts

                use_verbose = self._supports_verbose_json
                resp = await self._post_with_retry(
                    client,
                    url,
                    headers=headers,
                    files=_build_multipart(use_verbose),
                )
                if use_verbose and resp.status_code in (400, 422):
                    # Upstream (e.g. SiliconFlow SenseVoiceSmall or gpt-4o-transcribe) may only support json
                    self._supports_verbose_json = False
                    resp = await self._post_with_retry(
                        client,
                        url,
                        headers=headers,
                        files=_build_multipart(False),
                    )
                if resp.status_code != 200:
                    raise RuntimeError(
                        f"线上 ASR (openai_compat/{model}) 返回 HTTP {resp.status_code}: {_extract_error_snippet(resp)}"
                    )
                payload = resp.json()
                text = str(payload.get("text") or "").strip()
                lang_out = str(payload.get("language") or iso_lang or "")
                alignment = _build_alignment_from_verbose_json(payload, dur_ms)
                return (
                    {"text": text, "language": lang_out, "duration_ms": dur_ms},
                    alignment,
                )

            if self.config.provider == "dashscope":
                b64 = base64.b64encode(wav_bytes).decode("ascii")
                headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                }
                body: dict[str, Any] = {
                    "model": model,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_audio",
                                    "input_audio": {
                                        "data": f"data:audio/wav;base64,{b64}",
                                    },
                                }
                            ],
                        }
                    ],
                    "stream": False,
                }
                resp = await self._post_with_retry(client, url, headers=headers, json_body=body)
                if resp.status_code != 200:
                    raise RuntimeError(
                        f"阿里云百炼 ASR ({model}) 返回 HTTP {resp.status_code}: {_extract_error_snippet(resp)}"
                    )
                payload = resp.json()
                choices = payload.get("choices") or []
                msg_content = (choices[0].get("message") or {}).get("content") if choices else ""
                if isinstance(msg_content, list):
                    text = "".join(str(p.get("text", "")) for p in msg_content if isinstance(p, dict)).strip()
                else:
                    text = str(msg_content or "").strip()
                return (
                    {"text": text, "language": iso_lang or "", "duration_ms": dur_ms},
                    {"alignment_status": "SKIPPED", "duration_ms": dur_ms, "words": []},
                )

            raise ValueError(f"Unsupported online ASR provider: {self.config.provider}")

        if self._external_client is not None:
            return await _call(self._external_client)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            return await _call(client)

    async def ping(self) -> tuple[bool, str]:
        """Verify online ASR connectivity using a short generated 16kHz test tone WAV."""
        if self.config.is_disabled():
            return True, "ASR 已关闭（disabled：跳过校核与强制对齐，按段落精确时长切分字幕）"
        try:
            self._require_api_key()
            sr = 16000
            t = np.linspace(0, 0.5, sr // 2, endpoint=False, dtype=np.float32)
            tone = (0.05 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
            with tempfile.TemporaryDirectory(prefix="d2l_asr_ping_") as tmpdir:
                wav_p = Path(tmpdir) / "ping.wav"
                sf.write(str(wav_p), tone, sr, subtype="PCM_16")
                asr_res, al_res = await self.transcribe_and_align(wav_p, "测试", language="zh")
            model = self.config.resolve_model()
            base_url = self.config.resolve_base_url()
            align_note = (
                "支持词级时间戳"
                if self._supports_verbose_json and self.config.provider == "openai_compat"
                else "纯转写校核（字幕按段落精确边界自动切分）"
            )
            return (
                True,
                f"线上 ASR OK ({self.config.provider} | {model} | {base_url} | {align_note} | status={al_res.get('alignment_status')})",
            )
        except Exception as exc:
            return False, f"线上 ASR 连通失败: {exc}"
