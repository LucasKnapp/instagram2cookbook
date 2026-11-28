"""app.media — ffmpeg/ffprobe frame extraction for thumbnail candidates.

Implements the media utilities (frame extraction, crop, candidate thumbnails):
- probe a video's duration
- extract a single frame at a chosen timestamp (e.g. a user-picked frame)
- generate evenly spaced candidate thumbnails
- remove a job's media directory on cancellation/deletion

All ffmpeg/ffprobe calls are non-blocking (`asyncio.create_subprocess_exec`)
and bounded by timeouts.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

_PROBE_TIMEOUT_SECONDS = 30.0
_EXTRACT_TIMEOUT_SECONDS = 60.0


async def _run_process(args: list[str], timeout: float) -> tuple[int, str] | None:
    """Run a subprocess and return ``(exit_code, stdout)``.

    Returns ``None`` if the process cannot be started, times out, or fails
    to communicate — callers treat that as a clean failure.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                pass
            logger.warning("subprocess timed out after %.1fs: %s", timeout, args[0])
            return None
    except (OSError, asyncio.SubprocessError) as exc:
        logger.warning("failed to start subprocess %s: %s", args[0] if args else "?", exc)
        return None

    return proc.returncode or 0, stdout.decode(errors="replace")


async def get_video_duration(video_path: str) -> float:
    """Return the duration of the video in seconds (0.0 if it cannot be probed)."""
    result = await _run_process(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            video_path,
        ],
        _PROBE_TIMEOUT_SECONDS,
    )
    if result is None:
        return 0.0

    exit_code, stdout = result
    if exit_code != 0:
        return 0.0

    try:
        return float(stdout.strip())
    except ValueError:
        logger.warning("could not parse duration from ffprobe output: %r", stdout.strip())
        return 0.0


async def extract_frame(
    video_path: str,
    output_path: str,
    timestamp_seconds: float = 1.0,
) -> bool:
    """Extract a single frame at ``timestamp_seconds`` into ``output_path``.

    Returns True if ffmpeg exited with code 0 and the output file exists.
    """
    output = Path(output_path)
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("cannot create output directory for %s: %s", output_path, exc)
        return False

    result = await _run_process(
        [
            "ffmpeg",
            "-y",
            "-ss", f"{timestamp_seconds:.3f}",
            "-i", video_path,
            "-frames:v", "1",
            "-q:v", "2",
            output_path,
        ],
        _EXTRACT_TIMEOUT_SECONDS,
    )
    if result is None:
        return False

    exit_code, _stdout = result
    return exit_code == 0 and output.exists()


async def _probe_image_size(image_path: str) -> tuple[int, int] | None:
    """Return ``(width, height)`` of an image, or ``None`` if it cannot be probed."""
    result = await _run_process(
        [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            image_path,
        ],
        _PROBE_TIMEOUT_SECONDS,
    )
    if result is None:
        return None
    exit_code, stdout = result
    if exit_code != 0:
        return None
    parts = stdout.strip().split("x")
    try:
        if len(parts) == 2:
            w, h = int(parts[0]), int(parts[1])
            if w > 0 and h > 0:
                return w, h
    except ValueError:
        pass
    return None


async def crop_image(
    image_path: str,
    output_path: str,
    ratio: float = 4 / 3,
    y: float = 0.5,
) -> bool:
    """Crop ``image_path`` to a W x (W/ratio) horizontal band.

    ``ratio`` is the target width/height ratio (e.g. ``4/3`` for a landscape
    4:3 crop). ``y`` is the vertical position of the band: ``0.0`` keeps the
    top of the image, ``1.0`` keeps the bottom (default ``0.5`` = middle).
    The full frame width is kept; the band height is ``width / ratio``. If the
    band would be taller than the image it is clipped to the image height.
    Returns True if the crop was written.
    """
    size = await _probe_image_size(image_path)
    if size is None:
        return False
    w, h = size
    band_h = min(h, int(w / ratio))
    if band_h <= 0:
        return False
    max_top = h - band_h
    top = int(max_top * y)
    top = max(0, min(max_top, top))

    output = Path(output_path)
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("cannot create output directory for %s: %s", output_path, exc)
        return False

    result = await _run_process(
        [
            "ffmpeg", "-y",
            "-i", image_path,
            "-vf", f"crop=iw:{band_h}:0:{top}",
            output_path,
        ],
        _EXTRACT_TIMEOUT_SECONDS,
    )
    if result is None:
        return False
    exit_code, _stdout = result
    return exit_code == 0 and output.exists()


async def generate_candidate_thumbnails(
    video_path: str,
    output_dir: str,
    count: int = 5,
) -> list[dict]:
    """Extract ``count`` evenly spaced candidate frames into ``output_dir``.

    Timestamps are evenly spread between 10% and 90% of the duration
    (e.g. 10%, 30%, 50%, 70%, 90% for the default count of 5). Frames that
    fail to extract are skipped. Returns a list of
    ``{"timestamp": float, "path": str, "filename": str}`` dicts.
    """
    if count < 1:
        return []

    duration = await get_video_duration(video_path)
    if duration <= 0.0:
        logger.warning("could not determine duration of %s — skipping candidates", video_path)
        return []

    out_dir = Path(output_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("cannot create output dir %s: %s", output_dir, exc)
        return []

    candidates: list[dict] = []
    for i in range(count):
        timestamp = round(((i + 0.5) / count) * duration, 2)
        filename = f"candidate_{i}.jpg"
        path = str(out_dir / filename)
        if await extract_frame(video_path, path, timestamp):
            candidates.append({"timestamp": timestamp, "path": path, "filename": filename})
        else:
            logger.warning("candidate %d extraction failed for %s", i, video_path)
    return candidates


def cleanup_job_media(job_id: str, data_dir: str) -> bool:
    """Remove the media directory for a job (``data_dir/jobs/<job_id>``).

    Returns True if the directory was removed. Returns False if it did not
    exist or the path would escape the jobs root (e.g. a malicious job_id
    containing ``..``).
    """
    jobs_root = Path(data_dir).resolve() / "jobs"
    job_dir = (jobs_root / job_id).resolve()

    if not job_dir.is_relative_to(jobs_root):
        logger.warning("refusing to remove %s — path escapes jobs root", job_dir)
        return False

    if not job_dir.exists():
        return False

    try:
        shutil.rmtree(job_dir)
    except OSError as exc:
        logger.warning("failed to remove %s: %s", job_dir, exc)
        return False

    return True
