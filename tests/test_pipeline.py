"""Automated tests for yt-research-pipeline."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from yt_research import cli
from yt_research.naming import extract_video_id, resolve_unique_slug, slugify_title, slugify_topic
from yt_research.pipeline import (
    SYNTHESIS_END,
    SYNTHESIS_START,
    ingest_video,
    migrate_legacy_directory,
    promote_video,
    rebuild_topic_doc,
    verify_video,
)
from yt_research.storage import LibraryStore, group_segments


def _fake_source(vid: str = "bs81DNsMrnM", title: str = "OpenCV Python Pose Estimation (Demo)") -> dict:
    return {
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "title": title,
        "channel": "Demo Channel",
        "language": "English",
        "language_code": "en",
        "is_generated": True,
        "fetched_at": "2026-12-18T00:00:00+00:00",
        "method": "youtube-transcript-api",
        "segments": [
            {"start": 0.68, "duration": 3.96, "text": "All right, today we talk about post estimation."},
            {"start": 35.0, "duration": 4.0, "text": "Next we calibrate the camera intrinsics."},
            {"start": 310.0, "duration": 5.0, "text": "Finally we call solvePnP."},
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
            "title": "OpenCV Python Pose Estimation (Demo)",
            "channel": "Demo Channel",
            "channel_follower_count": 50000,
            "upload_date": "2024-05-12",
            "duration_seconds": 494,
            "view_count": 42000,
            "like_count": 1500,
            "comment_count": 87,
            "categories": ["Science & Technology"],
            "tags": ["opencv", "pose estimation"],
        },
        "description": "Demo video description.",
        "comments_fetched": 2,
        "comments": [
            {
                "author": "@DemoChannel",
                "text": "Pinned note: use OpenCV 4.8+ for the updated aruco API.",
                "like_count": 120,
                "is_pinned": True,
                "is_favorited": False,
                "author_is_uploader": True,
                "time_text": "1 year ago",
            },
            {
                "author": "@viewer1",
                "text": "Great walkthrough, works cleanly on Python 3.12!",
                "like_count": 45,
                "is_pinned": False,
                "is_favorited": True,
                "author_is_uploader": False,
                "time_text": "6 months ago",
            },
        ],
    }


class NamingTests(unittest.TestCase):
    def test_extract_video_id_variants_and_rejections(self):
        vid = "bs81DNsMrnM"
        for url in [
            vid,
            f"https://youtu.be/{vid}?si=abc",
            f"https://www.youtube.com/watch?v={vid}&t=10",
            f"https://youtube.com/shorts/{vid}",
            f"https://m.youtube.com/live/{vid}",
        ]:
            self.assertEqual(extract_video_id(url), vid)

        for bad in [
            "https://youtube.com.evil.com/watch?v=bs81DNsMrnM",
            "https://youtube.com/watch?v=short",
            "../../outside",
            "ftp://youtu.be/bs81DNsMrnM",
        ]:
            with self.assertRaises(ValueError):
                extract_video_id(bad)

    def test_slugify_and_collision_resolution(self):
        self.assertEqual(
            slugify_title("OpenCV: Pose Estimation (Algorithm & Code)!", "bs81DNsMrnM"),
            "opencv_pose_estimation_algorithm_code",
        )
        self.assertEqual(slugify_title("CON", "bs81DNsMrnM"), "con_video")
        self.assertEqual(slugify_title("!!!", "bs81DNsMrnM"), "bs81dnsmrnm")
        self.assertEqual(slugify_topic("Computer Vision / SfM"), "computer_vision_sfm")

        existing = {"same_title": "aaaaaaaaaaa"}
        self.assertEqual(resolve_unique_slug("same_title", "aaaaaaaaaaa", existing), "same_title")
        self.assertEqual(resolve_unique_slug("same_title", "bbbbbbbbbbb", existing), "same_title_bbbbbb")


class GroupingTests(unittest.TestCase):
    def test_sentence_boundary_grouping_preserves_all_cues(self):
        rows = [{"start": n * 5, "duration": 6, "text": f"cue {n}" + ("." if n == 6 else "")} for n in range(20)]
        groups = group_segments(rows, 30)
        self.assertEqual(groups[1]["start"], 35)
        self.assertEqual(" ".join(g["text"] for g in groups), " ".join(r["text"] for r in rows))
        self.assertEqual(groups[-1]["last_segment"], 19)
        self.assertEqual(groups[-1]["end"], 101)


class PipelineTests(unittest.TestCase):
    def test_full_ingest_verify_promote_and_running_doc_synthesis_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = LibraryStore(Path(tmp) / "library")
            src1 = _fake_source("bs81DNsMrnM", "OpenCV Python Pose Estimation (Demo)")
            eng1 = _fake_engagement("bs81DNsMrnM")

            with patch("yt_research.pipeline.fetch_transcript_and_oembed", return_value=src1), patch(
                "yt_research.pipeline.fetch_engagement_and_comments", return_value=eng1
            ):
                res = ingest_video(store, "https://youtu.be/bs81DNsMrnM")

            slug1 = "opencv_python_pose_estimation_demo"
            self.assertEqual(res["entry"]["slug"], slug1)
            self.assertEqual(res["entry"]["status"], "unverified")
            self.assertEqual(res["folder"], store.unverified_dir / slug1)
            self.assertTrue((res["folder"] / f"{slug1}_transcript.txt").exists())
            self.assertTrue((res["folder"] / f"{slug1}_source.json").exists())
            self.assertTrue((res["folder"] / f"{slug1}_analysis.json").exists())
            self.assertTrue((res["folder"] / f"{slug1}_engagement.json").exists())
            self.assertTrue((res["folder"] / f"{slug1}_verification.json").exists())

            transcript_text = (res["folder"] / f"{slug1}_transcript.txt").read_text(encoding="utf-8")
            self.assertIn("42,000 views", transcript_text)
            self.assertIn("(00:01) All right", transcript_text)

            # Cached re-ingest must not call network
            with patch("yt_research.pipeline.fetch_transcript_and_oembed", side_effect=AssertionError("Should use cache")), patch(
                "yt_research.pipeline.fetch_engagement_and_comments", side_effect=AssertionError("Should use cache")
            ):
                res_cached = ingest_video(store, "bs81DNsMrnM")
                self.assertTrue(res_cached["reused_cache"])

            # Promoting before verification must fail
            with self.assertRaises(ValueError):
                promote_video(store, slug1, topic="computer_vision")

            # Verify and auto-promote
            v_res = verify_video(
                store,
                slug1,
                status="pass",
                topic="Computer Vision",
                confidence="high",
                summary="Clear walkthrough of solvePnP.",
                key_takeaways=["Calibrate intrinsics first."],
                community_signals=["Pinned creator note mentions OpenCV 4.8+."],
                asr_corrections=['"post estimation" -> "pose estimation"'],
                auto_promote=True,
            )
            self.assertEqual(v_res["topic"], "computer_vision")
            self.assertFalse((store.unverified_dir / slug1).exists())
            self.assertTrue((store.topics_dir / "computer_vision" / slug1 / f"{slug1}_transcript.txt").exists())

            doc_path = store.topics_dir / "computer_vision" / "computer_vision_running_doc.md"
            self.assertTrue(doc_path.exists())
            doc_text = doc_path.read_text(encoding="utf-8")
            self.assertIn("OpenCV Python Pose Estimation (Demo)", doc_text)
            self.assertIn("Pinned creator note mentions OpenCV 4.8+.", doc_text)
            self.assertIn("42,000", doc_text)

            # Simulate an agent editing the Rolling Synthesis block
            custom_synthesis = "Key insight across all CV videos: always calibrate intrinsics before 3D pose."
            updated_doc = doc_text.replace(
                doc_text.split(SYNTHESIS_START)[1].split(SYNTHESIS_END)[0],
                f"\n{custom_synthesis}\n",
            )
            doc_path.write_text(updated_doc, encoding="utf-8")

            # Ingest + promote a second video into the same topic
            src2 = _fake_source("xYz12345678", "Structure from Motion Explained")
            eng2 = _fake_engagement("xYz12345678")
            with patch("yt_research.pipeline.fetch_transcript_and_oembed", return_value=src2), patch(
                "yt_research.pipeline.fetch_engagement_and_comments", return_value=eng2
            ):
                ingest_video(store, "xYz12345678")

            verify_video(
                store,
                "xYz12345678",
                status="pass",
                topic="computer_vision",
                confidence="medium",
                summary="Overview of SfM bundle adjustment.",
                auto_promote=True,
            )

            final_doc = doc_path.read_text(encoding="utf-8")
            self.assertIn(custom_synthesis, final_doc)
            self.assertIn("Structure from Motion Explained", final_doc)
            self.assertIn("OpenCV Python Pose Estimation (Demo)", final_doc)
            self.assertIn("**Verified videos:** 2", final_doc)

    def test_reject_workflow_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "library"
            src = _fake_source("abcDEF12345", "Clickbait Bad Tutorial")
            eng = _fake_engagement("abcDEF12345")
            with patch("yt_research.pipeline.fetch_transcript_and_oembed", return_value=src), patch(
                "yt_research.pipeline.fetch_engagement_and_comments", return_value=eng
            ):
                rc = cli.main(["--library", str(lib), "ingest", "abcDEF12345"])
                self.assertEqual(rc, 0)

            rc = cli.main(
                [
                    "--library",
                    str(lib),
                    "verify",
                    "clickbait_bad_tutorial",
                    "--status",
                    "fail",
                    "--notes",
                    "Top comments flag broken math.",
                    "--reject",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((lib / "rejected" / "clickbait_bad_tutorial").exists())
            self.assertFalse((lib / "unverified" / "clickbait_bad_tutorial").exists())
            self.assertEqual(cli.main(["--library", str(lib), "status"]), 0)

    def test_migrate_legacy_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "old_output" / "computer_vision" / "Some Old Folder"
            legacy.mkdir(parents=True)
            (legacy / "source.json").write_text(json.dumps(_fake_source()), encoding="utf-8")

            store = LibraryStore(Path(tmp) / "library")
            migrated = migrate_legacy_directory(store, Path(tmp) / "old_output")
            self.assertEqual(len(migrated), 1)
            slug = migrated[0]["slug"]
            self.assertTrue((store.unverified_dir / slug / f"{slug}_transcript.txt").exists())


if __name__ == "__main__":
    unittest.main()
