#!/usr/bin/env python3
"""Standalone smoke test for instagram2cookbook.

Runs the pipeline's critical steps end-to-end (or as close to it as is
safe without live services) and prints per-step PASS/FAIL output.

Usage:
    python tests/test_smoke.py          # safe local checks (default)
    python tests/test_smoke.py --full   # also ping live services

Default mode never touches the network and never writes to the real
``data/`` directory — the DB and the temp video live in a scratch dir.

Steps:
    1. db        SQLite init, create/update/get a job (temp dir)
    2. media     ffmpeg frame extraction on a synthetic clip
    3. scraper   shortcode + comment_id parsing
    4. config    presence of required settings
    5. asr       (--full) ScribeCrate/Whisper /models ping
    6. llm       (--full) one tiny structured-output prompt
    7. cookbook  (--full) GET /recipes with the configured credentials

Run from the repository root. Exit code 0 = everything that was run passed;
live steps that were skipped are reported, never failed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

# --- Scratch dir: never touch the real ./data -----------------------------
SCRATCH = Path(tempfile.mkdtemp(prefix="igcookbook_smoke_"))
os.environ["DATA_DIR"] = str(SCRATCH)

from app.config import settings  # noqa: E402

results: list[tuple[str, str, str]] = []  # (name, status, detail)


def record(name: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    results.append((name, status, detail))
    print(f"{status}  {name}" + (f"  — {detail}" if detail else ""))


def skip(name: str, detail: str = "") -> None:
    results.append((name, "SKIP", detail))
    print(f"SKIP  {name}" + (f"  — {detail}" if detail else ""))


# --- Step 1: db ------------------------------------------------------------
def step_db() -> bool:
    try:
        from app import db

        db.init_db()
        # contributor name is required — a blank one must be rejected
        try:
            db.create_job(
                "https://www.instagram.com/reel/SMOKETEST/?comment_id=123",
                shortcode="SMOKETEST",
            )
            record("db", False, "blank submitted_by was accepted")
            return False
        except ValueError:
            pass
        job_id = db.create_job(
            "https://www.instagram.com/reel/SMOKETEST/?comment_id=123",
            shortcode="SMOKETEST",
            submitted_by="Smoke Test",
        )
        db.update_job_status(job_id, "pending_review")
        job = db.get_job(job_id)
        ok = job is not None and job["status"] == "pending_review" and job.get("submitted_by") == "Smoke Test"
        record("db", ok, f"job {job_id[:8]}…" if job else "job vanished")
        return ok
    except Exception as exc:
        record("db", False, f"{type(exc).__name__}: {exc}")
        return False


# --- Step 2: media ---------------------------------------------------------
def step_media() -> bool:
    try:
        from app.media import extract_frame

        video = SCRATCH / "synthetic.mp4"
        frame = SCRATCH / "frame.jpg"
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "lavfi", "-i",
                "testsrc=duration=2:size=320x240:rate=10",
                "-pix_fmt", "yuv420p", str(video),
            ],
            check=True, capture_output=True,
        )
        ok = asyncio.run(extract_frame(str(video), str(frame), 1.0))
        valid = (
            ok
            and frame.exists()
            and subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                 "-of", "csv=p=0", str(frame)],
                capture_output=True, text=True,
            ).stdout.strip() != ""
        )
        record("media", valid, "frame extracted" if valid else "extract failed")
        return valid
    except Exception as exc:
        record("media", False, f"{type(exc).__name__}: {exc}")
        return False


# --- Step 3: scraper parsing ------------------------------------------------
def step_scraper() -> bool:
    try:
        from app.scraper import extract_comment_id, extract_shortcode

        url = "https://www.instagram.com/reel/Df5qRKDgd55?comment_id=17957147763318009&open_comments=true"
        ok = (
            extract_shortcode(url) == "Df5qRKDgd55"
            and extract_shortcode("https://www.instagram.com/p/AbC123/") == "AbC123"
            and extract_comment_id(url) == "17957147763318009"
            and extract_comment_id("https://www.instagram.com/reel/AbC123/") is None
        )
        record("scraper", ok, "shortcode + comment_id parsing")
        return ok
    except Exception as exc:
        record("scraper", False, f"{type(exc).__name__}: {exc}")
        return False


# --- Step 4: config presence -----------------------------------------------
def step_config() -> bool:
    missing = [n for n in ("APP_PUBLIC_URL", "ASR_BASE_URL", "LLM_BASE_URL", "LLM_MODEL",
                          "COOKBOOK_BASE_URL", "COOKBOOK_USER", "COOKBOOK_APP_PASSWORD")
               if not getattr(settings, n, "") or not str(getattr(settings, n)).strip()]
    ok = not missing
    record("config", ok, f"missing: {', '.join(missing)}" if missing else "all required settings set")
    return ok


# --- Steps 5–7: live (--full) ----------------------------------------------
async def step_asr() -> bool:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{settings.ASR_BASE_URL.rstrip('/')}/models",
                                    headers={"Authorization": f"Bearer {settings.ASR_API_KEY}"} if settings.ASR_API_KEY else {})
        ok = resp.status_code == 200
        record("asr", ok, f"GET /models → {resp.status_code}")
        return ok
    except Exception as exc:
        record("asr", False, f"{type(exc).__name__}: {exc}")
        return False


async def step_llm() -> bool:
    import httpx
    prompt = (
        "Antworte ausschließlich mit einem JSON-Objekt in deutscher Sprache, "
        'formatiert wie: {"name": "Test", "garzeit": "PT10M"}. '
        "Kein Text davor oder danach."
    )
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                f"{settings.LLM_BASE_URL.rstrip('/')}/v1/chat/completions",
                headers={"Authorization": f"Bearer {settings.LLM_API_KEY}", "Content-Type": "application/json"},
                json={"model": settings.LLM_MODEL,
                      "messages": [{"role": "user", "content": prompt}],
                      "temperature": 0.0},
            )
        ok = False
        detail = f"HTTP {resp.status_code}"
        if resp.status_code == 200:
            try:
                content = resp.json()["choices"][0]["message"]["content"]
                cleaned = content.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
                parsed = json.loads(cleaned)
                ok = isinstance(parsed, dict) and parsed.get("name")
                detail = f"LLM returned JSON: {json.dumps(parsed, ensure_ascii=False)[:120]}"
            except Exception as exc:
                detail = f"non-JSON/structured output: {exc}"
        record("llm", ok, detail)
        return ok
    except Exception as exc:
        record("llm", False, f"{type(exc).__name__}: {exc}")
        return False


async def step_cookbook() -> bool:
    import httpx
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(
                f"{settings.COOKBOOK_BASE_URL.rstrip('/')}/recipes",
                auth=(settings.COOKBOOK_USER, settings.COOKBOOK_APP_PASSWORD),
                headers={"Accept": "application/json"},
            )
        ok = resp.status_code == 200 and isinstance(resp.json(), list)
        record("cookbook", ok, f"GET /recipes → {resp.status_code}, {len(resp.json()) if resp.status_code == 200 and isinstance(resp.json(), list) else '?'} recipes")
        return ok
    except Exception as exc:
        record("cookbook", False, f"{type(exc).__name__}: {exc}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test for instagram2cookbook")
    parser.add_argument("--full", action="store_true",
                        help="Also run live checks (ASR/LLM/Cookbook). Hits the network.")
    args = parser.parse_args()

    print("=== instagram2cookbook smoke test ===")
    print(f"repo: {REPO_ROOT}")
    print(f"scratch dir (temp DATA_DIR): {SCRATCH}")
    print()

    results_ok = 0

    # --- Local steps (always) ---
    if step_db(): results_ok += 1
    if step_media(): results_ok += 1
    if step_scraper(): results_ok += 1
    if step_config(): results_ok += 1

    if args.full:
        async def live():
            asr_ok = await step_asr()
            llm_ok = await step_llm()
            cookbook_ok = await step_cookbook()
            return asr_ok, llm_ok, cookbook_ok

        asr_ok, llm_ok, cookbook_ok = asyncio.run(live())
        results_ok += (1 if asr_ok else 0) + (1 if llm_ok else 0) + (1 if cookbook_ok else 0)
    else:
        skip("asr", "use --full to ping the ASR server")
        skip("llm", "use --full to send a sample prompt")
        skip("cookbook", "use --full to GET /recipes")

    print()
    passed = sum(1 for _, status, _ in results if status == "PASS")
    failed = sum(1 for _, status, _ in results if status == "FAIL")
    skipped = sum(1 for _, status, _ in results if status == "SKIP")
    print(f"summary: {passed} passed, {failed} failed, {skipped} skipped")

    shutil.rmtree(SCRATCH, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
