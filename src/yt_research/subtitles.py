"""Pure-stdlib WebVTT (.vtt) and SubRip (.srt) subtitle parser for local import."""

from __future__ import annotations

import html
from pathlib import Path
import re
from typing import Any

TIMING_RE = re.compile(
    r"^(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*"
    r"(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})(?:\s.*)?$"
)
TAG_RE = re.compile(r"<[^>]+>")
YTDLP_BRACKET_ID_RE = re.compile(r"\[([\w-]{11})\]")
LANG_SUFFIX_RE = re.compile(r"\.([a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,4})?)$")


def parse_timestamp_seconds(raw: str) -> float:
    """Parse HH:MM:SS.mmm or MM:SS.mmm (with . or ,) into float seconds."""
    cleaned = raw.strip().replace(",", ".")
    parts = cleaned.split(":")
    if len(parts) == 3:
        hours, minutes, secs = int(parts[0]), int(parts[1]), float(parts[2])
        return round(hours * 3600 + minutes * 60 + secs, 3)
    if len(parts) == 2:
        minutes, secs = int(parts[0]), float(parts[1])
        return round(minutes * 60 + secs, 3)
    raise ValueError(f"Invalid subtitle timestamp: {raw!r}")


def _clean_cue_lines(lines: list[str]) -> list[str]:
    cleaned: list[str] = []
    for line in lines:
        no_tags = TAG_RE.sub("", line)
        unescaped = html.unescape(no_tags)
        normalized = " ".join(unescaped.split()).strip()
        if normalized:
            cleaned.append(normalized)
    return cleaned


def parse_subtitle_text(content: str) -> list[dict[str, Any]]:
    """Parse WebVTT or SRT text into [{text, start, duration}, ...] cue segments.

    Handles YouTube's rolling auto-caption VTT format by deduplicating repeated lines
    carried over from the immediately preceding cue.
    """
    text = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", text.strip())

    raw_cues: list[dict[str, Any]] = []
    for block in blocks:
        lines = [line.rstrip() for line in block.split("\n")]
        if not lines:
            continue
        first = lines[0].strip()
        if first.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue

        timing_idx = None
        match = None
        for idx, line in enumerate(lines[:3]):
            m = TIMING_RE.match(line.strip())
            if m:
                timing_idx = idx
                match = m
                break
        if timing_idx is None or match is None:
            continue

        start = parse_timestamp_seconds(match.group("start"))
        end = parse_timestamp_seconds(match.group("end"))
        duration = round(max(0.0, end - start), 3)
        cue_lines = _clean_cue_lines(lines[timing_idx + 1 :])
        if not cue_lines:
            continue
        raw_cues.append({"start": start, "duration": duration, "lines": cue_lines})

    # Deduplicate YouTube rolling captions (where line 1 repeats the previous cue's last line)
    segments: list[dict[str, Any]] = []
    prev_lines: list[str] = []
    for cue in raw_cues:
        lines = cue["lines"]
        if prev_lines and lines == prev_lines:
            continue
        if prev_lines and lines[0] == prev_lines[-1]:
            new_lines = lines[1:]
        else:
            new_lines = lines

        prev_lines = lines
        joined = " ".join(new_lines).strip()
        if not joined:
            continue
        if segments and segments[-1]["text"] == joined and abs(cue["start"] - segments[-1]["start"]) < 1.0:
            continue

        segments.append(
            {
                "text": joined,
                "start": cue["start"],
                "duration": cue["duration"] if cue["duration"] > 0 else 2.0,
            }
        )

    if not segments:
        raise ValueError("No valid subtitle cues found in file.")
    return segments


def parse_subtitle_file(path: Path) -> list[dict[str, Any]]:
    """Read and parse a local .vtt or .srt subtitle file."""
    suffix = path.suffix.lower()
    if suffix not in (".vtt", ".srt"):
        raise ValueError(f"Unsupported subtitle format {suffix!r}; expected .vtt or .srt.")
    return parse_subtitle_text(path.read_text(encoding="utf-8", errors="replace"))


def infer_metadata_from_filename(path: Path) -> dict[str, str | None]:
    """Infer video_id, clean title, and language code from a subtitle filename.

    Supports common yt-dlp naming like:
      'Camera Calibration [bs81DNsMrnM].en.vtt'
      'bs81DNsMrnM.en.srt'
    """
    stem = path.stem  # strips .vtt / .srt
    language_code: str | None = None
    lang_match = LANG_SUFFIX_RE.search(stem)
    if lang_match:
        language_code = lang_match.group(1).lower()
        stem = stem[: lang_match.start()]

    video_id: str | None = None
    id_match = YTDLP_BRACKET_ID_RE.search(stem)
    if id_match:
        video_id = id_match.group(1)
        title = (stem[: id_match.start()] + stem[id_match.end() :]).strip(" -_.")
    elif re.fullmatch(r"[\w-]{11}", stem, re.ASCII):
        video_id = stem
        title = ""
    else:
        title = stem.strip(" -_.")

    return {
        "video_id": video_id,
        "title": title or None,
        "language_code": language_code,
    }
