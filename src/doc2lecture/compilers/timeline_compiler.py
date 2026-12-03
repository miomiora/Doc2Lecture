"""Deterministic millisecond compiler for local FFmpeg timeline.json and UTF-8 SRT subtitles."""

from __future__ import annotations

import re

from doc2lecture.schemas.stage3 import (
    AudioManifest,
    AudioParagraphItem,
    ParagraphAlignment,
    Storyboard,
    SubtitleEntry,
    Timeline,
    TimelineAudio,
    TimelineScene,
    TimelineSource,
    TimelineSubtitles,
    TimelineValidationReport,
    TransitionSpec,
)
from doc2lecture.schemas.stage4 import ProducedAsset


_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？；!?;\n])|(?<=[，、,])")
_STRIP_PUNCT_RE = re.compile(r"[\s，。！？；：、“”‘’\"'（）()\[\]【】,.!?;:\-—…]+")


def _clean_token(text: str) -> str:
    return _STRIP_PUNCT_RE.sub("", text).lower()


def split_into_subtitle_clauses(text: str, max_chars: int = 24) -> list[str]:
    """Split narration into readable subtitle lines without losing wording."""
    raw_parts = [seg.strip() for seg in _CLAUSE_SPLIT_RE.split(text.strip()) if seg and seg.strip()]
    if not raw_parts:
        return [text.strip()] if text.strip() else []

    merged: list[str] = []
    buf = ""
    for part in raw_parts:
        # Clean trailing punctuation on display line while keeping internal clarity
        if not buf:
            buf = part
        elif len(buf) + len(part) <= max_chars:
            buf = buf + part
        else:
            merged.append(buf)
            buf = part
    if buf:
        merged.append(buf)

    # Hard-wrap any still-overlong clause without breaking ASCII words
    final_clauses: list[str] = []
    for clause in merged:
        stripped = clause.strip(" ，。！？；、,.!?;:")
        if not stripped:
            continue
        while len(stripped) > max_chars + 6:
            cut = max_chars
            while cut < len(stripped) - 1 and stripped[cut - 1].isascii() and stripped[cut].isascii():
                cut += 1
            final_clauses.append(stripped[:cut].strip())
            stripped = stripped[cut:].strip()
        if stripped:
            final_clauses.append(stripped)
    return final_clauses


def align_paragraph_subtitles(
    para_audio: AudioParagraphItem,
    narration: str,
    alignment: ParagraphAlignment | None,
    max_chars_per_line: int = 24,
) -> list[tuple[int, int, str]]:
    """Map subtitle clauses to millisecond intervals anchored on aligned words (never fabricating word alignments)."""
    clauses = split_into_subtitle_clauses(narration, max_chars=max_chars_per_line)
    if not clauses:
        return []

    p_start = para_audio.start_ms
    p_end = para_audio.end_ms
    if p_end <= p_start:
        return []

    # Build character-offset -> aligned word timestamp anchors when available
    aligned_words = [
        w for w in (alignment.words if alignment else [])
        if w.aligned and w.end_ms > w.start_ms
    ]

    clean_clauses = [_clean_token(c) for c in clauses]
    total_clean_chars = sum(max(len(c), 1) for c in clean_clauses)

    if not aligned_words:
        # Paragraph-level boundary fallback when no word alignment is available
        spans: list[tuple[int, int, str]] = []
        cursor = p_start
        remaining_chars = total_clean_chars
        for idx, (clause, c_clean) in enumerate(zip(clauses, clean_clauses, strict=True)):
            weight = max(len(c_clean), 1)
            if idx == len(clauses) - 1:
                end = p_end
            else:
                dur = round((p_end - cursor) * (weight / max(remaining_chars, 1)))
                end = min(p_end - (len(clauses) - 1 - idx) * 100, max(cursor + 120, cursor + dur))
            spans.append((cursor, end, clause))
            cursor = end
            remaining_chars -= weight
        return spans

    # Match aligned words monotonically onto character offsets of cleaned narration
    word_char_anchors: list[tuple[int, int, int]] = []  # (char_pos, abs_start_ms, abs_end_ms)
    # Detect whether word timestamps in audio alignment are paragraph-relative or lesson-absolute
    first_w_start = aligned_words[0].start_ms
    last_w_end = aligned_words[-1].end_ms
    is_relative = (p_start > 500 and first_w_start < p_start and last_w_end <= (p_end - p_start) + 200)
    offset_ms = p_start if is_relative else 0

    joined_clean = "".join(clean_clauses)
    search_pos = 0
    for w in aligned_words:
        w_tok = _clean_token(w.word)
        if not w_tok:
            continue
        found = joined_clean.find(w_tok, search_pos)
        if found >= 0 and found - search_pos <= 25:
            abs_s = max(p_start, min(p_end, w.start_ms + offset_ms))
            abs_e = max(abs_s + 20, min(p_end, w.end_ms + offset_ms))
            word_char_anchors.append((found, abs_s, abs_e))
            search_pos = found + len(w_tok)

    if not word_char_anchors:
        return align_paragraph_subtitles(para_audio, narration, None, max_chars_per_line)

    spans = []
    char_cursor = 0
    prev_end = p_start
    for idx, (clause, c_clean) in enumerate(zip(clauses, clean_clauses, strict=True)):
        c_start_char = char_cursor
        c_end_char = char_cursor + len(c_clean)
        char_cursor = c_end_char

        in_range = [a for a in word_char_anchors if c_start_char <= a[0] < max(c_end_char, c_start_char + 1)]
        if in_range:
            s_ms = max(prev_end, in_range[0][1]) if idx > 0 else p_start
            e_ms = in_range[-1][2]
        else:
            # Partial alignment: keep anchored neighbors, clamp smoothly between prev_end and next anchored clause
            next_anchored = [a for a in word_char_anchors if a[0] >= c_end_char]
            ceil_ms = next_anchored[0][1] if next_anchored else p_end
            s_ms = prev_end
            e_ms = max(s_ms + 120, min(p_end, (s_ms + ceil_ms) // 2 if next_anchored else p_end))

        if idx == len(clauses) - 1:
            e_ms = max(s_ms + 80, p_end)
        elif e_ms <= s_ms:
            e_ms = min(p_end, s_ms + 150)

        spans.append((s_ms, e_ms, clause))
        prev_end = e_ms

    return spans


def _ms_to_srt_time(ms: int) -> str:
    ms = max(0, ms)
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_srt(entries: list[SubtitleEntry]) -> str:
    blocks: list[str] = []
    for item in entries:
        blocks.append(
            f"{item.index}\n{_ms_to_srt_time(item.start_ms)} --> {_ms_to_srt_time(item.end_ms)}\n{item.text}\n"
        )
    return "\n".join(blocks)


def compile_timeline_and_srt(
    storyboard: Storyboard,
    audio_manifest: AudioManifest,
    alignments: dict[str, ParagraphAlignment],
    narration_by_pid: dict[str, str],
    produced_assets: dict[str, ProducedAsset] | None = None,
    profile: str = "1080p30",
    subtitle_mode: str = "burn",
    max_subtitle_chars: int = 24,
) -> tuple[Timeline, list[SubtitleEntry], str, TimelineValidationReport]:
    """Compile zero-drift video timeline.json and aligned SRT subtitles."""
    errors: list[str] = []
    warnings: list[str] = []

    if not storyboard.scenes:
        errors.append("Storyboard contains 0 scenes.")

    total_audio_ms = audio_manifest.total_duration_ms
    if total_audio_ms <= 0 and audio_manifest.paragraphs:
        last_p = audio_manifest.paragraphs[-1]
        total_audio_ms = last_p.end_ms + last_p.gap_after_ms

    # 1. Build Timeline scenes with exact xfade overlap compensation
    timeline_scenes: list[TimelineScene] = []
    scenes = storyboard.scenes
    n_scenes = len(scenes)

    for i, sc in enumerate(scenes):
        asset_id = sc.asset_ids[0] if sc.asset_ids else f"ASSET-{i + 1:03d}"
        prod = produced_assets.get(asset_id) if produced_assets else None

        if prod and prod.staged_timeline_rel_path:
            source = TimelineSource(
                type=prod.staged_timeline_source_type,
                path=prod.staged_timeline_rel_path,
            )
        else:
            # Pre-Stage4 placeholder path (updated deterministically once Stage 4 renders assets)
            source = TimelineSource(type="image", path=f"assets/{asset_id}.png")

        base_span = sc.audio_end_ms - sc.audio_start_ms
        if base_span <= 0:
            errors.append(f"Scene {sc.scene_id} has non-positive audio span: {base_span}ms.")

        if i < n_scenes - 1:
            raw_t = sc.transition_out
            if raw_t.type == "cut" or raw_t.duration_ms <= 0:
                trans = TransitionSpec(type="cut", duration_ms=0)
                t_ms = 0
            else:
                # Clamp transition to at most 1/3 of current or next scene span to prevent xfade errors
                next_span = scenes[i + 1].audio_end_ms - scenes[i + 1].audio_start_ms
                max_safe_t = min(1000, max(0, base_span // 3), max(0, next_span // 3))
                t_ms = min(raw_t.duration_ms, max_safe_t)
                if t_ms < 100:
                    trans = TransitionSpec(type="cut", duration_ms=0)
                    t_ms = 0
                else:
                    trans = TransitionSpec(type=raw_t.type, duration_ms=t_ms)
            start_ms = sc.audio_start_ms
            duration_ms = (scenes[i + 1].audio_start_ms - start_ms) + t_ms
        else:
            trans = None
            t_ms = 0
            start_ms = sc.audio_start_ms
            duration_ms = total_audio_ms - start_ms

        if prod and prod.staged_timeline_source_type == "video" and prod.duration_ms < duration_ms:
            errors.append(
                f"Motion video asset {asset_id} duration ({prod.duration_ms}ms) < scene {sc.scene_id} duration ({duration_ms}ms); looping is forbidden."
            )

        timeline_scenes.append(
            TimelineScene(
                scene_id=sc.scene_id,
                start_ms=start_ms,
                duration_ms=duration_ms,
                source=source,
                transition_out=trans,
            )
        )

    # Verify timeline continuity & effective duration invariant
    effective_duration_ms = 0
    for i, ts in enumerate(timeline_scenes):
        if i == 0 and ts.start_ms != 0:
            errors.append(f"First timeline scene must start at 0ms, got {ts.start_ms}ms.")
        if ts.duration_ms <= 0:
            errors.append(f"Timeline scene {ts.scene_id} has non-positive duration {ts.duration_ms}ms.")
        overlap = ts.transition_out.duration_ms if ts.transition_out else 0
        if i < len(timeline_scenes) - 1:
            expected_next_start = ts.start_ms + ts.duration_ms - overlap
            actual_next_start = timeline_scenes[i + 1].start_ms
            if expected_next_start != actual_next_start:
                errors.append(
                    f"Discontinuity between {ts.scene_id} and {timeline_scenes[i + 1].scene_id}: expected next start {expected_next_start}ms, got {actual_next_start}ms."
                )
        effective_duration_ms += ts.duration_ms - overlap

    drift_ms = effective_duration_ms - total_audio_ms
    if abs(drift_ms) > 5:
        errors.append(f"Effective video duration ({effective_duration_ms}ms) drifted from audio ({total_audio_ms}ms) by {drift_ms}ms.")

    # 2. Build Subtitle entries monotonically across paragraphs
    subtitles: list[SubtitleEntry] = []
    sub_idx = 1
    last_sub_end = 0
    for p_audio in audio_manifest.paragraphs:
        text = narration_by_pid.get(p_audio.paragraph_id, p_audio.narration)
        align = alignments.get(p_audio.paragraph_id)
        if align and align.alignment_status == "PARTIAL":
            warnings.append(f"Paragraph {p_audio.paragraph_id} had PARTIAL word alignment; unaligned spans were boundary-clamped.")
        raw_spans = align_paragraph_subtitles(p_audio, text, align, max_chars_per_line=max_subtitle_chars)
        for s_ms, e_ms, line in raw_spans:
            s_clamped = max(last_sub_end, s_ms)
            e_clamped = min(total_audio_ms, max(s_clamped + 80, e_ms))
            if e_clamped <= total_audio_ms:
                subtitles.append(
                    SubtitleEntry(index=sub_idx, start_ms=s_clamped, end_ms=e_clamped, text=line)
                )
                sub_idx += 1
                last_sub_end = e_clamped

    timeline = Timeline(
        lesson_id=storyboard.lesson_id,
        profile=profile,  # type: ignore[arg-type]
        audio=TimelineAudio(path="assets/narration.wav"),
        subtitles=TimelineSubtitles(path="assets/lesson.srt", mode=subtitle_mode),  # type: ignore[arg-type]
        scenes=timeline_scenes,
    )
    srt_text = format_srt(subtitles)
    validation = TimelineValidationReport(
        lesson_id=storyboard.lesson_id,
        is_valid=(len(errors) == 0),
        expected_audio_duration_ms=total_audio_ms,
        effective_video_duration_ms=effective_duration_ms,
        drift_ms=drift_ms,
        subtitle_count=len(subtitles),
        errors=errors,
        warnings=warnings,
    )
    return timeline, subtitles, srt_text, validation
