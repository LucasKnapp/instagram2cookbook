"""app.scraper — yt-dlp media/metadata harvest + schema.org JSON-LD parser.

Implements the scraper (yt-dlp harvest + JSON-LD parser):
- extract the Instagram shortcode (while preserving `?comment_id=...`)
- download `source.mp4`, the full caption, and up to 30 top comments via yt-dlp
- report the total comment count and any fetched comments by the uploader
- detect external URLs in the caption/comments and parse `schema.org/Recipe`
  JSON-LD from the linked pages
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import yt_dlp
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

_SHORTCODE_RE = re.compile(
    r"instagram\.com/(?:reels?|p|tv)/([A-Za-z0-9_-]{5,})", re.IGNORECASE
)
_URL_RE = re.compile(r"https?://[^\s<>\"'\)]+")
_EXCLUDED_HOSTS = ("instagram.com", "facebook.com")
_JSONLD_TIMEOUT_SECONDS = 10.0


class ScraperError(Exception):
    """Raised when reel harvesting or metadata extraction fails."""


def extract_shortcode(url: str) -> str | None:
    """Extract the shortcode from an Instagram URL.

    >>> extract_shortcode("https://www.instagram.com/reel/DeM2H8DBIcL/")
    'DeM2H8DBIcL'
    >>> extract_shortcode("https://www.instagram.com/p/DeM2H8DBIcL/?comment_id=180...")
    'DeM2H8DBIcL'

    Returns None if the URL cannot be parsed.
    """
    if not url:
        return None
    match = _SHORTCODE_RE.search(url)
    return match.group(1) if match else None


def extract_comment_id(url: str) -> str | None:
    """Extract the ``comment_id`` query parameter from an Instagram URL.

    >>> extract_comment_id("https://www.instagram.com/reel/Df5qRKDgd55?comment_id=17957147763318009&open_comments=true")
    '17957147763318009'
    >>> extract_comment_id("https://www.instagram.com/reel/Df5qRKDgd55/")
    None

    Returns None if no ``comment_id`` query parameter is present.
    """
    if not url:
        return None
    try:
        from urllib.parse import parse_qsl, urlparse
        qs = parse_qsl(urlparse(url).query, keep_blank_values=False)
        for key, value in qs:
            if key == "comment_id" and value.strip():
                return value.strip()
    except Exception:
        return None
    return None


def _find_downloaded_video(output_dir: str) -> str | None:
    """Return the path of the downloaded `source.*` file, or None."""
    candidates = [p for p in Path(output_dir).glob("source.*") if p.is_file()]
    if not candidates:
        return None
    mp4 = [p for p in candidates if p.suffix.lower() == ".mp4"]
    return str((mp4 or candidates)[0])


def _download_sync(url: str, output_dir: str, cookies_path: str | None) -> dict:
    """Run the yt-dlp download synchronously (called in a worker thread)."""
    params: dict[str, Any] = {
        "outtmpl": os.path.join(output_dir, "source.%(ext)s"),
        "format": "mp4/bestvideo+bestaudio/best",
        "getcomments": True,
        "max_comments": 30,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30.0,
    }
    if cookies_path and os.path.exists(cookies_path):
        params["cookiefile"] = cookies_path

    with yt_dlp.YoutubeDL(params) as ydl:
        info = ydl.extract_info(url, download=True)
    return info or {}


def _comment_matches_uploader(comment: dict, uploader: str, channel: str | None = None) -> bool:
    """Return True if a fetched comment was posted by the reel's uploader.

    Instagram comments carry an ``author`` (username). The uploader display
    name (e.g. ``"Steven Droulis | Cooking at Vivaldi"``) is not a username,
    so we match against the channel handle (e.g. ``restovivaldi``) and the
    uploader name as well, case-insensitively, with token-level fallback.
    """
    author = (comment.get("author") or "").strip().lower()
    if not author:
        return False
    for candidate in [channel or "", uploader or ""]:
        candidate = candidate.strip().lower()
        if not candidate:
            continue
        # exact match, or the author equals the handle inside a display name
        # ("Steven Droulis | Cooking at Vivaldi" is NOT a handle)
        if author == candidate:
            return True
        # token match: "restovivaldi" can't be a token of the display name,
        # but a username like "restovivaldi" appearing in the display name
        # would indicate the same person
        if author in candidate or candidate in author:
            return True
    return False


async def harvest_reel(
    url: str,
    output_dir: str,
    cookies_path: str | None = None,
) -> dict:
    """Download a reel and return its metadata.

    Runs yt-dlp in a worker thread (`asyncio.to_thread`) so the event loop is
    not blocked. `output_dir` is created if missing. If `cookies_path` is
    provided **and** exists, it is used as the yt-dlp `cookiefile` (optional
    burner session); otherwise the download is anonymous.

    Returns a dict with `video_path`, `title`, `caption`, `comments`, `owner`
    and `url`. The `url` field preserves the input exactly as given, including
    any `?comment_id=...` query parameter.

    Raises ScraperError on failure (empty URL, download error, missing file).
    """
    if not url or not url.strip():
        raise ScraperError("url must not be empty")

    os.makedirs(output_dir, exist_ok=True)

    try:
        info = await asyncio.to_thread(_download_sync, url, output_dir, cookies_path)
    except Exception as exc:
        raise ScraperError(f"failed to harvest reel {url!r}: {exc}") from exc

    video_path = _find_downloaded_video(output_dir)
    if video_path is None:
        raise ScraperError(
            f"yt-dlp did not produce a video file in {output_dir!r} for {url!r}"
        )

    comments: list[str] = []
    uploader_comments: list[str] = []
    uploader = info.get("uploader") or info.get("channel") or ""
    channel = info.get("channel") or info.get("uploader") or ""
    for comment in info.get("comments") or []:
        if isinstance(comment, dict):
            text = comment.get("text")
            author = comment.get("author") or ""
        else:
            text = comment
            author = ""
        if not text or not str(text).strip():
            continue
        stripped = str(text).strip()
        comments.append(stripped)
        if author and _comment_matches_uploader({"author": author}, uploader, channel):
            uploader_comments.append(stripped)

    try:
        comment_count = info.get("comment_count")
        comment_count = int(comment_count) if comment_count is not None else None
    except (TypeError, ValueError):
        comment_count = None

    return {
        "video_path": video_path,
        "title": info.get("title") or "",
        "caption": info.get("description") or "",
        "comments": comments,
        "owner": uploader,
        "uploader": uploader,
        "channel": channel,
        "comment_count": comment_count,
        "uploader_comments": uploader_comments,
        "url": url,
    }


def _find_external_urls(text: str) -> list[str]:
    """Extract deduplicated external http/https URLs from `text`.

    Instagram/Facebook URLs are excluded — they are not external blog links.
    """
    seen: set[str] = set()
    urls: list[str] = []
    for match in _URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;:!?)")
        host = (urlparse(url).hostname or "").lower()
        if not host:
            continue
        if any(host == h or host.endswith("." + h) for h in _EXCLUDED_HOSTS):
            continue
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _is_recipe_type(type_value: Any) -> bool:
    """Return True if a JSON-LD `@type` value refers to `schema.org/Recipe`.

    Accepts the bare type name (`"Recipe"`, case-insensitive) and fully
    qualified or path-style schema.org types (`"https://schema.org/Recipe"`,
    `"http://schema.org/Recipe"`, `"schema.org/Recipe"`).
    """
    if not isinstance(type_value, str):
        return False
    t = type_value.strip().lower().rstrip("/")
    return t == "recipe" or t.endswith("schema.org/recipe")


def _find_recipe_in_jsonld(obj: Any) -> dict | None:
    """Find the first `schema.org/Recipe` item in a parsed JSON-LD structure."""
    if isinstance(obj, list):
        for item in obj:
            found = _find_recipe_in_jsonld(item)
            if found:
                return found
        return None

    if not isinstance(obj, dict):
        return None

    type_ = obj.get("@type")
    types = type_ if isinstance(type_, list) else [type_]
    if any(_is_recipe_type(t) for t in types):
        return obj

    graph = obj.get("@graph")
    if isinstance(graph, list):
        for item in graph:
            found = _find_recipe_in_jsonld(item)
            if found:
                return found
    elif isinstance(graph, dict):
        found = _find_recipe_in_jsonld(graph)
        if found:
            return found

    return None


async def _fetch_recipe_from_url(url: str) -> dict | None:
    """Fetch a URL and return its first Recipe JSON-LD item (or None)."""
    try:
        async with httpx.AsyncClient(
            timeout=_JSONLD_TIMEOUT_SECONDS, follow_redirects=True
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
            html = response.text
    except Exception as exc:
        logger.warning("failed to fetch %s: %s", url, exc)
        return None

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:
        logger.warning("failed to parse HTML from %s: %s", url, exc)
        return None

    for tag in soup.find_all("script", type=lambda t: t and "ld+json" in t.lower()):
        try:
            data = json.loads(tag.string or tag.get_text())
        except (json.JSONDecodeError, ValueError):
            continue
        recipe = _find_recipe_in_jsonld(data)
        if recipe:
            return recipe

    return None


async def extract_recipe_jsonld(text: str) -> dict | None:
    """Find an external `schema.org/Recipe` JSON-LD page in `text`.

    Scans `text` (caption + comments) for http/https URLs, skipping
    Instagram/Facebook links, fetches each external page (10s timeout,
    following redirects) and returns the first parsed Recipe dict found
    (top-level or inside `@graph`). Returns None if nothing is found or a
    page cannot be fetched.
    """
    if not text:
        return None

    for url in _find_external_urls(text):
        recipe = await _fetch_recipe_from_url(url)
        if recipe:
            return recipe
    return None
