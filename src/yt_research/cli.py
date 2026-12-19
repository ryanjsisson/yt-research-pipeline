"""Command-line interface and interactive loop for yt-research-pipeline."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .pipeline import (
    import_local_subtitles,
    ingest_batch,
    ingest_video,
    migrate_legacy_directory,
    promote_video,
    rebuild_topic_doc,
    reject_video,
    verify_video,
)
from .runner import detect_accounts, load_runner_config, run_fact_check
from .storage import LibraryStore
from .web import serve_web_app


def default_library_dir() -> Path:
    """Default library folder at the repository/working root."""
    return Path.cwd() / "library"


def _print_status(store: LibraryStore) -> None:
    index = store.load_index()
    videos = list(index.get("videos", {}).values())
    unverified = [v for v in videos if v["status"] == "unverified"]
    passed = [v for v in videos if v["status"] == "passed"]
    failed = [v for v in videos if v["status"] == "failed"]

    print(f"Library: {store.root}")
    print(f"Total: {len(videos)} | Unverified: {len(unverified)} | Verified: {len(passed)} | Rejected: {len(failed)}")

    if unverified:
        print("\nUnverified (awaiting fact-check):")
        for v in unverified:
            print(f"  - {v['slug']} ({v['video_id']}) — {v['title']}")

    if passed:
        by_topic: dict[str, list[dict[str, Any]]] = {}
        for v in passed:
            by_topic.setdefault(v.get("topic") or "unassigned", []).append(v)
        print("\nVerified by topic:")
        for topic, items in sorted(by_topic.items()):
            print(f"  [{topic}] ({len(items)})")
            for v in items:
                print(f"    - {v['slug']} — {v['title']}")

    if failed:
        print("\nRejected:")
        for v in failed:
            print(f"  - {v['slug']} ({v['video_id']}) — {v['title']}")


def _ingest_one(store: LibraryStore, ref: str, args: argparse.Namespace) -> bool:
    try:
        result = ingest_video(
            store,
            ref,
            languages=args.languages,
            paragraph_seconds=args.paragraph_seconds,
            analysis_seconds=args.analysis_seconds,
            refresh=args.refresh,
            include_comments=not args.no_comments,
            max_comments=args.comments_limit,
        )
        entry = result["entry"]
        cache_note = " (reused cached transcript)" if result["reused_cache"] else ""
        engagement_note = (
            f"{result['comments_fetched']} top comments"
            if result["engagement_available"]
            else "engagement/comments unavailable"
        )
        print(f"OK: {entry['title']}{cache_note}")
        print(
            f"    {result['segments']} cues -> {result['paragraphs']} paragraphs, "
            f"{result['sections']} sections | {engagement_note}"
        )
        print(f"    Folder:     {result['folder']}")
        print(f"    Transcript: {result['paths']['transcript'].name}")
        return True
    except Exception as error:
        print(f"ERROR ({ref}): {type(error).__name__}: {error}", file=sys.stderr)
        return False


def _run_interactive(store: LibraryStore, args: argparse.Namespace) -> int:
    print("YouTube Research Pipeline — Interactive Mode")
    print(f"Library: {store.root}")
    print("Paste one or more YouTube URLs (or video IDs) and press Enter.")
    print("Commands: :status  :help  :quit\n")

    while True:
        try:
            raw = input("URL> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nDone.")
            return 0

        if not raw:
            continue
        lower = raw.lower()
        if lower in (":q", ":quit", ":exit", "quit", "exit"):
            print("Done.")
            return 0
        if lower in (":status", ":list", "status"):
            _print_status(store)
            print()
            continue
        if lower in (":help", "help"):
            print("Paste any YouTube URL or 11-char video ID (space-separated for multiple).")
            print("Saved videos land in library/unverified/<video_slug>/ for fact-checking.")
            print("Commands: :status | :quit\n")
            continue

        tokens = raw.split()
        for token in tokens:
            _ingest_one(store, token, args)
        print()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yt-research",
        description="Ingest YouTube transcripts + engagement/comments, fact-check, and build topic running docs.",
    )
    parser.add_argument(
        "--library",
        type=Path,
        default=default_library_dir(),
        help="Root library directory (default: ./library)",
    )
    sub = parser.add_subparsers(dest="command")

    # Shared ingest flags
    def add_ingest_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--languages", nargs="+", default=["en"], help="Preferred caption languages (default: en)")
        p.add_argument("--paragraph-seconds", type=int, default=30)
        p.add_argument("--analysis-seconds", type=int, default=300)
        p.add_argument("--refresh", action="store_true", help="Re-fetch transcript and engagement even if cached")
        p.add_argument("--no-comments", action="store_true", help="Skip fetching views/likes/top comments via yt-dlp")
        p.add_argument("--comments-limit", type=int, default=25, help="Max top comments to fetch (default: 25)")

    p_ingest = sub.add_parser("ingest", help="Download one or more YouTube videos into library/unverified/")
    p_ingest.add_argument("videos", nargs="*", help="YouTube URLs or 11-character video IDs")
    p_ingest.add_argument("--file", type=Path, help="Text file with one YouTube URL/ID per line (# comments ignored)")
    p_ingest.add_argument(
        "--max-ip-blocks",
        type=int,
        default=3,
        help="Pause batch after N consecutive IP-block errors (default: 3; 0 disables)",
    )
    p_ingest.add_argument(
        "--remaining-out",
        type=Path,
        help="Path to write resumable remaining URLs/IDs when paused or blocked (default: library/remaining_urls.txt)",
    )
    add_ingest_flags(p_ingest)

    p_import_sub = sub.add_parser(
        "import-subtitles",
        help="Import authorized local .vtt or .srt subtitle file(s) preserving video ID and timestamps",
    )
    p_import_sub.add_argument("path", type=Path, help="Path to a .vtt/.srt file or directory of subtitle files")
    p_import_sub.add_argument("--video", help="YouTube URL or 11-char video ID (optional if filename includes [VIDEO_ID])")
    p_import_sub.add_argument("--title", help="Override video title (default: inferred from filename or video ID)")
    p_import_sub.add_argument("--channel", help="Optional channel/speaker name")
    p_import_sub.add_argument("--language", help="Language display name (e.g. English)")
    p_import_sub.add_argument("--language-code", help="Language code (e.g. en)")
    p_import_sub.add_argument("--paragraph-seconds", type=int, default=30)
    p_import_sub.add_argument("--analysis-seconds", type=int, default=300)
    p_import_sub.add_argument("--fetch-engagement", action="store_true", help="Also fetch views/likes/comments via yt-dlp")
    p_import_sub.add_argument("--comments-limit", type=int, default=25)

    p_interactive = sub.add_parser("interactive", help="Stay open and ingest URLs in a loop")
    add_ingest_flags(p_interactive)

    sub.add_parser("status", help="Show unverified, verified (by topic), and rejected videos")

    p_verify = sub.add_parser("verify", help="Record fact-check verdict and findings for a video")
    p_verify.add_argument("video", help="Video ID, URL, or slug")
    p_verify.add_argument("--status", choices=["pass", "fail", "unverified"], help="Verification verdict")
    p_verify.add_argument("--topic", help="Topic name/slug (e.g. computer_vision, rtk)")
    p_verify.add_argument("--confidence", choices=["high", "medium", "low"], help="Verification confidence")
    p_verify.add_argument("--verified-by", default="agent", help="Verifier identifier (default: agent)")
    p_verify.add_argument("--summary", default="", help="Concise verified summary")
    p_verify.add_argument("--takeaway", action="append", default=None, help="Key takeaway (repeatable)")
    p_verify.add_argument("--verified-claim", action="append", default=None, help="Verified claim (repeatable)")
    p_verify.add_argument("--flagged-claim", action="append", default=None, help="Caveat or flagged claim (repeatable)")
    p_verify.add_argument(
        "--community-signal",
        action="append",
        default=None,
        help="Signal from views/likes/top comments (repeatable)",
    )
    p_verify.add_argument("--asr-correction", action="append", default=None, help="ASR error correction (repeatable)")
    p_verify.add_argument("--notes", default="", help="Additional verifier notes")
    p_verify.add_argument("--report-json", type=Path, help="Load structured verification fields from a JSON file")
    p_verify.add_argument("--promote", action="store_true", help="Automatically promote to topics/<topic>/ if passed")
    p_verify.add_argument("--reject", action="store_true", help="Automatically move to rejected/ if failed")

    p_promote = sub.add_parser("promote", help="Move a passed video to library/topics/<topic>/ and update running doc")
    p_promote.add_argument("video", help="Video ID, URL, or slug")
    p_promote.add_argument("--topic", help="Topic name/slug (defaults to topic recorded in verification)")
    p_promote.add_argument("--force", action="store_true", help="Promote even if not previously marked passed")

    p_reject = sub.add_parser("reject", help="Move a video to library/rejected/")
    p_reject.add_argument("video", help="Video ID, URL, or slug")

    p_rebuild = sub.add_parser("rebuild-topic", help="Rebuild a topic's running doc from its verified videos")
    p_rebuild.add_argument("topic", nargs="?", help="Topic slug (omit with --all to rebuild every topic)")
    p_rebuild.add_argument("--all", action="store_true", help="Rebuild all topics in library/topics/")

    p_migrate = sub.add_parser("migrate", help="Import legacy v1 output folders (with source.json) into library/unverified/")
    p_migrate.add_argument("source_dir", type=Path, help="Legacy output directory to scan")
    p_migrate.add_argument("--fetch-engagement", action="store_true", help="Also fetch views/likes/comments via yt-dlp")
    p_migrate.add_argument("--comments-limit", type=int, default=25)

    p_web = sub.add_parser("web", help="Launch the local HTML web app for browsing, ingesting, and verifying")
    p_web.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_web.add_argument("--port", type=int, default=8765, help="Preferred port (default: 8765)")
    p_web.add_argument("--no-browser", action="store_true", help="Start server without auto-opening a browser")

    sub.add_parser("whoami", help="Show which local Claude / Codex accounts are currently logged in")

    p_fc = sub.add_parser("fact-check", help="Run the configured local AI CLI to fact-check and promote a video")
    p_fc.add_argument("video", nargs="?", help="Video ID, URL, or slug (omit with --all-unverified)")
    p_fc.add_argument("--all-unverified", action="store_true", help="Fact-check every video in library/unverified/")
    p_fc.add_argument("--provider", choices=["claude", "codex"], help="Override configured provider")
    p_fc.add_argument("--model", help="Override configured model (e.g. sonnet)")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    store = LibraryStore(args.library)

    # Default to interactive mode when invoked with no subcommand
    if args.command is None:
        args.languages = ["en"]
        args.paragraph_seconds = 30
        args.analysis_seconds = 300
        args.refresh = False
        args.no_comments = False
        args.comments_limit = 25
        return _run_interactive(store, args)

    if args.command == "interactive":
        return _run_interactive(store, args)

    if args.command == "status":
        _print_status(store)
        return 0

    if args.command == "ingest":
        if args.paragraph_seconds <= 0 or args.analysis_seconds <= 0:
            parser.error("Grouping durations must be positive.")
        if args.max_ip_blocks < 0:
            parser.error("--max-ip-blocks must be 0 or greater.")
        targets = list(args.videos)
        if args.file:
            for line in args.file.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    targets.append(stripped)
        if not targets:
            parser.error("Provide at least one YouTube URL/ID or --file.")

        def _report_item(item: dict[str, Any]) -> None:
            if item["ok"]:
                entry = item["entry"]
                cache_note = " (cached)" if item["reused_cache"] else ""
                eng_note = (
                    f"{item['comments_fetched']} comments"
                    if item["engagement_available"]
                    else "no engagement"
                )
                print(
                    f"OK: {entry['title']}{cache_note} "
                    f"[{item['segments']} cues -> {item['paragraphs']}p/{item['sections']}s | {eng_note}]"
                )
                print(f"    -> {item['folder'] / item['paths']['transcript'].name}")
            else:
                tag = item["category"].upper()
                print(f"{tag} ({item['input']}): {item['error']}", file=sys.stderr)

        summary = ingest_batch(
            store,
            targets,
            languages=args.languages,
            paragraph_seconds=args.paragraph_seconds,
            analysis_seconds=args.analysis_seconds,
            refresh=args.refresh,
            include_comments=not args.no_comments,
            max_comments=args.comments_limit,
            max_ip_blocks=args.max_ip_blocks,
            remaining_out=args.remaining_out,
            on_item=_report_item,
        )

        if summary["total"] > 1 or summary["paused_on_ip_block"] or summary["failed"]:
            parts = [f"{len(summary['succeeded'])}/{summary['total']} succeeded"]
            for cat, count in sorted(summary["error_counts"].items()):
                parts.append(f"{count} {cat}")
            if summary["remaining"]:
                parts.append(f"{len(summary['remaining'])} paused/remaining")
            print("Summary: " + ", ".join(parts))
            if summary["paused_on_ip_block"]:
                print(
                    f"Paused early after {args.max_ip_blocks} consecutive IP-blocked responses "
                    "to avoid further rate-limiting.",
                    file=sys.stderr,
                )
            if summary["remaining_file"]:
                print(f"Resumable queue saved to: {summary['remaining_file']}")

        return 1 if (summary["failed"] or summary["remaining"]) else 0

    if args.command == "import-subtitles":
        if args.paragraph_seconds <= 0 or args.analysis_seconds <= 0:
            parser.error("Grouping durations must be positive.")
        target_path = args.path.expanduser().resolve()
        if target_path.is_dir():
            if args.video:
                parser.error("--video can only be used when importing a single subtitle file.")
            files = sorted(
                p for p in target_path.rglob("*") if p.is_file() and p.suffix.lower() in (".vtt", ".srt")
            )
            if not files:
                print(f"No .vtt or .srt files found in {target_path}", file=sys.stderr)
                return 1
        elif target_path.is_file():
            files = [target_path]
        else:
            print(f"ERROR: Path not found: {target_path}", file=sys.stderr)
            return 1

        failures = 0
        imported = 0
        for sub_file in files:
            try:
                res = import_local_subtitles(
                    store,
                    sub_file,
                    video_ref=args.video,
                    title=args.title if len(files) == 1 else None,
                    channel=args.channel,
                    language=args.language,
                    language_code=args.language_code,
                    paragraph_seconds=args.paragraph_seconds,
                    analysis_seconds=args.analysis_seconds,
                    fetch_engagement=args.fetch_engagement,
                    max_comments=args.comments_limit,
                )
                imported += 1
                print(
                    f"IMPORTED: {res['entry']['title']} ({res['entry']['video_id']}) "
                    f"[{res['segments']} cues -> {res['paragraphs']}p/{res['sections']}s]"
                )
                print(f"          -> {res['folder'] / res['paths']['transcript'].name}")
            except Exception as error:
                failures += 1
                print(f"ERROR ({sub_file.name}): {type(error).__name__}: {error}", file=sys.stderr)

        if len(files) > 1 or failures:
            print(f"Summary: {imported}/{len(files)} imported, {failures} failed")
        return 1 if failures else 0

    if args.command == "verify":
        payload: dict[str, Any] = {}
        if args.report_json:
            payload = json.loads(args.report_json.read_text(encoding="utf-8"))
        status = args.status or payload.get("status")
        if not status:
            parser.error("Provide --status (pass|fail|unverified) or include 'status' in --report-json.")
        try:
            result = verify_video(
                store,
                args.video,
                status=status,
                topic=args.topic or payload.get("topic"),
                confidence=args.confidence or payload.get("confidence"),
                verified_by=args.verified_by or payload.get("verified_by", "agent"),
                summary=args.summary or payload.get("summary", ""),
                key_takeaways=args.takeaway if args.takeaway is not None else payload.get("key_takeaways"),
                verified_claims=(
                    args.verified_claim if args.verified_claim is not None else payload.get("verified_claims")
                ),
                flagged_claims=(
                    args.flagged_claim if args.flagged_claim is not None else payload.get("flagged_claims")
                ),
                community_signals=(
                    args.community_signal if args.community_signal is not None else payload.get("community_signals")
                ),
                asr_corrections=(
                    args.asr_correction if args.asr_correction is not None else payload.get("asr_corrections")
                ),
                notes=args.notes or payload.get("notes", ""),
                auto_promote=args.promote,
                auto_reject=args.reject,
            )
            print(f"Verified: {result['entry']['slug']} -> {result['entry']['status']}")
            if result.get("running_doc"):
                print(f"Promoted to: {result['folder']}")
                print(f"Updated topic doc: {result['running_doc']}")
            return 0
        except Exception as error:
            print(f"ERROR: {type(error).__name__}: {error}", file=sys.stderr)
            return 1

    if args.command == "promote":
        try:
            result = promote_video(store, args.video, topic=args.topic, force=args.force)
            print(f"Promoted: {result['entry']['slug']} -> {result['folder']}")
            print(f"Updated topic doc: {result['running_doc']}")
            return 0
        except Exception as error:
            print(f"ERROR: {type(error).__name__}: {error}", file=sys.stderr)
            return 1

    if args.command == "reject":
        try:
            result = reject_video(store, args.video)
            print(f"Rejected: {result['entry']['slug']} -> {result['folder']}")
            return 0
        except Exception as error:
            print(f"ERROR: {type(error).__name__}: {error}", file=sys.stderr)
            return 1

    if args.command == "rebuild-topic":
        if args.all:
            if not store.topics_dir.exists():
                print("No topics directory found.")
                return 0
            count = 0
            for child in sorted(store.topics_dir.iterdir()):
                if child.is_dir():
                    doc = rebuild_topic_doc(store, child.name)
                    print(f"Rebuilt: {doc}")
                    count += 1
            if count == 0:
                print("No topic folders found.")
            return 0
        if not args.topic:
            parser.error("Provide a topic name or --all.")
        doc = rebuild_topic_doc(store, args.topic)
        print(f"Rebuilt: {doc}")
        return 0

    if args.command == "migrate":
        migrated = migrate_legacy_directory(
            store,
            args.source_dir,
            fetch_engagement=args.fetch_engagement,
            max_comments=args.comments_limit,
        )
        print(f"Migrated {len(migrated)} video(s) into {store.unverified_dir}")
        for entry in migrated:
            print(f"  - {entry['slug']} ({entry['video_id']})")
        return 0

    if args.command == "web":
        return serve_web_app(
            store,
            host=args.host,
            port=args.port,
            open_browser=not args.no_browser,
        )

    if args.command == "whoami":
        cfg = load_runner_config(store)
        info = detect_accounts(cfg)
        print(f"Active provider: {info['active_provider']} (model: {info['active_model']})")
        print(f"Active account:  {info['active_account']['account_label']}\n")
        for prov, details in info["providers"].items():
            marker = "*" if prov == info["active_provider"] else " "
            print(f" {marker} {prov}: {details['account_label']}")
            if details.get("config_dir"):
                print(f"     profile dir: {details['config_dir']}")
        return 0

    if args.command == "fact-check":
        override = {"provider": args.provider, "model": args.model}
        if args.all_unverified:
            index = store.load_index()
            targets = [v["video_id"] for v in index.get("videos", {}).values() if v["status"] == "unverified"]
            if not targets:
                print("No unverified videos to fact-check.")
                return 0
        elif args.video:
            targets = [args.video]
        else:
            parser.error("Provide a video reference or --all-unverified.")

        failures = 0
        for target in targets:
            try:
                res = run_fact_check(store, target, config_override=override)
                acc = res["account_used"]["account_label"]
                print(
                    f"OK: {res['entry']['slug']} -> {res['entry']['status']} "
                    f"(topic: {res['entry'].get('topic') or 'n/a'}) | account: {acc}"
                )
            except Exception as error:
                print(f"ERROR ({target}): {type(error).__name__}: {error}", file=sys.stderr)
                failures += 1
        return 1 if failures else 0

    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
