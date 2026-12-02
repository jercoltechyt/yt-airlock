---
name: yt-airlock
description: >-
  Stages AI-generated or edited videos, thumbnails, and November 2026-compliant
  YouTube metadata into a local YT Airlock outbox/ queue for Human-in-the-Loop
  publishing. Use whenever the user asks to queue, prepare, stage, upload, or
  send a video or YouTube Short to YouTube or YT Airlock.
---

# YT Airlock — Agent Staging Skill

YT Airlock is a local Human-in-the-Loop gateway between AI agents and the YouTube Data API v3.

## Strict Security Boundary

1. **Stage only — never publish autonomously:** Your responsibility ends once the bundle is staged inside `<yt_airlock>/outbox/<slug>/`. A human reviews and clicks **APPROVE & PUBLISH** in the local UI (`http://localhost:8000`).
2. **Hands off credentials:** Never read, modify, or copy `client_secrets.json` or `token.json`. Never call the YouTube Data API directly or send `POST /api/publish/{slug}` unless the user explicitly asks to run an automated API test.

---

## Step 1: Locate the Local `yt_airlock` Repository

Resolve `<yt_airlock>` in this order:
1. `YT_AIRLOCK_ROOT` environment variable, if set.
2. Current workspace root, if `./outbox` and `./app/outbox.py` exist.
3. Common local paths: `../yt_airlock`, `~/Documents/yt_airlock`, `~/yt_airlock`, `~/projects/yt_airlock`.
4. If none exist, ask the user for their local `yt_airlock` directory path.

---

## Step 2: Create the Bundle in `<yt_airlock>/outbox/<slug>/`

Create a subfolder `<yt_airlock>/outbox/<slug>/` where `<slug>` matches `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` (for example, `ep08_chatgpt_vs_gemini`).

Place up to three files inside `<yt_airlock>/outbox/<slug>/`:

1. **Video file (required):** `.mp4`, `.mov`, or `.webm` (`> 0` bytes). **Keep the original filename** (e.g., `ep08_chatgpt_vs_gemini.mp4`) — YT Airlock automatically selects the first valid video file alphabetically.
2. **Thumbnail image (optional, recommended):** `.png`, `.jpg`, or `.jpeg` (`<= 50 MB`). **Keep the original filename** (e.g., `ep08_cover.png`). Use `1080x1920` (`9:16`) for Shorts or `1920x1080` (`16:9`) for standard videos.
3. **`metadata.json` (required):** Must be encoded strictly as **UTF-8** (`encoding="utf-8"`).

### `metadata.json` Contract (November 2026 YouTube API Rules)

```json
{
  "title": "Why AI Agents Never Need Delete Access on YouTube",
  "description": "Clear summary, timestamps, links, and hashtags.\n\n#ai #youtube",
  "tags": ["ai agents", "youtube api", "security"],
  "categoryId": "28",
  "privacyStatus": "private",
  "publishAt": null,
  "notifySubscribers": true,
  "selfDeclaredMadeForKids": false,
  "hasPaidProductPlacement": false,
  "containsSyntheticMedia": false
}
```

### Field Rules & Traps to Avoid

- **`title`** (`1–100` chars) & **`description`** (`0–5000` chars): Do **not** include literal `<` or `>` characters (YouTube Data API v3 rejects angle brackets in snippets with `invalidTitle` / `invalidDescription`).
- **`privacyStatus`**: Always set `"private"` unless the user explicitly requested `"unlisted"` or `"public"`. Never omit this key (omitting it in YouTube Data API v3 defaults to `public`).
- **`publishAt`**: Set `null` unless scheduling. When scheduling, format as UTC ISO 8601 (`"YYYY-MM-DDTHH:MM:SSZ"`) and keep `"privacyStatus": "private"` (YouTube rejects `publishAt` with `public` or `unlisted`).
- **`hasPaidProductPlacement`**: Mandatory explicit boolean (`true` or `false`) since November 16, 2026.
- **`containsSyntheticMedia`**: Set `true` only if the video depicts realistic altered or synthetic scenes/voices of real events or people; set `false` for standard scripting, captions, or color/audio editing.
- **`categoryId`**: Numeric string (`"28"` Science & Technology, `"27"` Education, `"22"` People & Blogs, `"24"` Entertainment, `"20"` Gaming, `"10"` Music, `"25"` News & Politics, `"26"` Howto & Style).

---

## Step 3: Stage & Validate Using the Helper Script

Prefer running [stage_to_outbox.py](./scripts/stage_to_outbox.py) so file copying, UTF-8 encoding, angle-bracket sanitization, and size checks happen deterministically:

```bash
python "<path-to-skill>/scripts/stage_to_outbox.py" \
  --airlock-root "<yt_airlock>" \
  --slug "ep08_chatgpt_vs_gemini" \
  --video "/path/to/ep08_chatgpt_vs_gemini.mp4" \
  --thumbnail "/path/to/ep08_cover.png" \
  --metadata-json '{"title":"Episode 08","description":"Full breakdown","tags":["ai"],"categoryId":"28","privacyStatus":"private"}'
```

Or validate manually:
- Confirm `<yt_airlock>/outbox/<slug>/metadata.json` parses as valid UTF-8 JSON.
- If the YT Airlock server is already running locally, optionally query `GET http://localhost:8000/api/outbox/<slug>` and verify `"ready_to_publish": true` and `"warnings": []`.

---

## Step 4: Hand Off to the Human

Report to the user:
1. The staged folder path (`outbox/<slug>/`) and detected filenames/sizes.
2. That they can review the cover preview, edit any field, and click **APPROVE & PUBLISH** at `http://localhost:8000` (and if the server is not running yet, provide `uvicorn app.main:app --reload` inside `<yt_airlock>`).
