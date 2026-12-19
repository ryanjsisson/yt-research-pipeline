"""Local-only HTTP server and JSON API for the yt-research-pipeline web app."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
import webbrowser

from .naming import slugify_topic
from .pipeline import (
    SYNTHESIS_END,
    SYNTHESIS_START,
    ingest_video,
    promote_video,
    rebuild_topic_doc,
    reject_video,
    verify_video,
)
from .runner import detect_accounts, load_runner_config, run_fact_check, save_runner_config
from .storage import LibraryStore, atomic_write_text, video_file_paths

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _read_json_if_exists(path: Path) -> Any:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _build_library_snapshot(store: LibraryStore) -> dict[str, Any]:
    """Return full summary of unverified, topics, and rejected entries for the UI."""
    store.ensure_dirs()
    index = store.load_index()
    videos_raw = list(index.get("videos", {}).values())

    enriched: list[dict[str, Any]] = []
    topics_map: dict[str, dict[str, Any]] = {}

    for entry in videos_raw:
        folder = store.entry_folder(entry)
        slug = entry["slug"]
        paths = video_file_paths(folder, slug)
        ver = _read_json_if_exists(paths["verification"]) or {}
        eng = _read_json_if_exists(paths["engagement"]) or {}
        stats = eng.get("stats") or {}

        item = {
            **entry,
            "folder": str(folder),
            "transcript_file": paths["transcript"].name,
            "confidence": ver.get("confidence"),
            "summary": ver.get("summary") or "",
            "view_count": stats.get("view_count"),
            "like_count": stats.get("like_count"),
            "comment_count": stats.get("comment_count"),
            "comments_fetched": eng.get("comments_fetched", 0),
            "upload_date": stats.get("upload_date"),
            "duration_seconds": stats.get("duration_seconds"),
            "flagged_count": len(ver.get("flagged_claims") or []),
            "takeaways_count": len(ver.get("key_takeaways") or []),
        }
        enriched.append(item)

        if entry.get("status") == "passed" and entry.get("topic"):
            t_slug = entry["topic"]
            if t_slug not in topics_map:
                doc_path = store.topics_dir / t_slug / f"{t_slug}_running_doc.md"
                topics_map[t_slug] = {
                    "slug": t_slug,
                    "title": t_slug.replace("_", " ").title(),
                    "count": 0,
                    "running_doc_path": str(doc_path),
                    "has_running_doc": doc_path.exists(),
                }
            topics_map[t_slug]["count"] += 1

    # Also include any topic directories on disk even if empty
    if store.topics_dir.exists():
        for child in sorted(store.topics_dir.iterdir()):
            if child.is_dir() and child.name not in topics_map:
                doc_path = child / f"{child.name}_running_doc.md"
                topics_map[child.name] = {
                    "slug": child.name,
                    "title": child.name.replace("_", " ").title(),
                    "count": 0,
                    "running_doc_path": str(doc_path),
                    "has_running_doc": doc_path.exists(),
                }

    enriched.sort(
        key=lambda x: x.get("verified_at") or x.get("ingested_at") or "",
        reverse=True,
    )

    counts = {
        "total": len(enriched),
        "unverified": sum(1 for v in enriched if v["status"] == "unverified"),
        "passed": sum(1 for v in enriched if v["status"] == "passed"),
        "failed": sum(1 for v in enriched if v["status"] == "failed"),
    }

    return {
        "library_root": str(store.root),
        "counts": counts,
        "topics": sorted(topics_map.values(), key=lambda t: t["slug"]),
        "videos": enriched,
    }


def _build_video_detail(store: LibraryStore, video_ref: str) -> dict[str, Any]:
    vid, entry = store.resolve_entry(video_ref)
    folder = store.entry_folder(entry)
    slug = entry["slug"]
    paths = video_file_paths(folder, slug)

    source = _read_json_if_exists(paths["source"]) or {}
    analysis = _read_json_if_exists(paths["analysis"]) or {}
    engagement = _read_json_if_exists(paths["engagement"]) or {}
    verification = _read_json_if_exists(paths["verification"]) or {}
    transcript_text = (
        paths["transcript"].read_text(encoding="utf-8") if paths["transcript"].exists() else ""
    )

    return {
        "video_id": vid,
        "entry": entry,
        "folder": str(folder),
        "files": {k: str(v) for k, v in paths.items() if v.exists()},
        "source_meta": {k: v for k, v in source.items() if k != "segments"},
        "segment_count": len(source.get("segments") or []),
        "transcript_text": transcript_text,
        "analysis": analysis,
        "engagement": engagement,
        "verification": verification,
    }


def _read_topic_doc(store: LibraryStore, topic: str) -> dict[str, Any]:
    topic_slug = slugify_topic(topic)
    doc_path = store.topics_dir / topic_slug / f"{topic_slug}_running_doc.md"
    if not doc_path.exists():
        rebuild_topic_doc(store, topic_slug)
    content = doc_path.read_text(encoding="utf-8") if doc_path.exists() else ""

    synthesis = ""
    if SYNTHESIS_START in content and SYNTHESIS_END in content:
        synthesis = content.split(SYNTHESIS_START, 1)[1].split(SYNTHESIS_END, 1)[0].strip()

    return {
        "topic": topic_slug,
        "title": topic_slug.replace("_", " ").title(),
        "path": str(doc_path),
        "markdown": content,
        "synthesis": synthesis,
    }


def _update_topic_synthesis(store: LibraryStore, topic: str, synthesis: str) -> dict[str, Any]:
    topic_slug = slugify_topic(topic)
    doc_path = store.topics_dir / topic_slug / f"{topic_slug}_running_doc.md"
    if not doc_path.exists():
        rebuild_topic_doc(store, topic_slug)
    content = doc_path.read_text(encoding="utf-8")
    if SYNTHESIS_START in content and SYNTHESIS_END in content:
        before, rest = content.split(SYNTHESIS_START, 1)
        _, after = rest.split(SYNTHESIS_END, 1)
        updated = f"{before}{SYNTHESIS_START}\n{synthesis.strip()}\n{SYNTHESIS_END}{after}"
        atomic_write_text(doc_path, updated)
    rebuild_topic_doc(store, topic_slug)
    return _read_topic_doc(store, topic_slug)


def make_handler(store: LibraryStore) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to a specific LibraryStore."""

    class ResearchAppHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Keep terminal output quiet unless debugging
            return

        def _send_bytes(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _send_json(self, status: int, data: Any) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > 2_000_000:
                raise ValueError("Request body too large.")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                if path in ("/", "/index.html"):
                    html_path = STATIC_DIR / "index.html"
                    self._send_bytes(
                        HTTPStatus.OK,
                        "text/html; charset=utf-8",
                        html_path.read_bytes(),
                    )
                    return

                if path == "/api/library":
                    self._send_json(HTTPStatus.OK, _build_library_snapshot(store))
                    return

                if path == "/api/config":
                    cfg = load_runner_config(store)
                    self._send_json(
                        HTTPStatus.OK,
                        {"config": cfg, "accounts": detect_accounts(cfg)},
                    )
                    return

                if path.startswith("/api/video/"):
                    ref = unquote(path[len("/api/video/") :]).strip("/")
                    self._send_json(HTTPStatus.OK, _build_video_detail(store, ref))
                    return

                if path.startswith("/api/topic/"):
                    topic = unquote(path[len("/api/topic/") :]).strip("/")
                    self._send_json(HTTPStatus.OK, _read_topic_doc(store, topic))
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})
            except KeyError as error:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(error)})
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            except Exception as error:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": f"{type(error).__name__}: {error}"},
                )

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()

                if path == "/api/ingest":
                    raw_urls = body.get("urls") or []
                    if isinstance(raw_urls, str):
                        raw_urls = [u for u in raw_urls.replace("\r", "\n").split() if u.strip()]
                    if not raw_urls:
                        raise ValueError("Provide at least one YouTube URL or video ID.")

                    include_comments = bool(body.get("include_comments", True))
                    max_comments = int(body.get("max_comments", 25))
                    refresh = bool(body.get("refresh", False))
                    languages = body.get("languages") or ["en"]

                    results: list[dict[str, Any]] = []
                    for url in raw_urls:
                        try:
                            res = ingest_video(
                                store,
                                url,
                                languages=languages,
                                refresh=refresh,
                                include_comments=include_comments,
                                max_comments=max_comments,
                            )
                            results.append(
                                {
                                    "ok": True,
                                    "input": url,
                                    "slug": res["entry"]["slug"],
                                    "video_id": res["entry"]["video_id"],
                                    "title": res["entry"]["title"],
                                    "reused_cache": res["reused_cache"],
                                    "comments_fetched": res["comments_fetched"],
                                }
                            )
                        except Exception as err:
                            results.append(
                                {
                                    "ok": False,
                                    "input": url,
                                    "error": f"{type(err).__name__}: {err}",
                                }
                            )

                    self._send_json(
                        HTTPStatus.OK,
                        {"results": results, "library": _build_library_snapshot(store)},
                    )
                    return

                if path == "/api/verify":
                    ref = body.get("video")
                    if not ref:
                        raise ValueError("Missing 'video' reference.")
                    res = verify_video(
                        store,
                        ref,
                        status=body.get("status", "unverified"),
                        topic=body.get("topic") or None,
                        confidence=body.get("confidence") or None,
                        verified_by=body.get("verified_by") or "reviewer",
                        summary=body.get("summary") or "",
                        key_takeaways=body.get("key_takeaways"),
                        verified_claims=body.get("verified_claims"),
                        flagged_claims=body.get("flagged_claims"),
                        community_signals=body.get("community_signals"),
                        asr_corrections=body.get("asr_corrections"),
                        notes=body.get("notes") or "",
                        auto_promote=bool(body.get("promote", False)),
                        auto_reject=bool(body.get("reject", False)),
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "entry": res["entry"],
                            "library": _build_library_snapshot(store),
                        },
                    )
                    return

                if path == "/api/promote":
                    ref = body.get("video")
                    if not ref:
                        raise ValueError("Missing 'video' reference.")
                    res = promote_video(
                        store,
                        ref,
                        topic=body.get("topic") or None,
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "entry": res["entry"],
                            "library": _build_library_snapshot(store),
                        },
                    )
                    return

                if path == "/api/reject":
                    ref = body.get("video")
                    if not ref:
                        raise ValueError("Missing 'video' reference.")
                    res = reject_video(store, ref)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "entry": res["entry"],
                            "library": _build_library_snapshot(store),
                        },
                    )
                    return

                if path == "/api/topic/synthesis":
                    topic = body.get("topic")
                    if not topic:
                        raise ValueError("Missing 'topic'.")
                    doc = _update_topic_synthesis(store, topic, body.get("synthesis", ""))
                    self._send_json(HTTPStatus.OK, {"ok": True, "topic_doc": doc})
                    return

                if path == "/api/config":
                    cfg = save_runner_config(store, body)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "config": cfg, "accounts": detect_accounts(cfg)},
                    )
                    return

                if path == "/api/run-fact-check":
                    override = {
                        "provider": body.get("provider"),
                        "model": body.get("model"),
                    }
                    if body.get("all_unverified"):
                        snap = _build_library_snapshot(store)
                        targets = [v["video_id"] for v in snap["videos"] if v["status"] == "unverified"]
                        if not targets:
                            raise ValueError("No unverified videos to fact-check.")
                    else:
                        ref = body.get("video")
                        if not ref:
                            raise ValueError("Missing 'video' reference (or set all_unverified: true).")
                        targets = [ref]

                    results: list[dict[str, Any]] = []
                    for target in targets:
                        try:
                            res = run_fact_check(store, target, config_override=override)
                            results.append(
                                {
                                    "ok": True,
                                    "video_id": res["entry"]["video_id"],
                                    "slug": res["entry"]["slug"],
                                    "title": res["entry"]["title"],
                                    "status": res["entry"]["status"],
                                    "topic": res["entry"].get("topic"),
                                    "account_used": res.get("account_used"),
                                }
                            )
                        except Exception as err:
                            results.append(
                                {
                                    "ok": False,
                                    "video": target,
                                    "error": f"{type(err).__name__}: {err}",
                                }
                            )

                    self._send_json(
                        HTTPStatus.OK,
                        {"results": results, "library": _build_library_snapshot(store)},
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})
            except KeyError as error:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(error)})
            except (ValueError, FileExistsError) as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            except Exception as error:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": f"{type(error).__name__}: {error}"},
                )

    return ResearchAppHandler


def _find_available_port(host: str, preferred_port: int) -> int:
    for port in (preferred_port, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return sock.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("Could not bind a local TCP port.")


def create_server(store: LibraryStore, *, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """Create a local-only ThreadingHTTPServer for the research web app."""
    bound_port = _find_available_port(host, port)
    return ThreadingHTTPServer((host, bound_port), make_handler(store))


def serve_web_app(
    store: LibraryStore,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> int:
    """Run the local web app until interrupted."""
    server = create_server(store, host=host, port=port)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    print(f"YouTube Research Library running at {url}")
    print(f"Library folder: {store.root}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0
