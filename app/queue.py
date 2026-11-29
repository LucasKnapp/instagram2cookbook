"""app.queue — SQLite-backed background worker & pipeline orchestrator.

Implements the SQLite background worker / pipeline orchestrator:

- :class:`JobQueue` — a background polling loop (strictly one job at a time)
  over ``db.list_jobs(status="queued")``. The worker task is started on app
  startup and stopped on shutdown.
- :func:`process_job` — orchestrates one job through the pipeline:
  ``scraping`` → ``transcribing`` → ``extracting`` → (JSON-LD comparison)
  → thumbnail → ``pending_review``.
- :func:`cancel_job` — marks a job cancelled, deletes it from the DB and
  purges its media files.

Cancellation is tracked in a module-level set shared between the worker loop
and the module-level functions, so an in-flight job can exit at the next step
boundary. Stale entries (cancelled queued jobs that were never picked up) are
pruned by the worker loop's idle path.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from app import asr, db, llm, media, scraper
from app.config import settings

logger = logging.getLogger(__name__)

# Module-level cancel tracking — shared between JobQueue and the module-level
# process_job / cancel_job so an in-flight job sees the mark.
_cancelled_jobs: set[str] = set()

_POLL_INTERVAL_SECONDS = 1.0


def _is_cancelled(job_id: str) -> bool:
    """Return True if the job was cancelled (and discard the stale mark)."""
    if job_id in _cancelled_jobs:
        _cancelled_jobs.discard(job_id)
        return True
    return False


def _prune_stale_cancelled() -> None:
    """Drop cancel marks whose job no longer exists in the DB.

    A mark is stale when the job was deleted (e.g. cancelled while queued, so
    it never reached the worker) and no in-flight processing is watching it.
    """
    if not _cancelled_jobs:
        return
    for job_id in list(_cancelled_jobs):
        if db.get_job(job_id) is None:
            _cancelled_jobs.discard(job_id)


def _next_queued_job() -> dict[str, Any] | None:
    """Return the oldest queued job (FIFO), or None.

    ``db.list_jobs`` returns newest-first, so the oldest is the last element.
    """
    jobs = db.list_jobs(status="queued")
    if not jobs:
        return None
    return jobs[-1]


async def process_job(job_id: str) -> None:
    """Process one job through the pipeline.

    Steps: scrape → ASR → LLM extraction → (JSON-LD comparison) → thumbnail
    → ``pending_review``. Any exception marks the job ``failed`` with the
    error message (the job row is updated best-effort — if the job was
    cancelled mid-flight and deleted, the update is a no-op).

    Cancellation: the job is checked at each step boundary; if it was cancelled,
    the mark is discarded and the job exits early.
    """
    if _is_cancelled(job_id):
        return

    job = db.get_job(job_id)
    if job is None:
        # Job deleted before we started (e.g. cancelled while queued).
        return

    job_dir = os.path.join(settings.DATA_DIR, "jobs", job_id)
    try:
        os.makedirs(job_dir, exist_ok=True)

        # ---- Step 1: Scrape -------------------------------------------
        db.update_job_status(job_id, "scraping")
        if _is_cancelled(job_id):
            return
        harvested = await scraper.harvest_reel(
            job["url"], job_dir, settings.IG_COOKIES or None
        )
        if _is_cancelled(job_id):
            return

        json_ld_recipe = await scraper.extract_recipe_jsonld(
            "\n".join([harvested["caption"]] + harvested["comments"])
        )
        if _is_cancelled(job_id):
            return

        # ---- Step 2: ASR ----------------------------------------------
        db.update_job_status(job_id, "transcribing")
        if _is_cancelled(job_id):
            return
        transcript = await asr.transcribe_audio(
            harvested["video_path"],
            settings.ASR_BASE_URL,
            settings.ASR_API_KEY or None,
            settings.ASR_MODEL,
        )
        if _is_cancelled(job_id):
            return

        # ---- Step 3: Extract ------------------------------------------
        db.update_job_status(job_id, "extracting")
        if _is_cancelled(job_id):
            return
        evidence = {
            "caption": harvested["caption"],
            "comments": harvested["comments"],
            "transcript": transcript,
            "comment_count": harvested.get("comment_count"),
            "uploader_comments": harvested.get("uploader_comments") or [],
            "uploader": harvested.get("uploader") or harvested.get("owner") or "",
        }
        recipe = await llm.extract_recipe(
            evidence,
            settings.LLM_BASE_URL,
            settings.LLM_MODEL,
            settings.LLM_API_KEY,
            timeout=job.get("timeout_seconds"),
            max_tokens=settings.LLM_MAX_TOKENS,
        )
        if _is_cancelled(job_id):
            return

        # ---- Step 3a: persist extraction evidence (for offline re-extraction) ----
        db.set_job_evidence(job_id, evidence)

        # ---- Step 3b: JSON-LD comparison --------------------------------
        # If the blog had a valid Recipe JSON-LD, ask the LLM whether the
        # extracted recipe is the same one. On a match, the raw JSON-LD dict
        # is stored as recipe_data (native schema.org/Recipe import).
        recipe_data: dict[str, Any] = recipe.model_dump()
        if json_ld_recipe is not None:
            try:
                same = await llm.compare_recipes(
                    recipe,
                    json_ld_recipe,
                    settings.LLM_BASE_URL,
                    settings.LLM_MODEL,
                    settings.LLM_API_KEY,
                    timeout=job.get("timeout_seconds"),
                    max_tokens=settings.LLM_MAX_TOKENS,
                )
            except Exception as exc:  # comparison is best-effort
                logger.warning(
                    "recipe comparison failed for job %s — keeping LLM extraction: %s",
                    job_id,
                    exc,
                )
                same = False
            if same:
                logger.info("job %s: extracted recipe matches blog JSON-LD — using native import", job_id)
                recipe_data = json_ld_recipe
        if _is_cancelled(job_id):
            return

        # ---- Step 4: Thumbnail -----------------------------------------
        video_path = harvested["video_path"]
        duration = await media.get_video_duration(video_path)
        thumb_path = os.path.join(job_dir, "thumb.jpg")
        thumbnail_path: str | None = None
        if duration > 0:
            if await media.extract_frame(video_path, thumb_path, duration * 0.1):
                thumbnail_path = thumb_path
            else:
                logger.warning("job %s: thumbnail extraction failed", job_id)
        else:
            logger.warning("job %s: could not determine duration — skipping thumbnail", job_id)
        if _is_cancelled(job_id):
            return

        # ---- Step 5: pending_review ------------------------------------
        db.update_job_status(
            job_id,
            "pending_review",
            recipe_data=recipe_data,
            video_path=video_path,
            thumbnail_path=thumbnail_path,
        )
    except Exception as exc:
        logger.exception("job %s failed", job_id)
        try:
            db.update_job_status(job_id, "failed", error_message=str(exc))
        except Exception:
            # Job row may be gone (cancelled mid-flight) — nothing more to do.
            logger.warning("job %s: failed to record failed status", job_id)


async def cancel_job(job_id: str) -> bool:
    """Mark a job cancelled, delete it from the DB and purge its media files.

    The cancel mark is intentionally NOT discarded here — an in-flight job
    must observe it (and discard it itself) at the next step boundary.

    Returns True if the job existed in the DB.
    """
    if not job_id or not job_id.strip():
        return False
    _cancelled_jobs.add(job_id)
    deleted = db.delete_job(job_id)
    media.cleanup_job_media(job_id, settings.DATA_DIR)
    return deleted


class JobQueue:
    """Background polling worker (concurrency = 1).

    The worker loop is a single asyncio task started on app startup; it
    processes at most one queued job at a time, in FIFO order (oldest first).
    """

    def __init__(self, poll_interval: float = _POLL_INTERVAL_SECONDS) -> None:
        self.poll_interval = poll_interval
        self._task: asyncio.Task | None = None
        self._running = False

    def start(self) -> None:
        """Start the worker loop task. No-op if already running."""
        if self._task is not None and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self.worker_loop())

    async def stop(self) -> None:
        """Stop the worker loop and wait for the task to finish."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("worker loop task failed")
            self._task = None

    async def worker_loop(self) -> None:
        """Poll for queued jobs and process them sequentially (FIFO)."""
        while self._running:
            try:
                job = _next_queued_job()
                if job is None:
                    _prune_stale_cancelled()
                    await asyncio.sleep(self.poll_interval)
                    continue

                job_id = job["id"]
                if job_id in _cancelled_jobs:
                    _cancelled_jobs.discard(job_id)
                    continue

                await process_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("worker loop iteration failed")
                await asyncio.sleep(self.poll_interval)


# Module-level singleton — started/stopped by the FastAPI app (task 08).
job_queue = JobQueue()
