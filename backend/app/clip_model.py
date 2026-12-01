"""Local OpenCLIP image/text embedding runtime."""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from typing import Any, Sequence

import numpy as np
from PIL import Image, ImageOps

from .config import settings
from .performance import track_latency

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _runtime() -> tuple[Any, Any, Any, Any]:
    """Load OpenCLIP model (cached after first successful load).

    Supports HF_TOKEN environment variable for private/gated models on
    Hugging Face Hub.  Public models work without a token.
    """
    import open_clip
    import torch

    hf_token = os.getenv("HF_TOKEN", "").strip() or None
    if hf_token:
        logger.info("clip_model: HF_TOKEN found, will pass to open_clip for authenticated download.")
    else:
        logger.debug("clip_model: HF_TOKEN not set; using public access for model download.")

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    try:
        # open_clip ≥ 2.20 accepts hf_token for Hub-hosted weights.
        # Older versions silently ignore unknown kwargs, so pass via
        # a try/except to stay compatible with both.
        try:
            model, _, preprocess = open_clip.create_model_and_transforms(
                settings.visual_search_model,
                pretrained=settings.visual_search_pretrained,
                device=device,
                hf_token=hf_token,
            )
        except TypeError:
            # older open_clip version — no hf_token param
            model, _, preprocess = open_clip.create_model_and_transforms(
                settings.visual_search_model,
                pretrained=settings.visual_search_pretrained,
                device=device,
            )
        model.eval()
        tokenizer = open_clip.get_tokenizer(settings.visual_search_model)
        logger.info(
            "clip_model: loaded model=%s pretrained=%s device=%s",
            settings.visual_search_model,
            settings.visual_search_pretrained,
            device,
        )
        return model, preprocess, tokenizer, device
    except Exception as exc:
        # Clear the LRU cache so the next call retries the load instead
        # of returning a cached failure.
        _runtime.cache_clear()
        logger.error(
            "clip_model: failed to load model=%s pretrained=%s: %s",
            settings.visual_search_model,
            settings.visual_search_pretrained,
            exc,
        )
        raise RuntimeError(
            f"OpenCLIP model '{settings.visual_search_model}' could not be loaded. "
            "If this is a private model, set the HF_TOKEN environment variable. "
            f"Original error: {exc}"
        ) from exc


def _normalized_vectors(values: Any) -> np.ndarray:
    import torch.nn.functional as functional

    vectors = functional.normalize(values.float(), dim=-1)
    result = vectors.cpu().numpy().astype(np.float32, copy=False)
    if not np.isfinite(result).all():
        raise ValueError("OpenCLIP returned non-finite embeddings.")
    return result


@track_latency("embedding.image")
def encode_images(images: Sequence[Image.Image]) -> np.ndarray:
    if not images:
        return np.empty((0, 0), dtype=np.float32)

    import torch

    model, preprocess, _, device = _runtime()
    results: list[np.ndarray] = []
    batch_size = settings.visual_search_batch_size
    with torch.inference_mode():
        for start in range(0, len(images), batch_size):
            batch = [
                preprocess(ImageOps.exif_transpose(image).convert("RGB"))
                for image in images[start : start + batch_size]
            ]
            encoded = model.encode_image(torch.stack(batch).to(device))
            results.append(_normalized_vectors(encoded))
    return np.concatenate(results, axis=0)


@track_latency("embedding.text")
def encode_texts(texts: Sequence[str]) -> np.ndarray:
    if not texts:
        return np.empty((0, 0), dtype=np.float32)

    import torch

    model, _, tokenizer, device = _runtime()
    results: list[np.ndarray] = []
    batch_size = settings.visual_search_batch_size
    with torch.inference_mode():
        for start in range(0, len(texts), batch_size):
            batch = tokenizer(list(texts[start : start + batch_size])).to(device)
            results.append(_normalized_vectors(model.encode_text(batch)))
    return np.concatenate(results, axis=0)


def clear_runtime_cache() -> None:
    _runtime.cache_clear()
