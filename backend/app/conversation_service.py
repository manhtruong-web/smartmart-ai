"""Persistence helpers for isolated SmartMart conversations."""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from .config import settings

logger = logging.getLogger(__name__)
MAX_HISTORY_MESSAGES = 24
EXTERNAL_PRODUCTS_CONTEXT_MARKER = "[EXTERNAL_PRODUCTS_CONTEXT]"


def _clean_history(history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    cleaned = []
    for item in (history or [])[-MAX_HISTORY_MESSAGES:]:
        role = item.get("role")
        content = item.get("content")
        if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
            cleaned.append({"role": role, "content": content[:5000]})
    return cleaned


def _summarize_history(history: list[dict[str, str]]) -> list[dict[str, str]]:
    if len(history) <= 12:
        return history

    older = history[:-10]
    recent = history[-10:]
    older_text = " ".join(
        f"{item.get('role', 'user')}: {item.get('content', '')}".strip()
        for item in older
        if isinstance(item, dict)
    )
    summary = older_text[:1800].strip()
    if not summary:
        return recent

    return [
        {
            "role": "assistant",
            "content": f"Tóm tắt ngữ cảnh trước đó: {summary}",
        },
        *recent,
    ]


def _insert_history(
    db: Session,
    conversation_id: UUID,
    history: list[dict[str, str]],
) -> None:
    for item in history:
        db.execute(
            text("""
                INSERT INTO dbo.AI_ChatMessage (ConversationId, Role, Content)
                VALUES (:conversation_id, :role, :content)
            """),
            {
                "conversation_id": str(conversation_id),
                "role": item["role"],
                "content": item["content"],
            },
        )


def _history_context(tool_result_json: str | None) -> str:
    if not tool_result_json:
        return ""
    try:
        result = json.loads(tool_result_json)
    except json.JSONDecodeError:
        logger.warning("Ignoring invalid conversation tool result JSON.")
        return ""
    recipes = result.get("recipes")
    if not isinstance(recipes, list) or not recipes:
        context_parts = []
        health_context = result.get("health_consultation")
        if isinstance(health_context, dict) and health_context.get("active") is True:
            # This private context is added only to model history; the user sees
            # the normal answer text stored in Content.
            context_parts.append(
                "\n[HEALTH_CONSULTATION_CONTEXT] "
                + json.dumps(health_context, ensure_ascii=False, default=str)
            )
        products = result.get("products")
        if isinstance(products, list):
            compact_products = []
            for product in products[:10]:
                if not isinstance(product, dict):
                    continue
                product_id = product.get("MaSP") or product.get("ProductID")
                name = product.get("TenSP") or product.get("ProductName")
                if product_id and name:
                    compact_products.append(
                        {
                            "product_id": product_id,
                            "name": str(name)[:200],
                            "category": str(product.get("DanhMuc") or product.get("Category") or "")[:100],
                        }
                    )
            if compact_products:
                context_parts.append(
                    "\n[CATALOG_PRODUCTS_CONTEXT] "
                    + json.dumps(compact_products, ensure_ascii=False, default=str)
                )
        references = result.get("reference_products")
        if isinstance(references, list):
            compact_references = []
            for product in references[:4]:
                if not isinstance(product, dict) or product.get("kind") != "external_product":
                    continue
                name = str(product.get("name") or "").strip()
                if not name:
                    continue
                compact_references.append({
                    key: product.get(key)
                    for key in (
                        "name", "brand", "price", "currency", "source_name", "source_url",
                        "ingredients", "nutrition", "kind",
                    )
                    if product.get(key) is not None
                })
            if compact_references:
                context_parts.append(
                    f"\n{EXTERNAL_PRODUCTS_CONTEXT_MARKER} "
                    + json.dumps(compact_references, ensure_ascii=False, default=str)
                )
        return "".join(context_parts)

    suggestions_only = result.get("recipe_suggestions_only") is True
    compact_recipes = []
    for recipe_index, recipe in enumerate(
        recipes[:8] if suggestions_only else recipes[:5], start=1
    ):
        if not isinstance(recipe, dict):
            continue
        if suggestions_only:
            compact_recipes.append(
                {
                    "number": recipe_index,
                    "name": str(recipe.get("RecipeName") or recipe.get("recipe_name") or "")[:200],
                    "description": str(recipe.get("Description") or recipe.get("description") or "")[:240],
                }
            )
            continue
        is_first_recipe = recipe_index == 1
        compact_recipes.append(
            {
                "number": recipe_index,
                "name": str(recipe.get("RecipeName") or "")[:200],
                "description": str(recipe.get("Description") or "")[:240],
                "servings": recipe.get("Servings"),
                "ingredients": [
                    {
                        "name": str(ingredient.get("IngredientName") or "")[:150],
                        "quantity": ingredient.get("Quantity"),
                        "unit": ingredient.get("Unit"),
                        "primary": ingredient.get("IsPrimary"),
                    }
                    for ingredient in recipe.get("Ingredients", [])[
                        :12 if is_first_recipe else 6
                    ]
                    if isinstance(ingredient, dict)
                ],
                "steps": [
                    {
                        "step": step.get("step_number"),
                        "instruction": str(step.get("instruction") or "")[
                            :240 if is_first_recipe else 140
                        ],
                        "duration_minutes": step.get("duration_minutes"),
                        "temperature_c": step.get("temperature_c"),
                    }
                    for step in recipe.get("Instructions", [])[
                        :10 if is_first_recipe else 3
                    ]
                    if isinstance(step, dict)
                ],
                "tips": str(recipe.get("Tips") or "")[:240],
                "safety_notes": str(recipe.get("SafetyNotes") or "")[:240],
            }
        )
    compact_catalog_products = []
    if suggestions_only:
        for product in result.get("catalog_context_products", [])[:10]:
            if not isinstance(product, dict):
                continue
            product_id = product.get("MaSP") or product.get("ProductID")
            name = product.get("TenSP") or product.get("ProductName")
            if product_id and name:
                compact_catalog_products.append(
                    {
                        "product_id": product_id,
                        "name": str(name)[:200],
                        "category": str(product.get("DanhMuc") or product.get("Category") or "")[:100],
                    }
                )
    catalog_context = (
        "\n[CATALOG_PRODUCTS_CONTEXT] "
        + json.dumps(compact_catalog_products, ensure_ascii=False, default=str)
        if compact_catalog_products
        else ""
    )
    return (
        catalog_context
        + "\n[COOKING_CONTEXT] "
        + json.dumps(compact_recipes, ensure_ascii=False, default=str)
    )


def load_recommendation_state(
    db: Session,
    conversation_id: str,
) -> dict[str, Any]:
    row = db.execute(
        text("""
            SELECT MetadataJson
            FROM dbo.AI_Conversation
            WHERE ConversationId = :conversation_id
              AND Status = N'active'
        """),
        {"conversation_id": conversation_id},
    ).mappings().first()
    if not row:
        return {"hasRecommended": False, "recommendedProductIds": []}

    try:
        metadata = json.loads(row["MetadataJson"] or "{}")
    except (TypeError, json.JSONDecodeError):
        logger.warning("Ignoring invalid conversation metadata JSON.")
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}

    product_ids = metadata.get("recommendedProductIds", [])
    if not isinstance(product_ids, list):
        product_ids = []
    return {
        "hasRecommended": metadata.get("hasRecommended") is True,
        "recommendedProductIds": list(
            dict.fromkeys(
                product_id
                for product_id in product_ids
                if isinstance(product_id, int)
                and not isinstance(product_id, bool)
                and product_id > 0
            )
        ),
    }


def confirm_recommendation_displayed(
    db: Session,
    conversation_id: str,
    product_ids: list[int],
) -> dict[str, Any]:
    if any(
        not isinstance(product_id, int)
        or isinstance(product_id, bool)
        or product_id <= 0
        for product_id in product_ids
    ):
        raise ValueError("Mã sản phẩm đã hiển thị không hợp lệ.")
    displayed_ids = list(
        dict.fromkeys(
            product_id
            for product_id in product_ids
            if isinstance(product_id, int)
            and not isinstance(product_id, bool)
            and product_id > 0
        )
    )
    if not displayed_ids:
        raise ValueError("Cần ít nhất một mã sản phẩm đã hiển thị.")

    conversation = db.execute(
        text("""
            SELECT MetadataJson
            FROM dbo.AI_Conversation WITH (UPDLOCK, ROWLOCK)
            WHERE ConversationId = :conversation_id
              AND Status = N'active'
        """),
        {"conversation_id": conversation_id},
    ).mappings().first()
    if not conversation:
        raise ValueError("Không tìm thấy cuộc trò chuyện đang hoạt động.")

    latest_message = db.execute(
        text("""
            SELECT TOP (1) ToolResultJson
            FROM dbo.AI_ChatMessage
            WHERE ConversationId = :conversation_id
              AND Role = N'assistant'
            ORDER BY CreatedAt DESC, MessageId DESC
        """),
        {"conversation_id": conversation_id},
    ).mappings().first()
    try:
        tool_result = json.loads(
            latest_message["ToolResultJson"] or "{}"
        ) if latest_message else {}
    except (TypeError, json.JSONDecodeError):
        logger.warning("Ignoring invalid latest conversation tool result JSON.")
        tool_result = {}

    products = (
        tool_result.get("products", [])
        if isinstance(tool_result, dict)
        else []
    )
    if not isinstance(products, list):
        products = []
    available_ids = {
        product.get("MaSP")
        for product in products
        if isinstance(product, dict)
        and isinstance(product.get("MaSP"), int)
        and not isinstance(product.get("MaSP"), bool)
    } if isinstance(tool_result, dict) else set()
    if (
        not isinstance(tool_result, dict)
        or tool_result.get("recommendation_candidate") is not True
        or not set(displayed_ids).issubset(available_ids)
    ):
        raise ValueError("Kết quả hội thoại không có đề xuất sản phẩm hợp lệ.")

    try:
        metadata = json.loads(conversation["MetadataJson"] or "{}")
    except (TypeError, json.JSONDecodeError):
        logger.warning("Replacing invalid conversation metadata JSON.")
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    existing_ids = metadata.get("recommendedProductIds", [])
    if not isinstance(existing_ids, list):
        existing_ids = []
    metadata["hasRecommended"] = True
    metadata["recommendedProductIds"] = list(
        dict.fromkeys(
            [
                *(
                    product_id
                    for product_id in existing_ids
                    if isinstance(product_id, int)
                    and not isinstance(product_id, bool)
                    and product_id > 0
                ),
                *displayed_ids,
            ]
        )
    )
    db.execute(
        text("""
            UPDATE dbo.AI_Conversation
            SET MetadataJson = :metadata
            WHERE ConversationId = :conversation_id
        """),
        {
            "conversation_id": conversation_id,
            "metadata": json.dumps(metadata, ensure_ascii=False),
        },
    )
    db.commit()
    return {
        "hasRecommended": True,
        "recommendedProductIds": metadata["recommendedProductIds"],
    }


def load_conversation_history(
    db: Session,
    conversation_id: UUID | None,
    fallback_history: list[dict[str, str]] | None,
    first_question: str,
    session_key: UUID | None = None,
) -> tuple[str, list[dict[str, str]]]:
    requested_id = conversation_id
    if requested_id is not None:
        existing = db.execute(
            text("""
                SELECT Status, SessionKey
                FROM dbo.AI_Conversation
                WHERE ConversationId = :conversation_id
            """),
            {"conversation_id": str(requested_id)},
        ).mappings().first()
        stored_session_key = existing.get("SessionKey") if existing else None
        session_matches = (
            session_key is None
            or stored_session_key is None
            or stored_session_key == str(session_key)
        )
        if existing and existing["Status"] == "active" and session_matches:
            if session_key is not None and stored_session_key is None:
                db.execute(
                    text("""
                        UPDATE dbo.AI_Conversation
                        SET SessionKey = :session_key
                        WHERE ConversationId = :conversation_id
                    """),
                    {
                        "conversation_id": str(requested_id),
                        "session_key": str(session_key),
                    },
                )
            rows = db.execute(
                text("""
                    SELECT TOP (:limit) Role, Content, ToolResultJson
                    FROM dbo.AI_ChatMessage
                    WHERE ConversationId = :conversation_id
                      AND Role IN (N'user', N'assistant')
                    ORDER BY CreatedAt DESC, MessageId DESC
                """),
                {
                    "conversation_id": str(requested_id),
                    "limit": MAX_HISTORY_MESSAGES,
                },
            ).mappings().all()
            stored_history = []
            for row in reversed(rows):
                content = str(row["Content"] or "")
                if row["Role"] == "assistant":
                    content += _history_context(row["ToolResultJson"])
                stored_history.append(
                    {"role": str(row["Role"]), "content": content}
                )
            if stored_history:
                return str(requested_id), _summarize_history(stored_history)
            history = _clean_history(fallback_history)
            if history:
                _insert_history(db, requested_id, history)
                db.commit()
            return str(requested_id), history

    new_id = uuid4()
    history = [] if requested_id is not None else _clean_history(fallback_history)
    db.execute(
        text("""
            INSERT INTO dbo.AI_Conversation
                (ConversationId, SessionKey, Title, Status)
            VALUES (:conversation_id, :session_key, :title, N'active')
        """),
        {
            "conversation_id": str(new_id),
            "session_key": str(session_key) if session_key is not None else None,
            "title": first_question.strip()[:300] or None,
        },
    )
    if history:
        _insert_history(db, new_id, history)
    db.commit()
    return str(new_id), _summarize_history(history)


def save_user_message(
    db: Session,
    conversation_id: str,
    question: str,
    user_image: str | None = None,
) -> None:
    db.execute(
        text("""
            INSERT INTO dbo.AI_ChatMessage
                (ConversationId, Role, Content, ToolResultJson)
            VALUES (:conversation_id, N'user', :content, :tool_result)
        """),
        {
            "conversation_id": conversation_id,
            "content": question,
            "tool_result": json.dumps(
                {"image": user_image} if user_image else {},
                ensure_ascii=False,
            ),
        },
    )
    db.execute(
        text("""
            UPDATE dbo.AI_Conversation
            SET LastMessageAt = SYSDATETIME()
            WHERE ConversationId = :conversation_id
        """),
        {"conversation_id": conversation_id},
    )
    db.commit()


def save_chat_turn(
    db: Session,
    conversation_id: str,
    question: str,
    response: dict[str, Any],
) -> None:
    # ToolResultJson is already NVARCHAR(MAX) on SQL Server and TEXT on SQLite.
    # Keep the complete response contract here so the same cards and actions can
    # be reconstructed after a reload.
    result_context = dict(response)
    db.execute(
        text("""
            INSERT INTO dbo.AI_ChatMessage
                (ConversationId, Role, Content, ToolResultJson, ModelName)
            VALUES
                (:conversation_id, N'assistant', :content, :tool_result, :model_name)
        """),
        {
            "conversation_id": conversation_id,
            "content": str(response.get("answer") or ""),
            "tool_result": json.dumps(
                result_context,
                ensure_ascii=False,
                default=str,
            ),
            "model_name": settings.gemini_model
            if response.get("source") == "gemini"
            else None,
        },
    )
    db.execute(
        text("""
            UPDATE dbo.AI_Conversation
            SET LastMessageAt = SYSDATETIME()
            WHERE ConversationId = :conversation_id
        """),
        {"conversation_id": conversation_id},
    )
    db.commit()


def create_conversation(
    db: Session,
    session_key: UUID,
    title: str | None = None,
) -> str:
    conversation_id = uuid4()
    db.execute(
        text("""
            INSERT INTO dbo.AI_Conversation
                (ConversationId, SessionKey, Title, Status)
            VALUES (:conversation_id, :session_key, :title, N'active')
        """),
        {
            "conversation_id": str(conversation_id),
            "session_key": str(session_key),
            "title": title.strip()[:300] if title and title.strip() else None,
        },
    )
    db.commit()
    return str(conversation_id)


def get_conversation(
    db: Session,
    conversation_id: UUID,
    session_key: UUID,
) -> dict[str, Any] | None:
    conversation = db.execute(
        text("""
            SELECT ConversationId, SessionKey, Title, StartedAt, LastMessageAt
            FROM dbo.AI_Conversation
            WHERE ConversationId = :conversation_id
              AND Status IN (N'active', N'closed', N'archived')
        """),
        {"conversation_id": str(conversation_id)},
    ).mappings().first()
    if not conversation:
        return None

    stored_session_key = conversation.get("SessionKey")
    if stored_session_key not in (None, str(session_key)):
        return None
    if stored_session_key is None:
        # Let a browser that already has the unguessable legacy conversation ID
        # claim its pre-session conversation once, without exposing it in lists.
        db.execute(
            text("""
                UPDATE dbo.AI_Conversation
                SET SessionKey = :session_key
                WHERE ConversationId = :conversation_id
                  AND SessionKey IS NULL
            """),
            {
                "conversation_id": str(conversation_id),
                "session_key": str(session_key),
            },
        )
        db.commit()

    rows = db.execute(
        text("""
            SELECT MessageId, Role, Content, ToolResultJson, CreatedAt
            FROM dbo.AI_ChatMessage
            WHERE ConversationId = :conversation_id
              AND Role IN (N'user', N'assistant')
            ORDER BY CreatedAt, MessageId
        """),
        {"conversation_id": str(conversation_id)},
    ).mappings().all()

    messages = []
    for row in rows:
        try:
            payload = json.loads(row["ToolResultJson"] or "{}")
        except (TypeError, json.JSONDecodeError):
            logger.warning("Ignoring invalid saved chat message JSON.")
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        message = {
            "message_id": int(row["MessageId"]),
            "conversation_id": str(conversation_id),
            "role": str(row["Role"]),
            "content": str(row["Content"] or ""),
            "created_at": row["CreatedAt"],
        }
        if row["Role"] == "assistant":
            # New messages store the complete API response. Older rows contain
            # only their former subset of structured fields; keep them readable.
            response = dict(payload)
            response.setdefault("answer", message["content"])
            message["response"] = response
        elif isinstance(payload.get("image"), str):
            message["image"] = payload["image"]
        messages.append(message)

    return {
        "conversation_id": str(conversation_id),
        "title": str(conversation["Title"] or "Cuộc trò chuyện mới"),
        "started_at": conversation["StartedAt"],
        "last_message_at": conversation["LastMessageAt"],
        "messages": messages,
    }
