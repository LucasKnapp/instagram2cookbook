"""app.cookbook_client — Nextcloud Cookbook REST API v1 + WebDAV video upload.

Implements the commit step (create → upload → reindex) to Nextcloud Cookbook:

- dedupe check against existing recipes (``GET /recipes`` + ``url`` field)
- create a recipe from a ``schema.org/Recipe`` payload (``POST /recipes``)
- upload the archived ``source.mp4`` into the recipe folder via WebDAV
  (``PUT /remote.php/dav/files/<user>/Recipes/<name>/source.mp4``)
- trigger a reindex so Nextcloud Cookbook rescans the folder on disk
  (``POST /reindex``)

Nextcloud Cookbook v1 uses HTTP Basic Auth (``COOKBOOK_USER`` +
``COOKBOOK_APP_PASSWORD``). Base URL shape:
``https://<nextcloud-host>/index.php/apps/cookbook/api/v1``.
"""

from __future__ import annotations

import logging
import os
import re
from urllib.parse import quote, urlparse

import httpx

logger = logging.getLogger(__name__)

_REST_TIMEOUT_SECONDS = 30.0
_UPLOAD_TIMEOUT_SECONDS = 120.0

# Same shortcode shape as app/scraper.py (kept local on purpose: importing the
# scraper would pull yt-dlp into this client's import chain).
_SHORTCODE_RE = re.compile(
    r"instagram\.com/(?:reels?|p|tv)/([A-Za-z0-9_-]{5,})", re.IGNORECASE
)

_JSON_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
}


class CookbookError(Exception):
    """Raised when a Cookbook operation cannot be completed.

    Raised for input/configuration errors (empty ``base_url``/``user``/
    ``password``, empty ``shortcode_or_url``, empty ``recipe_name`` or
    ``thumbnail_url``, missing/unreadable ``video_path``, a ``recipe_dict``
    that lacks a non-empty ``name`` or has malformed ingredient items) and
    for any runtime failure: network errors, non-2xx responses, malformed
    responses, or unexpected payload shapes. Unlike transient ASR failures,
    an operation against Nextcloud Cookbook is not degradable — the recipe
    cannot be committed without it — so it raises loudly.
    """


def _extract_shortcode(shortcode_or_url: str) -> str:
    """Return the shortcode to match against recipe ``url`` fields.

    Bare shortcodes are returned as-is; Instagram URLs are parsed for their
    shortcode (same shape as ``app.scraper.extract_shortcode``). If the URL
    has no parseable shortcode, the raw string is returned so it can still
    be used as a substring match.
    """
    needle = shortcode_or_url.strip()
    if "instagram.com" not in needle:
        return needle
    match = _SHORTCODE_RE.search(needle)
    return match.group(1) if match else needle


def _build_payload(recipe_dict: dict, thumbnail_url: str) -> dict:
    """Build the ``schema.org/Recipe`` payload for ``POST /recipes``.

    Follows the exact field mapping from the spec, with two deliberate,
    documented safety extensions:

    - ``keywords`` is accepted as a list (joined with ``,``) or as a plain
      string (used as-is), so an already-joined value is never shredded.
    - ``recipeIngredient`` items are accepted as ``{"raw": ...}`` dicts or
      plain strings; a dict without a non-empty ``raw`` raises
      ``CookbookError``.
    """
    name = recipe_dict.get("name")
    if not isinstance(name, str) or not name.strip():
        raise CookbookError("recipe_dict must have a non-empty 'name'")

    keywords = recipe_dict.get("keywords", [])
    if isinstance(keywords, list):
        keywords = ",".join(str(k).strip() for k in keywords if str(k).strip())
    elif keywords is None:
        keywords = ""
    else:
        keywords = str(keywords)

    ingredients = []
    for item in recipe_dict.get("recipeIngredient", []) or []:
        if isinstance(item, dict):
            raw = item.get("raw")
            if not isinstance(raw, str) or not raw.strip():
                raise CookbookError(
                    "recipeIngredient dict item is missing a non-empty 'raw'"
                )
            ingredients.append(raw)
        elif item is None:
            continue
        else:
            ingredients.append(str(item))

    instructions = recipe_dict.get("recipeInstructions", [])
    if isinstance(instructions, str):
        instructions = [instructions]
    elif not isinstance(instructions, list):
        instructions = []

    return {
        "name": name,
        "description": recipe_dict.get("description", ""),
        "url": recipe_dict.get("url", ""),
        "image": thumbnail_url,
        "recipeYield": recipe_dict.get("recipeYield", "4 Portionen"),
        "prepTime": recipe_dict.get("prepTime", "PT15M"),
        "cookTime": recipe_dict.get("cookTime", "PT30M"),
        "recipeCategory": recipe_dict.get("recipeCategory", "Hauptgericht"),
        "keywords": keywords,
        "recipeIngredient": ingredients,
        "recipeInstructions": instructions,
    }


class CookbookClient:
    """Nextcloud Cookbook v1 REST API client + WebDAV video uploader.

    Args:
        base_url: Base URL of the Cookbook v1 API, e.g.
            ``https://<nextcloud-host>/index.php/apps/cookbook/api/v1``.
            Trailing slashes are stripped.
        user: Nextcloud username (Basic Auth).
        password: Nextcloud app password (Basic Auth).

    Raises:
        CookbookError: If ``base_url``, ``user`` or ``password`` is empty.
    """

    def __init__(self, base_url: str, user: str, password: str) -> None:
        if not base_url or not base_url.strip():
            raise CookbookError("base_url must not be empty")
        if not user or not user.strip():
            raise CookbookError("user must not be empty")
        if not password or not password.strip():
            raise CookbookError("password must not be empty")
        self.base_url = base_url.strip().rstrip("/")
        self.user = user.strip()
        self.password = password.strip()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _auth(self) -> tuple[str, str]:
        return (self.user, self.password)

    def _recipe_folder_candidates(self, recipe_name: str) -> list[str]:
        """Candidate WebDAV folder URLs for ``recipe_name``, most likely first."""
        parts = urlparse(self.base_url)
        if not parts.scheme or not parts.netloc:
            raise CookbookError(
                f"base_url is not an absolute URL: {self.base_url!r}"
            )
        root = f"{parts.scheme}://{parts.netloc}"
        user = quote(self.user, safe="")
        name = quote(recipe_name.strip(), safe="")
        # Whatever folder the Cookbook default/shared folder is set to —
        # probe the two we know about, with the documented layout last.
        return [
            f"{root}/remote.php/dav/files/{user}/Shared_Recipies/{name}/",
            f"{root}/remote.php/dav/files/{user}/Recipes/{name}/",
        ]

    async def _find_recipe_folder(self, recipe_name: str) -> str:
        """Return the WebDAV folder URL of ``recipe_name``.

        Probes the candidate folders (Shared_Recipies first, then Recipes).
        The API creates the recipe record wherever the default folder points
        to, so the video upload must follow it — not the stock Recipes path.
        Raises CookbookError if none exists (the recipe may not have been
        created yet).
        """
        for folder_url in self._recipe_folder_candidates(recipe_name):
            try:
                async with httpx.AsyncClient(
                    timeout=_REST_TIMEOUT_SECONDS,
                    auth=self._auth(),
                ) as client:
                    response = await client.request("PROPFIND", folder_url, headers={"Depth": "0"})
            except httpx.HTTPError as exc:
                raise CookbookError(f"PROPFIND {folder_url} failed: {exc}") from exc
            # WebDAV responses are 207 Multi-Status (or 200 for a plain GET).
            if response.status_code in (200, 207):
                return folder_url
        raise CookbookError(
            f"recipe folder for {recipe_name!r} could not be located "
            f"(probed: Shared_Recipies, Recipes) — was the recipe created?"
        )

    def _check_response(self, response: httpx.Response, context: str) -> None:
        """Raise ``CookbookError`` for non-2xx responses (spec: raise_for_status)."""
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise CookbookError(
                f"{context} returned status {response.status_code}: "
                f"{response.text[:500]}"
            ) from exc

    async def _list_recipes(self) -> list:
        """Fetch the recipe list from ``GET /recipes`` (dedupe source)."""
        endpoint = f"{self.base_url}/recipes"
        try:
            async with httpx.AsyncClient(
                timeout=_REST_TIMEOUT_SECONDS,
                auth=self._auth(),
                headers=_JSON_HEADERS,
            ) as client:
                response = await client.get(endpoint)
        except httpx.HTTPError as exc:
            raise CookbookError(f"GET {endpoint} failed: {exc}") from exc

        self._check_response(response, f"GET {endpoint}")

        try:
            data = response.json()
        except ValueError as exc:
            raise CookbookError(f"GET {endpoint} returned a non-JSON response") from exc

        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            # Defensive: tolerate a wrapped list ("recipes"/"data" key).
            for key in ("recipes", "data"):
                value = data.get(key)
                if isinstance(value, list):
                    return value
        raise CookbookError(
            f"GET {endpoint} returned an unexpected payload shape "
            f"(got {type(data).__name__})"
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    async def list_categories(self) -> list[str]:
        """Return the distinct recipe categories across all recipes (sorted).

        Uses ``category`` (the current field) with ``recipeCategory`` as a
        fallback for older payloads. Blank values are skipped.

        Raises:
            CookbookError: If the request fails or the shape is unexpected.
        """
        cats: set[str] = set()
        for recipe in await self._list_recipes():
            if not isinstance(recipe, dict):
                continue
            value = recipe.get("category") or recipe.get("recipeCategory")
            if isinstance(value, str) and value.strip():
                cats.add(value.strip())
        return sorted(cats)

    async def check_duplicate(self, shortcode_or_url: str) -> dict | None:
        """Return the existing recipe dict if ``shortcode_or_url`` is a duplicate.

        Calls ``GET /recipes`` and matches recipe summaries whose ``url``
        contains either the raw ``shortcode_or_url`` string or the shortcode
        extracted from it (e.g. ``DeM2H8DBIcL`` from a full Instagram URL).

        Args:
            shortcode_or_url: A bare shortcode (e.g. ``"DeM2H8DBIcL"``) or a
                full Instagram URL.

        Returns:
            The matching recipe summary dict, or ``None`` if no duplicate
            exists.

        Raises:
            CookbookError: If ``shortcode_or_url`` is empty, the request
                fails, or the response shape is unexpected.
        """
        if not shortcode_or_url or not shortcode_or_url.strip():
            raise CookbookError("shortcode_or_url must not be empty")

        raw = shortcode_or_url.strip()
        shortcode = _extract_shortcode(raw)

        for recipe in await self._list_recipes():
            if not isinstance(recipe, dict):
                continue
            url = recipe.get("url")
            if not isinstance(url, str) or not url.strip():
                continue
            url = url.strip()
            if raw in url or shortcode in url:
                return recipe
        return None

    async def create_recipe(self, recipe_dict: dict, thumbnail_url: str) -> int:
        """Create a recipe via ``POST /recipes`` and return its integer id.

        Builds the ``schema.org/Recipe`` payload (see ``_build_payload``) and
        sends it as JSON with the thumbnail URL in ``image`` — Nextcloud
        Cookbook downloads the image over HTTP and stores it as ``full.jpg``.

        Args:
            recipe_dict: Recipe data. Required: a non-empty ``name``. Optional
                fields: ``description``, ``url``, ``recipeYield``, ``prepTime``,
                ``cookTime``, ``recipeCategory``, ``keywords`` (list or string),
                ``recipeIngredient`` (list of ``{"raw": ...}`` dicts or plain
                strings), ``recipeInstructions`` (list of strings).
            thumbnail_url: URL of the thumbnail image (e.g.
                ``http://<nas-ip>:8085/jobs/<job_id>/thumb.jpg``).

        Returns:
            The integer ``id`` of the created recipe.

        Raises:
            CookbookError: If ``recipe_dict`` is not a dict, lacks a non-empty
                ``name``, contains malformed ingredient items, or if the
                thumbnail URL is empty, the request fails, or the response
                has no integer id.
        """
        if not isinstance(recipe_dict, dict):
            raise CookbookError(
                f"recipe_dict must be a dict, got {type(recipe_dict).__name__}"
            )
        if not thumbnail_url or not thumbnail_url.strip():
            raise CookbookError("thumbnail_url must not be empty")

        payload = _build_payload(recipe_dict, thumbnail_url.strip())

        endpoint = f"{self.base_url}/recipes"
        try:
            async with httpx.AsyncClient(
                timeout=_REST_TIMEOUT_SECONDS,
                auth=self._auth(),
                headers=_JSON_HEADERS,
            ) as client:
                response = await client.post(endpoint, json=payload)
        except httpx.HTTPError as exc:
            raise CookbookError(f"POST {endpoint} failed: {exc}") from exc

        self._check_response(response, f"POST {endpoint}")

        try:
            data = response.json()
        except ValueError as exc:
            raise CookbookError(f"POST {endpoint} returned a non-JSON response") from exc

        # The API returns the created recipe id either as a bare integer or
        # as a JSON object carrying it ({"id": 123}).
        if isinstance(data, int) and not isinstance(data, bool):
            return data
        if isinstance(data, dict):
            recipe_id = data.get("id")
            if isinstance(recipe_id, int) and not isinstance(recipe_id, bool):
                return recipe_id
        raise CookbookError(
            f"POST {endpoint} returned a response without an integer id: "
            f"{str(data)[:200]}"
        )

    async def upload_video(self, recipe_name: str, video_path: str) -> None:
        """Upload ``video_path`` as ``source.mp4`` via WebDAV.

        Resolves the recipe's actual folder (Shared_Recipies or Recipes —
        whatever the Cookbook default points to) via a WebDAV PROPFIND probe,
        then PUTs ``<folder>/source.mp4`` with Basic Auth.

        Args:
            recipe_name: Recipe folder name (e.g. ``"Karjalanpiirakka"``).
            video_path: Local path to the ``source.mp4`` file to upload.

        Raises:
            CookbookError: If ``recipe_name`` is empty, ``video_path`` is
                empty or does not exist, the file cannot be read, or the
                upload request fails.
        """
        if not recipe_name or not recipe_name.strip():
            raise CookbookError("recipe_name must not be empty")
        if not video_path or not video_path.strip():
            raise CookbookError("video_path must not be empty")
        if not os.path.exists(video_path):
            raise CookbookError(f"video file not found: {video_path!r}")
        if not os.path.isfile(video_path):
            raise CookbookError(f"video path is not a file: {video_path!r}")

        # The recipe was created wherever the Cookbook default folder points
        # to — resolve the real folder instead of assuming /Recipes/<name>/.
        recipe_folder = await self._find_recipe_folder(recipe_name)
        webdav_url = f"{recipe_folder}source.mp4"

        try:
            with open(video_path, "rb") as video_file:
                content = video_file.read()
        except OSError as exc:
            raise CookbookError(f"failed to read video file {video_path!r}: {exc}") from exc

        try:
            async with httpx.AsyncClient(
                timeout=_UPLOAD_TIMEOUT_SECONDS,
                auth=self._auth(),
                headers={"Content-Type": "application/octet-stream"},
            ) as client:
                response = await client.put(webdav_url, content=content)
        except httpx.HTTPError as exc:
            raise CookbookError(f"PUT {webdav_url} failed: {exc}") from exc

        self._check_response(response, f"PUT {webdav_url}")
        logger.info("uploaded %s to %s", video_path, webdav_url)

    async def upload_image(self, recipe_name: str, image_path: str) -> None:
        """Upload ``image_path`` as the recipe's ``full.jpg`` via WebDAV.

        ``POST /recipes`` does not reliably download the image (the app's
        image fetch blocks internal addresses — SSRF protection — which
        covers our LAN thumbnail URL), so the image is written directly
        into the resolved recipe folder instead. Thumbnails are generated
        by Cookbook on demand from ``full.jpg``.

        Args:
            recipe_name: Recipe folder name (e.g. ``"Karjalanpiirakka"``).
            image_path: Local path to the image file to upload (a JPG).

        Raises:
            CookbookError: If ``recipe_name`` or ``image_path`` is empty, the
                image file is missing/not a file, the file cannot be read,
                the recipe folder cannot be resolved, or the upload fails.
        """
        if not recipe_name or not recipe_name.strip():
            raise CookbookError("recipe_name must not be empty")
        if not image_path or not image_path.strip():
            raise CookbookError("image_path must not be empty")
        if not os.path.exists(image_path):
            raise CookbookError(f"image file not found: {image_path!r}")
        if not os.path.isfile(image_path):
            raise CookbookError(f"image path is not a file: {image_path!r}")

        recipe_folder = await self._find_recipe_folder(recipe_name)
        image_url = f"{recipe_folder}full.jpg"

        try:
            with open(image_path, "rb") as image_file:
                content = image_file.read()
        except OSError as exc:
            raise CookbookError(f"failed to read image file {image_path!r}: {exc}") from exc

        try:
            async with httpx.AsyncClient(
                timeout=_UPLOAD_TIMEOUT_SECONDS,
                auth=self._auth(),
                headers={"Content-Type": "image/jpeg"},
            ) as client:
                response = await client.put(image_url, content=content)
        except httpx.HTTPError as exc:
            raise CookbookError(f"PUT {image_url} failed: {exc}") from exc

        self._check_response(response, f"PUT {image_url}")
        logger.info("uploaded image %s to %s", image_path, image_url)

    async def reindex(self) -> None:
        """Trigger ``POST /reindex`` so Cookbook rescans the folders on disk.

        Raises:
            CookbookError: If the request fails or returns a non-2xx status.
        """
        endpoint = f"{self.base_url}/reindex"
        try:
            async with httpx.AsyncClient(
                timeout=_REST_TIMEOUT_SECONDS,
                auth=self._auth(),
                headers=_JSON_HEADERS,
            ) as client:
                response = await client.post(endpoint)
        except httpx.HTTPError as exc:
            raise CookbookError(f"POST {endpoint} failed: {exc}") from exc

        self._check_response(response, f"POST {endpoint}")
        logger.info("triggered Cookbook reindex at %s", endpoint)
