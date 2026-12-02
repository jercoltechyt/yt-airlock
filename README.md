# YT AIRLOCK

**A local, zero-delete Human-in-the-Loop gateway between AI agents and the YouTube Data API v3 (November 2026 compliant).**

[![License: MIT](https://img.shields.io/badge/License-MIT-0052FF.svg?style=flat-square)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-11131A.svg?style=flat-square)](#quickstart)
[![Safe Scopes](https://img.shields.io/badge/OAuth_Scopes-Upload_%2B_Readonly_(No_Delete)-0052FF.svg?style=flat-square)](#why-yt-airlock-exists)
[![Frontend](https://img.shields.io/badge/UI-Zero_Node_%2F_Vanilla_HTML-11131A.svg?style=flat-square)](#decoupled-architecture--rest-api)

---

## Why YT Airlock Exists

Autonomous coding and media agents (Antigravity, Claude Code, Cursor, Codex, FFmpeg/Remotion pipelines) are great at rendering videos, writing chapters, and generating thumbnails—until you hand them raw YouTube API credentials.

Most open-source upload scripts and YouTube MCP servers suffer from three production hazards:

1. **Over-privileged OAuth scopes (`youtube` / `youtube.force-ssl`):** Granting full YouTube scopes gives an agent technical permission to call `videos.delete`, overwrite existing videos, or mutate your channel. **YT Airlock hard-locks OAuth 2.0 to `youtube.upload` and `youtube.readonly`—and inspects `token.json` at runtime (`ScopeSecurityError`) to reject broader tokens.** Deleting a video is structurally impossible (`HTTP 403 Forbidden / insufficientPermissions`).
2. **November 2026 YouTube Data API v3 Breaking Defaults:**
   - **Accidental Public Leaks:** Omitting `status.privacyStatus` in `videos.insert` defaults to `public`. YT Airlock forces `"private"` whenever `privacyStatus` is omitted or blank.
   - **Mandatory Paid Placement Declarations:** Effective **November 16, 2026**, `paidProductPlacementDetails.hasPaidProductPlacement` no longer defaults to `false` when omitted. YT Airlock explicitly submits `part="snippet,status,paidProductPlacementDetails"` alongside `selfDeclaredMadeForKids` and `containsSyntheticMedia`.
3. **Broken Custom Thumbnails on Shorts:** Calling `thumbnails.set` immediately after `videos.insert` frequently fails or gets overwritten while YouTube is still transcoding vertical `9:16` Shorts. YT Airlock runs a deterministic polling loop against `videos.list(part="processingDetails")` every 5 seconds and fires `thumbnails.set` (`<= 50 MB`) the instant `processingStatus == "succeeded"`.

Agents drop files into `outbox/<slug>/`. **A human reviews the cover, chapters, and compliance flags on `http://localhost:8000`, then clicks `APPROVE & PUBLISH`.**

```text
[ AI Agent (Antigravity / Claude Code / Cursor / Codex) ]
                       │
        Writes files only (zero OAuth access)
                       ▼
           outbox/<slug>/ (Local Disk)
      (.mp4/.mov/.webm + cover + metadata.json)
                       │
      Human reviews & clicks APPROVE & PUBLISH
                       ▼
     [ YT Airlock Local Gateway :8000 ]
  Scopes locked: youtube.upload + youtube.readonly
    (videos.delete -> HTTP 403 BLOCKED BY GOOGLE)
                       │
    1. 5 MB resumable upload -> 2. Poll processingDetails
    3. Apply custom thumbnail -> 4. Archive publish_receipt.json
                       ▼
          published/<slug>/ + YouTube Studio
```

---

## Quickstart

Zero Node.js. Zero build step. Zero `npm install`. Works on Windows (PowerShell), macOS, and Linux.

**macOS / Linux:**
```bash
git clone https://github.com/jercoltechyt/yt-airlock.git
cd yt-airlock
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
# Open http://localhost:8000
```

**Windows (PowerShell):**
```powershell
git clone https://github.com/jercoltechyt/yt-airlock.git
Set-Location yt-airlock
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload
# Open http://localhost:8000
```

---

## Connect Your Agent in 1 Minute (`outbox/` Contract)

YT Airlock requires **zero SDK integration** inside your video pipeline. Any AI agent, cron script, or rendering tool simply writes a subfolder into `outbox/<slug>/`:

```text
outbox/
└── ep08_chatgpt_vs_gemini/
    ├── ep08_chatgpt_vs_gemini.mp4  # Any .mp4, .mov, or .webm (original filename preserved)
    ├── ep08_cover.png              # Optional .png/.jpg/.jpeg <= 50 MB (9:16 & 16:9 supported)
    └── metadata.json               # UTF-8 JSON contract below
```

### `metadata.json` Schema (November 2026 Compliant)

```json
{
  "title": "Let AI Agents Upload YouTube Videos Safely (Free)",
  "description": "Full video description with chapters and hashtags.\n\n0:00 Intro",
  "tags": ["ai agents", "youtube api", "python"],
  "categoryId": "28",
  "privacyStatus": "private",
  "publishAt": null,
  "notifySubscribers": true,
  "selfDeclaredMadeForKids": false,
  "hasPaidProductPlacement": false,
  "containsSyntheticMedia": false
}
```

- **Safety Default:** If an agent omits `privacyStatus`, YT Airlock automatically forces `"private"` and displays a warning notice in the review UI.
- **Angle-Bracket Sanitization:** YouTube Data API v3 rejects literal `<` and `>` characters inside `snippet.title` and `snippet.description` (`invalidTitle` / `invalidDescription`). The included staging helper sanitizes them automatically.
- **Scheduled Publishing (`publishAt`):** Pass an ISO 8601 UTC timestamp (e.g., `"2026-12-15T15:17:00Z"`) with `"privacyStatus": "private"`, or pick a local date/time directly in the UI's **Schedule** mode.

### Built-in Agent Skill (`yt-airlock`)

This repository ships with a ready-to-use agent skill at `.agents/skills/yt-airlock/SKILL.md` (including the deterministic stdlib staging helper `.agents/skills/yt-airlock/scripts/stage_to_outbox.py`):

- **Inside this repo:** Automatically discovered by Antigravity, Codex, Claude Code, and Cursor.
- **Across all your projects (global install):** Copy `.agents/skills/yt-airlock` into `~/.gemini/config/skills/yt-airlock` (or `~/.claude/skills/yt-airlock`, or run `npx skills add jercoltechyt/yt-airlock -g`) so any agent in any video-generation workspace can stage bundles when you say:
  > *"Send this video and thumbnail to YT Airlock as a private draft."*

---

## Verify the Zero-Delete Guarantee Yourself (`HTTP 403` Proof)

You do not have to trust documentation—prove how Google's API gateway treats YT Airlock's restricted token:

```bash
# 1. Offline audit ($0, zero network calls: checks SAFE_SCOPES, ScopeSecurityError & Nov 2026 schema)
python scripts/verify_delete_403.py --offline

# 2. Live server-side proof (after connecting OAuth): attempts videos.delete on a harmless probe ID
python scripts/verify_delete_403.py --live

# 3. Full automated security & staging unit test suite
python -m unittest discover -s tests -v
```

When `--live` runs, Google's YouTube Data API v3 immediately rejects `videos.delete` with **`HTTP 403 Forbidden (insufficientPermissions)`** because `token.json` only holds `youtube.upload` and `youtube.readonly`.

---

## Setting Up `client_secrets.json` (Google Cloud Console — $0)

Because YouTube Data API v3 quotas are allocated per Google Cloud project (`10,000` free units/day), you create your own free Desktop OAuth client once:

1. Open the [Google Cloud Console](https://console.cloud.google.com/) and create a new project (e.g., `yt-airlock-local`).
2. Go to **APIs & Services → Library**, search for **YouTube Data API v3**, and click **Enable**.
3. Go to **APIs & Services → OAuth consent screen**:
   - Choose **External** (unless you use a Google Workspace **Internal** organization).
   - Fill in the app name (`YT Airlock Local`) and your email.
   - Add the two least-privilege scopes:
     - `https://www.googleapis.com/auth/youtube.upload`
     - `https://www.googleapis.com/auth/youtube.readonly`
4. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Select **Desktop app** as the Application Type.
   - Download the JSON file, rename it to **`client_secrets.json`**, and place it in the root of `yt-airlock/` (already protected by `.gitignore`).
5. Click **Connect Google Account** in the YT Airlock topbar (`http://localhost:8000`). Your refreshable token is saved locally to `token.json` (also `.gitignore`d).

> [!WARNING]
> **Avoid the 7-Day `invalid_grant` Trap ("Testing" Mode Expiration)**
>
> By default, new Google Cloud **External** OAuth Consent Screens start in **Testing** status. Under Google's OAuth 2.0 policy, **Testing** apps authorizing YouTube scopes forcibly expire their refresh tokens after **7 days**, breaking `token.json` every week with `Token has been expired or revoked (invalid_grant)`.
>
> **How to fix it permanently for personal use:**
> 1. In **APIs & Services → OAuth consent screen**, click **Publish App** to switch Publishing Status from **Testing** to **In production**.
> 2. **You do NOT need to submit your app for Google Verification** to authenticate your own personal channel. When signing in once in the browser, click **Advanced → Go to YT Airlock Local (unsafe)** (this screen simply means Google has not reviewed your personal project for third-party public users). Once authorized in **In production** mode, `token.json` refreshes indefinitely without the 7-day wipe.

> [!NOTE]
> **Custom Thumbnails & Channel Phone Verification (`Intermediate features`):** YouTube requires one-time phone verification on a channel (**YouTube Studio → Settings → Channel → Feature eligibility → Intermediate features**) before `thumbnails.set` is permitted—both in Studio and via API. If missing, YT Airlock still uploads your video safely as private and surfaces a direct Studio link.

---

## Decoupled Architecture & REST API

YT Airlock separates its Python execution core from its zero-dependency Dark Editorial frontend (`static/index.html`), exposing a clean REST contract:

```text
yt-airlock/
├── app/
│   ├── main.py          # FastAPI server, CORS, /api/* routes, and /static mount
│   ├── models.py        # Pydantic v2 schemas, receipt models & Nov 2026 validators
│   ├── outbox.py        # Natural-filename scanner & automatic published/ archiver
│   ├── youtube.py       # OAuth 2.0 lock + 5 MB resumable upload + processing poll + thumbnails.set
│   └── jobs.py          # Thread-safe in-memory async job state & live logs
├── static/
│   └── index.html       # Single-file Dark Editorial UI (strict 90° geometry, zero JS build)
├── scripts/
│   └── verify_delete_403.py  # Offline & live HTTP 403 zero-delete verification tool
├── tests/
│   └── test_airlock_security.py  # Automated security & Nov 2026 compliance unit tests
├── .agents/skills/yt-airlock/    # Portable AI agent staging skill + stdlib helper
├── outbox/              # Git-ignored dropzone for pending AI agent bundles
├── published/           # Git-ignored archive of published bundles + publish_receipt.json
└── examples/
    └── sample_short/    # Ready-to-copy sample Short metadata contract
```

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/auth/status` | Checks `client_secrets.json`, `token.json` validity, safe scopes, and channel name. |
| `POST` | `/api/auth/connect` | Launches local Desktop OAuth 2.0 flow in the default browser. |
| `GET` | `/api/outbox` | Lists pending `outbox/<slug>/` bundles with natural filenames, sizes, and warnings. |
| `GET` | `/api/outbox/{slug}/thumbnail` | Streams the pending cover thumbnail (`image/png` or `image/jpeg`) for preview. |
| `GET` | `/api/published` | Lists archived `published/<slug>/` bundles sorted newest-first via `publish_receipt.json`. |
| `GET` | `/api/published/{slug}/thumbnail` | Streams the archived cover thumbnail for history inspection. |
| `POST` | `/api/publish/{slug}` | Validates human-edited metadata and launches the background upload + archive job. |
| `GET` | `/api/jobs/{job_id}` | Returns live upload `%`, `processingDetails` polling status, logs, and Studio URL. |

---

## License

Released under the [MIT License](LICENSE).
