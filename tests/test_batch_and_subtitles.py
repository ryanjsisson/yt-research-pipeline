"""Tests for IP-block classification, batch circuit-breaker, and local VTT/SRT import."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from yt_research import cli
from yt_research.fetch import TranscriptFetchError, classify_transcript_error
from yt_research.pipeline import import_local_subtitles, ingest_batch
from yt_research.storage import LibraryStore
from yt_research.subtitles import infer_metadata_from_filename, parse_subtitle_text


class IpBlocked(Exception):
    pass


class NoTranscriptFound(Exception):
    pass


class VideoUnavailable(Exception):
    pass


SAMPLE_VTT = """WEBVTT
Kind: captions
Language: en

NOTE rolling YouTube captions

00:00:00.500 --> 00:00:03.000 align:start position:0%
Welcome to <c>computer</c> <00:00:01.200><c>vision</c> &amp; optics.

00:00:03.000 --> 00:00:06.500
Welcome to computer vision &amp; optics.
Today we derive pinhole projection.

00:00:06.500 --> 00:00:10.000
Today we derive pinhole projection.
"""

SAMPLE_SRT = """1
00:00:01,250 --> 00:00:04,750
First line of <i>SRT</i> captions.

2
00:01:02,000 --> 00:01:05,500
Second cue at one minute two seconds.
"""


class ErrorClassificationTests(unittest.TestCase):
    def test_distinguishes_ip_blocked_from_missing_captions(self):
        err_ip = classify_transcript_error(IpBlocked("YouTube is blocking requests from your IP"), "aaaaaaaaaaa")
        self.assertEqual(err_ip.category, "ip_blocked")
        self.assertIn("blocked", str(err_ip).lower())

        err_missing = classify_transcript_error(NoTranscriptFound("none"), "bbbbbbbbbbb")
        self.assertEqual(err_missing.category, "no_captions")

        err_unavail = classify_transcript_error(VideoUnavailable("private"), "ccccccccccc")
        self.assertEqual(err_unavail.category, "video_unavailable")


class BatchCircuitBreakerTests(unittest.TestCase):
    def test_pauses_early_on_consecutive_ip_blocks_and_saves_resumable_queue(self):
        urls = [
            "https://youtu.be/aaaaaaaaaa1",
            "https://youtu.be/aaaaaaaaaa2",
            "https://youtu.be/aaaaaaaaaa3",
            "https://youtu.be/aaaaaaaaaa4",
            "https://youtu.be/aaaaaaaaaa5",
        ]
        calls: list[str] = []

        def fake_fetch(vid: str, languages: list[str]):
            calls.append(vid)
            raise TranscriptFetchError("ip_blocked", "Blocked from this IP", video_id=vid)

        with tempfile.TemporaryDirectory() as tmp:
            store = LibraryStore(Path(tmp) / "library")
            with patch("yt_research.pipeline.fetch_transcript_and_oembed", side_effect=fake_fetch):
                summary = ingest_batch(store, urls, max_ip_blocks=2, include_comments=False)

            self.assertEqual(len(calls), 2)
            self.assertTrue(summary["paused_on_ip_block"])
            self.assertEqual(summary["error_counts"], {"ip_blocked": 2})
            self.assertEqual(len(summary["remaining"]), 3)
            self.assertIsNotNone(summary["remaining_file"])
            self.assertTrue(summary["remaining_file"].exists())

            saved_lines = [
                line.strip()
                for line in summary["remaining_file"].read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#")
            ]
            # Includes the 2 blocked + 3 unprocessed so all 5 can be resumed
            self.assertEqual(saved_lines, urls)

    def test_cli_batch_returns_nonzero_when_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "library"
            picks = Path(tmp) / "picks.txt"
            picks.write_text("https://youtu.be/aaaaaaaaaa1\nhttps://youtu.be/aaaaaaaaaa2\n", encoding="utf-8")

            def fake_fetch(vid: str, languages: list[str]):
                raise TranscriptFetchError("ip_blocked", "Blocked", video_id=vid)

            with patch("yt_research.pipeline.fetch_transcript_and_oembed", side_effect=fake_fetch):
                rc = cli.main(
                    ["--library", str(lib), "ingest", "--file", str(picks), "--max-ip-blocks", "1", "--no-comments"]
                )
            self.assertEqual(rc, 1)
            self.assertTrue((lib / "remaining_urls.txt").exists())


class SubtitleImportTests(unittest.TestCase):
    def test_parse_vtt_deduplicates_rolling_lines_and_preserves_timestamps(self):
        segments = parse_subtitle_text(SAMPLE_VTT)
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]["start"], 0.5)
        self.assertEqual(segments[0]["duration"], 2.5)
        self.assertEqual(segments[0]["text"], "Welcome to computer vision & optics.")
        self.assertEqual(segments[1]["start"], 3.0)
        self.assertEqual(segments[1]["text"], "Today we derive pinhole projection.")

    def test_parse_srt_preserves_timestamps_and_strips_tags(self):
        segments = parse_subtitle_text(SAMPLE_SRT)
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]["start"], 1.25)
        self.assertEqual(segments[0]["duration"], 3.5)
        self.assertEqual(segments[0]["text"], "First line of SRT captions.")
        self.assertEqual(segments[1]["start"], 62.0)

    def test_infer_metadata_from_ytdlp_filename(self):
        meta = infer_metadata_from_filename(Path("Pinhole Camera Model [bs81DNsMrnM].en.vtt"))
        self.assertEqual(meta["video_id"], "bs81DNsMrnM")
        self.assertEqual(meta["title"], "Pinhole Camera Model")
        self.assertEqual(meta["language_code"], "en")

    def test_import_local_subtitles_single_and_directory_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub_dir = Path(tmp) / "subs"
            sub_dir.mkdir()
            vtt_path = sub_dir / "Pinhole Camera Model [bs81DNsMrnM].en.vtt"
            vtt_path.write_text(SAMPLE_VTT, encoding="utf-8")
            srt_path = sub_dir / "Camera Calibration [xYz12345678].en.srt"
            srt_path.write_text(SAMPLE_SRT, encoding="utf-8")

            lib = Path(tmp) / "library"
            rc = cli.main(["--library", str(lib), "import-subtitles", str(sub_dir), "--channel", "First Principles CV"])
            self.assertEqual(rc, 0)

            store = LibraryStore(lib)
            index = store.load_index()
            self.assertIn("bs81DNsMrnM", index["videos"])
            self.assertIn("xYz12345678", index["videos"])

            entry = index["videos"]["bs81DNsMrnM"]
            folder = store.entry_folder(entry)
            source = json.loads((folder / f"{entry['slug']}_source.json").read_text(encoding="utf-8"))
            self.assertEqual(source["video_id"], "bs81DNsMrnM")
            self.assertEqual(source["method"], "local-vtt")
            self.assertEqual(source["segments"][0]["start"], 0.5)
            transcript_text = (folder / f"{entry['slug']}_transcript.txt").read_text(encoding="utf-8")
            self.assertIn("(00:01) Welcome to computer vision & optics.", transcript_text)


if __name__ == "__main__":
    unittest.main()
