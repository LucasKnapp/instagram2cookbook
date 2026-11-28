"""app.db — SQLite-backed job storage.

Jobs are tracked in a persistent SQLite database (`DATA_DIR/app.db`) so they
survive container restarts. A job moves through the lifecycle:

    queued → scraping → transcribing → extracting → pending_review
          → committing → completed
          → failed (with error message)


"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from app.config import settings

# Known job lifecycle states (see module docstring). Not enforced on writes —
# callers may add new states in the future without breaking the DB layer.
JOB_STATUSES: tuple[str, ...] = (
    "queued",
    "scraping",
    "transcribing",
    "extracting",
    "pending_review",
    "committing",
    "completed",
    "failed",
)


def _db_path() -> Path:
    """Return the path to the SQLite database, creating DATA_DIR if needed."""
    data_dir = Path(settings.DATA_DIR)
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "app.db"


def init_db() -> None:
    """Create the `jobs` table if it does not exist."""
    with sqlite3.connect(_db_path()) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                shortcode TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                error_message TEXT,
                recipe_data TEXT,
                video_path TEXT,
                thumbnail_path TEXT,
                timeout_seconds INTEGER,
                submitted_by TEXT,
                crop_json TEXT,
                evidence_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Backward-compat: older DBs may predate the timeout_seconds column.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
        if "timeout_seconds" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN timeout_seconds INTEGER")
        if "crop_json" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN crop_json TEXT")
        if "evidence_json" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN evidence_json TEXT")
        if "submitted_by" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN submitted_by TEXT")


def create_job(url: str, shortcode: str | None = None, submitted_by: str | None = None) -> str:
    """Create a new job in the `queued` state and return its id.

    ``submitted_by`` (the person adding the recipe) is required — every recipe
    in the Cookbook must be attributable to a contributor.
    """
    if not url or not url.strip():
        raise ValueError("url must not be empty")
    if not submitted_by or not str(submitted_by).strip():
        raise ValueError("submitted_by must not be empty")

    job_id = str(uuid.uuid4())
    with sqlite3.connect(_db_path()) as conn:
        conn.execute(
            "INSERT INTO jobs (id, url, shortcode, status, submitted_by) VALUES (?, ?, ?, 'queued', ?)",
            (job_id, url, shortcode, str(submitted_by).strip()),
        )
    return job_id


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a `jobs` row to a dict, parsing `recipe_data` from JSON."""
    job = dict(row)
    raw_recipe = job.get("recipe_data")
    if raw_recipe:
        try:
            job["recipe_data"] = json.loads(raw_recipe)
        except json.JSONDecodeError:
            # Corrupted JSON in the DB: keep the raw string instead of crashing.
            job["recipe_data"] = raw_recipe
    else:
        job["recipe_data"] = None
    return job


def get_job(job_id: str) -> dict[str, Any] | None:
    """Return a job as a dict, or None if it does not exist."""
    with sqlite3.connect(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_dict(row) if row is not None else None


def list_jobs(status: str | None = None) -> list[dict[str, Any]]:
    """Return jobs sorted by `created_at` DESC (most recent first)."""
    with sqlite3.connect(_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        if status is None:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = ? "
                "ORDER BY created_at DESC, rowid DESC",
                (status,),
            ).fetchall()
        return [_row_to_dict(row) for row in rows]


def update_job_status(
    job_id: str,
    status: str,
    error_message: str | None = None,
    recipe_data: dict[str, Any] | None = None,
    video_path: str | None = None,
    thumbnail_path: str | None = None,
    timeout_seconds: int | None = None,
) -> bool:
    """Update a job's status (and optionally other fields).

    Only fields with a non-None value are applied; `status` always changes and
    `updated_at` is always refreshed. Returns True if the job exists.
    """
    fields = ["status = ?", "updated_at = CURRENT_TIMESTAMP"]
    params: list[Any] = [status]

    if error_message is not None:
        fields.append("error_message = ?")
        params.append(error_message)
    if recipe_data is not None:
        fields.append("recipe_data = ?")
        params.append(json.dumps(recipe_data, ensure_ascii=False))
    if video_path is not None:
        fields.append("video_path = ?")
        params.append(video_path)
    if thumbnail_path is not None:
        fields.append("thumbnail_path = ?")
        params.append(thumbnail_path)
    if timeout_seconds is not None:
        fields.append("timeout_seconds = ?")
        params.append(timeout_seconds)

    params.append(job_id)

    with sqlite3.connect(_db_path()) as conn:
        cursor = conn.execute(
            f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", params
        )
        return cursor.rowcount > 0


def delete_job(job_id: str) -> bool:
    """Delete a job. Returns True if the job existed."""
    with sqlite3.connect(_db_path()) as conn:
        cursor = conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        return cursor.rowcount > 0


def set_job_crop(job_id: str, crop: dict | None) -> bool:
    """Store the crop spec for a job (JSON), or clear it with ``None``.

    Returns True if the job exists.
    """
    with sqlite3.connect(_db_path()) as conn:
        cursor = conn.execute(
            "UPDATE jobs SET crop_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(crop, ensure_ascii=False) if crop else None, job_id),
        )
        return cursor.rowcount > 0


def set_job_evidence(job_id: str, evidence: dict | None) -> bool:
    """Store the extraction evidence for a job (JSON), or clear it with ``None``.

    The evidence dict holds ``caption``, ``comments``, ``transcript`` and an
    optional pasted ``pinned_comment`` so re-extraction works offline.
    Returns True if the job exists.
    """
    with sqlite3.connect(_db_path()) as conn:
        cursor = conn.execute(
            "UPDATE jobs SET evidence_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(evidence, ensure_ascii=False) if evidence else None, job_id),
        )
        return cursor.rowcount > 0
