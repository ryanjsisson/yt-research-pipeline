# yt-research-pipeline

A local, zero-API-key YouTube transcript & research knowledge-base pipeline built for agent-assisted learning.

## Why this exists

Instead of one-off transcript dumps saved under opaque video IDs, this pipeline turns YouTube URLs into a **verified, topic-organized research library**:

1. **Ingest (continuous or batch):** Paste URLs in an interactive loop (or pass a list/file). Each video saves to `library/unverified/<video_slug>/` with uniquely named files (`<video_slug>_transcript.txt`, etc.) plus engagement stats and top comments.
2. **Fact-check gate (agent-verified):** Before any downstream agent consumes a video, a verification agent inspects the transcript **and** community signals (views, likes, upload date, pinned errata, top comments) to catch errors, clickbait, or outdated advice.
3. **Promote & synthesize:** Passed videos move to `library/topics/<topic>/<video_slug>/` and automatically update `library/topics/<topic>/<topic>_running_doc.md`. Failed videos move to `library/rejected/`.

No YouTube API key, no AI API key, and no secrets are required.

## Library Layout

```text
library/                           # Gitignored local research library
  index.json                       # Tracks every video's ID, slug, status, and location
  unverified/
    <video_slug>/
      <video_slug>_transcript.txt  # Readable ~30s paragraphs + engagement header
      <video_slug>_analysis.json   # ~5-minute sections with timestamped links
      <video_slug>_source.json     # Raw caption cues & exact timing
      <video_slug>_engagement.json # Views, likes, upload date, description, top comments
      <video_slug>_verification.json
  topics/
    <topic_slug>/
      <topic_slug>_running_doc.md  # Auto-maintained running knowledge doc
      <video_slug>/
        ...
  rejected/
    <video_slug>/
      ...
```

## Quick Start

### Local Web App (recommended)

Browse your Unverified inbox, Topics, Rejected folder, clickable timestamped transcripts, views & top comments, and Topic Running Docs in a local browser UI (runs strictly on `127.0.0.1`, zero external frameworks):

- **Windows:** Double-click **`Open Research App.cmd`**
- **CLI (any OS):**
  ```bash
  yt-research web
  ```

#### One-click AI Fact-Check & Account Visibility

- The top bar shows **which local CLI account is active** (email, organization, and plan) for `claude` or `codex`, so you always know whether you are using a personal or work account.
- Click the account badge to open **AI Provider & Account Settings** (saved locally to gitignored `library/config.json`). You can switch between `claude` / `codex`, pick a model (e.g. `sonnet`), or set a separate `CLAUDE_CONFIG_DIR` / `CODEX_HOME` (such as `~/.claude-personal`) to keep a personal login completely isolated from a business account.
- Click **Run AI Fact-Check** on any video (or **Fact-Check All** in the Unverified Inbox), or run from the CLI:
  ```bash
  yt-research whoami
  yt-research fact-check <video_slug>
  yt-research fact-check --all-unverified
  ```

### Windows Terminal Loop

1. Ensure Python 3.10+ is installed and on `PATH`.
2. Double-click **`Download Transcript.cmd`**.
3. Paste YouTube URLs one after another (or multiple space-separated URLs). Type `:status` to see your library or `:quit` to exit.

The first launch creates a local `.venv` and installs dependencies automatically.

### Command Line (Windows / macOS / Linux)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -e .
```

#### 1. Interactive mode (stays open)

```bash
yt-research
# or:
yt-research interactive
```

#### 2. Direct / batch ingest (with IP-block circuit-breaker)

```bash
yt-research ingest "https://youtu.be/bs81DNsMrnM"
yt-research ingest --file urls.txt
yt-research ingest "https://youtu.be/bs81DNsMrnM" --no-comments   # skip yt-dlp metadata/comments for speed
```

- Distinguishes **IP blocks** (`IP_BLOCKED`) from **missing captions** (`NO_CAPTIONS`).
- After 3 consecutive IP-blocked responses (configurable via `--max-ip-blocks N`, or `0` to disable), batch ingest **pauses early** and saves all remaining + blocked URLs to `library/remaining_urls.txt` (or `--remaining-out <file>`) so you can resume later without losing progress.

#### 2b. Import authorized local `.vtt` / `.srt` subtitles

If YouTube blocks transcript scraping from your IP or you already have authorized local captions (e.g., from `yt-dlp --write-auto-subs` or downloaded course captions), import them directly while preserving `video_id` and timestamps:

```bash
# Single file (explicit video ID / URL)
yt-research import-subtitles "lecture1.en.vtt" --video "https://youtu.be/bs81DNsMrnM" --title "Lecture 1"

# Single file or whole folder (auto-detects [VIDEO_ID] from yt-dlp filenames like "Title [bs81DNsMrnM].en.vtt")
yt-research import-subtitles path/to/subtitles_folder/
```

Imported subtitles land in `library/unverified/<video_slug>/` with `"method": "local-vtt"` / `"local-srt"` and flow into the exact same web app, verification gate, and topic running docs.

#### 3. Check library status

```bash
yt-research status
```

#### 4. Fact-check & promote to a topic

See [docs/AGENT_WORKFLOW.md](docs/AGENT_WORKFLOW.md) for the full agent verification rubric.

```bash
# Record verification and promote in one step (moves folder + updates topic running doc)
yt-research verify opencv_python_pose_estimation_for_objects \
  --status pass \
  --topic computer_vision \
  --confidence high \
  --summary "Walks through 3D pose estimation with OpenCV solvePnP." \
  --takeaway "Calibrate camera intrinsics before calling solvePnP." \
  --community-signal "Top comments confirm OpenCV 4.x compatibility." \
  --promote

# Or load rich structured findings from a JSON file
yt-research verify opencv_python_pose_estimation_for_objects --report-json findings.json --promote

# Reject a misleading or broken video
yt-research verify some_bad_video --status fail --notes "Outdated and factually wrong" --reject
```

#### 5. Rebuild topic running docs

```bash
yt-research rebuild-topic computer_vision
yt-research rebuild-topic --all
```

#### 6. Migrate legacy v1 folders

If you have older folders containing `source.json`:

```bash
yt-research migrate path/to/old/output --fetch-engagement
```

## Running Tests

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```
