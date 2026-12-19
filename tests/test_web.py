"""Automated tests for the local web app server and JSON API."""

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

from yt_research.storage import LibraryStore
from yt_research.web import create_server


def _fake_source(vid: str = "bs81DNsMrnM", title: str = "OpenCV Pose Estimation Demo") -> dict:
    return {
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "title": title,
        "channel": "Demo Robotics",
        "language": "English",
        "language_code": "en",
        "is_generated": True,
        "fetched_at": "2026-12-18T00:00:00+00:00",
        "method": "youtube-transcript-api",
        "segments": [
            {"start": 1.0, "duration": 3.0, "text": "Hello pose estimation."},
            {"start": 40.0, "duration": 3.0, "text": "Calibrate first."},
        ],
    }


def _fake_engagement(vid: str = "bs81DNsMrnM") -> dict:
    return {
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "fetched_at": "2026-12-18T00:00:00+00:00",
        "available": True,
        "error": None,
        "stats": {
            "title": "OpenCV Pose Estimation Demo",
            "channel": "Demo Robotics",
            "channel_follower_count": 12000,
            "upload_date": "2025-01-10",
            "duration_seconds": 300,
            "view_count": 15000,
            "like_count": 620,
            "comment_count": 34,
        },
        "description": "Demo description.",
        "comments_fetched": 1,
        "comments": [
            {
                "author": "@DemoRobotics",
                "text": "Pinned: use OpenCV 4.9+",
                "like_count": 30,
                "is_pinned": True,
                "is_favorited": False,
                "author_is_uploader": True,
                "time_text": "1 year ago",
            }
        ],
    }


class WebAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = LibraryStore(Path(self._tmp.name) / "library")
        self.server = create_server(self.store, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _get_json(self, path: str) -> dict:
        with urlopen(f"{self.base_url}{path}") as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post_json(self, path: str, payload: dict) -> dict:
        req = Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_serves_html_and_full_api_lifecycle(self):
        # 1. Serves index.html
        with urlopen(f"{self.base_url}/") as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("YT Research Library", html)

        # 2. Empty library snapshot
        snap = self._get_json("/api/library")
        self.assertEqual(snap["counts"]["total"], 0)

        # 3. Ingest via POST /api/ingest
        with patch("yt_research.pipeline.fetch_transcript_and_oembed", return_value=_fake_source()), patch(
            "yt_research.pipeline.fetch_engagement_and_comments", return_value=_fake_engagement()
        ):
            ing = self._post_json("/api/ingest", {"urls": "https://youtu.be/bs81DNsMrnM"})
        self.assertTrue(ing["results"][0]["ok"])
        self.assertEqual(ing["library"]["counts"]["unverified"], 1)

        # 4. Read video detail including transcript + comments
        detail = self._get_json("/api/video/bs81DNsMrnM")
        self.assertIn("Hello pose estimation.", detail["transcript_text"])
        self.assertEqual(detail["engagement"]["stats"]["view_count"], 15000)
        self.assertEqual(len(detail["engagement"]["comments"]), 1)

        # 5. Verify and promote via POST /api/verify
        ver = self._post_json(
            "/api/verify",
            {
                "video": "bs81DNsMrnM",
                "status": "pass",
                "topic": "computer_vision",
                "confidence": "high",
                "summary": "Great pose estimation walkthrough.",
                "community_signals": ["Pinned comment notes OpenCV 4.9+"],
                "promote": True,
            },
        )
        self.assertTrue(ver["ok"])
        self.assertEqual(ver["library"]["counts"]["passed"], 1)
        self.assertEqual(ver["library"]["counts"]["unverified"], 0)

        # 6. Read and update topic running doc synthesis
        topic_doc = self._get_json("/api/topic/computer_vision")
        self.assertIn("OpenCV Pose Estimation Demo", topic_doc["markdown"])

        updated = self._post_json(
            "/api/topic/synthesis",
            {"topic": "computer_vision", "synthesis": "Always calibrate before solvePnP."},
        )
        self.assertIn("Always calibrate before solvePnP.", updated["topic_doc"]["markdown"])


if __name__ == "__main__":
    unittest.main()
