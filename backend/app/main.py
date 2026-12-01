"""API FastAPI cho tìm kiếm sản phẩm, chatbot AI và tìm kiếm ảnh từ SQL Server."""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
from queue import Queue
from threading import Thread
import time
from io import BytesIO
from typing import Callable, Literal
from uuid import UUID

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.middleware.base import RequestResponseEndpoint

from .assistant import (
    _infer_question_domain,
    answer_question,
    answer_product_information_from_json,
    detect_intent,
    is_recommendation_candidate,
    sanitize_user_facing_answer,
)
from .config import settings
from .conversation_service import (
    confirm_recommendation_displayed,
    create_conversation,
    get_conversation,
    load_conversation_history,
    load_recommendation_state,
    save_chat_turn,
    save_user_message,
)
from .database import SessionLocal, database_health_snapshot, get_db
from .gemini_service import GeminiProviderError, answer_with_gemini
from .gemini_client_manager import gemini_api_manager
from .performance import performance_metrics
from .image_service import (
    FaissProductIndex,
    sync_product_image_embeddings,
)
from .product_images import (
    ALLOWED_IMAGE_TYPES,
    DEFAULT_PRODUCT_IMAGE,
    resolve_product_image_path,
    resolve_recipe_ingredient_image_path,
)
from .products import (
    get_product_by_id,
    get_product_filter_options,
    list_categories,
    search_cache_status,
    search_products,
)
from .recipe_service import get_classification, get_product_recipes
from .recipe_images import (
    RecipeImageRequest,
    get_recipe_image_path,
    recipe_image_generation_status,
    run_recipe_image_generation,
    start_recipe_image_generation,
)
from .visual_search import (
    VisualSearchEngine,
    get_search_result_page,
    record_visual_search_event,
    record_visual_search_feedback,
    visual_search_metrics,
)
from .visual_search_admin import (
    get_visual_index_job,
    run_visual_index_job,
    schedule_visual_index_job,
)

logger = logging.getLogger(__name__)
app = FastAPI()

cors_allowed_origins = settings.cors_allowed_origin_list
if settings.debug:
    cors_allowed_origins.extend(
        [
            "http://localhost:5500",
            "http://127.0.0.1:5500",
        ]
    )
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_allowed_origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Admin-Token"],
    max_age=600,
)


@app.middleware("http")
async def record_request_latency(
    request: Request,
    call_next: RequestResponseEndpoint,
) -> Response:
    started = time.perf_counter()
    try:
        return await call_next(request)
    finally:
        performance_metrics.record(
            "http.request",
            (time.perf_counter() - started) * 1000,
        )


class ChatRequest(BaseModel):
    question: str = Field(default="", max_length=1000)
    history: list[dict[str, str]] = Field(default_factory=list, max_length=24)
    recent_product_ids: list[int] = Field(default_factory=list, max_length=30)
    image_base64: str | None = None
    conversation_id: UUID | None = None
    session_key: UUID | None = None


INTENT_CODES = {
    "search": "PRODUCT_SEARCH",
    "availability": "PRODUCT_SEARCH",
    "price": "PRODUCT_INFORMATION",
    "attribute": "FOOD_TASTE",
    "product_information": "PRODUCT_INFORMATION",
    "comparison": "PRODUCT_COMPARISON",
    "recommendation": "PRODUCT_SEARCH",
    "budget": "PRODUCT_SEARCH",
    "recipe_suggestion": "FOOD_SUGGESTION",
    "recipe_instruction": "FOOD_RECIPE",
    "food_taste": "FOOD_TASTE",
    "food_knowledge": "FOOD_KNOWLEDGE",
    "food_storage": "FOOD_KNOWLEDGE",
    "nutrition_advice": "DIET_ADVICE",
    "health_consultation": "DIET_ADVICE",
    "meal_planning": "DIET_ADVICE",
    "ingredient_substitution": "DIET_ADVICE",
    "ingredient_lookup": "INGREDIENT_LOOKUP",
    "promotion_search": "PRODUCT_SEARCH",
    "statistics": "PRODUCT_SEARCH",
    "low_stock": "PRODUCT_SEARCH",
    "greeting": "GENERAL_CHAT",
}


def _intent_codes_for_response(kind: str, result: dict) -> list[str]:
    code = INTENT_CODES.get(kind, "GENERAL_CHAT")
    codes = [code]
    if result.get("recipes"):
        if code not in {"FOOD_RECIPE", "FOOD_SUGGESTION"}:
            codes.insert(0, "FOOD_RECIPE")
        if "INGREDIENT_LOOKUP" not in codes:
            codes.append("INGREDIENT_LOOKUP")
        if result.get("products") and "PRODUCT_SEARCH" not in codes:
            codes.append("PRODUCT_SEARCH")
    return list(dict.fromkeys(codes))


def _sanitize_chat_response(result: dict) -> dict:
    result = dict(result)
    result["answer"] = sanitize_user_facing_answer(result.get("answer"))
    content_parts = result.get("content_parts")
    if isinstance(content_parts, list):
        result["content_parts"] = [
            {
                **part,
                "text": sanitize_user_facing_answer(part.get("text")),
            }
            if isinstance(part, dict) and part.get("type") == "text"
            else part
            for part in content_parts
        ]
    suggestions = result.get("suggestions")
    if isinstance(suggestions, list):
        result["suggestions"] = [
            sanitize_user_facing_answer(item) if isinstance(item, str) else item
            for item in suggestions
        ]
    products = result.get("products")
    if isinstance(products, list):
        sanitized_products = []
        for raw_product in products:
            if not isinstance(raw_product, dict):
                sanitized_products.append(raw_product)
                continue
            product = dict(raw_product)
            for field in ("MoTa", "matched_object"):
                if isinstance(product.get(field), str):
                    product[field] = sanitize_user_facing_answer(product[field])
            match_reason = product.get("match_reason")
            if isinstance(match_reason, list):
                product["match_reason"] = [
                    sanitize_user_facing_answer(item) if isinstance(item, str) else item
                    for item in match_reason
                ]
            elif isinstance(match_reason, str):
                product["match_reason"] = sanitize_user_facing_answer(match_reason)
            health_advice = product.get("health_advice")
            if isinstance(health_advice, dict):
                product["health_advice"] = {
                    **health_advice,
                    **{
                        field: sanitize_user_facing_answer(health_advice[field])
                        for field in (
                            "reason",
                            "ingredients",
                            "nutrition",
                            "age_note",
                            "usage_note",
                        )
                        if isinstance(health_advice.get(field), str)
                    },
                }
            sanitized_products.append(product)
        result["products"] = sanitized_products
    references = result.get("reference_products")
    if isinstance(references, list):
        result["reference_products"] = [
            {
                **item,
                **{
                    field: sanitize_user_facing_answer(item[field])
                    for field in (
                        "name",
                        "brand",
                        "age_note",
                        "audience",
                        "category",
                        "package_size",
                        "description",
                        "nutrition",
                        "ingredients",
                        "origin",
                    )
                    if isinstance(item.get(field), str)
                },
            }
            if isinstance(item, dict)
            else item
            for item in references
        ]
    return result


def _process_chat(
    payload: ChatRequest,
    db: Session,
    on_text_delta: Callable[[str], None] | None = None,
    on_conversation_created: Callable[[str], None] | None = None,
) -> dict:
    if payload.image_base64:
        encoded_image = payload.image_base64.split(",", 1)[-1]
        max_encoded_bytes = ((settings.max_image_size_mb * 1024 * 1024 + 2) // 3) * 4
        if len(encoded_image) > max_encoded_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Ảnh vượt quá giới hạn {settings.max_image_size_mb}MB.",
            )
        try:
            image_bytes = base64.b64decode(encoded_image, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Dữ liệu ảnh không hợp lệ.") from exc
        conversation_id, history = load_conversation_history(
            db,
            payload.conversation_id,
            payload.history,
            payload.question or "Tìm sản phẩm bằng ảnh.",
            payload.session_key,
        )
        safe_image = (
            payload.image_base64
            if payload.image_base64.startswith("data:image/jpeg;base64,")
            and len(payload.image_base64) <= 24000
            else None
        )
        save_user_message(
            db,
            conversation_id,
            payload.question or "Tìm sản phẩm bằng ảnh.",
            safe_image,
        )
        if on_conversation_created:
            on_conversation_created(conversation_id)
        result = _image_search_response(
            _process_image_content(image_bytes, db, payload.question),
            db,
            payload.question,
            history,
        )
        result["recommendation_candidate"] = False
        result["intent_name"] = "image_search"
        result["conversation_id"] = conversation_id
        result = _sanitize_chat_response(result)
        save_chat_turn(db, conversation_id, payload.question, result)
        return result

    conversation_id, history = load_conversation_history(
        db,
        payload.conversation_id,
        payload.history,
        payload.question,
        payload.session_key,
    )
    save_user_message(db, conversation_id, payload.question)
    if on_conversation_created:
        on_conversation_created(conversation_id)
    recommendation_state = load_recommendation_state(db, conversation_id)
    try:
        result = answer_question(
            db,
            question=payload.question,
            history=history,
            recent_product_ids=payload.recent_product_ids,
            recommendation_state=recommendation_state,
            on_text_delta=on_text_delta,
        )
    except GeminiProviderError as exc:
        logger.warning(
            "Gemini chat response failed (kind=%s, partial=%s)",
            exc.kind,
            exc.partial_response,
        )
        detected = detect_intent(payload.question, history)
        is_general = (
            _infer_question_domain(payload.question) == "general"
            and not payload.recent_product_ids
        )
        if not is_general and detected.kind in {
            "search", "availability", "price", "recommendation", "budget",
            "comparison", "product_information",
        }:
            answer = "Lượt này mình chưa thể tra cứu sản phẩm. Bạn có thể thử lại; mình không đoán giá hay tồn kho."
        else:
            answer = "Mình gặp trục trặc khi trả lời; bạn thử lại sau nhé."
        result = {
            "answer": answer,
            "products": [],
            "intent": "general" if is_general else detected.kind,
            "source": "gemini_unavailable",
            "retryable": True,
        }
    result = _sanitize_chat_response(result)
    result["recommendation_candidate"] = is_recommendation_candidate(
        payload.question,
        result,
    )
    detected_intent = detect_intent(payload.question, history)
    classified_intent = detected_intent.intent_name
    classified_kind = detected_intent.kind
    if (
        result.get("intent") == "product_information"
        and result.get("source") in {
            "product_knowledge_json", "product_knowledge_unverified", "internet",
        }
    ):
        classified_kind = "product_information"
        classified_intent = "product_information"
    elif (
        classified_kind == "general"
        and (
            (result.get("source") == "gemini" and result.get("intent") == "shopping")
            or result.get("intent") == "product_search"
        )
    ):
        classified_kind = "search"
        classified_intent = "product_search"
    elif (
        result.get("intent") == "general"
        and _infer_question_domain(payload.question) == "general"
        and not payload.recent_product_ids
    ):
        # Keep Gemini's semantic general-chat route when static rules matched
        # incidental words such as “value” or “network”.
        classified_kind = "general"
        classified_intent = "general"
    result["intent_name"] = classified_intent
    result["intent"] = classified_intent
    result["intent_codes"] = _intent_codes_for_response(
        classified_kind,
        result,
    )
    result["conversation_id"] = conversation_id
    result = _with_product_image_urls(result)
    save_chat_turn(db, conversation_id, payload.question, result)
    return result


def _answer_without_database(
    payload: ChatRequest,
    db: Session,
    *,
    on_text_delta: Callable[[str], None] | None = None,
) -> dict:
    """Keep a chat turn useful when SQL persistence/catalog access is down."""
    question = payload.question.strip()
    if payload.image_base64:
        answer = "Hiện không thể tra cứu ảnh vì catalog SmartMart đang mất kết nối. Bạn có thể thử lại hoặc mô tả sản phẩm bằng văn bản."
        result: dict = {"answer": answer, "products": [], "intent": "image_search"}
        detected = detect_intent(question)
    elif not question:
        result = {"answer": "Bạn hãy nhập câu hỏi để mình hỗ trợ nhé.", "products": [], "intent": "general"}
        detected = detect_intent(question)
    else:
        history = [
            item for item in payload.history[-12:]
            if isinstance(item, dict)
            and item.get("role") in {"user", "assistant"}
            and isinstance(item.get("content"), str)
        ]
        detected = detect_intent(question, history)
        product_knowledge_handled = False
        result = None
        if detected.kind == "product_information":
            result = answer_product_information_from_json(
                db,
                question,
                allow_external_on_no_match=True,
            )
            product_knowledge_handled = result is not None
        if result is None:
            try:
                result = answer_with_gemini(
                    db,
                    question,
                    history,
                    intent="general",
                    enable_tools=False,
                    catalog_unavailable=True,
                    on_text_delta=on_text_delta,
                ) or {}
            except GeminiProviderError as exc:
                logger.warning("Gemini database-outage fallback failed (%s)", exc.kind)
                result = {}
        answer = str(result.get("answer") or "").strip()
        is_general = (
            _infer_question_domain(question) == "general"
            and not payload.recent_product_ids
        )
        if (
            not product_knowledge_handled
            and not is_general
            and detected.kind not in {"general", "greeting", "food_knowledge", "food_taste", "food_storage"}
        ):
            notice = "Hiện mình chưa thể tra cứu thông tin, giá hoặc tồn kho trong cửa hàng. "
            if answer:
                answer = notice + answer
            else:
                answer = notice + "Bạn có thể thử lại sau."
        elif not answer:
            answer = "Mình gặp trục trặc khi trả lời; bạn thử lại sau nhé."
        result["answer"] = answer
        result["products"] = []
        if not product_knowledge_handled:
            result["source"] = "gemini_database_unavailable"
        result["catalog_available"] = False

    is_general = (
        bool(question)
        and not payload.image_base64
        and _infer_question_domain(question) == "general"
        and not payload.recent_product_ids
    )
    classified_kind = "general" if is_general else detected.kind
    classified_intent = "general" if is_general else detected.intent_name
    result.setdefault("source", "database_unavailable")
    result["intent_name"] = classified_intent
    result["intent"] = classified_kind
    result["intent_codes"] = _intent_codes_for_response(classified_kind, result)
    result["recommendation_candidate"] = False
    result = _sanitize_chat_response(result)
    # Do not invent a new persisted conversation identifier when SQL is down.
    return result


class RecommendationDisplayedRequest(BaseModel):
    conversation_id: UUID
    product_ids: list[int] = Field(min_length=1, max_length=10)


class VisualSearchFeedback(BaseModel):
    search_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    product_id: int = Field(gt=0)
    action: Literal["selected", "helpful", "not_helpful"]


def require_admin_token(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    expected = settings.admin_api_token.strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Dashboard quản trị chưa được cấu hình ADMIN_API_TOKEN.",
        )
    if not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(status_code=401, detail="Không có quyền quản trị.")


@app.get("/api/admin/performance")
def performance_snapshot(_: None = Depends(require_admin_token)) -> dict:
    return {
        "latency": performance_metrics.snapshot(),
        "search_normalization_cache": search_cache_status(),
        "gemini": gemini_api_manager.status(),
    }


# ---------------------------------------------------------------------------
# Health & Static
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "chat_ai_configured": gemini_api_manager.is_configured(),
        "database": database_health_snapshot(),
        "gemini": gemini_api_manager.health_snapshot(),
    }


def _image_headers(status: str) -> dict[str, str]:
    return {
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "X-Image-Status": status,
    }


def _product_image_url(product: dict) -> dict:
    product_with_image_url = dict(product)
    product_id = product_with_image_url.get("MaSP")
    product_with_image_url["Anh"] = (
        f"/api/products/{product_id}/image"
        if isinstance(product_id, int) and product_id > 0
        else None
    )
    return product_with_image_url


def _products_with_image_urls(items: list[dict]) -> list[dict]:
    return [_product_image_url(item) for item in items]


def _with_product_image_urls(payload: dict) -> dict:
    result = dict(payload)
    if isinstance(result.get("products"), list):
        result["products"] = _products_with_image_urls(result["products"])
    return result


@app.get("/api/products/default-image")
def default_product_image() -> Response:
    """Return a local, non-product-specific placeholder for missing images."""
    return Response(
        content=DEFAULT_PRODUCT_IMAGE,
        media_type="image/svg+xml",
        headers=_image_headers("placeholder"),
    )


@app.get("/api/products/{product_id}/image")
def product_image(product_id: int, db: Session = Depends(get_db)) -> Response:
    """Serve the product's local image file without exposing its disk path."""
    product = get_product_by_id(db, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy sản phẩm.")

    image_path = resolve_product_image_path(product.get("Anh"))
    if image_path is None:
        status = "missing" if not product.get("Anh") else "unavailable"
        return Response(
            content=DEFAULT_PRODUCT_IMAGE,
            media_type="image/svg+xml",
            headers={**_image_headers(status), "X-Image-Source": "placeholder"},
        )

    return FileResponse(
        image_path,
        media_type=ALLOWED_IMAGE_TYPES[image_path.suffix.lower()],
        headers={
            **_image_headers("ok"),
            "Cache-Control": "public, max-age=300",
            "X-Image-Source": "product",
        },
    )


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------

@app.get("/api/filters")
def product_filter_options(db: Session = Depends(get_db)):
    return get_product_filter_options(db)


@app.get("/api/products")
def products(
    keyword: str | None = None,
    category: str | None = None,
    brand: str | None = None,
    brands: list[str] | None = Query(default=None),
    min_price: float | None = Query(default=None, ge=0),
    max_price: float | None = Query(default=None, ge=0),
    in_stock_only: bool = False,
    out_of_stock_only: bool = False,
    sort_by: Literal["relevance", "name", "price", "stock"] = "relevance",
    order: Literal["asc", "desc"] = "asc",
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
):
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=422, detail="Giá thấp nhất không thể lớn hơn giá cao nhất.")
    if in_stock_only and out_of_stock_only:
        raise HTTPException(status_code=422, detail="Chỉ có thể chọn một tình trạng tồn kho.")
    brand_filters = ([brand] if brand else []) + (brands or [])
    found_products = search_products(
        db,
        keyword,
        category,
        brand_filters or None,
        min_price,
        max_price,
        in_stock_only=in_stock_only,
        out_of_stock_only=out_of_stock_only,
        limit=limit,
        sort_by=sort_by,
        descending=order == "desc",
        offset=offset,
    )
    return _products_with_image_urls(found_products)


@app.get("/api/products/search")
def product_search(
    keyword: str | None = None,
    q: str | None = None,
    category: str | None = None,
    brand: str | None = None,
    brands: list[str] | None = Query(default=None),
    min_price: float | None = Query(default=None, ge=0),
    max_price: float | None = Query(default=None, ge=0),
    in_stock_only: bool = False,
    out_of_stock_only: bool = False,
    sort_by: Literal["relevance", "name", "price", "stock"] = "relevance",
    order: Literal["asc", "desc"] = "asc",
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
):
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=422, detail="Giá thấp nhất không thể lớn hơn giá cao nhất.")
    if in_stock_only and out_of_stock_only:
        raise HTTPException(status_code=422, detail="Chỉ có thể chọn một tình trạng tồn kho.")
    brand_filters = ([brand] if brand else []) + (brands or [])
    found_products = search_products(
        db,
        keyword=keyword or q,
        category=category,
        brand=brand_filters or None,
        min_price=min_price,
        max_price=max_price,
        in_stock_only=in_stock_only,
        out_of_stock_only=out_of_stock_only,
        limit=limit,
        sort_by=sort_by,
        descending=order == "desc",
        offset=offset,
    )
    return _products_with_image_urls(found_products)


@app.get("/api/products/{product_id}")
def product_detail(product_id: int, db: Session = Depends(get_db)):
    product = get_product_by_id(db, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy sản phẩm.")
    return _product_image_url(product)


@app.get("/api/products/{product_id}/recipes")
def product_recipes(product_id: int, db: Session = Depends(get_db)) -> dict:
    product = get_product_by_id(db, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy sản phẩm.")
    classification = get_classification(db, product_id)
    return {
        "product": _product_image_url(product),
        "classification": classification,
        "recipes": get_product_recipes(db, product_id),
    }


@app.get("/api/recipe-ingredient-image")
def recipe_ingredient_image(name: str) -> Response:
    """Serve a curated, validated local image for a recipe's main ingredient."""
    image_path = resolve_recipe_ingredient_image_path(name)
    if image_path is None:
        return Response(
            content=DEFAULT_PRODUCT_IMAGE,
            media_type="image/svg+xml",
            headers={
                **_image_headers("placeholder"),
                "Cache-Control": "public, max-age=3600",
                "X-Image-Source": "placeholder",
            },
        )
    return FileResponse(
        image_path,
        media_type=ALLOWED_IMAGE_TYPES[image_path.suffix.lower()],
        headers={
            **_image_headers("ok"),
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Image-Source": "recipe-ingredient-library",
        },
    )


@app.get("/api/recipes/images/default")
def default_recipe_image():
    # Keep the old URL compatible, but never return the generic food illustration.
    return Response(
        content=DEFAULT_PRODUCT_IMAGE,
        media_type="image/svg+xml",
        headers={**_image_headers("placeholder"), "X-Image-Source": "placeholder"},
    )


@app.get("/api/recipes/images/{image_id}/status")
def recipe_image_status(image_id: str) -> dict:
    return recipe_image_generation_status(image_id)


@app.post("/api/recipes/images")
def start_recipe_image(
    payload: RecipeImageRequest,
    background_tasks: BackgroundTasks,
) -> dict[str, str]:
    result, should_start = start_recipe_image_generation(payload)
    if should_start:
        background_tasks.add_task(run_recipe_image_generation, payload)
    return result


@app.get("/api/recipes/images/{image_id}")
def recipe_image(image_id: str):
    path = get_recipe_image_path(image_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Chưa có ảnh món ăn.")
    return FileResponse(
        path,
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/api/categories")
def categories(db: Session = Depends(get_db)):
    return list_categories(db)


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------

@app.post("/api/chat")
def chat(payload: ChatRequest, db: Session = Depends(get_db)):
    try:
        return _process_chat(payload, db)
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        logger.error("Chat database failure: %s", type(exc).__name__)
        return _answer_without_database(payload, db)
    except Exception as exc:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        logger.error("Chat request failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=500,
            detail="Không thể xử lý câu hỏi lúc này. Vui lòng thử lại.",
        ) from exc


class CreateConversationRequest(BaseModel):
    session_key: UUID
    title: str | None = Field(default=None, max_length=300)


@app.post("/api/chat/session")
def start_chat_session(
    payload: CreateConversationRequest,
    db: Session = Depends(get_db),
) -> dict:
    return {
        "conversation_id": create_conversation(db, payload.session_key, payload.title)
    }


@app.get("/api/chat/session/{conversation_id}")
def current_chat_session(
    conversation_id: UUID,
    session_key: UUID = Query(...),
    db: Session = Depends(get_db),
) -> dict:
    conversation = get_conversation(db, conversation_id, session_key)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy cuộc trò chuyện.")
    return conversation


@app.post("/api/chat/stream")
def chat_stream(payload: ChatRequest) -> StreamingResponse:
    event_queue: Queue[dict | None] = Queue()

    def process_chat() -> None:
        db = SessionLocal()
        try:
            result = _process_chat(
                payload,
                db,
                on_text_delta=lambda text_delta: event_queue.put(
                    {"type": "delta", "text": text_delta}
                ),
                on_conversation_created=lambda conversation_id: event_queue.put(
                    {"type": "conversation", "conversation_id": conversation_id}
                ),
            )
            event_queue.put({"type": "result", "data": result})
        except HTTPException as exc:
            db.rollback()
            event_queue.put(
                {
                    "type": "error",
                    "status": exc.status_code,
                    "detail": exc.detail,
                }
            )
        except SQLAlchemyError as exc:
            try:
                db.rollback()
            except SQLAlchemyError:
                pass
            logger.error("Streaming chat database failure: %s", type(exc).__name__)
            try:
                event_queue.put({"type": "result", "data": _answer_without_database(payload, db)})
            except Exception as fallback_exc:
                logger.error("Streaming chat fallback failed: %s", type(fallback_exc).__name__)
                event_queue.put(
                    {
                        "type": "error",
                        "status": 503,
                        "detail": "Catalog SmartMart đang tạm mất kết nối. Câu hỏi chưa được lưu; vui lòng thử lại.",
                    }
                )
        except Exception as exc:
            db.rollback()
            logger.error("Streaming chat request failed: %s", type(exc).__name__)
            event_queue.put(
                {
                    "type": "error",
                    "status": 500,
                    "detail": "Không thể xử lý câu hỏi lúc này. Vui lòng thử lại.",
                }
            )
        finally:
            db.close()
            event_queue.put(None)

    def event_stream():
        started = time.perf_counter()
        first_text_recorded = False
        worker = Thread(target=process_chat, name="smartmart-chat-stream", daemon=True)
        worker.start()
        try:
            while True:
                event = event_queue.get()
                if event is None:
                    return
                if (
                    not first_text_recorded
                    and event.get("type") == "delta"
                    and event.get("text")
                ):
                    first_text_recorded = True
                    performance_metrics.record(
                        "chat.stream.first_text",
                        (time.perf_counter() - started) * 1000,
                    )
                encoded_event = json.dumps(
                    jsonable_encoder(event),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                yield f"data: {encoded_event}\n\n"
        finally:
            performance_metrics.record(
                "chat.stream.total",
                (time.perf_counter() - started) * 1000,
            )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/chat/recommendations/displayed")
def recommendation_displayed(
    payload: RecommendationDisplayedRequest,
    db: Session = Depends(get_db),
) -> dict:
    try:
        state = confirm_recommendation_displayed(
            db,
            str(payload.conversation_id),
            payload.product_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, **state}


# ---------------------------------------------------------------------------
# Image Search (standalone panel - giữ tương thích cũ)
# ---------------------------------------------------------------------------

# @app.post("/api/image-search")
# async def image_search(
#     file: UploadFile = File(...),
#     db: Session = Depends(get_db),
# ):
#     """Endpoint disabled as there is no FAISS index or product data source."""
#     return await _process_image_search(file, message=None, db=db, use_gemini=False)


@app.post("/api/chat/search-by-image")
async def chat_search_by_image(
    file: UploadFile = File(...),
    message: str | None = Form(default=None, max_length=1000),
    history: str | None = Form(default=None, max_length=32000),
    conversation_id: UUID | None = Form(default=None),
    session_key: UUID | None = Form(default=None),
    user_image: str | None = Form(default=None, max_length=32000),
    db: Session = Depends(get_db),
) -> dict:
    """Tìm sản phẩm từ ảnh và gợi ý văn bản tùy chọn."""
    content = await _read_limited_upload(file)
    question = message or "Tìm sản phẩm bằng ảnh."
    conversation_id, stored_history = load_conversation_history(
        db,
        conversation_id,
        _parse_image_history(history),
        question,
        session_key,
    )
    safe_image = (
        user_image
        if user_image
        and user_image.startswith("data:image/jpeg;base64,")
        and len(user_image) <= 24000
        else None
    )
    save_user_message(db, conversation_id, question, safe_image)
    response = _image_search_response(
        _process_image_content(content, db, message),
        db,
        message or "",
        stored_history,
    )
    response["recommendation_candidate"] = False
    response["intent_name"] = "image_search"
    response["conversation_id"] = conversation_id
    save_chat_turn(
        db,
        conversation_id,
        question,
        response,
    )
    return response


def _parse_image_history(history: str | None) -> list[dict[str, str]]:
    if not history:
        return []
    try:
        entries = json.loads(history)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Lịch sử hội thoại không hợp lệ.") from exc
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="Lịch sử hội thoại không hợp lệ.")
    messages = []
    for entry in entries[-12:]:
        role = entry.get("role") if isinstance(entry, dict) else None
        if (
            isinstance(role, str)
            and role in {"user", "assistant"}
            and isinstance(entry.get("content"), str)
        ):
            content = entry["content"].strip()
            if content:
                messages.append({"role": role, "content": content[:2000]})
    return messages


def _history_before_image_turn(
    history: list[dict[str, str]], question: str
) -> list[dict[str, str]]:
    if not history or history[-1]["role"] != "user":
        return history
    current_turn = question.strip() or "Tìm sản phẩm bằng ảnh."
    return history[:-1] if history[-1]["content"] == current_turn else history


def _image_search_fallback(products: list[dict]) -> str:
    lines = [
        "Mình đã đối chiếu ảnh với danh mục sản phẩm. Các kết quả dưới đây được sắp theo độ khớp; sản phẩm tương tự được ghi rõ:"
    ]
    for product in products[:5]:
        price = product.get("GiaBan")
        price_label = f"{price} đồng" if price is not None else "giá chưa có dữ liệu"
        stock = product.get("SoLuongTon")
        unit = product.get("DonViTinh") or "sản phẩm"
        reasons = product.get("match_reason")
        reason = " · ".join(reasons[:2]) if isinstance(reasons, list) else ""
        stock_label = (
            f"còn {stock} {unit}" if stock is not None and stock > 0 else
            "hết hàng" if stock == 0 else
            "tồn kho chưa có dữ liệu"
        )
        match_type = product.get("match_type")
        match_label = (
            "Khớp gần nhất"
            if match_type == "closest"
            else "Sản phẩm thay thế tương tự"
            if match_type == "substitute"
            else "Sản phẩm tương tự"
        )
        lines.append(
            f"- {match_label}: {product.get('TenSP', 'Sản phẩm')} ({product.get('DanhMuc', 'chưa rõ danh mục')}): "
            f"{price_label}, {stock_label}."
            + (f" Lý do được đề xuất: {reason}." if reason else "")
        )
    lines.append(
        "Thông tin thành phần và hướng dẫn bảo quản chưa có trong dữ liệu sản phẩm."
    )
    return "\n".join(lines)


def _image_search_response(
    result: dict,
    db: Session,
    question: str = "",
    history: list[dict[str, str]] | None = None,
) -> dict:
    response = _with_product_image_urls(result)
    products = response.get("products") or []
    if products:
        answer = _image_search_fallback(products)
        consultation_source = "catalog_visual_match"
        suggestions = [
            "Có thể chế biến món gì từ sản phẩm này?",
            "Có sản phẩm nào rẻ hơn không?",
            "Sản phẩm vừa tìm thấy còn hàng không?",
            "So sánh các sản phẩm vừa tìm thấy.",
        ]
    else:
        answer = "Hiện tại tôi chưa tìm thấy sản phẩm có hình ảnh đủ tương đồng trong siêu thị. Bạn có thể thử ảnh rõ hơn hoặc nhập tên sản phẩm để tôi tìm kiếm."
        consultation_source = "image_search"
        suggestions = []
    response["products"] = products
    response["answer"] = answer
    response["suggestions"] = suggestions
    response["consultation_source"] = consultation_source
    return {
        **response,
        "intent": "image_search",
        "domain": "shopping",
        "source": "image_embedding",
        "search_mode": "openclip_hybrid",
    }


async def _read_limited_upload(file: UploadFile) -> bytes:
    max_bytes = settings.max_image_size_mb * 1024 * 1024
    content = bytearray()
    while chunk := await file.read(min(64 * 1024, max_bytes + 1 - len(content))):
        content.extend(chunk)
        if len(content) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Ảnh vượt quá giới hạn {settings.max_image_size_mb}MB.",
            )
    return bytes(content)


def _image_sharpness(image: Image.Image) -> float:
    gray = np.asarray(
        image.convert("L").resize((224, 224), Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    laplacian = (
        4 * gray[1:-1, 1:-1]
        - gray[:-2, 1:-1]
        - gray[2:, 1:-1]
        - gray[1:-1, :-2]
        - gray[1:-1, 2:]
    )
    return float(np.var(laplacian))


def _process_image_content(
    content: bytes,
    db: Session,
    user_query: str | None = None,
) -> dict:
    """Kiểm tra ảnh tải lên rồi tìm sản phẩm tương tự trong SQL Server."""

    max_bytes = settings.max_image_size_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Ảnh vượt quá giới hạn {settings.max_image_size_mb}MB.",
        )
    if len(content) < 8:
        raise HTTPException(status_code=400, detail="File tải lên quá nhỏ, không phải ảnh hợp lệ.")

    try:
        with Image.open(BytesIO(content)) as image_probe:
            fmt = (image_probe.format or "").upper()
            width, height = image_probe.size
            if width < 32 or height < 32:
                raise HTTPException(
                    status_code=400,
                    detail="Ảnh quá nhỏ để nhận diện; hãy tải ảnh có kích thước tối thiểu 32×32 pixel.",
                )
            if width * height > 20_000_000:
                raise HTTPException(
                    status_code=413,
                    detail="Kích thước ảnh vượt quá giới hạn 20 megapixel.",
                )
            image_probe.verify()
        if fmt not in {"JPEG", "PNG", "WEBP"}:
            raise HTTPException(
                status_code=415,
                detail=f"Định dạng '{fmt or 'không xác định'}' không được hỗ trợ. Chỉ dùng JPG, PNG hoặc WebP.",
            )
        with Image.open(BytesIO(content)) as decoded:
            decoded.load()
            image = ImageOps.exif_transpose(decoded)
            image.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
            image = image.copy()
        if _image_sharpness(image) < 20:
            raise HTTPException(
                status_code=400,
                detail="Ảnh quá mờ để so sánh đáng tin cậy; hãy chụp lại rõ nét hơn.",
            )
    except HTTPException:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(
            status_code=400,
            detail="File ảnh bị lỗi hoặc không thể giải mã.",
        ) from exc

    try:
        started = time.perf_counter()
        result = VisualSearchEngine.search(
            db,
            image,
            user_query=user_query,
            limit=settings.image_search_top_k,
        )
        duration_ms = (time.perf_counter() - started) * 1000
        if result.get("search_id"):
            record_visual_search_event(
                search_id=result["search_id"],
                duration_ms=duration_ms,
                result_count=int(result.get("total_results") or 0),
                analysis_status=str(result.get("analysis_status") or "unknown"),
            )
        result["duration_ms"] = round(duration_ms, 2)
        return result
    except Exception as exc:
        logger.exception("Image similarity search failed")
        raise HTTPException(
            status_code=500,
            detail="Không thể so sánh hình ảnh lúc này. Vui lòng thử lại.",
        ) from exc


# ---------------------------------------------------------------------------
# Admin: Sync embeddings & rebuild FAISS index
# ---------------------------------------------------------------------------

@app.get("/api/admin/gemini/status")
def admin_gemini_status(
    _: None = Depends(require_admin_token),
) -> dict[str, object]:
    return {
        "model": settings.gemini_model,
        **gemini_api_manager.status(),
    }


@app.get("/api/chat/search-by-image/{search_id}")
def more_image_search_results(
    search_id: str,
    offset: int = Query(default=10, ge=0, le=1000),
    limit: int = Query(default=10, ge=1, le=10),
    db: Session = Depends(get_db),
) -> dict:
    page = get_search_result_page(db, search_id, offset, limit)
    if page is None:
        raise HTTPException(status_code=404, detail="Kết quả tìm kiếm đã hết hạn.")
    return _with_product_image_urls(page)


@app.post("/api/visual-search/feedback")
def visual_search_feedback(payload: VisualSearchFeedback) -> dict[str, bool]:
    helpful = True if payload.action == "helpful" else (
        False if payload.action == "not_helpful" else None
    )
    recorded = record_visual_search_feedback(
        payload.search_id,
        payload.product_id,
        helpful,
        payload.action,
    )
    if not recorded:
        raise HTTPException(status_code=404, detail="Không tìm thấy kết quả tìm kiếm.")
    return {"recorded": True}


@app.get("/api/admin/visual-search/status")
def admin_visual_search_status(
    _: None = Depends(require_admin_token),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    inventory = db.execute(text("""
        SELECT COUNT(*) AS total_products,
               SUM(CASE
                   WHEN NULLIF(LTRIM(RTRIM(sp.Anh)), '') IS NOT NULL
                     OR EXISTS (
                         SELECT 1 FROM dbo.SanPhamAnh spa
                         WHERE spa.MaSP = sp.MaSP
                           AND NULLIF(LTRIM(RTRIM(spa.DuongDanAnhDataset)), '') IS NOT NULL
                     )
                   THEN 1 ELSE 0
               END) AS products_with_images
        FROM dbo.SanPham sp
        WHERE sp.TrangThai = 1
    """)).mappings().one()
    return {
        "inventory": {
            "total_products": int(inventory["total_products"] or 0),
            "products_with_images": int(inventory["products_with_images"] or 0),
        },
        "index": VisualSearchEngine.status(),
        "metrics": visual_search_metrics(),
        "job": get_visual_index_job(),
        "gemini_vision_enabled": settings.visual_search_vision_enabled,
    }


@app.get("/api/admin/visual-search/errors")
def admin_visual_search_errors(
    _: None = Depends(require_admin_token),
) -> dict[str, object]:
    return {
        "errors": VisualSearchEngine.status()["errors"],
        "job": get_visual_index_job(),
    }


@app.post("/api/admin/visual-search/sync", status_code=202)
def admin_start_visual_search_sync(
    background_tasks: BackgroundTasks,
    _: None = Depends(require_admin_token),
) -> dict[str, object]:
    try:
        job = schedule_visual_index_job("sync")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    background_tasks.add_task(run_visual_index_job, str(job["id"]), "sync")
    return job


@app.post("/api/admin/visual-search/retry-failed", status_code=202)
def admin_retry_visual_search_failures(
    background_tasks: BackgroundTasks,
    _: None = Depends(require_admin_token),
) -> dict[str, object]:
    try:
        job = schedule_visual_index_job("retry_failed")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    background_tasks.add_task(run_visual_index_job, str(job["id"]), "retry_failed")
    return job


@app.post("/api/admin/sync-embeddings")
def admin_sync_embeddings(
    _: None = Depends(require_admin_token),
    db: Session = Depends(get_db),
):
    """Đồng bộ lại embedding ảnh từ SQL Server và rebuild FAISS index."""
    synced = sync_product_image_embeddings(db)
    total = FaissProductIndex._index.ntotal if FaissProductIndex._index else 0
    return {
        "synced": synced,
        "total_indexed": total,
        "message": f"Đã đồng bộ {synced} sản phẩm thay đổi ảnh. FAISS index hiện có {total} vectors.",
    }


@app.post("/api/admin/rebuild-index")
def admin_rebuild_index(
    _: None = Depends(require_admin_token),
    db: Session = Depends(get_db),
):
    """Xóa và build lại toàn bộ FAISS index từ SQL Server."""
    FaissProductIndex.invalidate()
    total = FaissProductIndex.build_from_db(db)
    return {
        "total_indexed": total,
        "message": f"Đã rebuild FAISS index với {total} vectors từ SQL Server.",
    }
