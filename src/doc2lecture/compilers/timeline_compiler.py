"""Deterministic millisecond compiler for local FFmpeg timeline.json and UTF-8 SRT subtitles."""

from __future__ import annotations

from difflib import SequenceMatcher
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


_HARD_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?;\n])")
_SOFT_CLAUSE_SPLIT_RE = re.compile(r"(?<=[，、,])")
_STRIP_PUNCT_RE = re.compile(r"[\s，。！？；：、“”‘’\"'（）()\[\]【】,.!?;:\-—…]+")


def _clean_token(text: str) -> str:
    return _STRIP_PUNCT_RE.sub("", text).lower()


def split_into_subtitle_clauses(text: str, max_chars: int = 24) -> list[str]:
    """Split narration into readable subtitle lines without merging across hard sentence boundaries.

    Never joins a new sentence (e.g. '第一步…' / '第二步…') onto the tail of a preceding sentence,
    preventing speech-beat trigger timestamps from being dragged several seconds early.
    """
    raw_sentences = [seg.strip() for seg in _HARD_SENTENCE_SPLIT_RE.split(text.strip()) if seg and seg.strip()]
    if not raw_sentences:
        return [text.strip()] if text.strip() else []

    merged: list[str] = []
    for sent in raw_sentences:
        soft_parts = [seg.strip() for seg in _SOFT_CLAUSE_SPLIT_RE.split(sent) if seg and seg.strip()]
        if not soft_parts:
            continue
        buf = ""
        for part in soft_parts:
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
            while cut < len(stripped) and stripped[cut - 1].isascii() and stripped[cut].isascii():
                cut += 1
            if cut >= len(stripped):
                break
            final_clauses.append(stripped[:cut].strip())
            stripped = stripped[cut:].strip()
        if stripped:
            final_clauses.append(stripped)
    return final_clauses


def align_text_segments(
    para_audio: AudioParagraphItem,
    segments: list[str],
    alignment: ParagraphAlignment | None,
) -> list[tuple[int, int, str]]:
    """Align arbitrary ordered text segments (sentences or clauses) onto millisecond audio intervals.

    Uses monotone sequence alignment (SequenceMatcher) over the flattened character stream of
    aligned words so pronunciation-dict expansions, numerals, English identifiers, or markup tokens
    cannot derail downstream anchors.
    """
    valid_segments = [s for s in segments if s and s.strip()]
    if not valid_segments:
        return []

    p_start = para_audio.start_ms
    p_end = para_audio.end_ms
    if p_end <= p_start:
        return []

    clean_segs = [_clean_token(s) for s in valid_segments]
    total_clean_chars = sum(max(len(c), 1) for c in clean_segs)

    aligned_words = [
        w for w in (alignment.words if alignment else [])
        if w.aligned and w.end_ms > w.start_ms
    ]

    if not aligned_words:
        spans: list[tuple[int, int, str]] = []
        cursor = p_start
        remaining_chars = total_clean_chars
        for idx, (seg, c_clean) in enumerate(zip(valid_segments, clean_segs, strict=True)):
            weight = max(len(c_clean), 1)
            if idx == len(valid_segments) - 1:
                end = p_end
            else:
                dur = round((p_end - cursor) * (weight / max(remaining_chars, 1)))
                end = min(p_end - (len(valid_segments) - 1 - idx) * 100, max(cursor + 120, cursor + dur))
            spans.append((cursor, end, seg))
            cursor = end
            remaining_chars -= weight
        return spans

    # Detect whether word timestamps in audio alignment are paragraph-relative or lesson-absolute
    first_w_start = aligned_words[0].start_ms
    last_w_end = aligned_words[-1].end_ms
    is_relative = (p_start > 500 and first_w_start < p_start and last_w_end <= (p_end - p_start) + 200)
    offset_ms = p_start if is_relative else 0

    aligned_chars: list[str] = []
    aligned_spans: list[tuple[int, int]] = []
    for w in aligned_words:
        w_tok = _clean_token(w.word)
        if not w_tok:
            continue
        abs_s = max(p_start, min(p_end, w.start_ms + offset_ms))
        abs_e = max(abs_s + 20, min(p_end, w.end_ms + offset_ms))
        n_ch = len(w_tok)
        for k, ch in enumerate(w_tok):
            c_s = abs_s + round((abs_e - abs_s) * (k / n_ch))
            c_e = abs_s + round((abs_e - abs_s) * ((k + 1) / n_ch))
            c_e = max(c_s + 1, min(p_end, c_e))
            aligned_chars.append(ch)
            aligned_spans.append((c_s, c_e))

    joined_clean = "".join(clean_segs)
    if not aligned_chars or not joined_clean:
        return align_text_segments(para_audio, valid_segments, None)

    matcher = SequenceMatcher(None, joined_clean, "".join(aligned_chars), autojunk=False)
    char_anchors: list[tuple[int, int, int]] = []  # (char_pos, abs_start_ms, abs_end_ms)
    for block in matcher.get_matching_blocks():
        if block.size <= 0:
            continue
        for k in range(block.size):
            a_s, a_e = aligned_spans[block.b + k]
            char_anchors.append((block.a + k, a_s, a_e))

    if not char_anchors:
        return align_text_segments(para_audio, valid_segments, None)

    total_len = len(joined_clean)
    anchor_positions = [a[0] for a in char_anchors]

    def _interp_ms(char_pos: int, *, prefer_end: bool) -> int:
        # Binary search for surrounding matched character anchors
        lo, hi = 0, len(anchor_positions)
        while lo < hi:
            mid = (lo + hi) // 2
            if anchor_positions[mid] < char_pos:
                lo = mid + 1
            else:
                hi = mid
        if lo < len(char_anchors) and char_anchors[lo][0] == char_pos:
            return char_anchors[lo][2] if prefer_end else char_anchors[lo][1]
        left_pos, left_ms = (char_anchors[lo - 1][0], char_anchors[lo - 1][2]) if lo > 0 else (0, p_start)
        right_pos, right_ms = (char_anchors[lo][0], char_anchors[lo][1]) if lo < len(char_anchors) else (total_len, p_end)
        if right_pos <= left_pos:
            return max(p_start, min(p_end, left_ms))
        frac = max(0.0, min(1.0, (char_pos - left_pos) / float(right_pos - left_pos)))
        return max(p_start, min(p_end, round(left_ms + (right_ms - left_ms) * frac)))

    spans = []
    char_cursor = 0
    prev_end = p_start
    for idx, (seg, c_clean) in enumerate(zip(valid_segments, clean_segs, strict=True)):
        c_start_char = char_cursor
        c_end_char = char_cursor + len(c_clean)
        char_cursor = c_end_char

        in_range = [a for a in char_anchors if c_start_char <= a[0] < max(c_end_char, c_start_char + 1)]
        if idx == 0:
            s_ms = p_start
        elif in_range and in_range[0][0] == c_start_char:
            s_ms = max(prev_end, in_range[0][1])
        else:
            s_ms = max(prev_end, _interp_ms(c_start_char, prefer_end=False))

        if idx == len(valid_segments) - 1:
            e_ms = max(s_ms + 80, p_end)
        else:
            if in_range and c_end_char > c_start_char and in_range[-1][0] == c_end_char - 1:
                e_ms = in_range[-1][2]
            else:
                e_ms = _interp_ms(c_end_char, prefer_end=True)
            if e_ms <= s_ms:
                e_ms = min(p_end, s_ms + 150)

        s_ms = min(s_ms, p_end)
        e_ms = max(s_ms + 40, min(p_end, e_ms)) if idx < len(valid_segments) - 1 else max(s_ms + 40, p_end)
        spans.append((s_ms, e_ms, seg))
        prev_end = e_ms

    return spans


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
    return align_text_segments(para_audio, clauses, alignment)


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
