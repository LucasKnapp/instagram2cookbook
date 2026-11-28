"""app.asr — ScribeCrate / ``hwdsl2/whisper-server`` OpenAI-compatible transcription.

Implements the always-on ASR step:
transcribe spoken recipe instructions/ingredients from ``source.mp4`` via an
OpenAI-compatible audio transcription endpoint
(``POST /v1/audio/transcriptions``). The video file is sent directly — no
ffmpeg audio extraction step is needed, because whisper-server accepts MP4
directly.
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "large-v3-turbo"
_REQUEST_TIMEOUT_SECONDS = 120.0


class ASRError(Exception):
    """Raised when audio transcription cannot be attempted.

    Raised for input/configuration errors that are not transient failures:
    an empty ``base_url`` or a nonexistent ``video_path``. Transient runtime
    failures (HTTP errors, network errors, timeouts, blank or malformed
    responses) are handled by returning ``""`` instead, so the pipeline
    continues with an empty transcript.
    """


async def transcribe_audio(
    video_path: str,
    base_url: str,
    api_key: str | None = None,
    model: str = _DEFAULT_MODEL,
) -> str:
    """Transcribe spoken audio from ``video_path`` via an ASR endpoint.

    Sends the video file to ``{base_url}/audio/transcriptions`` as multipart
    form data with ``model`` (default ``large-v3-turbo``), ``language=auto``
    (the server auto-detects DE/EN/ES/...) and ``response_format=json``.

    Args:
        video_path: Path to the source video file (or extracted audio) to
            transcribe. Must exist on disk.
        base_url: Base URL of the OpenAI-compatible ASR server, e.g.
            ``http://<NAS_HOST>:9000/v1``. Any trailing slash is stripped.
        api_key: Optional bearer token. When provided and non-empty, an
            ``Authorization: Bearer <api_key>`` header is sent; otherwise no
            Authorization header is sent.
        model: Model identifier sent in the multipart payload.

    Returns:
        The stripped transcript text. Returns ``""`` when the video has no
        audio track, the server returns an error status or an unreadable
        response, the request times out or fails to connect, or the
        transcription is blank — all without raising.

    Raises:
        ASRError: If ``base_url`` is empty/blank or ``video_path`` does not
            exist — these are caller errors, not transient failures.
    """
    if not base_url or not base_url.strip():
        raise ASRError("base_url must not be empty")
    if not video_path or not video_path.strip():
        raise ASRError("video_path must not be empty")
    if not os.path.exists(video_path):
        raise ASRError(f"video file not found: {video_path!r}")

    headers: dict[str, str] = {}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    endpoint = f"{base_url.rstrip('/')}/audio/transcriptions"

    try:
        with open(video_path, "rb") as video_file:
            files = {"file": (os.path.basename(video_path), video_file)}
            data = {
                "model": model,
                "language": "auto",
                "response_format": "json",
            }
            async with httpx.AsyncClient(
                timeout=_REQUEST_TIMEOUT_SECONDS,
                headers=headers,
            ) as client:
                response = await client.post(endpoint, files=files, data=data)
    except httpx.HTTPError as exc:
        # Timeout, connection refused, DNS failure, etc. — transient; degrade
        # gracefully to an empty transcript.
        logger.warning("ASR request to %s failed for %s: %s", endpoint, video_path, exc)
        return ""
    except OSError as exc:
        # Unreadable file (permissions, race with a concurrent delete, ...).
        logger.warning("failed to read video file %s: %s", video_path, exc)
        return ""

    if response.status_code != 200:
        logger.warning(
            "ASR endpoint %s returned status %d: %s",
            endpoint,
            response.status_code,
            response.text[:500],
        )
        return ""

    try:
        payload = response.json()
    except ValueError:
        logger.warning("ASR endpoint %s returned a non-JSON response", endpoint)
        return ""

    if not isinstance(payload, dict):
        logger.warning("ASR endpoint %s returned a JSON payload that is not an object", endpoint)
        return ""

    text = payload.get("text", "")
    if not isinstance(text, str):
        logger.warning("ASR endpoint %s returned a non-string 'text' field", endpoint)
        return ""

    return text.strip()
