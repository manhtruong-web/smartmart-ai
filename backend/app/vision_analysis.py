"""Optional Gemini Vision analysis for OCR and multi-object queries."""

from __future__ import annotations

import io
import json
import logging
from dataclasses import dataclass
from typing import Any

from google.genai import types
from PIL import Image, ImageOps

from .config import settings
from .gemini_client_manager import GeminiManagerError, gemini_api_manager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VisualObservation:
    name: str
    category: str
    brand: str
    package_details: str
    visible_text: str
    bbox: tuple[int, int, int, int] | None

    @property
    def search_text(self) -> str:
        return " ".join(
            item
            for item in (
                self.name,
                self.category,
                self.brand,
                self.package_details,
                self.visible_text,
            )
            if item
        )


def _bounded_text(value: Any, limit: int = 180) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _parse_bbox(value: Any) -> tuple[int, int, int, int] | None:
    if not isinstance(value, list) or len(value) != 4:
        return None
    try:
        x1, y1, x2, y2 = (int(round(float(item))) for item in value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (0 <= x1 < x2 <= 1000 and 0 <= y1 < y2 <= 1000):
        return None
    return x1, y1, x2, y2


def analyze_products_in_image(
    image: Image.Image,
    user_query: str | None = None,
) -> tuple[list[VisualObservation], str]:
    if not settings.visual_search_vision_enabled:
        return [], "disabled"
    if not gemini_api_manager.is_configured():
        return [], "not_configured"

    normalized = ImageOps.exif_transpose(image).convert("RGB")
    normalized.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    normalized.save(buffer, format="JPEG", quality=88, optimize=True)
    prompt = (
        "Analyze only retail products visible in this image. Return JSON with an "
        "objects array. For each distinct product, report product_name, category, "
        "brand only when legible, package_details, visible_text copied only when "
        "readable, and bbox as [left, top, right, bottom] normalized to 0..1000. "
        "Use a short, specific product/object name and category in Vietnamese when "
        "identifiable (for example cam, trứng gà, sữa, nước giặt); otherwise use "
        "the clearest name in the language visible on the package. Do not infer "
        "prices, stock, or products that are not visible. Ignore people and unrelated "
        "personal information. If none are identifiable, use an empty objects array. "
    )
    if user_query:
        prompt += f"User hint: {user_query[:300]}"

    try:
        models = [settings.gemini_vision_model, settings.gemini_model]
        models = list(dict.fromkeys(model for model in models if model.strip()))
        last_error: GeminiManagerError | None = None
        for model in models:
            try:
                response = gemini_api_manager.generate_content(
                    timeout_ms=settings.gemini_vision_timeout_ms,
                    total_timeout_ms=settings.gemini_vision_timeout_ms * 2,
                    operation="vision",
                    model=model,
                    contents=[
                        types.Part.from_text(text=prompt),
                        types.Part.from_bytes(data=buffer.getvalue(), mime_type="image/jpeg"),
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                break
            except GeminiManagerError as exc:
                last_error = exc
                if exc.kind not in {"server_error", "deadline_exceeded", "model_not_found"}:
                    raise
                logger.warning(
                    "Gemini Vision model unavailable: model=%s category=%s; trying fallback",
                    model,
                    exc.kind,
                )
        else:
            raise last_error or GeminiManagerError("unavailable")
        payload = json.loads(response.text or "{}")
    except (ValueError, json.JSONDecodeError) as exc:
        logger.warning("Gemini Vision returned invalid JSON: %s", type(exc).__name__)
        return [], "invalid_response"
    except GeminiManagerError as exc:
        logger.warning("Gemini Vision analysis unavailable: %s", exc.kind)
        return [], "unavailable"
    except Exception as exc:
        logger.warning("Gemini Vision analysis unavailable: %s", type(exc).__name__)
        return [], "unavailable"

    raw_objects = payload.get("objects", []) if isinstance(payload, dict) else []
    if not isinstance(raw_objects, list):
        return [], "invalid_response"

    observations: list[VisualObservation] = []
    for item in raw_objects[:6]:
        if not isinstance(item, dict):
            continue
        observation = VisualObservation(
            name=_bounded_text(item.get("product_name")),
            category=_bounded_text(item.get("category")),
            brand=_bounded_text(item.get("brand"), 100),
            package_details=_bounded_text(item.get("package_details")),
            visible_text=_bounded_text(item.get("visible_text")),
            bbox=_parse_bbox(item.get("bbox")),
        )
        if observation.search_text:
            observations.append(observation)
    return observations, "available"
