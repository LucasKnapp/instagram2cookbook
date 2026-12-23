# instagram2cookbook

Self-hosted service that turns an Instagram Reel/Post URL into a clean,
**idiomatic German recipe** in **Nextcloud Cookbook** — extracting the recipe
from captions, comments, or spoken audio, localizing it to metric units, and
archiving the original video alongside the recipe so it survives even if the
reel is deleted.

**Status:** app fully built and validated (SQLite queue, ASR transcription, German
LLM extraction, human review gate, Nextcloud commit).

## How it works

1. You paste a Reel URL (or a shared `?comment_id=…` link) into the web UI.
2. `yt-dlp` harvests the MP4, caption, and top comments; any linked
   `schema.org/Recipe` JSON-LD is used as a shortcut.
3. Whisper (ScribeCrate / whisper-server) transcribes the audio; a single
   LLM call extracts and translates to German with `stated` / `missing`
   provenance and metric unit conversion.
4. A review UI lets you check the evidence (caption, comments, transcript,
   comment count, uploader comments), pick a thumbnail frame (with an optional
   crop), paste the pinned comment, edit the recipe, and then commit.
5. The recipe + `full.jpg` + `source.mp4` are committed to Nextcloud Cookbook
   via its REST API and reindexed.

## Requirements

- A host/NAS running (all typically LAN/WireGuard-only):
  - **ScribeCrate** / `hwdsl2/whisper-server` — ASR (OpenAI-compatible, CPU mode)
  - **Ollama** or any OpenAI-compatible API — LLM (extraction + German translation)
  - **Nextcloud** with the **Cookbook** app (REST API v1)
- **Docker** with **Compose** (or a Python 3.11+ venv if you prefer to run without Docker)
- **ffmpeg** on the host running the app (installed in the image)
- The app itself is LAN-only; set `APP_USERNAME` + `APP_PASSWORD` to enable
  the built-in login page, or leave them empty behind a reverse proxy (see below).

## Install

```bash
# 1. Clone
git clone <your-repo-url>
cd instagram2cookbook

# 2. Configure
cp .env.example .env
#    Edit .env: fill in ASR/LLM/Nextcloud hosts + credentials.
#    .env is gitignored — never commit it.

# 3. Build & run
docker compose up --build -d

# 4. Smoke test (optional, safe — touches no live services by default)
python tests/test_smoke.py
#    With live checks (ASR ping, one tiny LLM prompt, Cookbook GET):
#    python tests/test_smoke.py --full
```

Open the dashboard at the URL from `.env` (`APP_PUBLIC_URL`), e.g.
`http://<nas-host>:8085`.

Without Docker:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8085
```

## Configuration

All settings come from `.env` (see `.env.example` for the full template):

| Variable | Purpose |
|---|---|
| `APP_PUBLIC_URL` | Public base URL of this app (used for thumbnail URLs in the Cookbook payload) |
| `APP_USERNAME` / `APP_PASSWORD` | Optional shared login. When both are set, all pages/APIs require signing in at `/login`; empty = no in-app login |
| `APP_SESSION_DAYS` | How long a logged-in browser stays signed in (default `30`) |
| `DATA_DIR` | Where `app.db`, `source.mp4` and thumbnails live (keep on a persistent volume) |
| `ASR_BASE_URL` / `ASR_MODEL` / `ASR_API_KEY` | OpenAI-compatible ASR endpoint (e.g. `http://<nas-host>:9000/v1`) |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | OpenAI-compatible endpoint, e.g. Ollama at `http://<nas-host>:11434/v1` or a cloud API. Base URL is normalized (`/v1/chat/completions` is appended) |
| `LLM_MAX_TOKENS` | Output budget in tokens (default `16384`). Raise it (or the server-side budget) if the endpoint truncates long recipes |
| `COOKBOOK_BASE_URL` | `https://<nextcloud-host>/index.php/apps/cookbook/api/v1` |
| `COOKBOOK_USER` / `COOKBOOK_APP_PASSWORD` | Nextcloud username + **app password** (Settings → Security → Devices & sessions) |
| `IG_COOKIES` | Optional netscape cookie file for uploader-comment detection (gitignored; use a burner account) |
| `SEARXNG_BASE_URL` | Optional bounded web fill (future, not implemented yet) |

## Usage

- **Dashboard** (`/`): paste a reel URL **and your name**, hit Enter — the
  job goes into the queue. The name is required and recorded on the job;
  it is shown in the dashboard and review page so you can tell your own
  recipes from your friends'. Status updates
  automatically every 3 s (queue → scraping → transcribing → extracting →
  pending review).
- **Review** (`/review/<job_id>`): inspect the evidence — caption, comments,
  transcript, comment count, uploader comments — pick a thumbnail frame (with
  an optional crop; auto-saved), edit the recipe, and paste the pinned comment.
  The `?comment_id=…` from a mobile share link is detected and shown on the
  page.
- **Commit** (button on the review page): creates the recipe in Nextcloud
  Cookbook, uploads `full.jpg` and `source.mp4`, and reindexes. You can edit
  the recipe in the review page before committing.

## Deploy to TrueNAS

The app is published as a pre-built image (no build needed on the NAS).

1. **Image** — a GitHub Actions workflow builds `Dockerfile` and pushes it to
   GitHub Container Registry on every push to `main`:
   `ghcr.io/<your-owner>/instagram2cookbook:latest`
   (and a `:<commit-sha>` tag per push). Pull it from TrueNAS or the command
   line — no build step on the NAS.
2. **Run it** — in the TrueNAS Docker app, create a **container** (not a
   compose stack):
   - **Name:** `instagram2cookbook`
   - **Image:** `ghcr.io/<your-owner>/instagram2cookbook:latest`
   - **Port:** publish `8085` on the LAN (e.g. `192.168.x.x:8085:8085` or
     `0.0.0.0:8085:8085`) — never WAN
   - **Volume:** a persistent NAS path → `/data` (job artifacts + `app.db`)
   - **Restart:** `unless-stopped`
3. **Configuration via environment variables** — the container reads the same
   `.env` settings as the local dev setup, but you pass them in the container's
   **Environment** section (no `.env` file needed). Required:
   - `APP_PUBLIC_URL` — e.g. `http://<nas-host>:8085`
   - `ASR_BASE_URL` / `ASR_MODEL` / `ASR_API_KEY`
   - `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY`
   - `LLM_MAX_TOKENS` — optional, default `16384`
   - `COOKBOOK_BASE_URL` / `COOKBOOK_USER` / `COOKBOOK_APP_PASSWORD`
   - `IG_COOKIES` — only if you use the uploader-comment detection (mount the
     cookie file read-only into the container and point to its path)
   - `DATA_DIR=/data` — set this explicitly (the image default is `./data`,
     which is not the mounted volume)
   - `APP_USERNAME` / `APP_PASSWORD` — optional shared login credentials;
     when both are set, users log in on the website's own `/login` page
     (session cookie, `APP_SESSION_DAYS` default 30)
4. **Network:** LAN-only, behind your reverse proxy (e.g. Nginx Proxy Manager
   with an IP-based access list — see Network / deployment below).

Note: the `docker-compose.yml` in this repo is for **local development**
(build from source, reads `.env`). The deployed container uses the published
image and UI-provided environment variables instead.

## Network / deployment

The app can run **with or without authentication**. For friends on iOS and
Android without installing anything:

- Set `APP_USERNAME` + `APP_PASSWORD` in the container environment to enable
  the in-app login page. Users sign in once on `/login` (normal HTML fields,
  paste/password-manager friendly) and stay signed in for `APP_SESSION_DAYS`.
  If you front the app with Nginx Proxy Manager, remove its Basic Auth prompt
  once the in-app login is live so users only see the website login.
- Leave `APP_USERNAME` / `APP_PASSWORD` empty to keep the original no-login
  LAN mode (e.g. behind an IP-only access list).
- Do **not** port-forward the app directly to the internet; keep the reverse
  proxy / HTTPS in front.
- No PWA, no share target — the mobile flow is paste-URL (or share to a
  browser and paste), which works on any device.

## Repository layout

```text
.
├── app/                     # FastAPI service
│   ├── auth.py              # optional in-app login (signed session cookie)
│   ├── main.py              # routes + review page rendering
│   ├── queue.py             # SQLite background worker / pipeline orchestrator
│   ├── config.py            # settings from env
│   ├── db.py                # jobs table (SQLite)
│   ├── scraper.py           # yt-dlp harvest + JSON-LD parser
│   ├── asr.py               # ASR client (ScribeCrate / whisper-server)
│   ├── llm.py               # recipe extraction + German localization
│   ├── media.py             # ffmpeg frame extraction / crop
│   ├── cookbook_client.py   # Nextcloud REST + WebDAV
│   └── templates/           # Jinja2 + HTMX (dashboard, review)
├── tests/
│   └── test_smoke.py        # standalone smoke test (safe local checks + --full)
├── docker-compose.yml       # container definition (LAN-only, no auth)
├── Dockerfile               # image (Python 3.12 slim + ffmpeg)
├── .env.example             # configuration template (safe to commit)
└── README.md
```

## Security notes

- All credentials live in `.env` / container env / `cookies.txt` (gitignored).
  They are never committed and never printed.
- In-app login credentials are passed via `APP_USERNAME` / `APP_PASSWORD` and
  are never stored in the repository. Sessions are signed HTTP-only cookies.
- Keep the app behind a reverse proxy with HTTPS; don't expose port 8085 directly.
- Automated scraping with a real Instagram account is an account-ToS risk;
  keep it to a burner/test account.
- `data/` (job artifacts and the SQLite database) is gitignored — treat it as
  private storage.

## Roadmap / open items

- HTTPS / domain setup via Nginx Proxy Manager (LAN-only, IP-based access list — see the
  Network / deployment section). If using the in-app login, drop NPM Basic Auth.
- Bounded web fill (SearXNG) — future, optional.
- Smoke test (`tests/test_smoke.py`) — implemented and passing.
