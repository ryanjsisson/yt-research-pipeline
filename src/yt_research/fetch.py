"""Transcript and video engagement/comment fetching (no API keys required)."""

from __future__ import annotations

from datetime import datetime, timezone
import sys
from typing import Any


class TranscriptFetchError(RuntimeError):
    """Typed transcript fetch error separating IP blocks from missing captions."""

    def __init__(self, category: str, message: str, *, video_id: str) -> None:
        super().__init__(message)
        self.category = category
        self.video_id = video_id


def classify_transcript_error(error: Exception, video_id: str) -> TranscriptFetchError:
    """Classify youtube-transcript-api exceptions into concise, actionable categories."""
    if isinstance(error, TranscriptFetchError):
        return error

    cls_name = type(error).__name__
    lower_msg = str(error).lower()

    if cls_name in ("IpBlocked", "RequestBlocked", "TooManyRequests") or "blocking requests from your ip" in lower_msg:
        return TranscriptFetchError(
            "ip_blocked",
            "YouTube blocked transcript requests from this IP (video may still have captions; retry later or import local VTT/SRT).",
            video_id=video_id,
        )
    if cls_name in ("TranscriptsDisabled", "NoTranscriptFound"):
        return TranscriptFetchError(
            "no_captions",
            f"No matching captions available ({cls_name}).",
            video_id=video_id,
        )
    if cls_name in ("VideoUnavailable", "InvalidVideoId", "AgeRestricted", "VideoUnplayable"):
        return TranscriptFetchError(
            "video_unavailable",
            f"Video unavailable for transcript retrieval ({cls_name}).",
            video_id=video_id,
        )
    first_line = str(error).strip().splitlines()[0] if str(error).strip() else cls_name
    return TranscriptFetchError("fetch_error", f"{cls_name}: {first_line}", video_id=video_id)


def fetch_transcript_and_oembed(video_id: str, languages: list[str]) -> dict[str, Any]:
    """Fetch caption segments via youtube-transcript-api and basic title/channel via oEmbed."""
    try:
        import requests
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError as error:
        raise RuntimeError(
            "Install dependencies first: python -m pip install -r requirements.txt"
        ) from error

    class BoundedSession(requests.Session):
        def request(self, *args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("timeout", 25)
            return super().request(*args, **kwargs)

    url = f"https://www.youtube.com/watch?v={video_id}"
    with BoundedSession() as session:
        try:
            track = YouTubeTranscriptApi(http_client=session).list(video_id).find_transcript(languages)
            result = track.fetch()
        except Exception as error:
            raise classify_transcript_error(error, video_id) from error
        title, channel = video_id, None
        try:
            response = session.get(
                "https://www.youtube.com/oembed",
                params={"url": url, "format": "json"},
            )
            response.raise_for_status()
            metadata = response.json()
            title = metadata.get("title") or video_id
            channel = metadata.get("author_name")
        except (requests.RequestException, ValueError, KeyError):
            print("Note: oEmbed title metadata unavailable; using video ID.", file=sys.stderr)

        segments = result.to_raw_data()
        if not segments:
            raise RuntimeError("YouTube returned an empty transcript.")

        return {
            "video_id": video_id,
            "url": url,
            "title": title,
            "channel": channel,
            "language": result.language,
            "language_code": result.language_code,
            "is_generated": result.is_generated,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "method": "youtube-transcript-api",
            "segments": segments,
        }


def fetch_engagement_and_comments(
    video_id: str,
    *,
    max_comments: int = 25,
    include_comments: bool = True,
) -> dict[str, Any]:
    """Fetch views, likes, upload date, channel stats, and top comments via yt-dlp.

    Gracefully returns an error note if yt-dlp is unavailable or YouTube blocks metadata,
    so transcript ingestion still succeeds.
    """
    url = f"https://www.youtube.com/watch?v={video_id}"
    fetched_at = datetime.now(timezone.utc).isoformat()

    try:
        import yt_dlp
    except ImportError:
        return {
            "video_id": video_id,
            "url": url,
            "fetched_at": fetched_at,
            "available": False,
            "error": "yt-dlp is not installed; run pip install -r requirements.txt to enable views/comments.",
            "stats": {},
            "comments": [],
        }

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 25,
        "extract_flat": False,
        "getcomments": bool(include_comments and max_comments > 0),
    }
    if include_comments and max_comments > 0:
        # Format: [max_comments, max_parents, max_replies, max_replies_per_thread]
        limit_str = str(max_comments)
        ydl_opts["extractor_args"] = {
            "youtube": {
                "comment_sort": ["top"],
                "max_comments": [limit_str, limit_str, "0", "0"],
            }
        }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as error:
        return {
            "video_id": video_id,
            "url": url,
            "fetched_at": fetched_at,
            "available": False,
            "error": f"{type(error).__name__}: {error}",
            "stats": {},
            "comments": [],
        }

    raw_comments = info.get("comments") or []
    comments: list[dict[str, Any]] = []
    for item in raw_comments[:max_comments] if include_comments else []:
        text = (item.get("text") or "").strip()
        if not text:
            continue
        comments.append(
            {
                "author": item.get("author"),
                "text": text,
                "like_count": item.get("like_count") or 0,
                "is_pinned": bool(item.get("is_pinned")),
                "is_favorited": bool(item.get("is_favorited")),
                "author_is_uploader": bool(item.get("author_is_uploader")),
                "time_text": item.get("_time_text"),
            }
        )

    # Sort pinned and uploader comments first, then by likes descending
    comments.sort(
        key=lambda c: (
            not c["is_pinned"],
            not c["author_is_uploader"],
            -(c["like_count"] or 0),
        )
    )

    upload_date = info.get("upload_date")
    if upload_date and len(upload_date) == 8 and upload_date.isdigit():
        upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"

    stats = {
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "channel_follower_count": info.get("channel_follower_count"),
        "upload_date": upload_date,
        "duration_seconds": info.get("duration"),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "categories": info.get("categories") or [],
        "tags": (info.get("tags") or [])[:20],
    }

    return {
        "video_id": video_id,
        "url": url,
        "fetched_at": fetched_at,
        "available": True,
        "error": None,
        "stats": stats,
        "description": (info.get("description") or "")[:4000],
        "comments_fetched": len(comments),
        "comments": comments,
    }
