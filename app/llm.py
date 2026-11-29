"""app.llm — Ollama Qwen3.5:9b (or any OpenAI-compatible API) recipe extraction.

Implements the single-call structured extraction:
consolidate caption, comments and spoken transcript into a structured German
``schema.org/Recipe``-compatible JSON object, with:

- natural German translation across ALL fields (title, ingredients, instructions),
- metric German kitchen unit conversion (``g``, ``kg``, ``ml``, ``l``, ``EL``, ``TL``, ``°C``),
- strict anti-hallucination provenance tagging (``stated`` / ``missing`` / ``from_web``),
- deterministic Python post-processing (``needs_web_fill`` is NEVER trusted from the LLM).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "qwen3.5:9b"
_DEFAULT_API_KEY = "ollama"
_REQUEST_TIMEOUT_SECONDS = 360.0


class LLMError(Exception):
    """Raised when LLM recipe extraction cannot be completed.

    Raised for input/configuration errors (empty ``base_url``, empty
    ``model``, non-dict ``evidence``) and for any extraction failure:
    network errors, non-200 responses, malformed or non-JSON responses,
    or responses that fail schema validation. Unlike transient ASR failures,
    an extraction failure is not degradable — the pipeline cannot produce a
    recipe without it — so it raises loudly with an informative message.
    """


class IngredientItem(BaseModel):
    """A single ingredient line, normalized to German metric units.

    Attributes:
        raw: The raw ingredient string as stated (e.g. ``"500 ml Vollmilch"``).
        name: The ingredient name in German (e.g. ``"Vollmilch"``).
        amount: Numeric quantity in metric units, or ``None`` if not stated.
        unit: Metric unit (``"g"``, ``"kg"``, ``"ml"``, ``"l"``, ``"EL"``, ``"TL"``), a whole-item unit (``"Zehen"``, ``"Stück"``, ``"Ei"``), or ``None``.
        provenance: ``"stated"`` if the quantity is present in the evidence,
            ``"missing"`` if the ingredient is mentioned but no quantity is
            stated (never hallucinated), or ``"from_web"`` (reserved for the
            bounded web-fill step, never produced by this module).
    """

    raw: str
    name: str
    amount: float | None
    unit: str | None
    provenance: str


class RecipeExtraction(BaseModel):
    """Structured German recipe extracted from Instagram evidence.

    Mirrors the ``schema.org/Recipe`` payload shape used for the Nextcloud
    Cookbook API.

    Attributes:
        name: German recipe title.
        description: German description.
        recipeYield: Human-readable German yield (e.g. ``"4 Portionen"``).
        prepTime: ISO 8601 duration, e.g. ``"PT15M"`` (empty string if unknown).
        cookTime: ISO 8601 duration, e.g. ``"PT30M"`` (empty string if unknown).
        recipeCategory: German category, e.g. ``"Hauptgericht"``, ``"Dessert"``, ``"Snack"``.
        keywords: Short German keywords.
        recipeIngredient: Normalized, German-metric ingredient list.
        recipeInstructions: German instruction steps, one step per string.
        needs_web_fill: Computed deterministically in Python (never trusted
            from the LLM). ``True`` when at least one ingredient is
            ``missing`` AND at least two ingredients were extracted.
    """

    name: str
    description: str
    recipeYield: str
    prepTime: str
    cookTime: str
    recipeCategory: str
    keywords: list[str]
    recipeIngredient: list[IngredientItem]
    recipeInstructions: list[str]
    # Computed deterministically in Python — never trusted from the LLM.
    needs_web_fill: bool = False


_SYSTEM_PROMPT = """\
You are a recipe extraction engine. You consolidate evidence from an Instagram recipe post (caption, comments, spoken transcript) into a single structured German recipe.

CRITICAL RULES:
- The `pinned_comment` (when present) is the post's pinned comment — often the ONLY source of the actual recipe (ingredients, link, quantities). Treat it as the highest-priority evidence. If it is present and contains a recipe or recipe instructions, extract from it as the primary source and use the other evidence only to fill gaps.
- Output MUST be a single JSON object conforming exactly to the schema below. No markdown, no prose, no code fences, no commentary.
- Translate ALL recipe text into natural, idiomatic German — title, description, ingredients, instructions, keywords and category. Do NOT leave any text in English or another language. Explicitly translate recipeInstructions, even when the source is non-German.
- Convert imperial/US units to metric German kitchen units, using the scale that matches what you are converting:
  - oz → g (1 oz ≈ 28.35 g); lb → kg (1 lb ≈ 0.4536 kg)
  - LIQUIDS (milk, water, oil, broth, juice): 1 cup ≈ 240 ml; tbsp → EL (1 tbsp ≈ 15 ml); tsp → TL (1 tsp ≈ 5 ml)
  - FLOUR and other dry dough/baking ingredients (Mehl): 1 cup ≈ 125 g (never leave flour in ml — "3 cups flour" is roughly 375 g, not 720 ml)
  - Shredded/grated cheese and other dry shredded goods: 1 cup ≈ 100 g
  - Flour-adjacent dry goods (sugar, cocoa, oats, rice): 1 cup ≈ 200 g
  - Grams/milliliters stay as-is — never mix the scales (no ml for a dry good, no g for a liquid)
  - °F → °C ((°F − 32) × 5/9)
  - Use only: g, kg, ml, l, EL, TL, °C — plus whole-item German units ("Zehen", "Stück", "Ei") for items with no reliable metric conversion; never convert an egg or a clove of garlic to ml
- RANGES: when a quantity is a range ("1–2", "2–3", "2 to 2 1/2 cups"), always use the average as the numeric amount — never leave `amount` empty and never write a range into a numeric field. "1–2 EL" → 1.5 EL; "2–3 Knoblauchzehen" → 2.5 Zehen; "2 cups to 2 1/2 cups" → 2.25 cups (converted like any other cup amount).
- The `raw` string must match the converted amount/unit — e.g. "375 g Weizenmehl", "1,5 EL Milch" — never keep an English raw ("3 cups flour") when you already converted it. Keep the raw string free of range wording; it is display text for the average you chose.
- Use idiomatic German culinary terms, NOT literal translations:
  - "frozen peas" → "TK-Erbsen" (never "Eiserne Erbsen")
  - "pork sausage" → "Bratwurst" (never "Schweineschnitzel")
  - "butter" → "Butter"; "sugar" → "Zucker"; "salt" → "Salz"; "flour" → "Mehl"
- Strict anti-hallucination provenance:
  - provenance "stated": the quantity IS present in the evidence.
  - provenance "missing": the ingredient is mentioned but the quantity is NOT stated. NEVER guess or invent quantities. For missing ingredients, set amount and unit to null.
  - Do NOT use "from_web" — it is reserved for a later step.
  - If no evidence supports a field, use an empty string (or empty list) — never invent values.
- prepTime and cookTime: ISO 8601 durations (e.g. "PT15M", "PT1H30M"), or "" if unknown.
- recipeYield: short human-readable yield in German (e.g. "4 Portionen"), or "" if unknown.
- recipeCategory: e.g. "Hauptgericht", "Dessert", "Snack", or "" if unknown.
- keywords: 3–8 short German keywords.
- recipeInstructions: German steps, in order, one step per string.
- needs_web_fill: always set to false (it is computed deterministically downstream — do not trust or set it).

SCHEMA (JSON object):
{
  "name": string,
  "description": string,
  "recipeYield": string,
  "prepTime": string,       // ISO 8601, e.g. "PT15M"
  "cookTime": string,       // ISO 8601, e.g. "PT30M"
  "recipeCategory": string,
  "keywords": [string],
  "recipeIngredient": [
    {
      "raw": string,        // e.g. "500 ml Vollmilch"
      "name": string,       // e.g. "Vollmilch"
      "amount": number|null, // e.g. 500
      "unit": string|null,  // e.g. "ml"
      "provenance": "stated"|"missing"
    }
  ],
  "recipeInstructions": [string]
}"""


def _normalize_evidence(evidence: dict) -> dict:
    """Normalize the raw evidence dict into a well-formed payload.

    Lenient by design — the worker (task 07) builds this dict from scraped
    metadata and ASR output, so missing keys degrade to empty values rather
    than raising. ``comments`` accepts a string (wrapped in a list) or a
    list of strings; other types are coerced to strings.

    Args:
        evidence: Raw dict with ``caption``, ``comments`` and ``transcript``.

    Returns:
        A dict with the same keys, normalized: ``caption``/``transcript``/
        ``pinned_comment`` are stripped strings, ``comments`` is a list of
        stripped non-empty strings.

    Raises:
        LLMError: If ``evidence`` is not a dict.
    """
    if not isinstance(evidence, dict):
        raise LLMError(f"evidence must be a dict, got {type(evidence).__name__}")

    caption = evidence.get("caption") or ""
    if not isinstance(caption, str):
        caption = str(caption)

    transcript = evidence.get("transcript") or ""
    if not isinstance(transcript, str):
        transcript = str(transcript)

    comments = evidence.get("comments") or []
    if isinstance(comments, str):
        comments = [comments]
    elif not isinstance(comments, list):
        comments = [str(comments)]
    comments = [c if isinstance(c, str) else str(c) for c in comments]
    comments = [c.strip() for c in comments if c and c.strip()]

    pinned = evidence.get("pinned_comment") or ""
    if not isinstance(pinned, str):
        pinned = str(pinned)

    return {
        "caption": caption.strip(),
        "comments": comments,
        "transcript": transcript.strip(),
        "pinned_comment": pinned.strip(),
    }


def _build_user_prompt(evidence: dict) -> str:
    """Build the user prompt containing the normalized evidence payload.

    Args:
        evidence: Normalized evidence dict (see ``_normalize_evidence``).

    Returns:
        The user prompt text: instruction + JSON-encoded evidence.
    """
    return (
        "Evidence from an Instagram recipe post (pinned comment, caption, comments, spoken transcript). "
        "Extract the recipe and return ONLY the JSON object.\n\n"
        "Evidence:\n"
        + json.dumps(evidence, ensure_ascii=False, indent=2)
    )


async def extract_recipe(
    evidence: dict,
    base_url: str,
    model: str = _DEFAULT_MODEL,
    api_key: str = _DEFAULT_API_KEY,
    timeout: float | None = None,
    max_tokens: int | None = None,
) -> RecipeExtraction:
    """Extract a structured German recipe from Instagram evidence.

    Sends the evidence (caption, comments, transcript) to the OpenAI-compatible
    ``{base_url}/v1/chat/completions`` endpoint with ``response_format``
    ``{"type": "json_object"}``, ``temperature=0.1`` and an English system
    prompt that enforces German output across all fields (including
    instructions) plus metric German unit conversion and anti-hallucination
    provenance tagging. The response is parsed, validated against
    ``RecipeExtraction`` and post-processed deterministically in Python.

    Args:
        evidence: Dict with ``caption`` (str), ``comments`` (list[str]) and
            ``transcript`` (str). Missing keys degrade to empty values.
        base_url: Base URL of the OpenAI-compatible LLM server, e.g.
            ``http://<NAS_HOST>:11434/v1``. Any trailing slash is stripped.
        model: Model identifier sent in the request, e.g. ``"qwen3.5:9b"``.
        api_key: Bearer token sent in the ``Authorization`` header. Defaults
            to ``"ollama"`` (the Ollama dummy key — harmless for Ollama,
            required for OpenAI-compatible proxies).
        max_tokens: Output budget in tokens. Long German recipes need a
            generous budget — the server's default may truncate
            (``finish_reason=length`` → 502). ``None`` uses the endpoint default.

    Returns:
        A validated ``RecipeExtraction`` with ``needs_web_fill`` recomputed
        deterministically: ``True`` when at least one ingredient is
        ``missing`` AND at least two ingredients were extracted.

    Raises:
        LLMError: If ``base_url`` or ``model`` is empty, ``evidence`` is not
            a dict, the request fails (network/timeout), the endpoint returns
            a non-200 status, the response is not valid JSON, the JSON is not
            an object, the ``choices[0].message.content`` is missing, or the
            parsed object fails ``RecipeExtraction`` validation.
    """
    if not base_url or not base_url.strip():
        raise LLMError("base_url must not be empty")
    if not model or not model.strip():
        raise LLMError("model must not be empty")

    normalized = _normalize_evidence(evidence)

    headers: dict[str, str] = {}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    endpoint = f"{base_url.rstrip('/')}/v1/chat/completions"
    payload = {
        "model": model,
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_prompt(normalized)},
        ],
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    try:
        async with httpx.AsyncClient(
            timeout=timeout if timeout is not None else _REQUEST_TIMEOUT_SECONDS,
            headers=headers,
        ) as client:
            response = await client.post(endpoint, json=payload)
    except httpx.HTTPError as exc:
        raise LLMError(f"LLM request to {endpoint} failed: {exc}") from exc

    if response.status_code != 200:
        body_text = response.text[:500]
        if response.status_code in (500, 502, 503) and "structured_output_failed" in body_text:
            raise LLMError(
                f"LLM endpoint {endpoint} returned status {response.status_code}: "
                f"structured output was truncated (finish_reason=length) — increase the "
                f"output budget (set LLM_MAX_TOKENS, e.g. 16384) or raise the server-side budget"
            )
        raise LLMError(
            f"LLM endpoint {endpoint} returned status {response.status_code}: "
            f"{body_text}"
        )

    try:
        envelope = response.json()
    except ValueError as exc:
        raise LLMError(f"LLM endpoint {endpoint} returned a non-JSON response") from exc

    try:
        content = envelope["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(
            f"LLM response is missing choices[0].message.content: {exc}"
        ) from exc

    if not isinstance(content, str):
        raise LLMError("LLM response content is not a string")

    try:
        raw_recipe = json.loads(content)
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM returned non-JSON content: {exc}") from exc

    if not isinstance(raw_recipe, dict):
        raise LLMError(
            f"LLM returned a JSON payload that is not an object "
            f"(got {type(raw_recipe).__name__})"
        )

    # Never trust the LLM's needs_web_fill boolean — computed below.
    raw_recipe.pop("needs_web_fill", None)

    try:
        extraction = RecipeExtraction.model_validate(raw_recipe)
    except ValidationError as exc:
        raise LLMError(f"LLM response failed schema validation: {exc}") from exc

    # Deterministic post-processing (never trust the LLM boolean).
    missing_count = sum(
        1
        for ingredient in extraction.recipeIngredient
        if ingredient.provenance.strip().lower() == "missing"
    )
    needs_web_fill = missing_count > 0 and len(extraction.recipeIngredient) >= 2

    return extraction.model_copy(update={"needs_web_fill": needs_web_fill})


# ----------------------------------------------------------------------
# Recipe comparison (task 07: JSON-LD shortcut verification)
# ----------------------------------------------------------------------
_COMPARISON_SYSTEM_PROMPT = """\
You are a recipe comparison engine. You decide whether two recipes describe the SAME recipe — the same dish with the same core ingredients and preparation — even when the languages and units differ (recipe A is a German translation/localization of recipe B).

Answer with ONLY a JSON object: {"same": true} or {"same": false}. No markdown, no prose, no code fences."""


def _serialize_recipe(recipe: Any) -> dict:
    """Serialize a recipe (pydantic model or plain dict) into a dict."""
    if isinstance(recipe, BaseModel):
        return recipe.model_dump()
    if isinstance(recipe, dict):
        return recipe
    raise LLMError(f"extracted recipe must be a dict, got {type(recipe).__name__}")


def _build_comparison_user_prompt(extracted: dict, json_ld_recipe: dict) -> str:
    return (
        "Compare these two recipes and decide whether they are the SAME recipe "
        "(same dish, same core ingredients and preparation — language and units may differ).\n\n"
        "Recipe A (LLM-extracted, German):\n"
        + json.dumps(extracted, ensure_ascii=False, indent=2)
        + "\n\nRecipe B (blog JSON-LD schema.org/Recipe):\n"
        + json.dumps(json_ld_recipe, ensure_ascii=False, indent=2)
        + '\n\nReturn ONLY the JSON object: {"same": true|false}.'
    )


def _parse_comparison_verdict(raw_payload: Any) -> bool:
    """Parse the LLM verdict. Accepts a bool, a dict carrying a ``same`` field,
    or a bare string (``true``/``false``/``yes``/``no``/``1``/``0``)."""
    if isinstance(raw_payload, dict):
        raw_payload = raw_payload.get("same")
    if isinstance(raw_payload, bool):
        return raw_payload
    if isinstance(raw_payload, str):
        value = raw_payload.strip().lower()
        if value in ("true", "yes", "1", "same"):
            return True
        if value in ("false", "no", "0", "different"):
            return False
    raise LLMError(f"comparison verdict is not parseable: {raw_payload!r}")


async def compare_recipes(
    extracted: "RecipeExtraction | dict",
    json_ld_recipe: dict,
    base_url: str,
    model: str = _DEFAULT_MODEL,
    api_key: str = _DEFAULT_API_KEY,
    timeout: float | None = None,
    max_tokens: int | None = None,
) -> bool:
    """Decide whether the LLM-extracted recipe and a blog JSON-LD recipe are the same.

    Makes a single comparison call against the OpenAI-compatible
    ``{base_url}/v1/chat/completions`` endpoint (``response_format``
    ``{"type": "json_object"}``, ``temperature=0.1``) asking the model to
    compare the two recipes and answer ``{"same": true|false}``.

    Args:
        extracted: The LLM-extracted recipe (a ``RecipeExtraction`` or a plain
            dict) — the German-localized one.
        json_ld_recipe: The blog's raw ``schema.org/Recipe`` JSON-LD dict.
        base_url: Base URL of the LLM server (any trailing slash is stripped).
        model: Model identifier sent in the request.
        api_key: Optional bearer token.

    Returns:
        ``True`` if the two recipes are the same dish/recipe.

    Raises:
        LLMError: If ``base_url``/``model`` is empty, ``json_ld_recipe`` is not
            a non-empty dict, ``extracted`` is not a dict/pydantic model, the
            request fails (network/timeout), the endpoint returns non-200, the
            response is not valid JSON or the ``same`` verdict cannot be parsed.
    """
    if not base_url or not base_url.strip():
        raise LLMError("base_url must not be empty")
    if not model or not model.strip():
        raise LLMError("model must not be empty")
    if not isinstance(json_ld_recipe, dict) or not json_ld_recipe:
        raise LLMError("json_ld_recipe must be a non-empty dict")

    extracted_payload = _serialize_recipe(extracted)

    headers: dict[str, str] = {}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    endpoint = f"{base_url.rstrip('/')}/v1/chat/completions"
    payload = {
        "model": model,
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": _COMPARISON_SYSTEM_PROMPT},
            {"role": "user", "content": _build_comparison_user_prompt(extracted_payload, json_ld_recipe)},
        ],
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    try:
        async with httpx.AsyncClient(
            timeout=timeout if timeout is not None else _REQUEST_TIMEOUT_SECONDS,
            headers=headers,
        ) as client:
            response = await client.post(endpoint, json=payload)
    except httpx.HTTPError as exc:
        raise LLMError(f"LLM comparison request to {endpoint} failed: {exc}") from exc

    if response.status_code != 200:
        body_text = response.text[:500]
        if response.status_code in (500, 502, 503) and "structured_output_failed" in body_text:
            raise LLMError(
                f"LLM endpoint {endpoint} returned status {response.status_code}: "
                f"structured output was truncated (finish_reason=length) — increase the "
                f"output budget (set LLM_MAX_TOKENS, e.g. 16384) or raise the server-side budget"
            )
        raise LLMError(
            f"LLM endpoint {endpoint} returned status {response.status_code}: "
            f"{body_text}"
        )

    try:
        envelope = response.json()
    except ValueError as exc:
        raise LLMError(f"LLM endpoint {endpoint} returned a non-JSON response") from exc

    try:
        content = envelope["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(
            f"LLM response is missing choices[0].message.content: {exc}"
        ) from exc

    if not isinstance(content, str):
        raise LLMError("LLM response content is not a string")

    try:
        raw_verdict = json.loads(content)
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM returned non-JSON content: {exc}") from exc

    return _parse_comparison_verdict(raw_verdict)
