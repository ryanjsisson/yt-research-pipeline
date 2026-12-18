"""Storage layout, index management, and uniquely named video artifact writers."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

INDEX_FILENAME = "index.json"
UNVERIFIED_DIR = "unverified"
TOPICS_DIR = "topics"
REJECTED_DIR = "rejected"


def atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically via a temporary sibling file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".{path.name}.tmp"
    temp.write_text(content, encoding="utf-8")
    temp.replace(path)


def atomic_write_json(path: Path, payload: Any) -> None:
    """Serialize JSON with UTF-8 encoding and write atomically."""
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds + 0.5))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{secs:02}" if hours else f"{minutes:02}:{secs:02}"


def _make_group(segments: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "start": segments[0]["start"],
        "end": max(s["start"] + s["duration"] for s in segments),
        "first_segment": segments[0]["segment_index"],
        "last_segment": segments[-1]["segment_index"],
        "text": " ".join(s["text"].replace("\n", " ").strip() for s in segments),
    }


def group_segments(segments: list[dict[str, Any]], target_seconds: int) -> list[dict[str, Any]]:
    """Group intact cues, preferring sentence ends within 10 seconds of target_seconds."""
    groups: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    for index, segment in enumerate(segments):
        if current:
            elapsed = segment["start"] - current[0]["start"]
            sentence_end = bool(
                re.search(r'[.!?][\)\]"\u201d\u2019]*$', current[-1]["text"].strip())
            )
            if elapsed >= target_seconds and (sentence_end or elapsed >= target_seconds + 10):
                groups.append(_make_group(current))
                current = []
        current.append({**segment, "segment_index": index})
    if current:
        groups.append(_make_group(current))
    return groups


def video_file_paths(folder: Path, slug: str) -> dict[str, Path]:
    """Return uniquely named artifact paths for a video folder."""
    return {
        "transcript": folder / f"{slug}_transcript.txt",
        "source": folder / f"{slug}_source.json",
        "analysis": folder / f"{slug}_analysis.json",
        "engagement": folder / f"{slug}_engagement.json",
        "verification": folder / f"{slug}_verification.json",
    }


def default_verification_record(source: dict[str, Any], slug: str) -> dict[str, Any]:
    """Initial verification record created at ingest time."""
    return {
        "schema_version": 1,
        "video_id": source["video_id"],
        "slug": slug,
        "title": source["title"],
        "url": source["url"],
        "status": "unverified",
        "topic": None,
        "confidence": None,
        "verified_by": None,
        "verified_at": None,
        "summary": "",
        "key_takeaways": [],
        "verified_claims": [],
        "flagged_claims": [],
        "community_signals": [],
        "asr_corrections": [],
        "notes": "",
    }


def write_video_artifacts(
    source: dict[str, Any],
    folder: Path,
    slug: str,
    *,
    paragraph_seconds: int = 30,
    analysis_seconds: int = 300,
    engagement: dict[str, Any] | None = None,
    preserve_verification: bool = True,
) -> tuple[int, int, dict[str, Path]]:
    """Write uniquely named transcript, source, analysis, engagement, and verification files."""
    folder.mkdir(parents=True, exist_ok=True)
    paths = video_file_paths(folder, slug)

    paragraphs = group_segments(source["segments"], paragraph_seconds)
    sections = group_segments(source["segments"], analysis_seconds)
    for section in sections:
        section["url"] = f'{source["url"]}&t={int(section["start"])}s'

    stats = (engagement or {}).get("stats") or {}
    header_lines = [
        f'Title: {source["title"]}',
        f'Channel: {source.get("channel") or stats.get("channel") or "Unknown"}',
        f'URL: {source["url"]}',
        f'Video ID: {source["video_id"]}',
        f'Language: {source.get("language", "Unknown")} (auto-generated: {source.get("is_generated")})',
    ]
    if stats.get("upload_date"):
        header_lines.append(f'Upload Date: {stats["upload_date"]}')
    if stats.get("view_count") is not None or stats.get("like_count") is not None:
        views = f'{stats["view_count"]:,}' if stats.get("view_count") is not None else "n/a"
        likes = f'{stats["like_count"]:,}' if stats.get("like_count") is not None else "n/a"
        comments_cnt = (
            f'{stats["comment_count"]:,}' if stats.get("comment_count") is not None else "n/a"
        )
        header_lines.append(f"Engagement: {views} views | {likes} likes | {comments_cnt} comments")

    transcript_body = "\n".join(
        f'({format_timestamp(p["start"])}) {p["text"]}' for p in paragraphs
    )
    transcript_text = "\n".join(header_lines) + "\n\nTranscript:\n" + transcript_body + "\n"

    analysis = {
        "video_id": source["video_id"],
        "slug": slug,
        "title": source["title"],
        "channel": source.get("channel") or stats.get("channel"),
        "url": source["url"],
        "language": source.get("language"),
        "is_generated": source.get("is_generated"),
        "target_section_seconds": analysis_seconds,
        "sections": sections,
    }

    enriched_source = {**source, "slug": slug}
    atomic_write_json(paths["source"], enriched_source)
    atomic_write_text(paths["transcript"], transcript_text)
    atomic_write_json(paths["analysis"], analysis)

    if engagement is not None:
        atomic_write_json(paths["engagement"], engagement)

    if not (preserve_verification and paths["verification"].exists()):
        atomic_write_json(paths["verification"], default_verification_record(source, slug))

    return len(paragraphs), len(sections), paths


class LibraryStore:
    """Manages library directories and library/index.json."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.unverified_dir = self.root / UNVERIFIED_DIR
        self.topics_dir = self.root / TOPICS_DIR
        self.rejected_dir = self.root / REJECTED_DIR
        self.index_path = self.root / INDEX_FILENAME

    def ensure_dirs(self) -> None:
        self.unverified_dir.mkdir(parents=True, exist_ok=True)
        self.topics_dir.mkdir(parents=True, exist_ok=True)
        self.rejected_dir.mkdir(parents=True, exist_ok=True)

    def load_index(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return {"schema_version": 1, "updated_at": None, "videos": {}}
        return json.loads(self.index_path.read_text(encoding="utf-8"))

    def save_index(self, index: dict[str, Any]) -> None:
        index["updated_at"] = datetime.now(timezone.utc).isoformat()
        atomic_write_json(self.index_path, index)

    def existing_slug_map(self, index: dict[str, Any] | None = None) -> dict[str, str]:
        data = index if index is not None else self.load_index()
        return {entry["slug"]: vid for vid, entry in data.get("videos", {}).items()}

    def resolve_entry(self, ref: str) -> tuple[str, dict[str, Any]]:
        """Resolve a video by video_id, YouTube URL, slug, or folder name."""
        from .naming import extract_video_id

        index = self.load_index()
        videos: dict[str, Any] = index.get("videos", {})

        # 1. Direct video_id match
        if ref in videos:
            return ref, videos[ref]

        # 2. Extract video_id from URL
        try:
            vid = extract_video_id(ref)
            if vid in videos:
                return vid, videos[vid]
        except ValueError:
            pass

        # 3. Exact slug match (or folder name match)
        cleaned = ref.strip().rstrip("/\\")
        basename = Path(cleaned).name
        for vid, entry in videos.items():
            if entry["slug"] in (cleaned, basename):
                return vid, entry

        # 4. Unique substring match on slug
        matches = [
            (vid, entry)
            for vid, entry in videos.items()
            if cleaned.lower() in entry["slug"].lower()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(entry["slug"] for _, entry in matches[:5])
            raise ValueError(f"Ambiguous video reference {ref!r}. Matches: {names}")

        raise KeyError(f"Video not found in library: {ref!r}")

    def entry_folder(self, entry: dict[str, Any]) -> Path:
        return self.root / entry["rel_path"]
