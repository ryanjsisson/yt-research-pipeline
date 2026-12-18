"""URL parsing and filesystem-safe, human-readable naming utilities."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qs, urlparse

VIDEO_ID_RE = re.compile(r"[\w-]{11}", re.ASCII)
WINDOWS_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def extract_video_id(value: str) -> str:
    """Extract and validate an 11-character YouTube video ID from a URL or raw ID."""
    cleaned = value.strip()
    if VIDEO_ID_RE.fullmatch(cleaned):
        return cleaned

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Use a YouTube URL or an 11-character video ID.")

    if host in ("youtu.be", "www.youtu.be"):
        candidate = parsed.path.strip("/").split("/")[0] if parsed.path.strip("/") else ""
    elif host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        if parsed.path == "/watch":
            candidate = parse_qs(parsed.query).get("v", [""])[0]
        elif re.fullmatch(r"/(shorts|embed|live)/[^/]+/?", parsed.path):
            candidate = parsed.path.split("/")[2]
        else:
            candidate = ""
    else:
        candidate = ""

    if not VIDEO_ID_RE.fullmatch(candidate):
        raise ValueError(f"Could not find a valid video ID in: {value!r}")
    return candidate


def slugify(text: str, *, max_length: int = 80, fallback: str = "untitled") -> str:
    """Convert a title or topic into a clean, readable, cross-platform snake_case slug."""
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    lowered = ascii_text.lower()
    cleaned = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
    if not cleaned:
        cleaned = fallback

    if len(cleaned) > max_length:
        truncated = cleaned[:max_length].rstrip("_")
        # Avoid cutting mid-word if we can keep most of the slug
        if "_" in truncated and len(truncated) > max_length // 2:
            head = truncated.rsplit("_", 1)[0]
            if len(head) >= max_length // 2:
                truncated = head
        cleaned = truncated or fallback

    if cleaned in WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_video"
    return cleaned


def slugify_title(title: str, video_id: str, *, max_length: int = 80) -> str:
    """Create a readable folder/file base name from a video title, falling back to video_id."""
    return slugify(title, max_length=max_length, fallback=video_id.lower())


def slugify_topic(topic: str, *, max_length: int = 50) -> str:
    """Normalize a topic name into a folder-safe snake_case slug."""
    result = slugify(topic, max_length=max_length, fallback="")
    if not result:
        raise ValueError(f"Topic name must contain letters or numbers: {topic!r}")
    return result


def resolve_unique_slug(base_slug: str, video_id: str, existing_slugs: dict[str, str]) -> str:
    """Ensure slug uniqueness across different video IDs.

    existing_slugs maps slug -> video_id.
    """
    owner = existing_slugs.get(base_slug)
    if owner is None or owner == video_id:
        return base_slug
    candidate = f"{base_slug}_{video_id[:6].lower()}"
    owner = existing_slugs.get(candidate)
    if owner is None or owner == video_id:
        return candidate
    return f"{base_slug}_{video_id.lower()}"
