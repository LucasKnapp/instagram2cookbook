# instagram2cookbook

Self-hosted service that turns an Instagram Reel/Post URL into a clean,
**idiomatic German recipe** in **Nextcloud Cookbook** — extracting the recipe
from captions, comments, or spoken audio, localizing it to metric units, and
archiving the source video so the recipe survives even if the reel is deleted.

**Status:** pipeline spike validated (see `docs/FINDINGS_PipelineSpike.md`);
application build is Phase 1 (see `docs/PLAN.md`).

## How it works

1. Paste a Reel URL (or a shared `?comment_id=…` link) in the Web UI.
2. `yt-dlp` harvests the MP4, caption, and top comments; any linked
   `schema.org/Recipe` JSON-LD is used as a shortcut.
3. Whisper (ScribeCrate) transcribes the audio; a single Qwen (Ollama) call
   extracts and translates to German with `stated` / `missing` provenance.
4. A review UI lets you pick a thumbnail frame, fill `missing` quantities
   (optionally via bounded SearXNG), and paste a pinned comment.
5. The recipe + thumbnail + `source.mp4` are committed to Nextcloud Cookbook
   via its REST API.

Full flow: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) ·
Design & roadmap: [`docs/PLAN.md`](docs/PLAN.md)

## Repository layout

```text
.
├── docs/
│   ├── PLAN.md                    # Source of truth, phases & roadmap
│   ├── ARCHITECTURE.md            # End-to-end flow (Mermaid)
│   ├── FINDINGS_PipelineSpike.md  # Empirical benchmarks
│   └── SETUP_AND_API.md           # Service configs + Cookbook API contract
├── app/                           # FastAPI service (Phase 1)
│   ├── main.py  scraper.py  asr.py  llm.py  web_fill.py  media.py  cookbook_client.py
│   └── templates/                 # Review UI (Phase 2)
├── tests/                         # Ground-truth URLs + smoke runner
├── docker-compose.yml
├── .env.example                   # Copy to .env and fill in
└── README.md
```

## Requirements

- A NAS (or host) running: **ScribeCrate** / `hwdsl2/whisper-server` (ASR),
  **Ollama** (LLM), and **Nextcloud** with the Cookbook app.
- These services are typically **LAN/WireGuard-only** — the importer talks to
  them over your internal network.

## Getting started

```bash
cp .env.example .env    # then fill in your internal hosts + credentials
docker compose up --build
```

See `docs/SETUP_AND_API.md` for the full service configuration and the
Nextcloud Cookbook REST API contract.

## Security notes

- All credentials live in `.env` (gitignored). **Never commit it.**
- Ollama has no built-in auth — keep it LAN/WireGuard-only and out of WAN.
- The optional burner-Instagram `cookies.txt` is gitignored; note that
  automated scraping with a real account is an IG ToS/account risk.
