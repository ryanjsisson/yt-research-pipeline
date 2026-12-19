"""Core pipeline: ingest -> unverified -> verify -> promote to topic & update running doc."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
from typing import Any

from .fetch import (
    TranscriptFetchError,
    fetch_engagement_and_comments,
    fetch_transcript_and_oembed,
)
from .naming import extract_video_id, resolve_unique_slug, slugify_title, slugify_topic
from .storage import (
    REJECTED_DIR,
    TOPICS_DIR,
    UNVERIFIED_DIR,
    LibraryStore,
    atomic_write_json,
    atomic_write_text,
    video_file_paths,
    write_video_artifacts,
)
from .subtitles import infer_metadata_from_filename, parse_subtitle_file

SYNTHESIS_START = "<!-- AGENT_SYNTHESIS_START -->"
SYNTHESIS_END = "<!-- AGENT_SYNTHESIS_END -->"
DEFAULT_SYNTHESIS = (
    "_No cross-video synthesis yet. An agent can update this section after reviewing "
    "the verified entries below; everything inside these markers is preserved automatically "
    "when new videos are added to this topic._"
)


def ingest_video(
    store: LibraryStore,
    video_ref: str,
    *,
    languages: list[str] | None = None,
    paragraph_seconds: int = 30,
    analysis_seconds: int = 300,
    refresh: bool = False,
    include_comments: bool = True,
    max_comments: int = 25,
) -> dict[str, Any]:
    """Ingest a YouTube URL/ID into library/unverified/<video_slug>/ (or update if cached)."""
    store.ensure_dirs()
    languages = languages or ["en"]
    vid = extract_video_id(video_ref)
    index = store.load_index()
    existing = index["videos"].get(vid)

    source: dict[str, Any] | None = None
    engagement: dict[str, Any] | None = None
    reused_cache = False

    if existing and not refresh:
        existing_folder = store.entry_folder(existing)
        existing_paths = video_file_paths(existing_folder, existing["slug"])
        if existing_paths["source"].exists():
            cached_source = json.loads(existing_paths["source"].read_text(encoding="utf-8"))
            if cached_source.get("video_id") == vid and cached_source.get("segments"):
                if cached_source.get("language_code") not in languages:
                    raise ValueError(
                        f"Cached transcript uses language {cached_source.get('language_code')!r}; "
                        "pass --refresh with --languages to re-fetch."
                    )
                source = cached_source
                reused_cache = True
        if existing_paths["engagement"].exists():
            engagement = json.loads(existing_paths["engagement"].read_text(encoding="utf-8"))

    if source is None:
        source = fetch_transcript_and_oembed(vid, languages)

    if engagement is None or refresh:
        engagement = fetch_engagement_and_comments(
            vid,
            max_comments=max_comments,
            include_comments=include_comments,
        )
        # Upgrade title/channel from yt-dlp if oEmbed fell back to video ID
        stats = engagement.get("stats") or {}
        if source.get("title") == vid and stats.get("title"):
            source["title"] = stats["title"]
        if not source.get("channel") and stats.get("channel"):
            source["channel"] = stats["channel"]

    if existing:
        slug = existing["slug"]
        folder = store.entry_folder(existing)
        status = existing["status"]
        topic = existing.get("topic")
        rel_path = existing["rel_path"]
        ingested_at = existing.get("ingested_at") or datetime.now(timezone.utc).isoformat()
        verified_at = existing.get("verified_at")
    else:
        base_slug = slugify_title(source["title"], vid)
        slug = resolve_unique_slug(base_slug, vid, store.existing_slug_map(index))
        folder = store.unverified_dir / slug
        status = "unverified"
        topic = None
        rel_path = f"{UNVERIFIED_DIR}/{slug}"
        ingested_at = datetime.now(timezone.utc).isoformat()
        verified_at = None

    paragraphs, sections, paths = write_video_artifacts(
        source,
        folder,
        slug,
        paragraph_seconds=paragraph_seconds,
        analysis_seconds=analysis_seconds,
        engagement=engagement,
        preserve_verification=True,
    )

    entry = {
        "video_id": vid,
        "slug": slug,
        "title": source["title"],
        "channel": source.get("channel"),
        "url": source["url"],
        "status": status,
        "topic": topic,
        "rel_path": rel_path,
        "ingested_at": ingested_at,
        "verified_at": verified_at,
    }
    index["videos"][vid] = entry
    store.save_index(index)

    return {
        "entry": entry,
        "folder": folder,
        "paths": paths,
        "reused_cache": reused_cache,
        "segments": len(source["segments"]),
        "paragraphs": paragraphs,
        "sections": sections,
        "comments_fetched": (engagement or {}).get("comments_fetched", 0),
        "engagement_available": bool((engagement or {}).get("available")),
    }


def ingest_batch(
    store: LibraryStore,
    targets: list[str],
    *,
    languages: list[str] | None = None,
    paragraph_seconds: int = 30,
    analysis_seconds: int = 300,
    refresh: bool = False,
    include_comments: bool = True,
    max_comments: int = 25,
    max_ip_blocks: int = 3,
    remaining_out: Path | None = None,
    on_item: Any = None,
) -> dict[str, Any]:
    """Ingest a batch of YouTube URLs/IDs with IP-block circuit-breaker and resumable queue.

    Stops early after `max_ip_blocks` consecutive `ip_blocked` failures (set 0 to disable)
    and writes all IP-blocked + unprocessed targets to `remaining_out` (defaulting to
    `library/remaining_urls.txt` when paused early).
    """
    store.ensure_dirs()
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in targets:
        cleaned = raw.strip()
        if not cleaned:
            continue
        try:
            key = extract_video_id(cleaned)
        except ValueError:
            key = cleaned
        if key not in seen:
            seen.add(key)
            deduped.append(cleaned)

    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    error_counts: dict[str, int] = {}
    ip_blocked_targets: list[str] = []
    remaining: list[str] = []
    consecutive_ip_blocks = 0
    paused_on_ip_block = False

    for idx, target in enumerate(deduped):
        try:
            res = ingest_video(
                store,
                target,
                languages=languages,
                paragraph_seconds=paragraph_seconds,
                analysis_seconds=analysis_seconds,
                refresh=refresh,
                include_comments=include_comments,
                max_comments=max_comments,
            )
            consecutive_ip_blocks = 0
            item = {"ok": True, "input": target, **res}
            succeeded.append(item)
            if on_item:
                on_item(item)
        except Exception as error:
            category = error.category if isinstance(error, TranscriptFetchError) else "error"
            message = str(error)
            error_counts[category] = error_counts.get(category, 0) + 1
            item = {
                "ok": False,
                "input": target,
                "category": category,
                "error_type": type(error).__name__,
                "error": message,
            }
            failed.append(item)
            if on_item:
                on_item(item)

            if category == "ip_blocked":
                ip_blocked_targets.append(target)
                consecutive_ip_blocks += 1
                if max_ip_blocks > 0 and consecutive_ip_blocks >= max_ip_blocks:
                    paused_on_ip_block = True
                    remaining = deduped[idx + 1 :]
                    break
            else:
                consecutive_ip_blocks = 0

    resumable_items = ip_blocked_targets + remaining
    saved_remaining_path: Path | None = None
    if resumable_items and (paused_on_ip_block or remaining_out is not None):
        out_path = remaining_out.expanduser().resolve() if remaining_out else (store.root / "remaining_urls.txt")
        header = [
            f"# Resumable YouTube queue generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
            f"# Re-run later with: yt-research ingest --file \"{out_path}\"",
        ]
        atomic_write_text(out_path, "\n".join(header + resumable_items) + "\n")
        saved_remaining_path = out_path

    return {
        "total": len(deduped),
        "succeeded": succeeded,
        "failed": failed,
        "remaining": remaining,
        "error_counts": error_counts,
        "paused_on_ip_block": paused_on_ip_block,
        "remaining_file": saved_remaining_path,
    }


def import_local_subtitles(
    store: LibraryStore,
    subtitle_path: Path,
    *,
    video_ref: str | None = None,
    title: str | None = None,
    channel: str | None = None,
    language: str | None = None,
    language_code: str | None = None,
    is_generated: bool | None = None,
    paragraph_seconds: int = 30,
    analysis_seconds: int = 300,
    fetch_engagement: bool = False,
    max_comments: int = 25,
) -> dict[str, Any]:
    """Import an authorized local .vtt or .srt subtitle file into library/unverified/."""
    store.ensure_dirs()
    path = subtitle_path.expanduser().resolve()
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Subtitle file not found: {path}")

    inferred = infer_metadata_from_filename(path)
    raw_vid = video_ref or inferred.get("video_id")
    if not raw_vid:
        raise ValueError(
            f"Could not infer YouTube video ID from {path.name!r}. "
            "Pass --video <YouTube URL or 11-char ID> (or include [VIDEO_ID] in the filename)."
        )
    vid = extract_video_id(raw_vid)
    segments = parse_subtitle_file(path)

    resolved_lang_code = (language_code or inferred.get("language_code") or "en").lower()
    resolved_lang = language or ("English" if resolved_lang_code.startswith("en") else resolved_lang_code)
    resolved_title = title or inferred.get("title") or vid

    engagement: dict[str, Any] | None = None
    if fetch_engagement:
        engagement = fetch_engagement_and_comments(
            vid,
            max_comments=max_comments,
            include_comments=True,
        )
        stats = engagement.get("stats") or {}
        if resolved_title == vid and stats.get("title"):
            resolved_title = stats["title"]
        if not channel and stats.get("channel"):
            channel = stats["channel"]

    source = {
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "title": resolved_title,
        "channel": channel,
        "language": resolved_lang,
        "language_code": resolved_lang_code,
        "is_generated": is_generated,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "method": f"local-{path.suffix.lower().lstrip('.')}",
        "source_file": path.name,
        "segments": segments,
    }

    index = store.load_index()
    existing = index["videos"].get(vid)
    if existing:
        slug = existing["slug"]
        folder = store.entry_folder(existing)
        status = existing["status"]
        topic = existing.get("topic")
        rel_path = existing["rel_path"]
        ingested_at = existing.get("ingested_at") or datetime.now(timezone.utc).isoformat()
        verified_at = existing.get("verified_at")
    else:
        base_slug = slugify_title(resolved_title, vid)
        slug = resolve_unique_slug(base_slug, vid, store.existing_slug_map(index))
        folder = store.unverified_dir / slug
        status = "unverified"
        topic = None
        rel_path = f"{UNVERIFIED_DIR}/{slug}"
        ingested_at = datetime.now(timezone.utc).isoformat()
        verified_at = None

    paragraphs, sections, paths = write_video_artifacts(
        source,
        folder,
        slug,
        paragraph_seconds=paragraph_seconds,
        analysis_seconds=analysis_seconds,
        engagement=engagement,
        preserve_verification=True,
    )

    entry = {
        "video_id": vid,
        "slug": slug,
        "title": resolved_title,
        "channel": channel,
        "url": source["url"],
        "status": status,
        "topic": topic,
        "rel_path": rel_path,
        "ingested_at": ingested_at,
        "verified_at": verified_at,
    }
    index["videos"][vid] = entry
    store.save_index(index)

    return {
        "entry": entry,
        "folder": folder,
        "paths": paths,
        "segments": len(segments),
        "paragraphs": paragraphs,
        "sections": sections,
        "source_file": str(path),
        "comments_fetched": (engagement or {}).get("comments_fetched", 0),
        "engagement_available": bool((engagement or {}).get("available")),
    }


def verify_video(
    store: LibraryStore,
    video_ref: str,
    *,
    status: str,
    topic: str | None = None,
    confidence: str | None = None,
    verified_by: str = "agent",
    summary: str = "",
    key_takeaways: list[str] | None = None,
    verified_claims: list[str] | None = None,
    flagged_claims: list[str] | None = None,
    community_signals: list[str] | None = None,
    asr_corrections: list[str] | None = None,
    notes: str = "",
    auto_promote: bool = False,
    auto_reject: bool = False,
) -> dict[str, Any]:
    """Record a fact-check / validation result for a video, optionally promoting or rejecting it."""
    normalized_status = status.strip().lower()
    if normalized_status in ("pass", "passed"):
        normalized_status = "passed"
    elif normalized_status in ("fail", "failed"):
        normalized_status = "failed"
    elif normalized_status != "unverified":
        raise ValueError("Verification status must be one of: pass, fail, unverified.")

    topic_slug = slugify_topic(topic) if topic else None
    vid, entry = store.resolve_entry(video_ref)
    folder = store.entry_folder(entry)
    paths = video_file_paths(folder, entry["slug"])

    existing_record: dict[str, Any] = {}
    if paths["verification"].exists():
        existing_record = json.loads(paths["verification"].read_text(encoding="utf-8"))

    verified_at = datetime.now(timezone.utc).isoformat()
    record = {
        "schema_version": 1,
        "video_id": vid,
        "slug": entry["slug"],
        "title": entry["title"],
        "url": entry["url"],
        "status": normalized_status,
        "topic": topic_slug or existing_record.get("topic"),
        "confidence": confidence or existing_record.get("confidence"),
        "verified_by": verified_by,
        "verified_at": verified_at,
        "summary": summary or existing_record.get("summary", ""),
        "key_takeaways": key_takeaways if key_takeaways is not None else existing_record.get("key_takeaways", []),
        "verified_claims": verified_claims if verified_claims is not None else existing_record.get("verified_claims", []),
        "flagged_claims": flagged_claims if flagged_claims is not None else existing_record.get("flagged_claims", []),
        "community_signals": (
            community_signals if community_signals is not None else existing_record.get("community_signals", [])
        ),
        "asr_corrections": (
            asr_corrections if asr_corrections is not None else existing_record.get("asr_corrections", [])
        ),
        "notes": notes or existing_record.get("notes", ""),
    }
    atomic_write_json(paths["verification"], record)

    index = store.load_index()
    index["videos"][vid]["status"] = normalized_status
    index["videos"][vid]["topic"] = record["topic"]
    index["videos"][vid]["verified_at"] = verified_at
    store.save_index(index)

    result: dict[str, Any] = {"verification": record, "entry": index["videos"][vid], "folder": folder}

    if auto_promote and normalized_status == "passed":
        promoted = promote_video(store, vid, topic=record["topic"])
        result.update(promoted)
    elif auto_reject and normalized_status == "failed":
        rejected = reject_video(store, vid)
        result.update(rejected)
    elif entry["rel_path"].startswith(f"{TOPICS_DIR}/") and record["topic"]:
        # Already in a topic folder; refresh that topic's running doc
        doc_path = rebuild_topic_doc(store, record["topic"])
        result["running_doc"] = doc_path

    return result


def promote_video(
    store: LibraryStore,
    video_ref: str,
    *,
    topic: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Move a passed video into library/topics/<topic>/<video_slug>/ and update the topic running doc."""
    store.ensure_dirs()
    vid, entry = store.resolve_entry(video_ref)
    current_folder = store.entry_folder(entry)
    paths = video_file_paths(current_folder, entry["slug"])

    verification: dict[str, Any] = {}
    if paths["verification"].exists():
        verification = json.loads(paths["verification"].read_text(encoding="utf-8"))

    if verification.get("status") != "passed" and not force:
        raise ValueError(
            f"Cannot promote {entry['slug']!r}: verification status is "
            f"{verification.get('status', 'unverified')!r}. Verify as 'pass' first (or use --force)."
        )

    raw_topic = topic or verification.get("topic") or entry.get("topic")
    if not raw_topic:
        raise ValueError("A topic is required to promote a video (pass --topic or set it in verify).")
    topic_slug = slugify_topic(raw_topic)

    old_topic = entry.get("topic") if entry["rel_path"].startswith(f"{TOPICS_DIR}/") else None
    target_topic_dir = store.topics_dir / topic_slug
    target_topic_dir.mkdir(parents=True, exist_ok=True)
    target_folder = target_topic_dir / entry["slug"]

    if current_folder.resolve() != target_folder.resolve():
        if target_folder.exists():
            raise FileExistsError(f"Target folder already exists: {target_folder}")
        shutil.move(str(current_folder), str(target_folder))

    # Keep verification record in sync with final topic
    new_paths = video_file_paths(target_folder, entry["slug"])
    if verification:
        verification["topic"] = topic_slug
        if force and verification.get("status") != "passed":
            verification["status"] = "passed"
            verification["verified_at"] = datetime.now(timezone.utc).isoformat()
        atomic_write_json(new_paths["verification"], verification)

    index = store.load_index()
    index["videos"][vid]["rel_path"] = f"{TOPICS_DIR}/{topic_slug}/{entry['slug']}"
    index["videos"][vid]["topic"] = topic_slug
    index["videos"][vid]["status"] = "passed"
    store.save_index(index)

    doc_path = rebuild_topic_doc(store, topic_slug)
    if old_topic and old_topic != topic_slug:
        rebuild_topic_doc(store, old_topic)

    return {
        "entry": index["videos"][vid],
        "folder": target_folder,
        "topic": topic_slug,
        "running_doc": doc_path,
    }


def reject_video(store: LibraryStore, video_ref: str) -> dict[str, Any]:
    """Move a failed video into library/rejected/<video_slug>/."""
    store.ensure_dirs()
    vid, entry = store.resolve_entry(video_ref)
    current_folder = store.entry_folder(entry)
    old_topic = entry.get("topic") if entry["rel_path"].startswith(f"{TOPICS_DIR}/") else None

    target_folder = store.rejected_dir / entry["slug"]
    if current_folder.resolve() != target_folder.resolve():
        if target_folder.exists():
            raise FileExistsError(f"Rejected target folder already exists: {target_folder}")
        shutil.move(str(current_folder), str(target_folder))

    index = store.load_index()
    index["videos"][vid]["rel_path"] = f"{REJECTED_DIR}/{entry['slug']}"
    index["videos"][vid]["status"] = "failed"
    store.save_index(index)

    if old_topic:
        rebuild_topic_doc(store, old_topic)

    return {"entry": index["videos"][vid], "folder": target_folder}


def _extract_preserved_synthesis(doc_path: Path) -> str:
    if not doc_path.exists():
        return DEFAULT_SYNTHESIS
    content = doc_path.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(SYNTHESIS_START) + r"(.*?)" + re.escape(SYNTHESIS_END),
        re.DOTALL,
    )
    match = pattern.search(content)
    if not match:
        return DEFAULT_SYNTHESIS
    body = match.group(1).strip()
    return body or DEFAULT_SYNTHESIS


def _format_count(value: int | None) -> str:
    return f"{value:,}" if isinstance(value, int) else "n/a"


def rebuild_topic_doc(store: LibraryStore, topic: str) -> Path:
    """Create or update library/topics/<topic>/<topic>_running_doc.md from verified entries."""
    topic_slug = slugify_topic(topic)
    topic_dir = store.topics_dir / topic_slug
    topic_dir.mkdir(parents=True, exist_ok=True)
    doc_path = topic_dir / f"{topic_slug}_running_doc.md"
    preserved_synthesis = _extract_preserved_synthesis(doc_path)

    entries: list[dict[str, Any]] = []
    for child in sorted(topic_dir.iterdir()):
        if not child.is_dir():
            continue
        slug = child.name
        paths = video_file_paths(child, slug)
        if not paths["source"].exists():
            continue
        source = json.loads(paths["source"].read_text(encoding="utf-8"))
        verification = (
            json.loads(paths["verification"].read_text(encoding="utf-8"))
            if paths["verification"].exists()
            else {}
        )
        engagement = (
            json.loads(paths["engagement"].read_text(encoding="utf-8"))
            if paths["engagement"].exists()
            else {}
        )
        entries.append(
            {
                "slug": slug,
                "source": source,
                "verification": verification,
                "engagement": engagement,
            }
        )

    # Sort newest verified first, fallback to title
    entries.sort(
        key=lambda e: (e["verification"].get("verified_at") or "", e["source"].get("title") or ""),
        reverse=True,
    )

    display_topic = topic_slug.replace("_", " ").title()
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = [
        f"# Topic Running Doc: {display_topic}",
        "",
        f"- **Topic slug:** `{topic_slug}`",
        f"- **Verified videos:** {len(entries)}",
        f"- **Last updated:** {now_str}",
        "",
        "## Rolling Synthesis",
        "",
        SYNTHESIS_START,
        preserved_synthesis,
        SYNTHESIS_END,
        "",
        "## Verified Sources Index",
        "",
        "| Video | Channel | Views | Likes | Confidence | Verified | Files |",
        "| --- | --- | ---: | ---: | --- | --- | --- |",
    ]

    for item in entries:
        slug = item["slug"]
        source = item["source"]
        ver = item["verification"]
        stats = (item["engagement"] or {}).get("stats") or {}
        title = (source.get("title") or slug).replace("|", "\\|")
        channel = (source.get("channel") or stats.get("channel") or "Unknown").replace("|", "\\|")
        views = _format_count(stats.get("view_count"))
        likes = _format_count(stats.get("like_count"))
        confidence = ver.get("confidence") or "unspecified"
        verified_date = (ver.get("verified_at") or "")[:10] or "n/a"
        transcript_link = f"[transcript]({slug}/{slug}_transcript.txt)"
        video_link = f"[watch]({source['url']})"
        lines.append(
            f"| {title} | {channel} | {views} | {likes} | {confidence} | {verified_date} | "
            f"{transcript_link} · {video_link} |"
        )

    lines.extend(["", "## Verified Video Entries", ""])

    if not entries:
        lines.append("_No verified videos in this topic yet._")
    else:
        for item in entries:
            slug = item["slug"]
            source = item["source"]
            ver = item["verification"]
            stats = (item["engagement"] or {}).get("stats") or {}
            lines.append(f'### {source.get("title") or slug}')
            lines.append("")
            meta_bits = [
                f'**Channel:** {source.get("channel") or stats.get("channel") or "Unknown"}',
                f'**URL:** {source["url"]}',
                f'**Transcript:** `{slug}/{slug}_transcript.txt`',
                f'**Confidence:** {ver.get("confidence") or "unspecified"}',
            ]
            if stats.get("upload_date"):
                meta_bits.append(f'**Uploaded:** {stats["upload_date"]}')
            if stats.get("view_count") is not None:
                meta_bits.append(f'**Views:** {_format_count(stats.get("view_count"))}')
            lines.append("- " + " | ".join(meta_bits))
            lines.append("")

            if ver.get("summary"):
                lines.append(f'**Summary:** {ver["summary"]}')
                lines.append("")

            for label, field in [
                ("Key Takeaways", "key_takeaways"),
                ("Verified Claims", "verified_claims"),
                ("Caveats / Flagged Claims", "flagged_claims"),
                ("Community / Comment Signals", "community_signals"),
                ("ASR Corrections", "asr_corrections"),
            ]:
                values = ver.get(field) or []
                if values:
                    lines.append(f"**{label}:**")
                    for v in values:
                        lines.append(f"- {v}")
                    lines.append("")

            if ver.get("notes"):
                lines.append(f'**Notes:** {ver["notes"]}')
                lines.append("")

    atomic_write_text(doc_path, "\n".join(lines).rstrip() + "\n")
    return doc_path


def migrate_legacy_directory(
    store: LibraryStore,
    legacy_root: Path,
    *,
    fetch_engagement: bool = False,
    max_comments: int = 25,
) -> list[dict[str, Any]]:
    """Import existing v1 output folders containing source.json into library/unverified/."""
    store.ensure_dirs()
    legacy_root = legacy_root.expanduser().resolve()
    migrated: list[dict[str, Any]] = []

    for source_file in sorted(legacy_root.rglob("source.json")):
        source = json.loads(source_file.read_text(encoding="utf-8"))
        vid = source.get("video_id")
        if not vid or not source.get("segments"):
            continue
        index = store.load_index()
        if vid in index["videos"]:
            continue

        engagement = None
        if fetch_engagement:
            engagement = fetch_engagement_and_comments(
                vid,
                max_comments=max_comments,
                include_comments=True,
            )

        base_slug = slugify_title(source.get("title") or vid, vid)
        slug = resolve_unique_slug(base_slug, vid, store.existing_slug_map(index))
        folder = store.unverified_dir / slug
        write_video_artifacts(
            source,
            folder,
            slug,
            engagement=engagement,
            preserve_verification=True,
        )
        entry = {
            "video_id": vid,
            "slug": slug,
            "title": source.get("title") or vid,
            "channel": source.get("channel"),
            "url": source.get("url") or f"https://www.youtube.com/watch?v={vid}",
            "status": "unverified",
            "topic": None,
            "rel_path": f"{UNVERIFIED_DIR}/{slug}",
            "ingested_at": datetime.now(timezone.utc).isoformat(),
            "verified_at": None,
        }
        index["videos"][vid] = entry
        store.save_index(index)
        migrated.append(entry)

    return migrated
