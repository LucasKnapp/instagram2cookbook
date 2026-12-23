"""app.main — FastAPI routes & job orchestration.

Implements the routes:

- HTML pages (Dashboard & Review UI) rendered via Jinja2 (minimal placeholder
  templates — replaced by the full HTMX UI in Task 09).
- Queue API: submit (``POST /api/queue``), list (``GET /api/jobs``), cancel
  (``DELETE /api/jobs/{job_id}``).
- Recipe commit endpoint (``POST /api/jobs/{job_id}/commit``) — updates the
  thumbnail and drives ``app.cookbook_client`` (create → upload → reindex).
- Temporary thumbnail ``GET /jobs/{job_id}/thumb.jpg`` (FileResponse) for
  Nextcloud Cookbook to fetch, and ``GET /jobs/{job_id}/video`` (FileResponse,
  range-supported) for the in-app video player.
- Inert PWA manifest (``GET /manifest.json``) and share target (``GET /share``) — kept in
  place (see the NOTE above the route) but unused; the mobile flow is paste-URL.
- Healthcheck (``GET /health``).

The enqueue route consults the Nextcloud Cookbook duplicate check before
creating a job (per user direction): a duplicate URL is rejected, not queued.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from starlette.responses import FileResponse

from app import auth, db, llm, queue, scraper
from app.config import settings
from app.cookbook_client import CookbookClient, CookbookError
from app.media import crop_image, extract_frame

logger = logging.getLogger(__name__)

# Ensure app.* INFO logs reach the container output under Uvicorn (whose default
# logging config leaves the root/app loggers at WARNING).
_app_logger = logging.getLogger("app")
_app_logger.setLevel(logging.INFO)
if not _app_logger.handlers:
    _app_handler = logging.StreamHandler()
    _app_handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
    _app_logger.addHandler(_app_handler)
    _app_logger.propagate = False

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

# Local shortcode regex (same shape as app/scraper.py) — importing the scraper
# would pull yt-dlp into the web import chain for no benefit.
_SHORTCODE_RE = re.compile(
    r"instagram\.com/(?:reels?|p|tv)/([A-Za-z0-9_-]{5,})", re.IGNORECASE
)

_templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


_ACTIVE_STATUSES = {"queued", "scraping", "transcribing", "extracting", "committing"}


def _parse_crop(crop_raw: Any) -> dict | None:
    """Validate and normalize a crop spec.

    Accepts ``{"ratio": float, "y": float}`` (ratio = target width/height,
    y = vertical position 0..1) or ``None``. Returns ``{"ratio": ..., "y": ...}``
    or ``None`` if the input is absent; raises ``ValueError``-style by returning
    ``None`` for invalid input (callers distinguish "absent" from "invalid"
    by checking the raw value).
    """
    if crop_raw is None:
        return None
    if isinstance(crop_raw, (str, int, float)):
        return None
    if not isinstance(crop_raw, dict):
        return None

    def _num(v: Any) -> float | None:
        try:
            n = float(v)
        except (TypeError, ValueError):
            return None
        return n if n == n and abs(n) != float("inf") else None  # reject NaN/inf

    ratio = _num(crop_raw.get("ratio"))
    y = _num(crop_raw.get("y"))
    if ratio is None or y is None:
        return None
    if not (0.25 <= ratio <= 4.0):
        return None
    if not (0.0 <= y <= 1.0):
        return None
    return {"ratio": ratio, "y": y}


def _fmt_duration(seconds: float) -> str:
    """Format seconds as ``M:SS`` (or ``H:MM:SS`` past one hour)."""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _stage_info(job: dict) -> dict:
    """Elapsed time (and timeout limit) for an in-flight job, if any."""
    elapsed: int | None = None
    ts = job.get("updated_at")
    if ts:
        try:
            from datetime import datetime, timezone

            parsed = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            elapsed = int((datetime.now(timezone.utc) - parsed).total_seconds())
        except Exception:
            elapsed = None
    info: dict[str, Any] = {"elapsed": None, "elapsed_fmt": None, "limit_fmt": None, "limit_seconds": None}
    if elapsed is not None and job.get("status") in _ACTIVE_STATUSES:
        info["elapsed"] = elapsed
        info["elapsed_fmt"] = _fmt_duration(elapsed)
        if job.get("status") == "extracting":
            limit = job.get("timeout_seconds") or 360
            info["limit_seconds"] = limit
            info["limit_fmt"] = _fmt_duration(limit)
    return info


def _annotate_jobs(jobs: list[dict]) -> list[dict]:
    """Attach per-job stage metadata (elapsed time, limits) for display."""
    for job in jobs:
        job["stage"] = _stage_info(job)
    return jobs


def _render_jobs_table(request: Request, jobs: list[dict] | None = None):
    """Render the jobs-table partial (used by the dashboard and the HTMX fragment endpoint)."""
    if jobs is None:
        jobs = db.list_jobs()
    return _templates.TemplateResponse(request, "_jobs_table.html", {"jobs": _annotate_jobs(jobs)})



def _public_url() -> str:
    """Return the externally reachable base URL (trailing slashes stripped)."""
    return settings.APP_PUBLIC_URL.strip().rstrip("/")


def _extract_shortcode(url: str) -> str | None:
    """Extract the shortcode from an Instagram URL (or return None)."""
    match = _SHORTCODE_RE.search(url)
    return match.group(1) if match else None


def _is_htmx(request: Request) -> bool:
    return bool(request.headers.get("HX-Request"))


def _wants_json(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    return "application/json" in content_type


class _DuplicateError(Exception):
    """Raised when a URL is already present in the Cookbook."""

    def __init__(self, url: str, recipe: dict):
        super().__init__(f"duplicate recipe: {url!r}")
        self.url = url
        self.recipe = recipe


async def _check_duplicate(url: str) -> dict | None:
    """Return the existing Cookbook recipe for ``url``, or None.

    Skips the check (returns None) when the Cookbook is not configured — the
    app can still enqueue jobs, it just cannot dedupe. Raises
    ``CookbookError`` when the configured Cookbook is unreachable.
    """
    if not (
        settings.COOKBOOK_BASE_URL.strip()
        and settings.COOKBOOK_USER.strip()
        and settings.COOKBOOK_APP_PASSWORD.strip()
    ):
        logger.info("Cookbook not configured — skipping duplicate check")
        return None
    client = CookbookClient(
        settings.COOKBOOK_BASE_URL, settings.COOKBOOK_USER, settings.COOKBOOK_APP_PASSWORD
    )
    return await client.check_duplicate(url)


async def _enqueue(url: str, submitted_by: str | None = None) -> str:
    """Create a queued job for ``url``.

    Returns the new job id. ``submitted_by`` is required — every recipe in
    the Cookbook must be attributable to a contributor.

    Raises:
        ValueError: If ``url`` or ``submitted_by`` is empty/blank.
        _DuplicateError: If the URL is already in the Cookbook.
        CookbookError: If the duplicate check fails (Cookbook unreachable).
    """
    url = url.strip()
    if not url:
        raise ValueError("url must not be empty")
    if not submitted_by or not str(submitted_by).strip():
        raise ValueError("submitted_by must not be empty")
    duplicate = await _check_duplicate(url)
    if duplicate is not None:
        raise _DuplicateError(url, duplicate)
    shortcode = _extract_shortcode(url)
    return db.create_job(url, shortcode=shortcode, submitted_by=str(submitted_by).strip())


async def _read_url_payload(request: Request) -> tuple[str | None, str | None, str | None]:
    """Extract ``url`` and ``submitted_by`` from a JSON or form-data request body.

    Returns ``(url, submitted_by, error)`` — ``url`` and ``submitted_by`` are
    None when ``error`` is set. ``submitted_by`` may be None (the caller
    reports a clear error).
    """
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            return None, None, "invalid JSON body"
        if not isinstance(data, dict):
            return None, None, "JSON body must be an object with a 'url' key"
        url = data.get("url")
        if not isinstance(url, str) or not url.strip():
            return None, None, "missing or empty 'url'"
        name = data.get("submitted_by")
        name = name.strip() if isinstance(name, str) else None
        return url.strip(), name or None, None
    try:
        form = await request.form()
    except Exception:
        return None, None, "invalid form data"
    url = form.get("url")
    if not isinstance(url, str) or not url.strip():
        return None, None, "missing or empty 'url'"
    name = form.get("submitted_by")
    name = name.strip() if isinstance(name, str) else None
    return url.strip(), name or None, None


# ---------------------------------------------------------------------------
# Lifespan & app setup
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize storage, start the queue worker, and stop it on shutdown."""
    db.init_db()
    queue.job_queue.start()
    logger.info(
        "instagram2cookbook started (version=%s, DATA_DIR=%s)",
        settings.APP_VERSION,
        settings.DATA_DIR,
    )
    yield
    await queue.job_queue.stop()
    logger.info("instagram2cookbook stopped")


app = FastAPI(title="instagram2cookbook", lifespan=lifespan)

# --- Login gate (only active when APP_USERNAME + APP_PASSWORD are set) ---
_PUBLIC_PATHS = {"/health", "/login"}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    auth_on = auth.auth_enabled()
    request.state.auth_enabled = auth_on
    request.state.auth_user = None
    if not auth_on:
        return await call_next(request)

    username = auth.verify_session_token(request.cookies.get(auth.COOKIE_NAME))
    if username:
        request.state.auth_user = username

    if request.url.path in _PUBLIC_PATHS:
        if request.url.path == "/login" and request.method == "GET" and username:
            return RedirectResponse("/", status_code=303)
        return await call_next(request)

    if username:
        return await call_next(request)

    if request.url.path.startswith("/api/") or request.method not in ("GET", "HEAD"):
        response = JSONResponse({"detail": "Authentication required"}, status_code=401)
        if request.headers.get("hx-request"):
            response.headers["HX-Redirect"] = "/login"
        return response

    next_url = request.url.path
    if request.url.query:
        next_url += "?" + request.url.query
    return RedirectResponse(f"/login?next={quote(next_url, safe='')}", status_code=303)


# CORS — self-hosted LAN app; keep permissive so any local UI origin can call
# the API. ProxyHeaders — trust X-Forwarded-* from the reverse proxy so the
# app sees the public scheme/host (redirects point at the public URL).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Health & manifest
# ---------------------------------------------------------------------------
@app.get("/health")
async def health():
    """Healthcheck for Docker/orchestrators (includes build version)."""
    return {"status": "ok", "version": settings.APP_VERSION}


# NOTE: the Web Share Target manifest below was deliberately left in place but is
# not used. It was rejected for two reasons:
#   1. Most of your friends are on iOS, which does not support Web Share Targets at all.
#   2. Nobody wants to install anything — it would mean telling every friend they have
#      to install a PWA, which is a hard sell for a private LAN tool.
# The mobile flow is: share/paste the reel URL into the review page. Keep this route and
# /share untouched (they are inert) so the git history documents the decision.
@app.get("/manifest.json")
async def manifest():
    """Web Share Target manifest — not used (see NOTE above)."""
    return {
        "name": "instagram2cookbook",
        "short_name": "IG→Cookbook",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#ffffff",
        "share_target": {
            "action": "/share",
            "method": "GET",
            "params": {"url": "url"},
        },
    }



# ---------------------------------------------------------------------------
# Categories scan (distinct recipeCategory values across all Cookbook recipes)
# ---------------------------------------------------------------------------
_CATEGORIES_CACHE: dict[str, Any] = {"at": 0.0, "categories": []}
_CATEGORIES_TTL_SECONDS = 60.0


async def _fetch_categories() -> tuple[list[str], str | None]:
    """Return (categories, error) — error is set on failure.

    Result is cached for a short TTL so the dashboard/review pages and the
    /api/categories endpoint do not hammer the Cookbook (which reads the
    full recipe list).
    """
    now = time.time()
    if _CATEGORIES_CACHE.get("at") and now - _CATEGORIES_CACHE["at"] < _CATEGORIES_TTL_SECONDS:
        return list(_CATEGORIES_CACHE["categories"]), None
    if not (
        settings.COOKBOOK_BASE_URL.strip()
        and settings.COOKBOOK_USER.strip()
        and settings.COOKBOOK_APP_PASSWORD.strip()
    ):
        return [], "Cookbook not configured"
    try:
        client = CookbookClient(
            settings.COOKBOOK_BASE_URL, settings.COOKBOOK_USER, settings.COOKBOOK_APP_PASSWORD
        )
        categories = await client.list_categories()
    except CookbookError as exc:
        return [], str(exc)
    _CATEGORIES_CACHE["at"] = now
    _CATEGORIES_CACHE["categories"] = categories
    return list(categories), None


@app.get("/api/categories")
async def api_categories():
    """Return distinct recipe categories from the Cookbook (cached 60s)."""
    categories, error = await _fetch_categories()
    if error and not categories:
        return JSONResponse({"categories": [], "error": error}, status_code=503)
    return {"categories": categories, **({"error": error} if error else {})}


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
def _safe_next(next_url: str | None) -> str:
    """Only allow same-site relative redirect targets."""
    if not next_url or not next_url.startswith("/") or next_url.startswith("//"):
        return "/"
    if "\\" in next_url:
        return "/"
    return next_url


def _login_page(
    request: Request,
    *,
    error: str | None = None,
    next_url: str = "/",
    username: str = "",
    status_code: int = 200,
):
    return _templates.TemplateResponse(
        request,
        "login.html",
        {
            "error": error,
            "next": _safe_next(next_url),
            "username": username,
            "session_days": auth.session_ttl_seconds() // 86400,
        },
        status_code=status_code,
    )


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if not auth.auth_enabled():
        return RedirectResponse("/", status_code=303)
    return _login_page(request, next_url=request.query_params.get("next") or "/")


@app.post("/login")
async def login_submit(request: Request):
    if not auth.auth_enabled():
        return RedirectResponse("/", status_code=303)
    try:
        form = await request.form()
    except Exception:
        return _login_page(request, error="Ungültige Anfrage.", status_code=400)
    username = str(form.get("username") or "")
    password = str(form.get("password") or "")
    next_url = _safe_next(str(form.get("next") or "/"))
    if not auth.verify_credentials(username, password):
        await asyncio.sleep(0.35)  # slow down password guessing
        return _login_page(
            request,
            error="Benutzername oder Passwort ist falsch.",
            next_url=next_url,
            username=username,
            status_code=401,
        )
    ttl = auth.session_ttl_seconds()
    response = RedirectResponse(next_url, status_code=303)
    response.set_cookie(
        auth.COOKIE_NAME,
        auth.create_session_token(username, ttl),
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=(request.url.scheme == "https"),
        path="/",
    )
    return response


@app.post("/logout")
async def logout(request: Request):
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(
        auth.COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=(request.url.scheme == "https"),
    )
    return response


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Render the dashboard with all jobs (newest first)."""
    jobs = _annotate_jobs(db.list_jobs())
    return _templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "jobs": jobs,
            "duplicate": request.query_params.get("duplicate"),
            "error": request.query_params.get("error"),
        },
    )


@app.get("/review/{job_id}", response_class=HTMLResponse)
async def review(request: Request, job_id: str):
    """Render the review page for a job in ``pending_review``."""
    job = db.get_job(job_id)
    if job is None:
        return HTMLResponse("<h1>Job not found</h1>", status_code=404)
    if job["status"] != "pending_review":
        return HTMLResponse(
            f"<h1>Job is not pending review</h1><p>Status: {job['status']}</p>",
            status_code=409,
        )
    recipe = job.get("recipe_data") or {}
    comment_id = scraper.extract_comment_id(job.get("url") or "")

    # Scan existing categories so the review page offers a dropdown plus a
    # custom "add new" option. On failure the page still renders — the current
    # value is always kept as an option.
    categories, _cat_error = await _fetch_categories()
    current_category = (recipe.get("recipeCategory") or "").strip()
    if current_category and current_category not in categories:
        categories = [current_category] + categories

    # Parse the stored crop spec for the template (None if absent/invalid).
    crop_data = None
    raw_crop = job.get("crop_json")
    if raw_crop:
        try:
            parsed = json.loads(raw_crop)
            _c = _parse_crop(parsed)
            if _c is not None:
                crop_data = _c
        except Exception:
            crop_data = None

    # Parse the stored extraction evidence for the template.
    pinned_comment = ""
    has_evidence = False
    comment_count = None
    uploader_comments: list[str] = []
    uploader_name = ""
    raw_evidence = job.get("evidence_json")
    if raw_evidence:
        try:
            parsed = json.loads(raw_evidence)
            if isinstance(parsed, dict):
                has_evidence = bool(parsed.get("caption") or parsed.get("transcript") or parsed.get("comments"))
                pc = parsed.get("pinned_comment")
                if isinstance(pc, str):
                    pinned_comment = pc
                cc = parsed.get("comment_count")
                if isinstance(cc, int):
                    comment_count = cc
                uc = parsed.get("uploader_comments")
                if isinstance(uc, list):
                    uploader_comments = [c for c in uc if isinstance(c, str) and c.strip()]
                un = parsed.get("uploader")
                if isinstance(un, str):
                    uploader_name = un
        except Exception:
            has_evidence = False
    return _templates.TemplateResponse(
        request,
        "review.html",
        {
            "job": job,
            "submitted_by": (job.get("submitted_by") or "").strip() or None,
            "recipe": recipe,
            "crop_data": crop_data,
            "comment_id": comment_id,
            "pinned_comment": pinned_comment,
            "has_evidence": has_evidence,
            "comment_count": comment_count,
            "uploader_comments": uploader_comments,
            "uploader_name": uploader_name,
            "recipe_json": json.dumps(recipe, ensure_ascii=False, indent=2),
            "categories": categories,
            "categories_error": _cat_error,
        },
    )


# ---------------------------------------------------------------------------
# Queue API
# ---------------------------------------------------------------------------
def _htmx_feedback(request: Request, message: str, kind: str = "info"):
    """Return the jobs-table fragment with an HX-Trigger flash event."""
    trigger = json.dumps({"job-feedback": {"level": kind, "message": message}})
    response = _render_jobs_table(request)
    response.headers["HX-Trigger"] = trigger
    return response


@app.post("/api/queue")
async def api_queue(request: Request):
    """Enqueue a job from form data or JSON ``{"url": "..."}``.

    Duplicate URLs are rejected (redirect to ``/?duplicate=...`` or an HTMX
    fragment + flash event). Success redirects to ``/`` (form) or returns
    JSON/HTMX fragment.
    """
    url, submitted_by, error = await _read_url_payload(request)
    if error is not None:
        if _is_htmx(request):
            return _htmx_feedback(request, error, "error")
        if _wants_json(request):
            return JSONResponse({"detail": error}, status_code=400)
        return RedirectResponse(f"/?error={quote(error)}", status_code=303)
    if not submitted_by:
        error = "missing or empty 'submitted_by'"
        if _is_htmx(request):
            return _htmx_feedback(request, error, "error")
        if _wants_json(request):
            return JSONResponse({"detail": error}, status_code=400)
        return RedirectResponse(f"/?error={quote(error)}", status_code=303)

    try:
        job_id = await _enqueue(url, submitted_by)
    except _DuplicateError as exc:
        message = f"Already in the Cookbook: {exc.recipe.get('name', '?')}"
        if _is_htmx(request):
            return _htmx_feedback(request, message, "warn")
        if _wants_json(request):
            return JSONResponse({"detail": message, "duplicate": True}, status_code=409)
        return RedirectResponse(f"/?duplicate={quote(exc.url)}", status_code=303)
    except CookbookError as exc:
        message = f"Duplicate check failed: {exc}"
        if _is_htmx(request):
            return _htmx_feedback(request, message, "error")
        if _wants_json(request):
            return JSONResponse({"detail": message}, status_code=502)
        return RedirectResponse(f"/?error={quote(message)}", status_code=303)
    except ValueError as exc:
        if _is_htmx(request):
            return _htmx_feedback(request, str(exc), "error")
        if _wants_json(request):
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return RedirectResponse(f"/?error={quote(str(exc))}", status_code=303)

    if _is_htmx(request):
        return _htmx_feedback(request, f"Job {job_id[:8]} queued", "success")
    if _wants_json(request):
        return JSONResponse({"id": job_id, "status": "queued"}, status_code=201)
    return RedirectResponse("/", status_code=303)


@app.get("/api/jobs")
async def api_jobs():
    """Return the full job list (newest first)."""
    return db.list_jobs()


@app.get("/api/jobs/table", response_class=HTMLResponse)
async def api_jobs_table(request: Request):
    """Return the jobs-table partial for the HTMX dashboard (poll every 3s)."""
    return _render_jobs_table(request)


@app.delete("/api/jobs/{job_id}")
async def api_delete_job(job_id: str, request: Request):
    """Cancel a job (purges its media and deletes it from the DB).

    HTMX callers get a ``jobs-table-refresh`` HX-Trigger event so the table
    re-fetches immediately; JSON callers get ``{"ok": ..., "deleted": ...}``.
    """
    deleted = await queue.cancel_job(job_id)
    if _is_htmx(request):
        return HTMLResponse(
            "",
            headers={"HX-Trigger": json.dumps({"jobs-table-refresh": True})},
        )
    return {"ok": True, "deleted": deleted}


@app.post("/api/jobs/{job_id}/retry")
async def api_retry(job_id: str, request: Request):
    """Re-queue a failed job with a longer (or custom) time window.

    The request body (JSON or form) is optional: ``{"timeout": <seconds>}``.
    When no timeout is given, a long default window (600s) is used. Once a
    job has been retried at least once, the UI offers a custom window via the
    same endpoint (the dashboard only shows the custom input when
    ``timeout_seconds`` is already set).

    Returns ``HX-Redirect: /`` for HTMX clients; JSON ``{"ok", "status",
    "timeout_seconds"}`` otherwise.
    """
    timeout: int | None = None
    try:
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            payload = await request.json()
            if isinstance(payload, dict):
                timeout = payload.get("timeout")
        else:
            form = await request.form()
            timeout = form.get("timeout")
    except Exception:
        timeout = None

    if timeout is None or timeout == "":
        timeout = 600
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        return JSONResponse({"detail": "invalid 'timeout'"}, status_code=400)
    if timeout < 30 or timeout > 3600:
        return JSONResponse(
            {"detail": "timeout must be between 30 and 3600 seconds"}, status_code=400
        )

    job = db.get_job(job_id)
    if job is None:
        return JSONResponse({"detail": "job not found"}, status_code=404)
    if job["status"] != "failed":
        return JSONResponse(
            {"detail": f"only failed jobs can be retried (status: {job['status']})"},
            status_code=409,
        )

    db.update_job_status(job_id, "queued", error_message="", timeout_seconds=timeout)
    response = JSONResponse({"ok": True, "status": "queued", "timeout_seconds": timeout})
    response.headers["HX-Redirect"] = "/"
    return response


@app.post("/api/jobs/{job_id}/reanalyze")
async def api_reanalyze(job_id: str):
    """Reset a job to ``queued`` so the worker re-runs the pipeline.

    Only jobs in ``pending_review`` or ``failed`` may be re-analyzed. Returns
    an ``HX-Redirect`` to the dashboard so HTMX clients navigate back.
    """
    job = db.get_job(job_id)
    if job is None:
        return JSONResponse({"detail": "job not found"}, status_code=404)
    if job["status"] not in ("pending_review", "failed"):
        return JSONResponse(
            {"detail": f"only pending_review or failed jobs can be re-analyzed (status: {job['status']})"},
            status_code=409,
        )
    db.update_job_status(job_id, "queued", error_message="")
    response = JSONResponse({"ok": True, "status": "queued"})
    response.headers["HX-Redirect"] = "/"
    return response


@app.post("/api/jobs/{job_id}/thumbnail")
async def api_set_thumbnail(job_id: str, request: Request):
    """Extract a frame at ``timestamp`` and use it as the job thumbnail.

    Accepts JSON ``{"timestamp": 12.5, "crop": {"ratio": 1.33, "y": 0.5}}``
    (or flat ``{"timestamp": 12.5, "ratio": 1.33, "y": 0.5}``) or form data
    (same keys, with ``crop`` as a JSON string, or flat ``ratio``/``y``).

    An optional crop (horizontal band, full width, target ``ratio`` and
    vertical position ``y`` — 0 = top, 1 = bottom) is applied to the frame
    before saving; it is also stored on the job. On success the job is marked
    ``pending_review`` again (no-op status-wise) with the new
    ``thumbnail_path`` and the response is the updated thumbnail preview
    fragment (HTMX) or JSON.
    """
    job = db.get_job(job_id)
    if job is None:
        return JSONResponse({"detail": "job not found"}, status_code=404)
    if job["status"] != "pending_review":
        return JSONResponse(
            {"detail": f"job is not pending review (status: {job['status']})"},
            status_code=409,
        )
    video_path = job.get("video_path")
    if not video_path or not os.path.exists(video_path):
        return JSONResponse(
            {"detail": "video file missing — cannot extract frame"}, status_code=400
        )

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            return JSONResponse({"detail": "invalid JSON body"}, status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"detail": "invalid JSON body"}, status_code=400)
        ts_raw = data.get("timestamp")
        crop_raw = data.get("crop")
        if crop_raw is None and ("y" in data or "ratio" in data):
            crop_raw = {k: data.get(k) for k in ("ratio", "y") if data.get(k) is not None}
    else:
        try:
            form = await request.form()
        except Exception:
            return JSONResponse({"detail": "invalid form data"}, status_code=400)
        ts_raw = form.get("timestamp")
        crop_raw = form.get("crop")
        if crop_raw is None and ("y" in form or "ratio" in form):
            crop_raw = {k: form.get(k) for k in ("ratio", "y") if form.get(k) is not None}
        # Form data is always strings: parse a nested JSON crop string if given.
        if crop_raw is not None and isinstance(crop_raw, str):
            try:
                crop_raw = json.loads(crop_raw)
            except Exception:
                return JSONResponse({"detail": "invalid 'crop'"}, status_code=400)

    try:
        ts = float(ts_raw) if ts_raw is not None and ts_raw != "" else None
    except (TypeError, ValueError):
        return JSONResponse({"detail": "invalid 'timestamp'"}, status_code=400)
    if ts is None or ts < 0:
        return JSONResponse({"detail": "invalid 'timestamp'"}, status_code=400)

    crop = _parse_crop(crop_raw)
    if crop_raw is not None and crop is None:
        return JSONResponse({"detail": "invalid 'crop'"}, status_code=400)

    thumb_path = os.path.join(settings.DATA_DIR, "jobs", job_id, "thumb.jpg")
    raw_path = thumb_path + ".raw.jpg"

    if not await extract_frame(video_path, raw_path, ts):
        return JSONResponse(
            {"detail": f"failed to extract frame at {ts}s"}, status_code=400
        )

    if crop is not None:
        if not await crop_image(raw_path, thumb_path, crop["ratio"], crop["y"]):
            return JSONResponse({"detail": "failed to crop thumbnail"}, status_code=500)
    else:
        # Keep the raw frame (thumb.raw.jpg) so the optional crop can be
        # re-applied later via the /crop endpoint without re-extracting.
        shutil.copy2(raw_path, thumb_path)

    db.set_job_crop(job_id, crop)
    db.update_job_status(job_id, "pending_review", thumbnail_path=thumb_path)

    if _is_htmx(request):
        cache_bust = job.get("updated_at") or ""
        src = f"/jobs/{job_id}/thumb.jpg?v={quote(str(cache_bust), safe='')}"
        fragment = (
            f'<img src="{src}" alt="Thumbnail" width="320"'
            f' style="max-width:100%;border-radius:8px;display:block">'
        )
        trigger = json.dumps({"thumbnail-updated": {"message": f"Frame at {ts}s selected"}})
        response = HTMLResponse(fragment)
        response.headers["HX-Trigger"] = trigger
        return response
    return {"ok": True, "thumbnail_path": thumb_path, "timestamp": ts, "crop": crop}


@app.post("/api/jobs/{job_id}/crop")
async def api_crop(job_id: str, request: Request):
    """Re-apply the optional crop to the stored raw frame.

    Accepts JSON ``{"crop": {"ratio": 1.333, "y": 0.5}}`` (nested, or flat
    ``ratio``/``y`` keys), or ``{"enabled": false}`` / ``{"crop": null}`` to
    disable the crop. The crop is re-applied to the raw frame
    (``thumb.raw.jpg``) and stored on the job — no re-extraction needed.
    Requires the job in ``pending_review`` with a stored raw frame.
    """
    job = db.get_job(job_id)
    if job is None:
        return JSONResponse({"detail": "job not found"}, status_code=404)
    if job["status"] != "pending_review":
        return JSONResponse(
            {"detail": f"job is not pending review (status: {job['status']})"},
            status_code=409,
        )
    thumbnail_path = job.get("thumbnail_path")
    if not thumbnail_path:
        return JSONResponse({"detail": "no thumbnail — pick a frame first"}, status_code=400)
    raw_path = thumbnail_path + ".raw.jpg"
    if not os.path.exists(raw_path):
        return JSONResponse(
            {"detail": "raw frame missing — pick a frame again"}, status_code=400
        )

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            return JSONResponse({"detail": "invalid JSON body"}, status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"detail": "invalid JSON body"}, status_code=400)
        enabled_flag = data.get("enabled")
        crop_raw = data.get("crop")
        if crop_raw is None and ("y" in data or "ratio" in data):
            crop_raw = {k: data.get(k) for k in ("ratio", "y") if data.get(k) is not None}
    else:
        try:
            form = await request.form()
        except Exception:
            return JSONResponse({"detail": "invalid form data"}, status_code=400)
        enabled_flag = form.get("enabled")
        crop_raw = form.get("crop")
        if crop_raw is None and ("y" in form or "ratio" in form):
            crop_raw = {k: form.get(k) for k in ("ratio", "y") if form.get(k) is not None}
        if crop_raw is not None and isinstance(crop_raw, str):
            try:
                crop_raw = json.loads(crop_raw)
            except Exception:
                return JSONResponse({"detail": "invalid 'crop'"}, status_code=400)

    # Explicit disable.
    if enabled_flag is False or enabled_flag == "false" or enabled_flag == "0":
        crop_raw = None
    elif crop_raw is not None and isinstance(crop_raw, dict) and crop_raw.get("enabled") is False:
        crop_raw = None
    elif crop_raw is None and ("y" in (data if isinstance(data, dict) else {}) or "ratio" in (data if isinstance(data, dict) else {})):
        pass  # handled above
    if enabled_flag is None and crop_raw is None:
        return JSONResponse(
            {"detail": "missing crop spec — provide crop, ratio/y or enabled:false"},
            status_code=400,
        )

    if crop_raw is None:
        shutil.copy2(raw_path, thumbnail_path)
        db.set_job_crop(job_id, None)
        db.update_job_status(job_id, "pending_review", thumbnail_path=thumbnail_path)
        return {"ok": True, "crop": None, "thumbnail_path": thumbnail_path,
                "src": f"/jobs/{job_id}/thumb.jpg?v={quote(str(db.get_job(job_id).get('updated_at')), safe='')}"}

    crop = _parse_crop(crop_raw)
    if crop is None:
        return JSONResponse({"detail": "invalid 'crop'"}, status_code=400)

    if not await crop_image(raw_path, thumbnail_path, crop["ratio"], crop["y"]):
        return JSONResponse({"detail": "failed to crop thumbnail"}, status_code=500)

    db.set_job_crop(job_id, crop)
    db.update_job_status(job_id, "pending_review", thumbnail_path=thumbnail_path)
    return {"ok": True, "crop": crop, "thumbnail_path": thumbnail_path,
            "src": f"/jobs/{job_id}/thumb.jpg?v={quote(str(db.get_job(job_id).get('updated_at')), safe='')}"}


@app.post("/api/jobs/{job_id}/extract")
async def api_extract(job_id: str, request: Request):
    """Re-run the recipe extraction with an optional pasted pinned comment.

    Accepts JSON ``{"pinned_comment": "..."}`` (or form field ``pinned_comment``).
    The pasted comment is merged into the stored extraction evidence and the
    LLM is re-run; the job's ``recipe_data`` is replaced with the new recipe
    and the merged evidence is persisted (so the comment survives reloads).
    The job stays in ``pending_review``. Returns JSON either way; on failure
    the current recipe is left untouched.
    """
    job = db.get_job(job_id)
    if job is None:
        return JSONResponse({"detail": "job not found"}, status_code=404)
    if job["status"] != "pending_review":
        return JSONResponse(
            {"detail": f"job is not pending review (status: {job['status']})"},
            status_code=409,
        )

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            return JSONResponse({"detail": "invalid JSON body"}, status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"detail": "invalid JSON body"}, status_code=400)
        raw_comment = data.get("pinned_comment")
    else:
        try:
            form = await request.form()
        except Exception:
            return JSONResponse({"detail": "invalid form data"}, status_code=400)
        raw_comment = form.get("pinned_comment")

    if raw_comment is not None and not isinstance(raw_comment, str):
        raw_comment = str(raw_comment)
    pinned = (raw_comment or "").strip()

    evidence_raw = job.get("evidence_json")
    evidence: dict | None = None
    if evidence_raw:
        try:
            parsed = json.loads(evidence_raw)
            if isinstance(parsed, dict):
                evidence = parsed
        except Exception:
            evidence = None
    if evidence is None:
        return JSONResponse(
            {"detail": "no extraction evidence stored for this job — cannot re-extract (job was created before this feature, or was never extracted)"},
            status_code=400,
        )

    merged = dict(evidence)
    if pinned:
        merged["pinned_comment"] = pinned
    else:
        merged.pop("pinned_comment", None)

    try:
        new_recipe = await llm.extract_recipe(
            merged,
            settings.LLM_BASE_URL,
            settings.LLM_MODEL,
            settings.LLM_API_KEY,
            timeout=job.get("timeout_seconds"),
            max_tokens=settings.LLM_MAX_TOKENS,
        )
    except llm.LLMError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=502)
    except Exception as exc:  # defensive — never crash the request
        logger.exception("re-extraction failed for job %s", job_id)
        return JSONResponse({"detail": str(exc)}, status_code=500)

    new_recipe_dict = new_recipe.model_dump()
    db.update_job_status(job_id, "pending_review", recipe_data=new_recipe_dict, error_message="")
    db.set_job_evidence(job_id, merged)

    return {
        "ok": True,
        "recipe": new_recipe_dict,
        "pinned_comment": pinned or None,
        "status": "pending_review",
    }


# ---------------------------------------------------------------------------
# Share target
# ---------------------------------------------------------------------------
@app.get("/share")
async def share(request: Request):
    """Web Share Target ingress — enqueue a shared URL and redirect to /."""
    url = request.query_params.get("url")
    if not url or not url.strip():
        return HTMLResponse(
            "<h1>Missing shared URL</h1><p>Share an Instagram URL to this app.</p>",
            status_code=400,
        )
    try:
        await _enqueue(url.strip(), request.query_params.get("name") or "")
    except _DuplicateError as exc:
        return RedirectResponse(f"/?duplicate={quote(exc.url)}", status_code=303)
    except CookbookError as exc:
        return RedirectResponse(
            f"/?error={quote(f'Duplicate check failed: {exc}')}", status_code=303
        )
    except ValueError as exc:
        return HTMLResponse(f"<h1>Invalid URL</h1><p>{exc}</p>", status_code=400)
    return RedirectResponse("/", status_code=303)


# ---------------------------------------------------------------------------
# Thumbnail / video
# ---------------------------------------------------------------------------
@app.get("/jobs/{job_id}/thumb.jpg")
async def job_thumb(job_id: str):
    """Serve the job's thumbnail (FileResponse) for Cookbook to fetch."""
    job = db.get_job(job_id)
    if job is None:
        return HTMLResponse("<h1>Job not found</h1>", status_code=404)
    thumbnail_path = job.get("thumbnail_path")
    if not thumbnail_path or not os.path.exists(thumbnail_path):
        return HTMLResponse("<h1>Thumbnail not available</h1>", status_code=404)
    return FileResponse(thumbnail_path, media_type="image/jpeg")


@app.get("/jobs/{job_id}/video")
async def job_video(job_id: str):
    """Serve the job's source video (FileResponse — range requests supported)."""
    job = db.get_job(job_id)
    if job is None:
        return HTMLResponse("<h1>Job not found</h1>", status_code=404)
    video_path = job.get("video_path")
    if not video_path or not os.path.exists(video_path):
        return HTMLResponse("<h1>Video not available</h1>", status_code=404)
    return FileResponse(video_path, media_type="video/mp4")


# ---------------------------------------------------------------------------
# Commit
# ---------------------------------------------------------------------------
def _cookbook_config_error() -> str | None:
    """Return a human-readable error if Nextcloud Cookbook is not configured."""
    base_url = settings.COOKBOOK_BASE_URL.strip()
    if not base_url:
        return "Nextcloud Cookbook is not configured — set COOKBOOK_BASE_URL in .env"
    if "YOUR-NEXTCLOUD-HOST" in base_url:
        return (
            "Nextcloud Cookbook is not configured — replace the placeholder COOKBOOK_BASE_URL "
            "in .env (https://<your-nextcloud-host>/index.php/apps/cookbook/api/v1)"
        )
    if not settings.COOKBOOK_USER.strip():
        return "Nextcloud Cookbook is not configured — set COOKBOOK_USER in .env"
    if not settings.COOKBOOK_APP_PASSWORD.strip():
        return "Nextcloud Cookbook is not configured — set COOKBOOK_APP_PASSWORD in .env"
    return None


def _read_commit_body(data: Any) -> tuple[dict | None, float | None, str | None]:
    """Validate the parsed commit body. Returns (recipe, timestamp, error)."""
    if not isinstance(data, dict):
        return None, None, "commit body must be an object"
    recipe = data.get("recipe")
    if not isinstance(recipe, dict) or not recipe:
        return None, None, "missing or invalid 'recipe' object"
    timestamp_raw = data.get("timestamp")
    timestamp: float | None = None
    if timestamp_raw is not None and timestamp_raw != "":
        try:
            timestamp = float(timestamp_raw)
        except (TypeError, ValueError):
            return None, None, "invalid 'timestamp'"
        if timestamp < 0:
            return None, None, "invalid 'timestamp'"
    return recipe, timestamp, None


@app.post("/api/jobs/{job_id}/commit")
async def api_commit(job_id: str, request: Request):
    """Commit the reviewed recipe to Nextcloud Cookbook.

    Accepts JSON (``{"recipe": {...}, "timestamp": 12.5}``) or form data
    (``recipe`` as a JSON string, ``timestamp`` as a number). Updates the
    thumbnail when ``timestamp`` is provided, then calls
    ``create_recipe`` + ``upload_video`` + ``reindex`` and marks the job
    ``completed``.
    """
    job = db.get_job(job_id)
    if job is None:
        return JSONResponse({"detail": "job not found"}, status_code=404)
    if job["status"] != "pending_review":
        return JSONResponse(
            {"detail": f"job is not pending review (status: {job['status']})"},
            status_code=409,
        )

    # ---- Config check: fail with a clear, actionable error ----
    config_error = _cookbook_config_error()
    if config_error:
        return JSONResponse({"detail": config_error}, status_code=503)

    # ---- Parse & validate the payload ----
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            return JSONResponse({"detail": "invalid JSON body"}, status_code=400)
    else:
        try:
            form = await request.form()
        except Exception:
            return JSONResponse({"detail": "invalid form data"}, status_code=400)
        recipe_raw = form.get("recipe")
        if not recipe_raw:
            return JSONResponse({"detail": "missing 'recipe' field"}, status_code=400)
        try:
            recipe = json.loads(recipe_raw)
        except Exception:
            return JSONResponse({"detail": "'recipe' is not valid JSON"}, status_code=400)
        data = {"recipe": recipe, "timestamp": form.get("timestamp")}

    recipe, timestamp, error = _read_commit_body(data)
    if error is not None:
        return JSONResponse({"detail": error}, status_code=400)

    # The source URL is the job's own URL — never trust the client to send it.
    if job.get("url"):
        recipe["url"] = job.get("url")


    # ---- Thumbnail ----
    thumbnail_path = job.get("thumbnail_path")
    video_path = job.get("video_path")
    raw_crop = job.get("crop_json")
    crop_to_apply: dict | None = None
    if raw_crop:
        try:
            crop_to_apply = _parse_crop(json.loads(raw_crop))
        except Exception:
            crop_to_apply = None

    if timestamp is not None:
        # Fresh frame extraction: store the raw frame, then apply the crop.
        if not video_path or not os.path.exists(video_path):
            return JSONResponse(
                {"detail": "video file missing — cannot extract frame"},
                status_code=400,
            )
        raw_path = os.path.join(settings.DATA_DIR, "jobs", job_id, "thumb.raw.jpg")
        thumb_path = os.path.join(settings.DATA_DIR, "jobs", job_id, "thumb.jpg")
        if not await extract_frame(video_path, raw_path, timestamp):
            return JSONResponse(
                {"detail": f"failed to extract frame at {timestamp}s"},
                status_code=400,
            )
        thumbnail_path = thumb_path

    # Safety net / consistency: (re-)apply the stored crop from the raw frame.
    if thumbnail_path and os.path.exists(thumbnail_path + ".raw.jpg"):
        if crop_to_apply is not None:
            if not await crop_image(thumbnail_path + ".raw.jpg", thumbnail_path, crop_to_apply["ratio"], crop_to_apply["y"]):
                logger.warning("commit: re-applying stored crop failed for job %s — using stored thumbnail", job_id)
        else:
            # No stored crop: make sure the raw frame is served as-is.
            if thumbnail_path.endswith("thumb.jpg") and not os.path.exists(thumbnail_path):
                shutil.copy2(thumbnail_path + ".raw.jpg", thumbnail_path)
    if not thumbnail_path:
        return JSONResponse(
            {"detail": "no thumbnail available — pick a frame or keep a valid one"},
            status_code=400,
        )

    # ---- Mark committing; on failure, return to pending_review ----
    db.update_job_status(job_id, "committing", thumbnail_path=thumbnail_path)

    try:
        client = CookbookClient(
            settings.COOKBOOK_BASE_URL,
            settings.COOKBOOK_USER,
            settings.COOKBOOK_APP_PASSWORD,
        )
        recipe_name = recipe.get("name") or ""
        thumbnail_url = f"{_public_url()}/jobs/{job_id}/thumb.jpg"
        recipe_id = await client.create_recipe(recipe, thumbnail_url)
        # The API's image download blocks internal addresses (SSRF protection —
        # our thumbnail URL is on the LAN), so the image is uploaded directly.
        await client.upload_image(recipe_name, thumbnail_path)
        await client.upload_video(recipe_name, video_path)
        await client.reindex()
    except CookbookError as exc:
        db.update_job_status(
            job_id, "pending_review", error_message=str(exc)
        )
        return JSONResponse({"detail": str(exc)}, status_code=502)
    except Exception as exc:  # defensive — never crash the request
        logger.exception("commit failed for job %s", job_id)
        db.update_job_status(
            job_id, "pending_review", error_message=str(exc)
        )
        return JSONResponse({"detail": str(exc)}, status_code=500)

    db.update_job_status(job_id, "completed", thumbnail_path=thumbnail_path)
    return {"ok": True, "recipe_id": recipe_id, "status": "completed"}
