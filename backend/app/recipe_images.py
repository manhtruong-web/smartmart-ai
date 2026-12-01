"""Cached AI generated food photography for generated recipe cards."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field
from google import genai

from .config import settings
from .gemini_client_manager import (
    GeminiApiManager,
    GeminiManagerError,
    _read_key_configuration,
    _read_key_quota_groups,
)
from google.genai import types

logger = logging.getLogger(__name__)
IMAGE_DIR = Path(__file__).resolve().parents[1] / "static" / "Images" / "Recipes"
FALLBACK_IMAGE_PATH = IMAGE_DIR / "recipe-fallback.svg"
_IMAGE_SEMAPHORE = threading.BoundedSemaphore(2)
_IMAGE_JOBS_LOCK = threading.Lock()
_IMAGE_JOBS: dict[str, str] = {}
_IMAGE_FAILURES: dict[str, dict[str, Any]] = {}
_image_keys, _image_primary_key, _ = _read_key_configuration()
_image_key_quota_groups = _read_key_quota_groups(
    [key_id for key_id, _ in _image_keys]
)


def _image_client_factory(api_key: str, timeout_ms: int) -> Any:
    # The Gemini Interactions API currently uses v1beta.
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=timeout_ms, api_version="v1beta"),
    )


# Keep image quota failures isolated so image generation cannot suspend text chat.
_image_api_manager = GeminiApiManager(
    key_entries=_image_keys,
    primary_key=_image_primary_key,
    key_quota_groups=_image_key_quota_groups,
    client_factory=_image_client_factory,
    max_retries=0,
    max_concurrent_requests=2,
)


class RecipeImageIngredient(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    quantity: str = Field(default="", max_length=80)
    is_primary: bool = False


class RecipeImageRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=500)
    ingredients: list[RecipeImageIngredient] = Field(default_factory=list, max_length=30)
    instructions: list[str] = Field(default_factory=list, max_length=30)


def recipe_image_id(recipe: RecipeImageRequest) -> str:
    def stable_text(value: str) -> str:
        normalized = unicodedata.normalize("NFKD", value.casefold())
        return " ".join("".join(ch for ch in normalized if not unicodedata.combining(ch)).split())

    canonical = {
        "name": stable_text(recipe.name),
        "ingredients": sorted({
            (stable_text(item.name), bool(item.is_primary))
            for item in recipe.ingredients
        }),
        "method": [stable_text(step) for step in recipe.instructions[:2]],
    }
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:32]


def _image_prompt(recipe: RecipeImageRequest) -> str:
    primary = ", ".join(item.name for item in recipe.ingredients if item.is_primary)
    ingredients = ", ".join(
        item.name for item in recipe.ingredients[:18] if not item.is_primary
    )
    method = " ".join(recipe.instructions[:3])[:500]
    return (
        "Create a photorealistic finished-food photograph for a cooking recipe card. "
        f"Dish: {recipe.name}. Description: {recipe.description}. "
        f"Main ingredients: {primary or ingredients}. Other ingredients: {ingredients}. "
        f"Cooking method: {method}. "
        "Show only the fully cooked, ready-to-eat dish, plated naturally for a home kitchen. "
        "The appearance must match the dish name and cooking method. Do not show raw ingredients, "
        "packaging, product labels, text, logos, watermarks, people, or split panels. "
        "Landscape 4:3 framing, appetizing natural light, realistic food photography."
    )


def _extract_image_bytes(response: Any) -> bytes:
    output_image = getattr(response, "output_image", None)
    output_data = getattr(output_image, "data", None) if output_image else None
    if isinstance(output_data, str) and output_data:
        import base64

        return base64.b64decode(output_data, validate=True)
    if isinstance(output_data, (bytes, bytearray, memoryview)) and output_data:
        return bytes(output_data)
    for step in getattr(response, "steps", None) or []:
        for block in getattr(step, "content", None) or []:
            data = getattr(block, "data", None)
            if isinstance(data, (bytes, bytearray, memoryview)) and data:
                return bytes(data)
            if isinstance(data, str) and data:
                import base64

                return base64.b64decode(data, validate=True)
    for candidate in getattr(response, "candidates", None) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            blob = getattr(part, "inline_data", None)
            data = getattr(blob, "data", None) if blob else None
            if isinstance(data, bytes) and data:
                return data
            if isinstance(data, str) and data:
                import base64

                return base64.b64decode(data, validate=True)
    raise ValueError("Image model returned no image data")


def create_or_get_recipe_image(recipe: RecipeImageRequest) -> dict[str, str]:
    image_id = recipe_image_id(recipe)
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    image_path = IMAGE_DIR / f"{image_id}.webp"
    image_url = f"/api/recipes/images/{image_id}"
    if image_path.is_file():
        _save_recipe_image_metadata(recipe, image_id, image_url)
        return {"status": "ready", "image_id": image_id, "image_url": image_url}
    if not _IMAGE_SEMAPHORE.acquire(timeout=120):
        return {"status": "busy", "image_id": image_id, "image_url": ""}
    try:
        if image_path.is_file():
            _save_recipe_image_metadata(recipe, image_id, image_url)
            return {"status": "ready", "image_id": image_id, "image_url": image_url}
        response = _image_api_manager.generate_content(
            api_method="interactions.create",
            model=settings.gemini_image_model,
            input=_image_prompt(recipe),
            response_format={
                "type": "image",
                "mime_type": "image/jpeg",
                "aspect_ratio": "4:3",
                "image_size": "1K",
            },
            background=True,
            timeout=15,
            timeout_ms=15_000,
            total_timeout_ms=15_000,
            operation="recipe_image",
        )
        interaction_id = getattr(response, "id", None)
        if not interaction_id:
            raise ValueError("Image interaction did not return an id")
        deadline = time.monotonic() + min(
            90,
            max(30, settings.gemini_image_timeout_ms / 1000),
        )
        while getattr(response, "status", "") not in {"completed", "failed"}:
            if time.monotonic() >= deadline:
                raise TimeoutError("Image generation exceeded its time budget")
            time.sleep(2)
            response = _image_api_manager.generate_content(
                api_method="interactions.get",
                id=interaction_id,
                timeout_ms=10_000,
                total_timeout_ms=10_000,
                operation="recipe_image_poll",
            )
        if getattr(response, "status", "") != "completed":
            errors = getattr(response, "errors", None) or []
            error_summary = "; ".join(
                " ".join(
                    str(value)
                    for value in (
                        getattr(error, "code", None),
                        getattr(error, "message", None),
                    )
                    if value
                )
                for error in errors[:2]
            )
            raise ValueError(error_summary[:160] or "Image interaction failed")
        image_bytes = _extract_image_bytes(response)
        with Image.open(io.BytesIO(image_bytes)) as generated:
            image = ImageOps.exif_transpose(generated).convert("RGB")
            image.thumbnail((1200, 900), Image.Resampling.LANCZOS)
            temporary_path = image_path.with_suffix(".tmp")
            image.save(temporary_path, format="WEBP", quality=86, method=6)
            temporary_path.replace(image_path)
        _save_recipe_image_metadata(recipe, image_id, image_url)
        return {"status": "ready", "image_id": image_id, "image_url": image_url}
    except (GeminiManagerError, OSError, TimeoutError, ValueError, UnidentifiedImageError) as exc:
        logger.warning("Recipe image generation failed: %s", type(exc).__name__)
        manager_status = _image_api_manager.status()
        safe_error = (
            getattr(exc, "kind", None)
            or (str(exc)[:160] if isinstance(exc, ValueError) else "image_generation_failed")
        )
        return {
            "status": "failed",
            "image_id": image_id,
            "image_url": "",
            "error": safe_error,
            "http_status": manager_status.get("last_http_status"),
        }
    finally:
        _IMAGE_SEMAPHORE.release()


def start_recipe_image_generation(
    recipe: RecipeImageRequest,
) -> tuple[dict[str, str], bool]:
    image_id = recipe_image_id(recipe)
    image_url = f"/api/recipes/images/{image_id}"
    image_path = IMAGE_DIR / f"{image_id}.webp"
    if image_path.is_file():
        _save_recipe_image_metadata(recipe, image_id, image_url)
        return {"status": "ready", "image_id": image_id, "image_url": image_url}, False
    with _IMAGE_JOBS_LOCK:
        if _IMAGE_JOBS.get(image_id) == "generating":
            return {"status": "generating", "image_id": image_id, "image_url": image_url}, False
        _IMAGE_JOBS[image_id] = "generating"
    return {"status": "generating", "image_id": image_id, "image_url": image_url}, True


def run_recipe_image_generation(recipe: RecipeImageRequest) -> None:
    image_id = recipe_image_id(recipe)
    try:
        result = create_or_get_recipe_image(recipe)
        with _IMAGE_JOBS_LOCK:
            _IMAGE_JOBS[image_id] = result["status"]
            if result["status"] == "failed":
                _IMAGE_FAILURES[image_id] = {
                    "error": result.get("error", "image_generation_failed"),
                    "http_status": result.get("http_status"),
                }
            else:
                _IMAGE_FAILURES.pop(image_id, None)
    except Exception as exc:
        logger.warning("Recipe image background job failed: %s", type(exc).__name__)
        with _IMAGE_JOBS_LOCK:
            _IMAGE_JOBS[image_id] = "failed"
            _IMAGE_FAILURES[image_id] = {"error": "image_generation_failed"}


def recipe_image_generation_status(image_id: str) -> dict[str, str]:
    image_url = f"/api/recipes/images/{image_id}"
    path = get_recipe_image_path(image_id)
    if path is not None:
        with _IMAGE_JOBS_LOCK:
            _IMAGE_JOBS[image_id] = "ready"
        return {"status": "ready", "image_id": image_id, "image_url": image_url}
    if not re.fullmatch(r"[a-f0-9]{32}", image_id):
        return {"status": "not_found", "image_id": image_id, "image_url": ""}
    with _IMAGE_JOBS_LOCK:
        status = _IMAGE_JOBS.get(image_id, "not_found")
        failure = _IMAGE_FAILURES.get(image_id, {})
    return {
        "status": status,
        "image_id": image_id,
        "image_url": image_url if status == "generating" else "",
        **failure,
    }


def _save_recipe_image_metadata(
    recipe: RecipeImageRequest,
    image_id: str,
    image_url: str,
) -> None:
    metadata_path = IMAGE_DIR / f"{image_id}.json"
    if metadata_path.is_file():
        return
    payload = {
        "image_id": image_id,
        "image_url": image_url,
        "recipe_name": recipe.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    temporary_path = metadata_path.with_suffix(".tmp")
    try:
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary_path.replace(metadata_path)
    except OSError as exc:
        logger.warning("Recipe image metadata could not be stored: %s", type(exc).__name__)


def get_recipe_image_path(image_id: str) -> Path | None:
    if not re.fullmatch(r"[a-f0-9]{32}", image_id):
        return None
    path = IMAGE_DIR / f"{image_id}.webp"
    return path if path.is_file() else None
