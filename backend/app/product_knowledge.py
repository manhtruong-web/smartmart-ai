"""Load verified and advisory product data without conflating their trust levels."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session


logger = logging.getLogger(__name__)

_SCALAR_FIELDS = {
    "detailed_description": "MoTaChiTiet",
    "ingredients": "ThanhPhan",
    "flavor": "HuongVi",
    "uses": "CongDung",
    "target_users": "DoiTuongSuDung",
    "usage_instructions": "HuongDanSuDung",
    "storage_instructions": "CachBaoQuan",
    "packaging": "QuyCachDongGoi",
    "origin": "NguonGoc",
    "shelf_life_information": "ThongTinHanSuDung",
}
_FULL_VERIFICATION_REQUIRED_FIELDS = frozenset(_SCALAR_FIELDS)
_OPTIONAL_PRODUCT_IDENTITY_FIELDS = frozenset({"product_name", "brand"})
_FIELD_EVIDENCE_SOURCE_TYPES = {
    "official_manufacturer",
    "official_government",
    "official_regulator",
    "product_label",
    "reputable_retailer",
    "trusted_retailer",
    "trusted_public_procurement",
}

_PROJECT_PRODUCT_KNOWLEDGE_PATH = (
    Path(__file__).resolve().parents[1]
    / "knowledge"
    / "products_knowledge.json"
)
_PROJECT_PRODUCT_KNOWLEDGE_DRAFTS_PATH = (
    Path(__file__).resolve().parents[1]
    / "knowledge"
    / "product_knowledge_drafts.json"
)
_PROJECT_PRODUCT_KNOWLEDGE_AI_REVIEW_PATH = (
    Path(__file__).resolve().parents[1]
    / "knowledge"
    / "product_knowledge_ai_review-20261201.json"
)
_SUPPORTED_VERIFICATION_STATUSES = {
    "verified": "verified",
    "partially_verified": "partially_verified",
    "verified_partial": "partially_verified",
}
_VERIFIED_FIELD_ALIASES = {
    "product_name": "product_name",
    "ten_san_pham": "product_name",
    "brand": "brand",
    "thuong_hieu": "brand",
    "product_identity": "product_identity",
    "mo_ta_chi_tiet": "detailed_description",
    "detailed_description": "detailed_description",
    "thanh_phan": "ingredients",
    "ingredients": "ingredients",
    "huong_vi": "flavor",
    "flavor": "flavor",
    "cong_dung": "uses",
    "uses": "uses",
    "doi_tuong_su_dung": "target_users",
    "target_users": "target_users",
    "huong_dan_su_dung": "usage_instructions",
    "usage_instructions": "usage_instructions",
    "cach_bao_quan": "storage_instructions",
    "storage_instructions": "storage_instructions",
    "quy_cach_dong_goi": "packaging",
    "packaging": "packaging",
    "nguon_goc": "origin",
    "origin": "origin",
    "thong_tin_han_su_dung": "shelf_life_information",
    "shelf_life_information": "shelf_life_information",
}
_NUTRITION_KEY_ALIASES = {
    "energy": "nang_luong",
    "calories": "nang_luong",
    "calorie": "nang_luong",
    "calo": "nang_luong",
    "nangluong": "nang_luong",
    "protein": "chat_dam",
    "chatdam": "chat_dam",
    "fat": "chat_beo",
    "chatbeo": "chat_beo",
    "sugar": "duong_tong_so",
    "sugars": "duong_tong_so",
    "duong": "duong_tong_so",
    "duongtongso": "duong_tong_so",
    "calcium": "canxi",
    "phosphorus": "phospho",
    "selenium": "selen",
    "sodium": "natri",
    "sat": "iron",
    "photpho": "phospho",
    "vitamina": "vitamin_a",
}
_PRODUCT_KNOWLEDGE_STOPWORDS = {
    "thanh", "phan", "cua", "mo", "ta", "chi", "tiet", "thong", "tin",
    "dinh", "duong", "huong", "vi", "cong", "dung", "doi", "tuong", "su", "bao",
    "quan", "han", "la", "gi", "ve", "cho", "toi", "biet", "san", "pham",
    "loai", "nao", "bao", "lau", "the", "nhiu", "nhieu", "co", "hay", "vay",
    "khong", "khong", "nhu", "ai", "lam", "giup", "minh", "nhung", "xin", "hoi", "xem", "kiem", "tra",
    "cach", "quy", "dong", "goi", "tich", "va", "phu", "hop", "voi", "da", "xac", "duoc", "mot", "ngay",
    "quay", "lai", "tro",
}
_PRODUCT_KNOWLEDGE_CACHE_LOCK = threading.RLock()
_PRODUCT_KNOWLEDGE_CACHE: dict[
    Path, tuple[tuple[int, int], tuple[dict[str, Any], ...]]
] = {}


class ProductKnowledgeLoadError(RuntimeError):
    """The official product knowledge file could not be loaded safely."""


def _normalize_knowledge_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value.casefold())
    without_marks = "".join(
        character
        for character in decomposed
        if unicodedata.category(character) != "Mn"
    ).replace("đ", "d")
    normalized = re.sub(r"[^a-z0-9]+", " ", without_marks).strip()

    def normalize_litres(match: re.Match[str]) -> str:
        try:
            millilitres = int(round(float(match.group(1).replace(",", ".")) * 1000))
        except (ValueError, OverflowError):
            return match.group(0).replace(" ", "")
        return f"{millilitres}ml"

    normalized = re.sub(
        r"\b(\d+(?:[.,]\d+)?)\s*(?:l|lit|liter|litre|litro)\b",
        normalize_litres,
        normalized,
    )
    return re.sub(r"\b(\d+)\s+ml\b", r"\1ml", normalized)


def _draft_document_policy(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    policy = data.get("verification_policy")
    return isinstance(policy, str) and (
        "approved_fields" in policy.casefold()
        or "approved fields" in policy.casefold()
        or "editorial draft" in policy.casefold()
        or "draft" in policy.casefold()
    )


def load_official_product_knowledge(
    path: Path | str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Load the primary file and its field-approved drafts by matching product ID.

    Only draft fields present in ``approved_fields`` can contribute to
    ``verified_fields``. Raw draft and AI-review records are attached separately
    for advisory use and never affect verification. Passing a path loads that
    file alone, keeping fixture and admin tooling behavior deterministic.
    """
    use_both_files = path is None
    source_path = Path(path) if path is not None else _PROJECT_PRODUCT_KNOWLEDGE_PATH
    source_path = source_path.resolve()
    try:
        stat = source_path.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError as exc:
        logger.error(
            "[PRODUCT_KNOWLEDGE] source_file=%s load_success=false error=%s",
            source_path.name,
            type(exc).__name__,
        )
        raise ProductKnowledgeLoadError(
            f"Could not stat official product knowledge file: {source_path.name}"
        ) from exc

    with _PRODUCT_KNOWLEDGE_CACHE_LOCK:
        cached = _PRODUCT_KNOWLEDGE_CACHE.get(source_path)
        if cached is not None and cached[0] == signature:
            loaded = cached[1]
        else:
            loaded = ()

    if not loaded:
        try:
            raw_data = source_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw_data)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            logger.error(
                "[PRODUCT_KNOWLEDGE] source_file=%s load_success=false error=%s",
                source_path.name,
                type(exc).__name__,
            )
            raise ProductKnowledgeLoadError(
                f"Could not read product knowledge file: {source_path.name}"
            ) from exc

        if isinstance(data, list):
            records = data
        elif isinstance(data, dict) and isinstance(data.get("products"), list):
            records = data["products"]
        else:
            logger.error(
                "[PRODUCT_KNOWLEDGE] source_file=%s load_success=false rejection=invalid_root",
                source_path.name,
            )
            raise ProductKnowledgeLoadError(
                "Official product knowledge must be a list or an object with a products list."
            )

        products: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        source_kind = (
            "draft"
            if source_path == _PROJECT_PRODUCT_KNOWLEDGE_DRAFTS_PATH.resolve()
            or _draft_document_policy(data)
            else "primary"
        )
        for index, record in enumerate(records):
            product_id = record.get("ma_san_pham") if isinstance(record, dict) else None
            if (
                not isinstance(record, dict)
                or not isinstance(product_id, int)
                or isinstance(product_id, bool)
                or product_id <= 0
                or not isinstance(record.get("ten_san_pham") or record.get("ten_goc"), str)
                or not (record.get("ten_san_pham") or record.get("ten_goc") or "").strip()
            ):
                logger.error(
                    "[PRODUCT_KNOWLEDGE] source_file=%s load_success=false rejection=invalid_product index=%s",
                    source_path.name,
                    index,
                )
                raise ProductKnowledgeLoadError(
                    f"Invalid product knowledge record at index {index}."
                )
            if product_id in seen_ids:
                logger.error(
                    "[PRODUCT_KNOWLEDGE] source_file=%s load_success=false rejection=duplicate_id product_id=%s",
                    source_path.name,
                    product_id,
                )
                raise ProductKnowledgeLoadError(
                    f"Duplicate product ID: {product_id}."
                )
            seen_ids.add(product_id)
            normalized_record = dict(record)
            normalized_record["_knowledge_source_file"] = source_path.name
            normalized_record["_knowledge_source_kind"] = source_kind
            products.append(normalized_record)

        loaded = tuple(products)
        with _PRODUCT_KNOWLEDGE_CACHE_LOCK:
            _PRODUCT_KNOWLEDGE_CACHE[source_path] = (signature, loaded)
        logger.info(
            "[PRODUCT_KNOWLEDGE] source_file=%s load_success=true total_products=%s",
            source_path.name,
            len(loaded),
        )

    if not use_both_files:
        return loaded

    drafts = load_official_product_knowledge(_PROJECT_PRODUCT_KNOWLEDGE_DRAFTS_PATH)
    drafts_by_id = {draft["ma_san_pham"]: draft for draft in drafts}
    try:
        ai_reviews = load_official_product_knowledge(
            _PROJECT_PRODUCT_KNOWLEDGE_AI_REVIEW_PATH
        )
    except ProductKnowledgeLoadError:
        logger.warning(
            "[PRODUCT_KNOWLEDGE] advisory_source_unavailable source_file=%s",
            _PROJECT_PRODUCT_KNOWLEDGE_AI_REVIEW_PATH.name,
        )
        ai_reviews = ()
    reviews_by_id = {review["ma_san_pham"]: review for review in ai_reviews}
    combined: list[dict[str, Any]] = []
    for record in loaded:
        draft = drafts_by_id.get(record["ma_san_pham"])
        review = reviews_by_id.get(record["ma_san_pham"])
        merged = dict(record)
        if draft is not None:
            merged["_advisory_draft_record"] = draft
            merged["_advisory_draft_identity_match"] = _same_product_name(
                record.get("ten_san_pham") or record.get("ten_goc"),
                draft.get("ten_san_pham") or draft.get("ten_goc"),
            )
        if review is not None:
            merged["_ai_review_record"] = review
            merged["_ai_review_identity_match"] = _same_product_name(
                record.get("ten_san_pham") or record.get("ten_goc"),
                review.get("ten_san_pham") or review.get("ten_goc"),
            )
        if draft is not None and merged.get("_advisory_draft_identity_match"):
            approved = draft.get("approved_fields")
            if isinstance(approved, (dict, list)):
                merged["_approved_draft_fields"] = approved
            merged["_draft_record"] = draft
            if record.get("trang_thai_xac_minh") in (None, "unverified") and draft.get(
                "trang_thai_xac_minh"
            ) in {"verified", "verified_partial", "partially_verified"}:
                merged["trang_thai_xac_minh"] = draft["trang_thai_xac_minh"]
            merged["_draft_source_file"] = draft.get("_knowledge_source_file")
        combined.append(merged)
    logger.info(
        "[PRODUCT_KNOWLEDGE] combined_sources=%s primary_products=%s matched_drafts=%s",
        "primary+approved_drafts+ai_review_advisory",
        len(combined),
        sum("_advisory_draft_identity_match" in record and record["_advisory_draft_identity_match"] for record in combined),
    )
    return tuple(combined)


def _canonical_verified_field(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw_parts = value.strip().casefold().split(".")
    if len(raw_parts) > 1:
        parts = [_normalize_knowledge_text(part).replace(" ", "_") for part in raw_parts]
        if parts[0] in {"nutrition", "thong_tin_dinh_duong"}:
            if len(parts) == 2 and parts[1] in {"", "*", "all"}:
                return "nutrition.*"
            key = "_".join(parts[1:])
            compact_key = key.replace("_", "")
            return "nutrition." + _NUTRITION_KEY_ALIASES.get(
                compact_key,
                _NUTRITION_KEY_ALIASES.get(key, key),
            )
        if parts[0] in {"category_attributes", "thuoc_tinh_danh_muc"}:
            return "category_attributes." + "_".join(parts[1:])
    normalized = _normalize_knowledge_text(value).replace(" ", "_")
    if normalized in _VERIFIED_FIELD_ALIASES:
        return _VERIFIED_FIELD_ALIASES[normalized]
    parts = normalized.split("_")
    if parts[0] in {"nutrition", "thong_tin_dinh_duong"} and len(parts) > 1:
        key = "_".join(parts[1:])
        compact_key = key.replace("_", "")
        return "nutrition." + _NUTRITION_KEY_ALIASES.get(
            compact_key,
            _NUTRITION_KEY_ALIASES.get(key, key),
        )
    if parts[0] in {"category_attributes", "thuoc_tinh_danh_muc"} and len(parts) > 1:
        return "category_attributes." + "_".join(parts[1:])
    if normalized in {"gia_tri_dinh_duong", "thong_tin_dinh_duong", "nutrition"}:
        return "nutrition.*"
    if normalized in {"dac_diem_noi_bat", "highlights"}:
        return "category_attributes.highlights"
    if normalized in {"dung_tich", "volume"}:
        return "category_attributes.volume"
    return None


def _verification_metadata(record: dict[str, Any]) -> tuple[str, set[str], dict[str, Any]]:
    details = record.get("thong_tin_chi_tiet")
    containers = [record]
    if isinstance(details, dict):
        containers.append(details)
    for key in ("verification", "verification_metadata", "metadata"):
        value = record.get(key)
        if isinstance(value, dict):
            containers.append(value)
    if isinstance(details, dict):
        for key in ("verification", "verification_metadata"):
            value = details.get(key)
            if isinstance(value, dict):
                containers.append(value)

    raw_status: Any = record.get("trang_thai_xac_minh")
    if isinstance(details, dict):
        raw_status = raw_status or details.get("trang_thai_xac_minh")
    if not isinstance(raw_status, str):
        raw_status = next(
            (
                container.get("status") or container.get("trang_thai_xac_minh")
                for container in containers[1:]
                if isinstance(container.get("status") or container.get("trang_thai_xac_minh"), str)
            ),
            "unverified",
        )
    normalized_status = _normalize_knowledge_text(str(raw_status)).replace(" ", "_")
    status = _SUPPORTED_VERIFICATION_STATUSES.get(normalized_status, "unverified")

    verified_fields: set[str] = set()
    for container in containers:
        if record.get("_knowledge_source_kind") == "draft":
            field_maps = [container.get("approved_fields")] if container is record else []
        else:
            field_maps = [container.get("verified_fields")]
            if container is record:
                field_maps.append(record.get("_approved_draft_fields"))
        for raw_fields in field_maps:
            if isinstance(raw_fields, list):
                verified_fields.update(
                    field
                    for field in (_canonical_verified_field(item) for item in raw_fields)
                    if field
                )
            elif isinstance(raw_fields, dict):
                verified_fields.update(
                    canonical
                    for raw_name, value in raw_fields.items()
                    for canonical in [_canonical_verified_field(raw_name)]
                    if canonical and value is not False and value is not None
                )
    return status, verified_fields, {str(id(container)): container for container in containers}


def _metadata_containers(record: dict[str, Any]) -> list[dict[str, Any]]:
    details = record.get("thong_tin_chi_tiet")
    containers = [record]
    if isinstance(details, dict):
        containers.append(details)
    for key in ("verification", "verification_metadata", "metadata"):
        value = record.get(key)
        if isinstance(value, dict):
            containers.append(value)
    if isinstance(details, dict):
        for key in ("verification", "verification_metadata"):
            value = details.get(key)
            if isinstance(value, dict):
                containers.append(value)
    return containers


def _normalized_json_source(
    source: Any,
    *,
    field: str,
) -> dict[str, str] | None:
    if not isinstance(source, dict):
        return None
    source_name = (
        source.get("source_name")
        or source.get("ten_nguon")
        or source.get("name")
    )
    reference = (
        source.get("reference")
        or source.get("tham_chieu")
        or source.get("url")
        or source.get("citation")
    )
    if not isinstance(source_name, str) or not source_name.strip():
        return None
    if not isinstance(reference, str) or not reference.strip():
        return None
    if _canonical_verified_field(source.get("field")) != field:
        return None
    verification_status = _normalize_knowledge_text(
        str(source.get("verification_status") or "")
    ).replace(" ", "_")
    if verification_status != "verified":
        return None
    if source.get("loai_nguon") not in _FIELD_EVIDENCE_SOURCE_TYPES:
        return None
    if not reference.strip().startswith("https://"):
        return None
    normalized = {
        "source_name": source_name.strip()[:160],
        "reference": reference.strip()[:500],
    }
    for key in ("field", "verification_status", "loai_nguon", "source_file"):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            normalized[key] = value.strip()[:160]
    return normalized


def _explicit_field_entry(
    record: dict[str, Any],
    field: str,
) -> tuple[bool, Any, dict[str, str] | None]:
    for container in _metadata_containers(record):
        if record.get("_knowledge_source_kind") == "draft":
            field_maps = (
                [("approved_fields", container.get("approved_fields"))]
                if container is record
                else []
            )
        else:
            field_maps = [("verified_fields", container.get("verified_fields"))]
            if container is record:
                field_maps.append(("approved_fields", record.get("_approved_draft_fields")))
        for _map_name, raw_fields in field_maps:
            if not isinstance(raw_fields, dict):
                continue
            for raw_name, entry in raw_fields.items():
                if _canonical_verified_field(raw_name) != field:
                    continue
                if not isinstance(entry, dict) or "value" not in entry:
                    return False, None, None
                verification_status = _normalize_knowledge_text(
                    str(entry.get("verification_status") or "")
                ).replace(" ", "_")
                if verification_status != "verified":
                    return False, None, None
                source = _normalized_json_source(
                    entry.get("source") or entry.get("nguon") or entry,
                    field=field,
                )
                if source is not None and not source.get("source_file"):
                    source["source_file"] = (
                        record.get("_draft_source_file")
                        if raw_fields is record.get("_approved_draft_fields")
                        else record.get("_knowledge_source_file")
                    ) or _PROJECT_PRODUCT_KNOWLEDGE_PATH.name
                return True, entry.get("value"), source
    return False, None, None


def _usable_json_fact(value: Any) -> bool:
    if isinstance(value, str):
        normalized = _normalize_knowledge_text(value)
        return bool(normalized) and not normalized.startswith(
            ("chua co du lieu xac minh", "chua xac minh")
        )
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, (int, bool))


def _record_field_candidates(record: dict[str, Any]) -> dict[str, list[Any]]:
    details = record.get("thong_tin_chi_tiet")
    details = details if isinstance(details, dict) else {}
    category = details.get("thuoc_tinh_danh_muc")
    category = category if isinstance(category, dict) else {}
    candidates: dict[str, list[Any]] = {}

    def add(field: str, *values: Any) -> None:
        present = [value for value in values if _usable_json_fact(value)]
        if present:
            candidates.setdefault(field, []).extend(present)

    scalar_json_keys = {
        "detailed_description": ("mo_ta_chi_tiet",),
        "ingredients": ("thanh_phan",),
        "flavor": ("huong_vi",),
        "uses": ("cong_dung",),
        "target_users": ("doi_tuong_su_dung",),
        "usage_instructions": ("huong_dan_su_dung",),
        "storage_instructions": ("cach_bao_quan",),
        "packaging": ("quy_cach_dong_goi",),
        "origin": ("nguon_goc",),
        "shelf_life_information": ("thong_tin_han_su_dung",),
    }
    add("product_name", record.get("ten_san_pham"), record.get("ten_goc"))
    add("brand", record.get("thuong_hieu"), record.get("thuong_hieu_catalog"))
    for field, keys in scalar_json_keys.items():
        values = [record.get(key) for key in keys]
        values.extend(details.get(key) for key in keys)
        category_alias = {
            "ingredients": "ingredients",
            "flavor": "flavor",
            "uses": "uses",
            "target_users": "target_users",
            "storage_instructions": "storage_instructions",
            "packaging": "volume_and_packaging",
        }.get(field)
        if category_alias:
            values.append(category.get(category_alias))
        add(field, *values)

    nutrition_values: list[dict[str, Any]] = []
    for source in (record.get("thong_tin_dinh_duong"), details.get("thong_tin_dinh_duong"), category.get("nutrition")):
        if isinstance(source, dict):
            nutrition_values.append(source)
    nutrition_keys = {key for source in nutrition_values for key in source if isinstance(key, str)}
    for key in nutrition_keys:
        normalized_key = _normalize_knowledge_text(key).replace(" ", "_")
        compact_key = normalized_key.replace("_", "")
        canonical_key = _NUTRITION_KEY_ALIASES.get(
            compact_key,
            _NUTRITION_KEY_ALIASES.get(normalized_key, normalized_key),
        )
        field = "nutrition." + canonical_key
        add(field, *(source.get(key) for source in nutrition_values if key in source))

    attributes = category.get("attributes")
    if isinstance(attributes, dict):
        for key, value in attributes.items():
            if isinstance(key, str):
                field = "category_attributes." + _normalize_knowledge_text(key).replace(" ", "_")
                add(field, value)
    draft_record = record.get("_draft_record")
    if isinstance(draft_record, dict):
        for field, draft_candidates in _record_field_candidates(draft_record).items():
            candidates.setdefault(field, []).extend(draft_candidates)
    return candidates


_ADVISORY_FIELD_ALIASES = {
    "product_name": "product_name",
    "ten_san_pham": "product_name",
    "brand": "brand",
    "thuong_hieu": "brand",
    "thuong_hieu_catalog": "brand",
    "manufacturer": "manufacturer",
    "nha_san_xuat": "manufacturer",
    "weight_volume": "category_attributes.volume",
    "dung_tich": "category_attributes.volume",
    "packaging": "packaging",
    "selling_price": "selling_price",
    "gia_ban": "selling_price",
    "unit": "unit",
    "don_vi_tinh": "unit",
    "description": "detailed_description",
    "mo_ta": "detailed_description",
    "mo_ta_chi_tiet": "detailed_description",
    "flavor": "flavor",
    "huong_vi": "flavor",
    "uses": "uses",
    "cong_dung": "uses",
    "target_users": "target_users",
    "doi_tuong_su_dung": "target_users",
    "usage_instructions": "usage_instructions",
    "huong_dan_su_dung": "usage_instructions",
    "storage_instructions": "storage_instructions",
    "cach_bao_quan": "storage_instructions",
    "nutrition": "nutrition",
    "thong_tin_dinh_duong": "nutrition",
    "energy_calories": "nutrition.nang_luong",
    "shelf_life": "shelf_life_information",
    "han_su_dung": "shelf_life_information",
    "thong_tin_han_su_dung": "shelf_life_information",
    "origin": "origin",
    "nguon_goc": "origin",
    "barcode": "barcode",
    "category": "category",
    "danh_muc": "category",
}
_ADVISORY_IGNORED_KEYS = {
    "approved_fields",
    "accessed_on",
    "confidence",
    "chatbot_usable",
    "doi_chieu_ten_san_pham",
    "evidence_excerpt",
    "field",
    "fields",
    "hinh_anh",
    "image",
    "inference_basis",
    "label",
    "metadata",
    "ma_san_pham",
    "name",
    "product_id",
    "rationale",
    "reference",
    "rejection_reasons",
    "source",
    "source_file",
    "source_name",
    "source_type",
    "source_url",
    "sources",
    "status",
    "ten_goc",
    "ten_san_pham",
    "trang_thai_xac_minh",
    "thuong_hieu",
    "thuong_hieu_catalog",
    "url",
    "so_luong",
    "so_luong_ton",
    "so_luong_ton_kho",
    "stock",
    "ton_kho",
    "inventory",
    "verification",
    "verification_checklist",
    "verification_metadata",
    "verified_fields",
}


def _advisory_field_name(value: str, *, parent: str | None = None) -> str:
    normalized = _normalize_knowledge_text(value).replace(" ", "_")
    if parent == "nutrition":
        canonical = _canonical_verified_field(f"nutrition.{normalized}")
        return canonical or f"nutrition.{normalized}"
    if normalized in _ADVISORY_FIELD_ALIASES:
        return _ADVISORY_FIELD_ALIASES[normalized]
    canonical = _canonical_verified_field(normalized)
    if canonical:
        return canonical
    if parent:
        return f"{parent}.{normalized}"
    return f"other.{normalized}"


def _advisory_scalar(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return _usable_json_fact(value)


def _normalized_advisory_value(value: Any) -> str:
    return re.sub(r"\s+", "", _normalize_knowledge_text(str(value)))


def _append_advisory_value(
    fields: dict[str, list[dict[str, Any]]],
    field: str,
    value: Any,
    *,
    source_file: str,
    source_kind: str,
    field_status: str,
    identity_match: bool,
    value_kind: str,
    confidence: Any = None,
    source_metadata: Any = None,
) -> None:
    if isinstance(value, list) and all(_advisory_scalar(item) for item in value):
        value = "; ".join(str(item) for item in value)
    if not _advisory_scalar(value):
        return
    if isinstance(value, str):
        value = value.strip()[:2000]
    candidate = {
        "value": value,
        "source_file": source_file,
        "source_kind": source_kind,
        "field_status": field_status,
        "identity_match": identity_match,
        "value_kind": value_kind,
        "confidence": confidence,
        "source_metadata": source_metadata,
    }
    values = fields.setdefault(field, [])
    if not any(
        existing["value"] == value
        and existing["source_file"] == source_file
        and existing["field_status"] == field_status
        and existing["value_kind"] == value_kind
        for existing in values
    ):
        values.append(candidate)


def _approved_draft_values(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    approved = record.get("approved_fields")
    if not isinstance(approved, dict):
        return {}
    values: dict[str, dict[str, Any]] = {}
    for raw_field, entry in approved.items():
        if not isinstance(raw_field, str):
            continue
        field = _advisory_field_name(raw_field)
        value = entry.get("value") if isinstance(entry, dict) else entry
        if _advisory_scalar(value):
            values.setdefault(field, {})[_normalized_advisory_value(value)] = entry
    return values


def _append_generic_advisory_fields(
    fields: dict[str, list[dict[str, Any]]],
    record: dict[str, Any],
    *,
    source_file: str,
    source_kind: str,
    field_status: str,
    identity_match: bool,
) -> None:
    known_detail_keys = {
        "cach_bao_quan",
        "cong_dung",
        "doi_tuong_su_dung",
        "huong_dan_su_dung",
        "huong_vi",
        "mo_ta_chi_tiet",
        "nguon_goc",
        "quy_cach_dong_goi",
        "thanh_phan",
        "thong_tin_dinh_duong",
        "thong_tin_han_su_dung",
        "thuoc_tinh_danh_muc",
    }

    def visit(values: dict[str, Any], parent: str | None = None) -> None:
        for key, value in values.items():
            if not isinstance(key, str):
                continue
            normalized = _normalize_knowledge_text(key).replace(" ", "_")
            if key.startswith("_") or normalized in _ADVISORY_IGNORED_KEYS:
                continue
            if parent is None and normalized == "thong_tin_chi_tiet" and isinstance(value, dict):
                visit(value)
                continue
            if normalized in {"attributes", "thuoc_tinh_danh_muc"} and isinstance(value, dict):
                visit(value, "category_attributes")
                continue
            if parent is None and normalized in known_detail_keys:
                continue
            if parent is None and normalized in {
                "thong_tin_dinh_duong",
            }:
                continue
            if isinstance(value, dict):
                nested_parent = _advisory_field_name(key, parent=parent)
                visit(value, nested_parent)
                continue
            if isinstance(value, list):
                continue
            field = _advisory_field_name(key, parent=parent)
            _append_advisory_value(
                fields,
                field,
                value,
                source_file=source_file,
                source_kind=source_kind,
                field_status=field_status,
                identity_match=identity_match,
                value_kind="raw_value",
            )

    visit(record)


def _advisory_product_fields(
    record: dict[str, Any],
    verified_fields: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    sources: list[tuple[dict[str, Any], str, str, bool]] = []
    primary = {
        key: value
        for key, value in record.items()
        if key not in {
            "_draft_record",
            "_approved_draft_fields",
            "_advisory_draft_record",
            "_ai_review_record",
            "_advisory_draft_identity_match",
            "_ai_review_identity_match",
        }
    }
    sources.append((
        primary,
        str(record.get("_knowledge_source_file") or _PROJECT_PRODUCT_KNOWLEDGE_PATH.name),
        str(record.get("_knowledge_source_kind") or "primary"),
        True,
    ))
    draft = record.get("_advisory_draft_record") or record.get("_draft_record")
    if isinstance(draft, dict):
        sources.append((
            draft,
            str(draft.get("_knowledge_source_file") or _PROJECT_PRODUCT_KNOWLEDGE_DRAFTS_PATH.name),
            "draft",
            bool(record.get("_advisory_draft_identity_match", True)),
        ))

    fields: dict[str, list[dict[str, Any]]] = {}
    verified_values: dict[str, set[str]] = {}
    for field, raw_entry in verified_fields.items():
        entries = raw_entry.items() if field in {"nutrition", "category_attributes"} and isinstance(raw_entry, dict) else [(None, raw_entry)]
        for subfield, entry in entries:
            if isinstance(entry, dict) and entry.get("value") not in (None, ""):
                canonical = f"{field}.{subfield}" if subfield is not None else field
                verified_values.setdefault(canonical, set()).add(
                    _normalized_advisory_value(entry["value"])
                )

    for source_record, source_file, source_kind, identity_match in sources:
        clean_record = {
            key: value
            for key, value in source_record.items()
            if key not in {
                "_draft_record",
                "_approved_draft_fields",
                "_advisory_draft_record",
                "_ai_review_record",
                "_advisory_draft_identity_match",
                "_ai_review_identity_match",
            }
        }
        candidates = _record_field_candidates(clean_record)
        approved_values = _approved_draft_values(source_record) if source_kind == "draft" else {}
        for field, values in candidates.items():
            for value in values:
                is_verified = _normalized_advisory_value(value) in verified_values.get(field, set())
                approved_entry = approved_values.get(field, {}).get(
                    _normalized_advisory_value(value)
                )
                field_status = (
                    "VERIFIED"
                    if source_kind == "primary" and is_verified
                    else "APPROVED"
                    if approved_entry is not None
                    else "NEEDS_REVIEW"
                )
                _append_advisory_value(
                    fields,
                    field,
                    value,
                    source_file=source_file,
                    source_kind=source_kind,
                    field_status=field_status,
                    identity_match=identity_match,
                    value_kind="raw_value",
                    source_metadata=approved_entry,
                )
        _append_generic_advisory_fields(
            fields,
            clean_record,
            source_file=source_file,
            source_kind=source_kind,
            field_status="NEEDS_REVIEW",
            identity_match=identity_match,
        )
        if source_kind == "draft":
            for field, entries in approved_values.items():
                for normalized_value, metadata in entries.items():
                    value = metadata.get("value") if isinstance(metadata, dict) else metadata
                    _append_advisory_value(
                        fields,
                        field,
                        value,
                        source_file=source_file,
                        source_kind=source_kind,
                        field_status="APPROVED",
                        identity_match=identity_match,
                        value_kind="approved_value",
                        source_metadata=metadata,
                    )

    review = record.get("_ai_review_record")
    if isinstance(review, dict):
        review_file = str(
            review.get("_knowledge_source_file")
            or _PROJECT_PRODUCT_KNOWLEDGE_AI_REVIEW_PATH.name
        )
        identity_match = bool(record.get("_ai_review_identity_match", True))
        review_fields = review.get("fields")
        if isinstance(review_fields, dict):
            for raw_field, entry in review_fields.items():
                if not isinstance(raw_field, str) or not isinstance(entry, dict):
                    continue
                field = _advisory_field_name(raw_field)
                source_value = entry.get("source_value")
                assessed_value = entry.get("assessed_value")
                source_metadata = {
                    "sources": entry.get("sources"),
                    "rationale": entry.get("rationale"),
                    "inference_basis": entry.get("inference_basis"),
                    "schema_field_supported": entry.get("schema_field_supported"),
                    "assessed_value": assessed_value,
                }
                if field == "nutrition" and isinstance(source_value, dict):
                    source_nutrition_fields: list[tuple[str, Any]] = []
                    for raw_key, value in source_value.items():
                        if isinstance(raw_key, str):
                            source_nutrition_fields.append((
                                _advisory_field_name(raw_key, parent="nutrition"),
                                value,
                            ))
                    for nutrition_field, value in source_nutrition_fields:
                        matched_assessment = (
                            _advisory_scalar(assessed_value)
                            and _normalized_advisory_value(assessed_value)
                            == _normalized_advisory_value(value)
                        )
                        _append_advisory_value(
                            fields,
                            nutrition_field,
                            assessed_value if matched_assessment else value,
                            source_file=review_file,
                            source_kind="ai_review",
                            field_status=str(entry.get("status") or "UNKNOWN"),
                            identity_match=identity_match,
                            value_kind="assessed_value" if matched_assessment else "source_value",
                            confidence=entry.get("confidence"),
                            source_metadata=source_metadata,
                        )
                    continue

                values: list[tuple[Any, str]] = []
                if source_value not in (None, "", [], {}):
                    values.append((source_value, "source_value"))
                if assessed_value not in (None, "", [], {}):
                    if not any(
                        _normalized_advisory_value(assessed_value)
                        == _normalized_advisory_value(value)
                        for value, _ in values
                        if _advisory_scalar(value)
                    ):
                        values.append((assessed_value, "assessed_value"))
                for value, value_kind in values:
                    _append_advisory_value(
                        fields,
                        field,
                        value,
                        source_file=review_file,
                        source_kind="ai_review",
                        field_status=str(entry.get("status") or "UNKNOWN"),
                        identity_match=identity_match,
                        value_kind=value_kind,
                        confidence=entry.get("confidence"),
                        source_metadata=source_metadata,
                    )

    result: dict[str, dict[str, Any]] = {}
    for field, candidates in fields.items():
        distinct_values = {
            _normalized_advisory_value(candidate["value"])
            for candidate in candidates
        }
        result[field] = {
            "values": candidates,
            "conflict": len(distinct_values) > 1,
        }
    return result


def _json_product_knowledge(
    record: dict[str, Any],
    *,
    match_method: str | None = None,
    include_advisory: bool = True,
) -> dict[str, Any]:
    product_id = int(record["ma_san_pham"])
    raw_status, declared_verified, _ = _verification_metadata(record)
    status = raw_status
    values = _record_field_candidates(record)
    verified_fields: dict[str, Any] = {}
    rejection_reasons: dict[str, str] = {}
    for field, candidates in values.items():
        explicitly_verified = field in declared_verified
        if "nutrition.*" in declared_verified and field.startswith("nutrition."):
            explicitly_verified = True
        if status not in {"verified", "partially_verified"}:
            rejection_reasons[field] = "unsupported_verification_status"
            continue
        if not explicitly_verified:
            rejection_reasons[field] = "missing_verified_fields_metadata"
            continue
        metadata_value, source = None, None
        has_field_entry, metadata_value, source = _explicit_field_entry(record, field)
        if not has_field_entry:
            rejection_reasons[field] = "field_not_explicitly_verified"
            continue
        if source is None:
            rejection_reasons[field] = "missing_field_source"
            continue
        normalized_candidates = {
            str(value).strip() if isinstance(value, str) else value
            for value in candidates
        }
        if len(normalized_candidates) > 1:
            if metadata_value not in normalized_candidates:
                rejection_reasons[field] = "conflicting_field_values"
                continue
            value = metadata_value
        else:
            value = next(iter(normalized_candidates))
            if metadata_value is not None and metadata_value != value:
                rejection_reasons[field] = "verification_value_mismatch"
                continue
        if not _usable_json_fact(value):
            rejection_reasons[field] = "empty_or_invalid_field_value"
            continue
        entry = {
            "value": value,
            "source": {
                **source,
                "source_file": source.get("source_file")
                or record.get("_knowledge_source_file")
                or _PROJECT_PRODUCT_KNOWLEDGE_PATH.name,
            },
        }
        if field.startswith("nutrition."):
            verified_fields.setdefault("nutrition", {})[field.split(".", 1)[1]] = entry
        elif field.startswith("category_attributes."):
            verified_fields.setdefault("category_attributes", {})[field.split(".", 1)[1]] = entry
        else:
            verified_fields[field] = entry

    available_fields = sorted(values)
    verified_flat = set()
    for field, entry in verified_fields.items():
        if field in {"nutrition", "category_attributes"} and isinstance(entry, dict):
            verified_flat.update(f"{field}.{key}" for key in entry)
        else:
            verified_flat.add(field)
    unverified_fields = sorted(set(available_fields) - verified_flat)
    if status == "verified":
        complete = (
            _FULL_VERIFICATION_REQUIRED_FIELDS.issubset(verified_flat)
            and (
                set(available_fields) - _OPTIONAL_PRODUCT_IDENTITY_FIELDS
            ).issubset(verified_flat)
            and _has_verified_product_identity(record)
        )
        if not complete:
            status = "partially_verified" if verified_fields else "unverified"
            rejection_reasons["verification_status"] = (
                "incomplete_required_fields_or_product_identity"
            )

    advisory_fields = (
        _advisory_product_fields(record, verified_fields)
        if include_advisory
        else {}
    )
    source_files = {
        entry.get("source", {}).get("source_file")
        for value in verified_fields.values()
        for entry in (
            value.values()
            if isinstance(value, dict)
            and value
            and all(isinstance(item, dict) for item in value.values())
            else [value]
        )
        if isinstance(entry, dict)
        and isinstance(entry.get("source"), dict)
        and entry["source"].get("source_file")
    }
    source_files.update(
        candidate.get("source_file")
        for field_data in advisory_fields.values()
        for candidate in field_data.get("values", [])
        if isinstance(candidate, dict) and candidate.get("source_file")
    )
    return {
        "status": status,
        "verified_fields": verified_fields,
        "provided_fields": {},
        "available_fields": available_fields,
        "unverified_fields": unverified_fields,
        "rejection_reasons": rejection_reasons,
        "source_file": record.get("_knowledge_source_file") or _PROJECT_PRODUCT_KNOWLEDGE_PATH.name,
        "source_files": sorted(source_files),
        "advisory_fields": advisory_fields,
        "chatbot_usable": bool(verified_fields),
        "match_method": match_method,
    }


def _has_verified_product_identity(record: dict[str, Any]) -> bool:
    product_id = record.get("ma_san_pham")
    product_name = record.get("ten_san_pham") or record.get("ten_goc")
    if (
        not isinstance(product_id, int)
        or isinstance(product_id, bool)
        or product_id <= 0
        or not isinstance(product_name, str)
        or not product_name.strip()
    ):
        return False

    checklist_records = [record]
    draft_record = record.get("_draft_record")
    if isinstance(draft_record, dict):
        checklist_records.append(draft_record)
    for checklist_record in checklist_records:
        checklist = checklist_record.get("verification_checklist")
        identity = checklist.get("product_identity") if isinstance(checklist, dict) else None
        if not isinstance(identity, dict):
            continue
        if identity.get("product_id") != product_id:
            continue
        if not _same_product_name(identity.get("product_name"), product_name):
            continue
        verification_status = _normalize_knowledge_text(
            str(identity.get("verification_status") or "")
        ).replace(" ", "_")
        if verification_status != "verified":
            continue
        if _normalized_json_source(
            identity.get("source"),
            field="product_identity",
        ) is not None:
            return True
    return False


def _product_record_to_runtime(record: dict[str, Any], *, match_method: str, score: float) -> dict[str, Any]:
    name = record.get("ten_san_pham") or record.get("ten_goc") or ""
    return {
        "MaSP": record["ma_san_pham"],
        "TenSP": str(name).strip(),
        "DanhMuc": str(record.get("danh_muc") or "").strip() or None,
        "ThuongHieu": str(record.get("thuong_hieu") or "").strip() or None,
        "DonViTinh": str(record.get("don_vi_tinh") or "").strip() or None,
        "product_knowledge": _json_product_knowledge(record, match_method=match_method),
        "_json_match_method": match_method,
        "_json_match_score": score,
        "_json_record": record,
    }


def _token_matches(query_token: str, product_tokens: set[str]) -> bool:
    if query_token in product_tokens:
        return True
    if len(query_token) < 4:
        return False
    return any(
        SequenceMatcher(None, query_token, candidate, autojunk=False).ratio() >= 0.86
        for candidate in product_tokens
        if len(candidate) >= 4
    )


def search_official_product_knowledge(
    query: str,
    *,
    limit: int = 5,
    path: Path | str | None = None,
    include_unverified: bool = False,
) -> list[dict[str, Any]]:
    """Search JSON by product identity, optionally including advisory-only records."""
    if not isinstance(query, str) or not query.strip():
        return []
    normalized_query = _normalize_knowledge_text(query)
    canonical_query = _normalize_knowledge_text(query)
    id_match = re.search(r"\bma\s+(?:san\s+pham|sp)\s+(\d+)\b", normalized_query)
    requested_volumes = set(re.findall(r"\b(\d+(?:\.\d+)?)\s*ml\b", canonical_query))
    wants_sweetened = bool(re.search(r"\bco\s+duong\b", normalized_query))
    wants_sugar_free = bool(re.search(r"\bkhong\s+(?:co\s+)?duong\b", normalized_query))
    query_tokens = [
        token for token in canonical_query.split()
        if token not in _PRODUCT_KNOWLEDGE_STOPWORDS and not token.isdigit()
    ]
    if id_match:
        query_tokens = []
    if not id_match and len(query_tokens) < 2:
        return []

    records = load_official_product_knowledge(path)
    ranked: list[tuple[float, str, dict[str, Any]]] = []
    for record in records:
        if (
            not include_unverified
            and not _json_product_knowledge(
                record,
                include_advisory=False,
            ).get("chatbot_usable")
        ):
            continue
        product_id = record["ma_san_pham"]
        if id_match:
            if product_id != int(id_match.group(1)):
                continue
            ranked.append((1000.0, "exact_product_id", record))
            continue

        name = str(record.get("ten_san_pham") or record.get("ten_goc") or "")
        brand = str(record.get("thuong_hieu") or "")
        aliases = record.get("ten_goi_khac")
        aliases = aliases if isinstance(aliases, list) else []
        tags = record.get("tu_khoa_tim_kiem")
        tags = tags if isinstance(tags, list) else []
        unit = str(record.get("don_vi_tinh") or "")
        primary_text = _normalize_knowledge_text(" ".join([name, brand, *map(str, aliases), unit]))
        tag_text = _normalize_knowledge_text(" ".join(map(str, tags)))
        name_text = _normalize_knowledge_text(name)
        alias_texts = [_normalize_knowledge_text(str(alias)) for alias in aliases]
        brand_tokens = set(_normalize_knowledge_text(brand).split())
        primary_tokens = set(primary_text.split())
        tag_tokens = set(tag_text.split())

        if wants_sweetened:
            identity_text = " ".join([name_text, *alias_texts])
            if "khong duong" in identity_text or "co duong" not in identity_text:
                continue
        elif wants_sugar_free:
            identity_text = " ".join([name_text, *alias_texts])
            if "co duong" in identity_text or not re.search(r"\bkhong\s+duong\b", identity_text):
                continue

        product_volumes = set(re.findall(r"\b(\d+(?:\.\d+)?)\s*ml\b", primary_text))
        if requested_volumes and not requested_volumes.issubset(product_volumes):
            continue

        if brand_tokens and brand_tokens.issubset(set(canonical_query.split())) and not brand_tokens.issubset(primary_tokens):
            continue
        matched = [token for token in query_tokens if _token_matches(token, primary_tokens | tag_tokens)]
        if len(matched) != len(query_tokens):
            continue
        if not brand_tokens.intersection(query_tokens) and len(set(matched)) < 2:
            continue

        score = 10.0 * len(matched)
        if brand_tokens and brand_tokens.issubset(set(canonical_query.split())):
            score += 12.0
        if requested_volumes:
            score += 12.0
        if wants_sweetened or wants_sugar_free:
            score += 10.0
        if canonical_query == name_text or canonical_query in alias_texts:
            method = "exact_name_match"
            score += 100.0
        elif any(canonical_query in alias or alias in canonical_query for alias in alias_texts if alias):
            method = "alias_match"
            score += 60.0
        elif requested_volumes or wants_sweetened or wants_sugar_free:
            method = "brand_volume_attribute_match"
        else:
            method = "fuzzy_name_match"
        ranked.append((score, method, record))

    ranked.sort(key=lambda item: (-item[0], item[2]["ma_san_pham"]))
    return [
        _product_record_to_runtime(record, match_method=method, score=score)
        for score, method, record in ranked[: max(1, min(int(limit), 10))]
    ]

_missing_table_warning_logged = False
_warning_lock = threading.Lock()


def _json_value(raw_value: Any, *, product_id: int, field: str) -> Any:
    if isinstance(raw_value, (dict, list)):
        return raw_value
    if not isinstance(raw_value, str):
        return None
    try:
        return json.loads(raw_value)
    except json.JSONDecodeError:
        logger.error(
            "Invalid product knowledge JSON: product_id=%s field=%s",
            product_id,
            field,
        )
        return None


def _source_for_field(sources: dict[str, Any], field: str) -> dict[str, str] | None:
    source = sources.get(field)
    if not isinstance(source, dict):
        return None
    source_name = source.get("ten_nguon")
    reference = source.get("tham_chieu")
    if not isinstance(source_name, str) or not source_name.strip():
        return None
    if not isinstance(reference, str) or not reference.strip():
        return None
    return {
        "source_name": source_name.strip()[:160],
        "reference": reference.strip()[:500],
    }


def _verified_value(
    field: str,
    value: Any,
    verified_fields: set[str],
    sources: dict[str, Any],
) -> dict[str, Any] | None:
    if field not in verified_fields or value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        value = value[:2000]
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
    elif not isinstance(value, (int, bool)):
        return None
    source = _source_for_field(sources, field)
    if source is None:
        return None
    return {"value": value, "source": source}


def _verified_nested_values(
    namespace: str,
    values: Any,
    verified_fields: set[str],
    sources: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(values, dict):
        return {}
    verified: dict[str, Any] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not key or len(key) > 100:
            continue
        field = f"{namespace}.{key}"
        result = _verified_value(field, value, verified_fields, sources)
        if result is not None:
            verified[key] = result
    return verified


def _provided_value(
    field: str,
    value: Any,
    sources: dict[str, Any],
) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        value = value[:2000]
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
    elif not isinstance(value, (int, bool)):
        return None
    source = _source_for_field(sources, field)
    if source is None:
        return None
    return {"value": value, "source": source}


def _provided_nested_values(
    namespace: str,
    values: Any,
    sources: dict[str, Any],
    verified_fields: set[str],
) -> dict[str, Any]:
    if not isinstance(values, dict):
        return {}
    provided: dict[str, Any] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not key or len(key) > 100:
            continue
        field = f"{namespace}.{key}"
        if field in verified_fields:
            continue
        item = _provided_value(field, value, sources)
        if item is not None:
            provided[key] = item
    return provided


def _knowledge_from_row(row: dict[str, Any]) -> dict[str, Any]:
    product_id = int(row["MaSP"])
    raw_status = str(row.get("TrangThaiXacMinh") or "unverified")
    status_key = _normalize_knowledge_text(raw_status).replace(" ", "_")
    status = _SUPPORTED_VERIFICATION_STATUSES.get(status_key, raw_status)
    if status == "rejected":
        return {
            "status": status,
            "verified_fields": {},
            "provided_fields": {},
            "available_fields": [],
            "unverified_fields": [],
        }

    verified_value = _json_value(
        row.get("TruongDaXacMinhJson"),
        product_id=product_id,
        field="TruongDaXacMinhJson",
    )
    source_value = _json_value(
        row.get("NguonDuLieuJson"),
        product_id=product_id,
        field="NguonDuLieuJson",
    )
    if not isinstance(verified_value, list) or not isinstance(source_value, dict):
        logger.error("Invalid verification metadata: product_id=%s", product_id)
        return {
            "status": "unverified",
            "verified_fields": {},
            "provided_fields": {},
            "available_fields": [],
            "unverified_fields": [],
        }

    verified_fields = {
        item for item in verified_value if isinstance(item, str) and item
    } if status in {"partially_verified", "verified"} else set()
    available_fields: list[str] = []
    for logical_name, column_name in _SCALAR_FIELDS.items():
        value = row.get(column_name)
        if value is not None and (not isinstance(value, str) or value.strip()):
            available_fields.append(logical_name)

    nutrition = _json_value(
        row.get("ThongTinDinhDuongJson"),
        product_id=product_id,
        field="ThongTinDinhDuongJson",
    )
    if isinstance(nutrition, dict):
        for key in nutrition:
            if isinstance(key, str) and key:
                available_fields.append(f"nutrition.{key}")

    category_attributes = _json_value(
        row.get("ThuocTinhDanhMucJson"),
        product_id=product_id,
        field="ThuocTinhDanhMucJson",
    )
    if isinstance(category_attributes, dict):
        for key in category_attributes:
            if isinstance(key, str) and key:
                available_fields.append(f"category_attributes.{key}")

    verified_fields_payload: dict[str, Any] = {}
    provided_fields_payload: dict[str, Any] = {}
    for logical_name, column_name in _SCALAR_FIELDS.items():
        value = _verified_value(
            logical_name,
            row.get(column_name),
            verified_fields,
            source_value,
        )
        if value is not None:
            verified_fields_payload[logical_name] = value
            continue
        provided = _provided_value(logical_name, row.get(column_name), source_value)
        if provided is not None:
            provided_fields_payload[logical_name] = provided

    verified_nutrition = _verified_nested_values(
        "nutrition",
        nutrition,
        verified_fields,
        source_value,
    )
    provided_nutrition = _provided_nested_values(
        "nutrition",
        nutrition,
        source_value,
        verified_fields,
    )
    if verified_nutrition:
        verified_fields_payload["nutrition"] = verified_nutrition
    if provided_nutrition:
        provided_fields_payload["nutrition"] = provided_nutrition

    verified_attributes = _verified_nested_values(
        "category_attributes",
        category_attributes,
        verified_fields,
        source_value,
    )
    provided_attributes = _provided_nested_values(
        "category_attributes",
        category_attributes,
        source_value,
        verified_fields,
    )
    if verified_attributes:
        verified_fields_payload["category_attributes"] = verified_attributes
    if provided_attributes:
        provided_fields_payload["category_attributes"] = provided_attributes

    effective_status = status if verified_fields_payload else "unverified"
    if effective_status == "verified":
        # SQL rows have no product-identity/full-completeness checklist yet.
        effective_status = "partially_verified"
    unverified_fields = sorted(
        {
            field
            for field in available_fields
            if field not in verified_fields
        }
    )
    return {
        "status": effective_status,
        "verified_fields": verified_fields_payload,
        "provided_fields": provided_fields_payload,
        "available_fields": sorted(set(available_fields)),
        "unverified_fields": unverified_fields,
    }


def _same_product_name(left: Any, right: Any) -> bool:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    return _normalize_knowledge_text(left) == _normalize_knowledge_text(right)


def _json_record_for_runtime_product(
    product: dict[str, Any],
    records_by_id: dict[int, dict[str, Any]],
) -> dict[str, Any] | None:
    product_id = product.get("MaSP")
    if not isinstance(product_id, int) or isinstance(product_id, bool):
        return None
    record = records_by_id.get(product_id)
    if record is None:
        return None
    product_name = product.get("TenSP")
    names = [record.get("ten_san_pham"), record.get("ten_goc")]
    aliases = record.get("ten_goi_khac")
    if isinstance(aliases, list):
        names.extend(aliases)
    if product_name and not any(_same_product_name(product_name, name) for name in names):
        return None
    return record


def _merge_verified_field_maps(
    primary: dict[str, Any],
    fallback: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(primary)
    for key, value in fallback.items():
        if key not in merged:
            merged[key] = value
        elif isinstance(merged[key], dict) and isinstance(value, dict):
            nested = dict(merged[key])
            for nested_key, nested_value in value.items():
                nested.setdefault(nested_key, nested_value)
            merged[key] = nested
    return merged


def _merge_product_knowledge(
    database_knowledge: dict[str, Any],
    json_knowledge: dict[str, Any] | None,
) -> dict[str, Any]:
    if not json_knowledge:
        return database_knowledge
    if database_knowledge.get("status") == "rejected":
        return database_knowledge

    verified = _merge_verified_field_maps(
        database_knowledge.get("verified_fields", {}),
        json_knowledge.get("verified_fields", {}),
    )
    available_fields = sorted(
        set(database_knowledge.get("available_fields", []))
        | set(json_knowledge.get("available_fields", []))
    )
    verified_names = set()
    for field, entry in verified.items():
        if field in {"nutrition", "category_attributes"} and isinstance(entry, dict):
            verified_names.update(f"{field}.{nested}" for nested in entry)
        else:
            verified_names.add(field)
    status = database_knowledge.get("status", "unverified")
    if (
        status in {"unverified", "schema_not_installed", "database_unavailable", "not_loaded"}
        and json_knowledge.get("verified_fields")
    ):
        status = json_knowledge.get("status", status)
    source_files = list(json_knowledge.get("source_files", []))
    if (
        json_knowledge.get("source_file")
        and json_knowledge.get("source_file") not in source_files
        and (json_knowledge.get("verified_fields") or json_knowledge.get("advisory_fields"))
    ):
        source_files.append(json_knowledge["source_file"])
    return {
        **database_knowledge,
        "status": status,
        "verified_fields": verified,
        "advisory_fields": json_knowledge.get("advisory_fields", {}),
        "available_fields": available_fields,
        "unverified_fields": sorted(set(available_fields) - verified_names),
        "provided_fields": database_knowledge.get("provided_fields", {}),
        "rejection_reasons": json_knowledge.get("rejection_reasons", {}),
        "source_file": json_knowledge.get("source_file"),
        "source_files": source_files,
    }


def enrich_products_with_knowledge(
    db: Session,
    products: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach verified fields and separately labeled advisory JSON values."""
    global _missing_table_warning_logged
    if not products:
        return products

    all_product_ids = list(
        dict.fromkeys(
            product["MaSP"]
            for product in products
            if isinstance(product.get("MaSP"), int)
            and not isinstance(product.get("MaSP"), bool)
            and product["MaSP"] > 0
        )
    )
    if not all_product_ids:
        return products
    product_ids = all_product_ids[:10]

    json_records_by_id: dict[int, dict[str, Any]] = {}
    try:
        json_records_by_id = {
            int(record["ma_san_pham"]): record
            for record in load_official_product_knowledge()
        }
    except ProductKnowledgeLoadError:
        # SQL-backed product knowledge remains available if the optional JSON
        # source is missing or invalid; the loader has already logged the error.
        pass

    knowledge_by_id: dict[int, dict[str, Any]] = {}
    table_exists = False
    database_status = "schema_not_installed"
    try:
        bind = db.get_bind()
        if bind.dialect.name != "sqlite":
            table_exists = bool(
                db.execute(
                    text(
                        "SELECT CASE WHEN OBJECT_ID(N'dbo.ChiTietSanPham', N'U') "
                        "IS NULL THEN 0 ELSE 1 END"
                    )
                ).scalar()
            )
        else:
            table_exists = inspect(bind).has_table("ChiTietSanPham")
        if table_exists:
            placeholders = ", ".join(f":product_id_{index}" for index in range(len(product_ids)))
            params = {
                f"product_id_{index}": product_id
                for index, product_id in enumerate(product_ids)
            }
            rows = db.execute(
                text(f"""
                    SELECT MaSP, MoTaChiTiet, ThanhPhan, HuongVi,
                           ThongTinDinhDuongJson, CongDung, DoiTuongSuDung,
                           HuongDanSuDung, CachBaoQuan, QuyCachDongGoi, NguonGoc,
                           ThongTinHanSuDung, ThuocTinhDanhMucJson,
                           TruongDaXacMinhJson, NguonDuLieuJson, TrangThaiXacMinh
                    FROM dbo.ChiTietSanPham
                    WHERE MaSP IN ({placeholders})
                """),
                params,
            ).mappings().all()
            knowledge_by_id = {
                int(row["MaSP"]): _knowledge_from_row(dict(row))
                for row in rows
            }
            database_status = "unverified"
    except Exception as exc:
        database_status = "database_unavailable"
        logger.warning(
            "[PRODUCT_KNOWLEDGE] database_enrichment_failed error=%s",
            type(exc).__name__,
        )

    if not table_exists and database_status == "schema_not_installed":
        with _warning_lock:
            if not _missing_table_warning_logged:
                logger.warning(
                    "Product knowledge SQL schema is unavailable; applying JSON-only field verification where metadata permits."
                )
                _missing_table_warning_logged = True

    enriched_products = []
    loaded_ids = set(product_ids)
    for product in products:
        product_id = product.get("MaSP")
        json_record = _json_record_for_runtime_product(product, json_records_by_id)
        json_knowledge = (
            _json_product_knowledge(json_record)
            if json_record is not None
            else None
        )
        if (
            not isinstance(product_id, int)
            or isinstance(product_id, bool)
            or product_id not in loaded_ids
        ):
            database_knowledge = {
                "status": "not_loaded",
                "verified_fields": {},
                "provided_fields": {},
                "available_fields": [],
                "unverified_fields": [],
            }
        elif product_id in knowledge_by_id:
            database_knowledge = knowledge_by_id[product_id]
        else:
            database_knowledge = {
                "status": database_status,
                "verified_fields": {},
                "provided_fields": {},
                "available_fields": [],
                "unverified_fields": [],
            }
        knowledge = _merge_product_knowledge(database_knowledge, json_knowledge)
        enriched_products.append({**product, "product_knowledge": knowledge})
    return enriched_products
