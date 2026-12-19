"""Tests for local AI CLI runner, account detection, and web fact-check endpoints."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from yt_research.pipeline import ingest_video
from yt_research.runner import (
    extract_json_object,
    load_runner_config,
    run_fact_check,
    save_runner_config,
)
from yt_research.storage import LibraryStore
from yt_research.web import create_server


def _fake_source(vid: str = "bs81DNsMrnM") -> dict:
    return {
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "title": "Pose Estimation Guide",
        "channel": "Demo Channel",
        "language": "English",
        "language_code": "en",
        "is_generated": True,
        "fetched_at": "2026-12-18T00:00:00+00:00",
        "method": "youtube-transcript-api",
        "segments": [{"start": 1.0, "duration": 3.0, "text": "Use solvePnP after calibration."}],
    }


def _fake_engagement(vid: str = "bs81DNsMrnM") -> dict:
    return {
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "fetched_at": "2026-12-18T00:00:00+00:00",
        "available": True,
        "error": None,
        "stats": {"view_count": 10000, "like_count": 400, "comment_count": 20, "upload_date": "2025-02-01"},
        "description": "Test",
        "comments_fetched": 1,
        "comments": [
            {
                "author": "@viewer",
                "text": "Works on OpenCV 4.9!",
                "like_count": 12,
                "is_pinned": False,
                "is_favorited": False,
                "author_is_uploader": False,
                "time_text": "1 year ago",
            }
        ],
    }


def _fake_accounts() -> dict:
    claude = {
        "provider": "claude",
        "installed": True,
        "logged_in": True,
        "email": "personal@example.com",
        "org_name": "Personal",
        "subscription_type": "pro",
        "account_label": "personal@example.com (Personal · pro)",
        "config_dir": "/home/user/.claude-personal",
    }
    codex = {
        "provider": "codex",
        "installed": True,
        "logged_in": True,
        "email": "personal@example.com",
        "org_name": None,
        "subscription_type": "plus",
        "account_label": "personal@example.com (plus)",
        "config_dir": "/home/user/.codex",
    }
    return {
        "active_provider": "claude",
        "active_model": "sonnet",
        "active_account": claude,
        "providers": {"claude": claude, "codex": codex},
    }


class RunnerTests(unittest.TestCase):
    def test_extract_json_object_handles_code_fences(self):
        raw = 'Here is the result:\n```json\n{"status": "pass", "topic": "computer_vision"}\n```'
        parsed = extract_json_object(raw)
        self.assertEqual(parsed["status"], "pass")
        self.assertEqual(parsed["topic"], "computer_vision")

    def test_config_roundtrip_and_run_fact_check_promotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = LibraryStore(Path(tmp) / "library")
            cfg = save_runner_config(store, {"provider": "claude", "model": "sonnet", "auto_promote": True})
            self.assertEqual(load_runner_config(store)["model"], "sonnet")
            self.assertEqual(cfg["provider"], "claude")

            with patch("yt_research.pipeline.fetch_transcript_and_oembed", return_value=_fake_source()), patch(
                "yt_research.pipeline.fetch_engagement_and_comments", return_value=_fake_engagement()
            ):
                ingest_video(store, "bs81DNsMrnM")

            verdict_json = json.dumps(
                {
                    "status": "pass",
                    "topic": "computer_vision",
                    "confidence": "high",
                    "summary": "Solid solvePnP walkthrough.",
                    "key_takeaways": ["Calibrate camera intrinsics first."],
                    "verified_claims": ["solvePnP estimates 3D pose from 2D-3D correspondences."],
                    "flagged_claims": [],
                    "community_signals": ["Comments confirm OpenCV 4.9 compatibility."],
                    "asr_corrections": [],
                    "notes": "Verified.",
                }
            )

            with patch("yt_research.runner.detect_accounts", return_value=_fake_accounts()), patch(
                "yt_research.runner._invoke_provider_cli", return_value=verdict_json
            ):
                res = run_fact_check(store, "bs81DNsMrnM")

            self.assertEqual(res["entry"]["status"], "passed")
            self.assertEqual(res["entry"]["topic"], "computer_vision")
            self.assertEqual(res["account_used"]["email"], "personal@example.com")
            self.assertTrue((store.topics_dir / "computer_vision" / "computer_vision_running_doc.md").exists())

    def test_web_config_and_run_fact_check_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = LibraryStore(Path(tmp) / "library")
            server = create_server(store, host="127.0.0.1", port=0)
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch("yt_research.web.detect_accounts", return_value=_fake_accounts()):
                    with urlopen(f"{base_url}/api/config") as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(data["accounts"]["active_account"]["email"], "personal@example.com")

                    req = Request(
                        f"{base_url}/api/config",
                        data=json.dumps({"provider": "codex", "model": ""}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urlopen(req) as resp:
                        saved = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(saved["config"]["provider"], "codex")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
