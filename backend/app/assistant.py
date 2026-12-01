"""Chatbot siêu thị có phân tích ý định và trả lời dựa trên SQL Server."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Callable
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from .config import settings
from .gemini_service import GeminiProviderError, answer_with_gemini
from .gemini_client_manager import gemini_api_manager
from .performance import track_latency
from .product_knowledge import (
    ProductKnowledgeLoadError,
    _record_field_candidates,
    enrich_products_with_knowledge,
    search_official_product_knowledge,
)
from .web_search import search_product_references, search_web_with_status
from .products import (
    CATEGORY_ALIASES,
    get_low_stock_products,
    get_product_statistics,
    get_products_by_ids,
    search_products,
    search_products_by_verified_knowledge,
)
from .recipe_service import (
    _match_catalog_product,
    _cooking_request_mode,
    _requested_recipe_name,
    build_recipe_consultation,
    extract_recipe_product_query,
    is_recipe_question,
)

logger = logging.getLogger(__name__)

STOP_WORDS = {
    "cho", "toi", "tôi", "hoi", "hỏi", "biet", "biết", "xin", "vui", "long",
    "lòng", "co", "có", "khong", "không", "san", "sản", "pham", "phẩm",
    "nao", "nào", "giup", "giúp", "tu", "tư", "van", "vấn", "gia", "giá",
    "bao", "bao", "nhieu", "nhiêu", "mot", "một", "loai", "loại", "con",
    "còn", "hang", "hàng", "voi", "với", "ngan", "ngân", "sach", "sách",
    "muon", "muốn", "mua", "show", "me", "the", "san", "pham", "product",
    "products", "what", "is", "do", "you", "have", "find", "please", "can",
    "stock", "check", "of",
    "gi", "gì", "loai", "loại", "nhe", "nhé", "nao", "nào",
    "nen", "nên", "sanh", "và", "va", "similar", "similarity", "nghin",
    "ngan", "dong", "trieu", "k", "d",
    "nhung", "những", "re", "rẻ", "nhat", "nhất", "dat", "đắt",
    "cao", "thap", "thấp", "kia", "nay", "no", "nó", "do", "đó",
    "kho", "kho?", "trong", "cua", "của", "hon", "dang", "thap", "tim", "tai",
    "dat", "nhat", "con", "ton", "hang", "gia", "them", "nua",
    "qua", "quả",
    "xem", "tiep", "lua", "chon", "more", "options",
    "tot", "tot nhat", "khoe", "suc", "manh", "danh", "tre", "em",
}
SHORT_PRODUCT_TERMS = {"ga", "ca"}

PRODUCT_ATTRIBUTE_TERMS = {
    "bao", "bao quan", "cay", "chat", "chua", "cong", "dai", "dang",
    "dinh", "duong", "g", "gram", "han", "huong", "it", "khoi", "luong",
    "man", "ml", "mem", "ngot", "nhieu", "phan", "protein", "thanh",
    "thoi", "vi", "vitamin", "xo",
}

PRODUCT_REFERENCE_PATTERN = re.compile(
    r"\b(?:san pham|loai|hop|chai|goi|lon|cai|mieng|tuyp|sua|mi|banh|"
    r"nuoc ep|nuoc uong|dau an|dau goi|kem|chai nuoc|mon) nay\b"
)

SPECIFIC_PRODUCT_MARKERS = (
    # Dairy / Beverages
    "vinamilk", "th true milk", "th true nut", "dutch lady", "devondale", "anchor",
    "milo", "yakult", "fami", "nescafe", "coca cola", "cocacola", "pepsi",
    "omachi", "hao hao", "knorr", "maggi", "cp", "ma sp", "ma san pham",
    # Fish sauce / Condiments
    "chinsu", "nam ngu", "phu quoc", "chin-su",
    # Seasoning / Cooking
    "masan", "magi", "ajinomoto", "knor",
    # Noodles / Instant food
    "acecook", "vifon", "colusa", "miliket",
    # Beverages
    "redbull", "red bull", "sting", "number 1", "revive", "aquafina",
    "dasani", "lavie", "vital", "sapuwa",
    # Snacks / Confectionery
    "oishi", "poca", "lay", "kinh do", "bibica", "hai ha",
    # Household / Health
    "nestle", "ensure", "glucerna", "pediasure", "similac", "nan",
    # Personal care
    "colgate", "oral-b", "dove", "lifebuoy", "sunsilk", "clear", "head shoulders",
    "pantene", "rejoice", "lux", "palmolive",
    # Other common Vietnamese brands
    "vissan", "sagrifood", "cj", "campina", "meadow fresh",
)


@dataclass(frozen=True)
class ChatIntent:
    kind: str
    keyword: str | None = None
    max_price: Decimal | None = None
    min_price: Decimal | None = None
    in_stock_only: bool = False
    category: str | None = None
    sort_by: str = "name"
    descending: bool = False
    additional_intents: tuple[str, ...] = ()

    @property
    def intent_name(self) -> str:
        """Stable user-facing intent label; kind remains the routing key."""
        return {
            "search": "product_search",
            "availability": "product_search",
            "price": "product_information",
            "attribute": "product_information",
            "product_information": "product_information",
            "recommendation": "product_recommendation",
            "comparison": "product_comparison",
            "budget": "shopping_budget",
            "nutrition_advice": "nutrition_advice",
            "health_consultation": "health_consultation",
            "food_storage": "food_storage",
            "meal_planning": "meal_planning",
            "ingredient_substitution": "ingredient_substitution",
            "promotion_search": "promotion_search",
            "greeting": "general_chat",
            "recipe_suggestion": "recipe_suggestion",
            "recipe_instruction": "recipe_instruction",
            "food_taste": "food_taste",
            "food_knowledge": "food_knowledge",
            "food_selection": "food_selection",
            "ingredient_lookup": "ingredient_lookup",
        }.get(self.kind, self.kind)

    @property
    def intent_names(self) -> list[str]:
        names = [self.intent_name]
        names.extend(self.additional_intents)
        return list(dict.fromkeys(names))


def _normalized(text: str) -> str:
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    text = text.replace("\u0111", "d")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", text)).strip()


_INTERNAL_PRODUCT_STATUSES = re.compile(
    r"\b(?:NEEDS_REVIEW|UNVERIFIED|PENDING_REVIEW|PENDING|VERIFIED_PARTIAL|"
    r"PARTIALLY_VERIFIED|VERIFIED|APPROVED|AI_INFERRED|AI_GENERATED|CONFLICT|"
    r"NOT_FIELD_VERIFIED|UNVERIFIED_DRAFT|UNKNOWN)\b",
    re.IGNORECASE,
)


def sanitize_user_facing_answer(answer: Any) -> str:
    """Remove internal review details and duplicate facts from visible answers."""
    text = str(answer or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(
        r"(?im)^\s*(?:[-*]\s*)?(?:nguồn xác minh|nguồn tham khảo|nguồn)\s*:[^\n]*$",
        "",
        text,
    )
    text = re.sub(r"\[[^\]]+\]\(https?://[^)]+\)", "", text, flags=re.IGNORECASE)
    text = re.sub(r"https?://\S+|\bwww\.\S+", "", text, flags=re.IGNORECASE)
    text = re.sub(
        r"(?i)\bdữ liệu hiện có về (.+?) chưa thống nhất\s*:",
        r"Các thông tin về \1 khác nhau:",
        text,
    )
    text = re.sub(r"(?i)\bdữ liệu chưa thống nhất\b", "các thông tin khác nhau", text)
    text = re.sub(
        r"(?i)\bmình chưa thể chọn một giá trị\b",
        "Thông tin có thể khác theo phiên bản",
        text,
    )
    text = re.sub(
        r"(?i)\bthông tin tham khảo bên ngoài,\s*chưa được xác minh trong SmartMart\b",
        "Thông tin tham khảo bên ngoài",
        text,
    )
    text = re.sub(
        r"(?i)\bthông tin tham khảo do AI suy luận,\s*chưa xác minh\s*:",
        "Gợi ý tham khảo:",
        text,
    )
    text = re.sub(
        r"(?i)\bmình chưa xác minh được\b",
        "Mình chưa tìm thấy",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:trường này|thông tin này)\s+chưa được xác minh\b",
        "Mình chưa có thông tin phù hợp về phần này",
        text,
    )
    text = re.sub(
        r"(?i)\bchưa được xác minh\b",
        "chưa có thông tin phù hợp",
        text,
    )
    text = re.sub(
        r"(?i)\bchưa tìm thấy sản phẩm có trường thông tin đã xác minh phù hợp\b",
        "Chưa tìm thấy thông tin phù hợp về sản phẩm này",
        text,
    )
    text = re.sub(
        r"(?i)\bchưa có đủ dữ liệu được xác minh\b",
        "chưa có đủ thông tin",
        text,
    )
    text = re.sub(
        r"(?i)\btrạng thái xác minh không thay đổi\b|\btrạng thái(?:\s+[\w.-]+)?",
        "",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:cần rà soát|chưa được xác minh đầy đủ|đã được xác minh|"
        r"chưa được xác minh|không được xác minh|AI suy luận|AI review ghi)\b",
        "",
        text,
    )
    text = _INTERNAL_PRODUCT_STATUSES.sub("", text)
    text = re.sub(
        r"(?i)\b(?:product_knowledge|verified_fields|approved_fields|advisory_fields|"
        r"source_files|source_kind|field_status|verification_status)\b",
        "",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:status|confidence)\s*[:=]\s*[\w.-]+",
        "",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:đang chờ đánh giá|chờ rà soát|được đánh dấu duyệt trong bản nháp|"
        r"AI review ghi|thông tin được duyệt trong bản nháp)\b",
        "",
        text,
    )
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\.(?=[;,])", "", text)
    text = re.sub(r"\.{2,}", ".", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"\(\s*\)|\[\s*\]", "", text)

    lines: list[str] = []
    seen_lines: set[str] = set()
    labelled_lines: dict[str, int] = {}
    label_pattern = re.compile(r"^(\s*(?:[-*]\s*)?)([^:：\n]{1,60})[:：]\s*(.+?)\s*$")
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        match = label_pattern.match(line)
        if match:
            prefix, label, value = match.groups()
            label_key = _normalized(label)
            if label_key in labelled_lines:
                index = labelled_lines[label_key]
                previous = lines[index]
                previous_match = label_pattern.match(previous)
                if previous_match:
                    old_values = previous_match.group(3).split("; ")
                    if _normalized(value) not in {_normalized(item) for item in old_values}:
                        joined = "; ".join(old_values + [value])
                        lines[index] = (
                            f"{prefix}{label}: Có các mô tả khác nhau: {joined}. "
                            "Thông tin có thể khác theo phiên bản."
                        )
                continue
            labelled_lines[label_key] = len(lines)
            line = f"{prefix}{label}: {value}"
        line_key = _normalized(line)
        if line_key not in seen_lines:
            seen_lines.add(line_key)
            lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines).strip()


NORMALIZED_STOP_WORDS = {_normalized(item) for item in STOP_WORDS}

HEALTH_CONTEXT_MARKER = "[HEALTH_CONSULTATION_CONTEXT]"
EXTERNAL_PRODUCTS_CONTEXT_MARKER = "[EXTERNAL_PRODUCTS_CONTEXT]"
HEALTH_CONDITION_TERMS = {
    "diabetes": ("tieu duong", "dai thao duong", "diabetes", "diabetic"),
    "kidney_disease": ("benh than", "suy than", "than man", "kidney disease", "renal disease"),
    "hypertension": ("cao huyet ap", "tang huyet ap", "hypertension", "high blood pressure"),
    "heart_disease": ("benh tim", "suy tim", "heart disease", "heart failure"),
    "anemia": ("thieu mau", "thieu sat", "anemia", "anaemia"),
    "stomach_condition": ("dau da day", "viem da day", "loet da day", "stomach ulcer", "gastritis"),
    "allergy": ("di ung", "khong dung nap", "allergy", "allergic", "intolerance"),
    "sore_throat": ("dau hong", "viem hong", "sore throat"),
    "flu": ("cam cum", "cum", "cam lanh", "flu", "influenza"),
    "fever": ("sot", "sot cao", "fever"),
    "cough": ("ho", "ho khan", "cough"),
}
HEALTH_DIET_PREFERENCES = {
    "vegan": ("thuần chay", "thuan chay", "ăn chay thuần", "an chay thuan", "vegan", "plant based", "plant-based", "ăn chay trường", "an chay truong"),
}
HEALTH_GOALS = {
    "weight_management": ("giam can", "kiem soat can nang", "an kieng", "weight loss", "weight management"),
}
HEALTH_GENERIC_ILLNESS_TERMS = (
    "bi om", "nguoi om", "om dau", "om nen", "om thi", "dang om",
    "bi benh", "dang benh", "cam thay met", "met moi", "chan an", "bieng an",
    "sick", "ill", "unwell",
)
HEALTH_URGENT_TERMS = (
    "kho tho", "khong tho duoc", "dau nguc", "bat tinh", "mat y thuc",
    "co giat", "chay mau nhieu", "di ung nang", "sung mat va kho tho",
    "trouble breathing", "chest pain", "unconscious", "seizure", "severe bleeding",
)
HEALTH_ADVICE_MARKERS = (
    "nen mua", "nen uong", "nen an", "mua gi", "uong gi", "an gi",
    "nen dung", "bo sung", "dinh duong", "san pham", "thuc pham",
    "goi y", "phu hop", "loai sua", "sua gi", "co sua", "danh cho",
    "sua", "milk", "product", "products", "food", "foods", "recommend",
    "what should", "should i buy", "what to eat", "what to drink", "nutrition",
)
EXPLICIT_RECIPE_MARKERS = (
    "cong thuc", "cach nau", "cach lam", "huong dan nau", "huong dan lam",
    "cach che bien", "huong dan che bien", "goi y mon", "mon gi ngon",
    "nau mon gi", "lam mon gi", "hom nay an gi",
)
HEALTH_SPECIAL_DIET_CONDITIONS = {
    "diabetes", "kidney_disease", "hypertension", "heart_disease", "anemia",
    "stomach_condition",
}
ALLERGEN_TERMS = (
    "sua bo", "lactose", "dau phong", "lac", "peanut", "hai san",
    "tom", "cua", "shellfish", "trung", "egg", "gluten", "lua mi",
    "dau nanh", "soy", "fish", "ca", "me", "sesame", "hat dieu", "cashew",
    "hanh nhan", "almond", "oc cho", "walnut", "hazelnut", "tree nuts", "nuts", "wheat",
)


def _health_age_from_text(normalized: str) -> tuple[int | None, str | None]:
    explicit_group = (
        ("under_1", ("duoi 1 tuoi", "duoi mot tuoi", "so sinh", "newborn", "infant", "baby", "duoi 12 thang")),
        ("1_5", ("1 5 tuoi", "1 den 5 tuoi", "tu 1 den 5", "1-5 tuoi")),
        ("6_12", ("6 12 tuoi", "6 den 12 tuoi", "tu 6 den 12", "6-12 tuoi")),
        ("13_17", ("13 17 tuoi", "13 den 17 tuoi", "tu 13 den 17", "13-17 tuoi")),
        ("18_59", ("18 59 tuoi", "18 den 59 tuoi", "tu 18 den 59", "18-59 tuoi", "nguoi truong thanh", "nguoi lon", "thanh nien")),
        ("60_plus", ("60 tuoi tro len", "tu 60 tuoi", "tren 60 tuoi", "nguoi cao tuoi", "nguoi gia")),
        ("13_17", ("thanh thieu nien", "vi thanh nien")),
    )
    for group, phrases in explicit_group:
        if any(phrase in normalized for phrase in phrases):
            return None, group

    month_match = re.search(r"\b(\d{1,2})\s*(?:thang(?: tuoi)?|months?)\b", normalized)
    if month_match:
        months = int(month_match.group(1))
        if 0 <= months < 12:
            return None, "under_1"
        years = months // 12
        return years, _age_group_for_years(years)

    year_match = re.search(r"\b(\d{1,3})\s*(?:tuoi|years?(?: old)?)\b", normalized)
    if not year_match:
        if normalized.isdigit() and 1 <= int(normalized) <= 120:
            years = int(normalized)
            return years, _age_group_for_years(years)
        if (
            re.search(r"\b(?:tre|be)\b", normalized)
            and any(term in normalized for term in ("sua", "milk"))
        ) or any(term in normalized for term in (
            "tre em", "tre nho", "be nha", "em be",
        )):
            return None, "child_unknown"
        return None, None
    years = int(year_match.group(1))
    if years > 120:
        return None, None
    return years, _age_group_for_years(years)


def _health_age_months_from_text(normalized: str) -> int | None:
    match = re.search(r"\b(\d{1,2})\s*(?:thang(?: tuoi)?|months?)\b", normalized)
    if not match:
        return None
    months = int(match.group(1))
    return months if 0 <= months < 36 else None


def _age_group_for_years(years: int) -> str:
    if years < 1:
        return "under_1"
    if years <= 5:
        return "1_5"
    if years <= 12:
        return "6_12"
    if years <= 17:
        return "13_17"
    if years <= 59:
        return "18_59"
    return "60_plus"


def _health_condition_from_text(normalized: str) -> str | None:
    for condition, phrases in HEALTH_CONDITION_TERMS.items():
        if any(re.search(rf"\b{re.escape(phrase)}\b", normalized) for phrase in phrases):
            return condition
    if any(phrase in normalized for phrase in HEALTH_GENERIC_ILLNESS_TERMS):
        return "unspecified_illness"
    return None


def _health_preference_from_text(normalized: str) -> str | None:
    for preference, phrases in HEALTH_DIET_PREFERENCES.items():
        if any(_normalized(phrase) in normalized for phrase in phrases):
            return preference
    if any(term in normalized for term in ("an chay", "vegetarian")):
        if any(term in normalized for term in (
            "co su va trung", "co trung va sua", "co su trung", "co dung sua",
            "co dung trung", "an chay co trung", "an chay co sua",
            "ovo lacto", "lacto ovo", "co an trung",
        )):
            return "vegetarian"
        return "vegetarian_unspecified"
    return None


def _health_goal_from_text(normalized: str) -> str | None:
    for goal, phrases in HEALTH_GOALS.items():
        if any(_normalized(phrase) in normalized for phrase in phrases):
            return goal
    return None


def _health_product_request(normalized: str) -> tuple[str | None, str | None]:
    if any(term in normalized for term in ("an dam", "be an dam", "bot an dam", "thuc pham an dam")):
        return "an dam", "complementary_food"
    if any(term in normalized for term in ("sua cong thuc", "infant formula", "baby formula")):
        return "sua", "milk"
    care_products = (
        "kem chong nang", "dau goi", "sua tam", "kem duong da", "cham soc da",
        "cham soc toc", "nuoc rua tay", "kem danh rang", "ve sinh rang mieng",
    )
    if any(term in normalized for term in care_products):
        return _health_product_keyword(normalized), "personal_care"
    if any(term in normalized for term in ("my pham", "hoa my pham", "cham soc ca nhan")):
        return None, None
    if any(term in normalized for term in (
        "protein", "whey", "tap gym", "tap the thao", "nguoi tap the thao", "sports nutrition",
    )):
        return _health_product_keyword(normalized) or "protein", "sports_nutrition"
    if _health_preference_from_text(normalized):
        return None, "all_food"
    if _health_goal_from_text(normalized):
        return None, "all_food"
    if "sua" in normalized and any(term in normalized for term in ("khong duong", "it duong")):
        sugar_term = "khong duong" if "khong duong" in normalized else "it duong"
        return f"sua {sugar_term}", "milk"
    if any(term in normalized for term in ("sua hat", "sua dau nanh", "sua oc cho")):
        return "sua", "milk"
    if "sua" in normalized or "milk" in normalized:
        return "sua", "milk"
    if "nuoc ep" in normalized:
        return None, "juice"
    if any(term in normalized for term in ("nuoc uong", "do uong", "uong gi")):
        return None, "all_drinks"
    if any(term in normalized for term in ("trai cay", "hoa qua")):
        return None, "fruit"
    if any(term in normalized for term in (
        "thuc pham", "mua gi", "an gi", "food", "foods", "what to eat", "what should i buy",
    )):
        return None, "all_food"
    return None, None


def _health_product_keyword(normalized: str) -> str | None:
    excluded = {
        "an", "cho", "nguoi", "tre", "be", "em", "toi", "muon", "nen", "mua",
        "gi", "loai", "san", "pham", "thuc", "dinh", "duong", "bo", "sung",
        "phu", "hop", "voi", "the", "nao", "can", "dang", "bi", "benh",
        "cao", "tuoi", "gia", "danh", "tang", "tap", "gym", "the", "thao",
        "cho", "ca", "nhan", "va", "ve", "sinh",
    }
    words = [word for word in normalized.split() if word not in excluded]
    return " ".join(words[:4]) or None


def _is_explicit_recipe_request(normalized: str) -> bool:
    return any(marker in normalized for marker in EXPLICIT_RECIPE_MARKERS)


def _is_health_consultation_request(normalized: str) -> bool:
    has_child_product_context = (
        bool(re.search(r"\b(?:tre|be)\b", normalized))
        and any(term in normalized for term in ("sua", "milk"))
    )
    _, age_group = _health_age_from_text(normalized)
    has_explicit_child_age = bool(
        re.search(r"\b(?:tre|be)\b", normalized)
        and age_group in {"under_1", "1_5", "6_12", "13_17"}
    )
    has_health_context = (
        any(phrase in normalized for phrase in HEALTH_GENERIC_ILLNESS_TERMS)
        or any(
            re.search(rf"\b{re.escape(phrase)}\b", normalized)
            for phrases in HEALTH_CONDITION_TERMS.values()
            for phrase in phrases
        )
        or any(phrase in normalized for phrase in (
            "tre em", "tre nho", "be nha", "em be", "nguoi gia", "cao tuoi", "nguoi lon",
            "nguoi truong thanh", "thanh thieu nien", "vi thanh nien",
            "so sinh", "newborn", "infant", "an dam",
        ))
        or bool(re.search(r"\b(?:tre|be)\s+\d{1,3}\s+tuoi\b", normalized))
        or has_child_product_context
        or has_explicit_child_age
        or any(phrase in normalized for phrase in HEALTH_URGENT_TERMS)
        or ("dinh duong" in normalized and "bo sung" in normalized)
        or _health_preference_from_text(normalized) is not None
        or any(term in normalized for term in (
            "tap gym", "tap the thao", "nguoi tap the thao", "thuc pham an dam",
            "an dam", "thuc pham chuc nang", "thuc pham bo sung",
        "cham soc ca nhan", "an kieng", "giam can", "kiem soat can nang",
        "sports nutrition", "fitness", "protein", "whey", "an dam", "formula",
        ))
    )
    has_advice_request = any(marker in normalized for marker in HEALTH_ADVICE_MARKERS) or any(
        phrase in normalized for phrase in HEALTH_URGENT_TERMS
    )
    product_needs = any(term in normalized for term in (
        "an dam", "tap gym", "tap the thao", "sports nutrition", "protein", "whey",
        "cham soc ca nhan", "an kieng", "giam can", "kiem soat can nang",
    ))
    return has_health_context and (
        has_advice_request
        or _health_preference_from_text(normalized) is not None
        or product_needs
    )


def _health_context_from_history(
    history: list[dict[str, str]] | None,
) -> dict[str, Any] | None:
    for item in reversed(history or []):
        if item.get("role") != "assistant":
            continue
        content = str(item.get("content") or "")
        marker_index = content.rfind(HEALTH_CONTEXT_MARKER)
        if marker_index < 0:
            return None
        encoded = content[marker_index + len(HEALTH_CONTEXT_MARKER):].strip()
        try:
            value, _ = json.JSONDecoder().raw_decode(encoded)
        except (ValueError, TypeError):
            return None
        return value if isinstance(value, dict) and value.get("active") is True else None
    return None


def _health_age_is_required(context: dict[str, Any]) -> bool:
    if context.get("age_group") == "child_unknown":
        return True
    if context.get("age_group") == "under_1" and context.get("product_category") in {
        "milk", "complementary_food",
    } and context.get("age_months") is None:
        return True
    return context.get("product_category") == "complementary_food" and not context.get("age_group")


def _refuses_more_health_details(normalized: str) -> bool:
    return any(phrase in normalized for phrase in (
        "khong muon noi", "khong muon cho biet", "khong can hoi", "khong ro",
        "xin phep khong tra loi", "khong tien noi", "toi khong muon chia se",
    ))


def _has_named_allergen(normalized: str) -> bool:
    return any(re.search(rf"\b{re.escape(term)}\b", normalized) for term in ALLERGEN_TERMS)


def _answers_pending_health_question(normalized: str, pending: dict[str, Any] | None) -> bool:
    if not pending or not pending.get("awaiting"):
        return False
    if any(term in normalized for term in (
        "san pham", "thuc pham", "sua", "mua", "goi y", "nen uong", "nen an",
        "cho tre", "cho nguoi", "cho be", "toi muon", "tim giup",
    )):
        return False
    awaiting = pending.get("awaiting")
    if awaiting == "age":
        return _health_age_from_text(normalized)[1] is not None
    if awaiting == "age_detail":
        return _health_age_months_from_text(normalized) is not None or normalized.isdigit()
    if awaiting in {"condition", "special_need"}:
        return bool(_health_condition_from_text(normalized)) or any(term in normalized for term in (
            "khong", "chi bo sung", "thong thuong", "khong han che", "dinh duong",
        ))
    if awaiting == "dietary_detail":
        return _health_preference_from_text(normalized) is not None or _refuses_more_health_details(normalized)
    if awaiting == "allergy":
        return _has_named_allergen(normalized) or any(word in normalized.split() for word in ("khong", "no"))
    if awaiting == "allergy_detail":
        return _has_named_allergen(normalized) or _refuses_more_health_details(normalized)
    if awaiting == "product_type":
        return _health_product_request(normalized)[1] is not None
    return False


def _answers_existing_health_context(
    normalized: str,
    pending: dict[str, Any] | None,
) -> bool:
    """Recognize concise age/condition details volunteered after a health answer."""
    if not pending or pending.get("active") is not True or pending.get("awaiting"):
        return False
    if _health_product_request(normalized)[1] is not None:
        return False
    age_years, age_group = _health_age_from_text(normalized)
    if age_group and not pending.get("age_group"):
        return True
    condition = _health_condition_from_text(normalized)
    if condition and pending.get("condition") in {None, "unspecified_illness"}:
        return True
    preference = _health_preference_from_text(normalized)
    if preference and not pending.get("dietary_preference"):
        return True
    if (_has_named_allergen(normalized) or "di ung" in normalized) and not pending.get("allergy_answered"):
        return True
    return False


def _health_context_for_turn(
    question: str,
    history: list[dict[str, str]] | None,
) -> dict[str, Any] | None:
    normalized = _normalized(question)
    if _is_explicit_recipe_request(normalized):
        return None
    product_fact_terms = (
        "thanh phan", "bao quan", "han su dung", "gia bao nhieu", "bao nhieu tien",
        "con hang", "ton kho", "co duong", "duong khong", "cong dung",
        "huong dan su dung", "cach su dung",
    )
    if any(term in normalized for term in product_fact_terms):
        return None

    pending = _health_context_from_history(history)
    answers_pending = _answers_pending_health_question(normalized, pending)
    answers_existing_detail = _answers_existing_health_context(normalized, pending)
    if _is_health_consultation_request(normalized) and not answers_pending and not answers_existing_detail:
        age_years, age_group = _health_age_from_text(normalized)
        product_query, product_category = _health_product_request(normalized)
        condition = _health_condition_from_text(normalized)
        allergy_declared = "di ung" in normalized or "khong dung nap" in normalized
        named_allergy = allergy_declared and _has_named_allergen(normalized)
        context: dict[str, Any] = {
            "active": True,
            "concern": question[:300],
            "condition": condition,
            "age_years": age_years,
            "age_months": _health_age_months_from_text(normalized),
            "age_group": age_group,
            "product_query": product_query,
            "product_category": product_category,
            "dietary_preference": _health_preference_from_text(normalized),
            "preference_answered": _health_preference_from_text(normalized) in {"vegan", "vegetarian"},
            "goal": _health_goal_from_text(normalized),
            "allergy_answered": named_allergy,
            "allergy_declared": allergy_declared,
            "allergies": question[:160] if named_allergy else None,
            "catalog_only": any(term in normalized for term in (
                "smartmart", "trong catalog", "trong he thong", "trong cua hang",
            )),
            "age_declined": False,
            "details_declined": False,
        }
    elif pending and (pending.get("awaiting") or answers_existing_detail):
        if any(marker in normalized for marker in ("gia bao nhieu", "thanh phan", "bao quan", "con hang")):
            return None
        context = dict(pending)
        context["concern"] = str(context.get("concern") or "")[:300]
        if context.get("awaiting") == "age":
            age_years, age_group = _health_age_from_text(normalized)
            if age_group:
                context.update(
                    age_years=age_years,
                    age_months=_health_age_months_from_text(normalized),
                    age_group=age_group,
                )
            elif _refuses_more_health_details(normalized):
                context.update(age_group="unknown", age_declined=True)
            else:
                return None
        elif context.get("awaiting") == "age_detail":
            age_months = _health_age_months_from_text(normalized)
            if age_months is None and normalized.isdigit():
                parsed_months = int(normalized)
                age_months = parsed_months if 0 <= parsed_months < 36 else None
            if age_months is not None:
                years = age_months // 12
                context.update(
                    age_months=age_months,
                    age_years=years,
                    age_group=_age_group_for_years(years),
                )
            else:
                return None
        elif context.get("awaiting") == "condition":
            condition = _health_condition_from_text(normalized)
            if condition:
                context["condition"] = condition
            elif any(term in normalized for term in (
                "khong co", "khong can", "chi bo sung", "dinh duong thong thuong",
                "khong han che", "khong bi benh", "khong mac benh",
            )):
                context["condition"] = None
                context["details_declined"] = True
            elif _refuses_more_health_details(normalized):
                context["details_declined"] = True
            else:
                return None
        elif context.get("awaiting") == "special_need":
            condition = _health_condition_from_text(normalized)
            preference = _health_preference_from_text(normalized)
            if condition:
                context["condition"] = condition
            elif preference:
                context["dietary_preference"] = preference
            elif any(term in normalized for term in (
                "khong", "thong thuong", "bo sung binh thuong", "khong han che",
                "khong co benh", "khong co nhu cau dac biet", "khong can han che",
            )):
                context["condition"] = None
                context["special_needs_answered"] = True
            elif _refuses_more_health_details(normalized):
                context["condition"] = None
                context["special_needs_answered"] = True
            else:
                return None
        elif context.get("awaiting") == "dietary_detail":
            preference = _health_preference_from_text(normalized)
            if preference in {"vegan", "vegetarian"}:
                context["dietary_preference"] = preference
                context["preference_answered"] = True
            elif _refuses_more_health_details(normalized):
                context["dietary_preference"] = "unknown"
                context["preference_answered"] = True
            else:
                return None
        elif context.get("awaiting") == "allergy":
            if _refuses_more_health_details(normalized):
                context["allergy_answered"] = True
                context["allergies"] = "unknown"
            elif _has_named_allergen(normalized):
                context["allergy_answered"] = True
                context["allergies"] = question[:160]
            elif any(word in normalized.split() for word in ("khong", "khongco", "no")):
                context["allergy_answered"] = True
                context["allergies"] = None
            else:
                context["allergies"] = "unspecified"
        elif context.get("awaiting") == "allergy_detail":
            if _refuses_more_health_details(normalized):
                context["allergy_answered"] = True
                context["allergies"] = "unknown"
            elif _has_named_allergen(normalized):
                context["allergy_answered"] = True
                context["allergies"] = question[:160]
            else:
                return None
        elif context.get("awaiting") == "product_type":
            product_query, product_category = _health_product_request(normalized)
            if not product_category:
                return None
            context.update(product_query=product_query, product_category=product_category)
        elif answers_existing_detail:
            age_years, age_group = _health_age_from_text(normalized)
            if age_group and not context.get("age_group"):
                context.update(
                    age_years=age_years,
                    age_months=_health_age_months_from_text(normalized),
                    age_group=age_group,
                )
            condition = _health_condition_from_text(normalized)
            if condition and context.get("condition") in {None, "unspecified_illness"}:
                context["condition"] = condition
            preference = _health_preference_from_text(normalized)
            if preference and not context.get("dietary_preference"):
                context["dietary_preference"] = preference
                context["preference_answered"] = preference in {"vegan", "vegetarian"}
            if _has_named_allergen(normalized) or "di ung" in normalized:
                context["allergy_declared"] = True
                context["allergy_answered"] = _has_named_allergen(normalized)
                context["allergies"] = question[:160] if context["allergy_answered"] else None
        else:
            return None
    else:
        return None

    urgent_terms = [term for term in HEALTH_URGENT_TERMS if term in normalized]
    if urgent_terms and not any(
        f"khong {term}" in normalized or f"khong bi {term}" in normalized
        for term in urgent_terms
    ):
        context["concern"] = question[:300]
        context["awaiting"] = None
        return context

    has_known_age = bool(
        context.get("age_group")
        and context.get("age_group") not in {"unknown", "child_unknown"}
    )
    if _health_age_is_required(context) and not has_known_age and not context.get("age_declined"):
        context["awaiting"] = "age"
    elif (
        context.get("age_group") == "under_1"
        and context.get("product_category") in {"milk", "complementary_food"}
        and context.get("age_months") is None
    ):
        context["awaiting"] = "age_detail"
    elif (
        context.get("product_category") == "complementary_food"
        and isinstance(context.get("age_months"), int)
        and context["age_months"] < 6
    ):
        context["awaiting"] = None
        context["complementary_food_too_early"] = True
    elif (
        context.get("allergy_declared")
        and not context.get("allergy_answered")
    ) or (
        context.get("condition") == "allergy"
        and not context.get("allergy_answered")
    ):
        context["awaiting"] = "allergy"
    elif not context.get("product_category"):
        context["awaiting"] = "product_type"
    else:
        context["awaiting"] = None
    return context


def _verified_product_value(product: dict[str, Any], field: str) -> Any:
    value = (
        product.get("product_knowledge", {})
        .get("verified_fields", {})
        .get(field)
    )
    return value.get("value") if isinstance(value, dict) else None


def _health_target_matches_age(
    target_users: str,
    age_group: str,
    age_years: int | None = None,
    age_months: int | None = None,
) -> bool:
    target = _normalized(target_users)
    if age_group in {"under_1", "1_5"} and age_months is not None:
        month_range = re.search(
            r"\b(\d{1,3})\s+(?:(?:den|toi|to|through)\s+)?(\d{1,3})\s+(?:thang|months?)\b",
            target,
        )
        if month_range:
            low, high = (int(value) for value in month_range.groups())
            return low <= age_months < high
        minimum_month = re.search(r"\b(?:tu|from)\s+(\d{1,3})\s+(?:thang|months?)\b", target)
        if minimum_month:
            return age_months >= int(minimum_month.group(1))
        if age_group == "under_1":
            return False
    if age_years is not None:
        year_range = re.search(r"\b(\d{1,3})\s+(?:(?:den|toi)\s+)?(\d{1,3})\s+tuoi\b", target)
        if year_range:
            low, high = (int(value) for value in year_range.groups())
            return low <= age_years <= high
        english_range = re.search(r"\b(\d{1,3})\s+(?:(?:to|through)\s+)?(\d{1,3})\s+years?\b", target)
        if english_range:
            low, high = (int(value) for value in english_range.groups())
            return low <= age_years <= high
        english_aged_range = re.search(
            r"\b(?:aged|age)\s+(\d{1,3})\s+(?:to|through)\s+(\d{1,3})(?:\s+years?)?\b",
            target,
        )
        if english_aged_range:
            low, high = (int(value) for value in english_aged_range.groups())
            return low <= age_years <= high
        minimum_year = re.search(r"\b(?:tu|from|over)\s+(\d{1,3})\s+tuoi\b", target)
        if minimum_year:
            return age_years >= int(minimum_year.group(1))
        english_minimum = re.search(r"\b(?:aged|age|over)\s+(\d{1,3})(?:\s+years?)?\b", target)
        if english_minimum:
            return age_years >= int(english_minimum.group(1))

    year_range = re.search(r"\b(\d{1,3})\s+(?:(?:den|toi)\s+)?(\d{1,3})\s+tuoi\b", target)
    if not year_range:
        year_range = re.search(r"\b(\d{1,3})\s+(?:(?:to|through)\s+)?(\d{1,3})\s+years?\b", target)
    if year_range:
        low, high = (int(value) for value in year_range.groups())
        if age_years is not None:
            return low <= age_years <= high
        query_ranges = {
            "1_5": (1, 5), "6_12": (6, 12), "13_17": (13, 17), "18_59": (18, 59),
        }
        if age_group in query_ranges:
            group_low, group_high = query_ranges[age_group]
            return low <= group_low and high >= group_high
        return False

    age_expressions = {
        "under_1": ("duoi 1 tuoi", "0 12 thang", "0 den 12 thang", "so sinh", "tu luc sinh", "infant", "newborn"),
        "1_5": ("tu 1 tuoi", "tu 1 den 3 tuoi", "tu 1 den 5 tuoi", "1 3 tuoi", "1 5 tuoi", "2 6 tuoi", "tre nho tu 1 tuoi", "toddler"),
        "6_12": ("6 12 tuoi", "6 den 12 tuoi", "tu 6 tuoi", "hoc sinh tieu hoc", "school age"),
        "13_17": ("13 17 tuoi", "tu 13 den 17 tuoi", "thanh thieu nien", "tu 13 tuoi", "teenager", "adolescent"),
        "18_59": ("nguoi truong thanh", "adult", "18 tuoi tro len", "18+"),
        "60_plus": (
            "nguoi cao tuoi", "nguoi lon tuoi", "nguoi gia", "tu 60 tuoi",
            "tren 60 tuoi", "60 tuoi tro len", "senior", "elderly", "60+",
            "60 years and older", "60 years or older",
        ),
    }
    if age_group == "under_1" and age_months is not None:
        if any(term in target for term in ("duoi 1 tuoi", "so sinh", "tu luc sinh", "infant", "newborn")):
            return True
    elif age_group == "60_plus":
        minimum_year = re.search(r"\b(?:tu|from)\s+(\d{1,3})\s+tuoi\b", target)
        if not minimum_year:
            minimum_year = re.search(r"\b(?:aged|age|over|from)\s+(\d{1,3})(?:\s+years?)?\b", target)
        if minimum_year and int(minimum_year.group(1)) <= 60:
            return True
        if any(expression in target for expression in age_expressions.get(age_group, ())):
            return True
    elif age_group == "18_59":
        if any(term in target for term in ("nguoi truong thanh", "adult")):
            return True
        if "nguoi lon" in target and "nguoi lon tuoi" not in target:
            return True
    elif any(expression in target for expression in age_expressions.get(age_group, ())):
        return True

    if age_group == "unknown":
        return any(term in target for term in (
            "nguoi tieu dung noi chung", "phu hop moi lua tuoi", "danh cho moi lua tuoi",
            "all ages", "for all ages",
        ))
    return False


def _health_product_is_age_eligible(
    product: dict[str, Any],
    context: dict[str, Any],
) -> bool:
    age_group = str(context.get("age_group") or "unknown")
    target_users = _verified_product_value(product, "target_users")
    product_text = _normalized(
        f"{product.get('TenSP') or ''} {product.get('MoTa') or ''} "
        f"{_verified_product_value(product, 'ingredients') or ''}"
    )
    if age_group in {"under_1", "1_5", "6_12", "13_17"}:
        if not isinstance(target_users, str) or not _health_target_matches_age(
            target_users,
            age_group,
            context.get("age_years"),
            context.get("age_months"),
        ):
            return False
        if age_group == "under_1" and context.get("age_months") is None:
            return False
    elif age_group == "unknown":
        if _health_age_is_required(context) or context.get("age_declined"):
            if not isinstance(target_users, str) or not _health_target_matches_age(target_users, "unknown"):
                return False
        else:
            restricted_age_text = _normalized(str(target_users or ""))
            restricted_age_text += " " + product_text
            if any(term in restricted_age_text for term in (
                "tre em", "so sinh", "infant", "toddler", "baby", "children",
                "tu 1 tuoi", "tu 6 tuoi", "6 12 tuoi", "13 17 tuoi",
            )):
                return False
    elif not isinstance(target_users, str) or not _health_target_matches_age(
        target_users,
        age_group,
        context.get("age_years"),
        context.get("age_months"),
    ):
        return False

    if age_group == "under_1" and any(term in product_text for term in ("mat ong", "honey")):
        return False
    return True


def _health_advisory_values(product: dict[str, Any], field: str) -> list[str]:
    knowledge = product.get("product_knowledge")
    advisory_fields = knowledge.get("advisory_fields") if isinstance(knowledge, dict) else None
    if not isinstance(advisory_fields, dict):
        return []
    values: list[str] = []
    for candidate in advisory_fields.get(field, {}).get("values", []):
        if (
            isinstance(candidate, dict)
            and candidate.get("identity_match") is not False
            and isinstance(candidate.get("value"), str)
            and candidate["value"].strip()
        ):
            value = candidate["value"].strip()
            if value not in values:
                values.append(value)
    return values


def _health_advisory_age_match(
    product: dict[str, Any],
    context: dict[str, Any],
) -> bool:
    knowledge = product.get("product_knowledge")
    advisory_fields = knowledge.get("advisory_fields") if isinstance(knowledge, dict) else None
    target_data = advisory_fields.get("target_users", {}) if isinstance(advisory_fields, dict) else {}
    if not isinstance(target_data, dict) or target_data.get("conflict"):
        return False
    values = _health_advisory_values(product, "target_users")
    age_group = str(context.get("age_group") or "unknown")
    if not values or age_group == "unknown":
        return False
    return all(
        _health_target_matches_age(
            value,
            age_group,
            context.get("age_years"),
            context.get("age_months"),
        )
        for value in values
    )


HEALTH_MATCHED = "MATCHED"
HEALTH_UNVERIFIED = "UNVERIFIED"
HEALTH_NOT_MATCHED = "NOT_MATCHED"


def _health_target_explicitly_mismatches_age(
    target_users: str,
    context: dict[str, Any],
) -> bool:
    target = _normalized(target_users)
    age_group = str(context.get("age_group") or "unknown")
    age_years = context.get("age_years")
    age_months = context.get("age_months")

    if age_group in {"under_1", "1_5"} and isinstance(age_months, int):
        month_range = re.search(
            r"\b(\d{1,3})\s+(?:(?:den|toi|to|through)\s+)?(\d{1,3})\s+(?:thang|months?)\b",
            target,
        )
        if month_range:
            low, high = (int(value) for value in month_range.groups())
            return not low <= age_months < high
        minimum_month = re.search(r"\b(?:tu|from)\s+(\d{1,3})\s+(?:thang|months?)\b", target)
        if minimum_month:
            return age_months < int(minimum_month.group(1))

    year_range = re.search(
        r"\b(\d{1,3})\s+(?:(?:den|toi|to|through)\s+)?(\d{1,3})\s+(?:tuoi|years?)\b",
        target,
    )
    if not year_range:
        year_range = re.search(
            r"\b(?:aged|age)\s+(\d{1,3})\s+(?:to|through)\s+(\d{1,3})(?:\s+years?)?\b",
            target,
        )
    if year_range:
        low, high = (int(value) for value in year_range.groups())
        if isinstance(age_years, int):
            return not low <= age_years <= high
        group_ranges = {
            "1_5": (1, 5), "6_12": (6, 12), "13_17": (13, 17), "18_59": (18, 59),
            "60_plus": (60, 130),
        }
        if age_group in group_ranges:
            requested_low, requested_high = group_ranges[age_group]
            return high < requested_low or low > requested_high

    explicit_groups = {
        "under_1": ("newborn", "infant", "so sinh", "duoi 1 tuoi", "0 12 thang"),
        "1_5": ("toddler", "tre nho", "1 3 tuoi", "1 5 tuoi", "1 5 years", "1 to 5 years"),
        "6_12": ("school age", "6 12 tuoi", "6 to 12 years"),
        "13_17": ("teenager", "adolescent", "thanh thieu nien", "13 17 tuoi"),
        "18_59": ("nguoi truong thanh", "nguoi lon", "adult", "18 59 tuoi", "18 to 59 years"),
        "60_plus": (
            "nguoi cao tuoi", "nguoi lon tuoi", "nguoi gia", "elderly", "senior",
            "60+", "60 tuoi tro len",
        ),
    }
    other_group_terms = {
        term
        for group, terms in explicit_groups.items()
        if group != age_group
        for term in terms
    }
    requested_terms = explicit_groups.get(age_group, ())
    has_requested_group = any(term in target for term in requested_terms)
    has_other_group = any(term in target for term in other_group_terms)
    return has_other_group and not has_requested_group


def _health_product_match_status(
    product: dict[str, Any],
    context: dict[str, Any],
) -> str:
    """Classify catalog evidence without conflating missing data with a mismatch."""
    statuses: list[str] = []
    age_group = str(context.get("age_group") or "unknown")
    target_users = _verified_product_value(product, "target_users")
    if _health_age_is_required(context) or age_group != "unknown":
        if not isinstance(target_users, str) or not target_users.strip():
            advisory_target_users = _health_advisory_values(product, "target_users")
            if any(
                _health_target_explicitly_mismatches_age(value, context)
                for value in advisory_target_users
            ):
                statuses.append(HEALTH_NOT_MATCHED)
            else:
                statuses.append(HEALTH_UNVERIFIED)
        elif _health_product_is_age_eligible(product, context):
            statuses.append(HEALTH_MATCHED)
        elif _health_target_explicitly_mismatches_age(target_users, context):
            statuses.append(HEALTH_NOT_MATCHED)
        else:
            statuses.append(HEALTH_UNVERIFIED)
    elif not _health_product_is_age_eligible(product, context):
        statuses.append(HEALTH_NOT_MATCHED)
    else:
        statuses.append(HEALTH_MATCHED)

    if not _health_product_is_category_eligible(product, context):
        category = context.get("product_category")
        if category == "complementary_food" and (
            not isinstance(_verified_product_value(product, "ingredients"), str)
            or not any(term in _normalized(
                f"{product.get('TenSP') or ''} {product.get('MoTa') or ''} {product.get('DanhMuc') or ''}"
            ) for term in ("an dam", "weaning", "baby food", "infant cereal"))
        ):
            statuses.append(HEALTH_UNVERIFIED)
        elif category == "sports_nutrition" and not _health_verified_text(product, "uses"):
            statuses.append(HEALTH_UNVERIFIED)
        elif category == "personal_care" and not _health_verified_text(product, "uses"):
            statuses.append(HEALTH_UNVERIFIED)
        elif category == "all_food" and not _verified_product_value(product, "nutrition"):
            statuses.append(HEALTH_UNVERIFIED)
        else:
            statuses.append(HEALTH_NOT_MATCHED)
    else:
        statuses.append(HEALTH_MATCHED)

    condition = context.get("condition")
    if condition in HEALTH_SPECIAL_DIET_CONDITIONS or context.get("goal") == "weight_management":
        if _health_product_is_condition_eligible(product, context):
            statuses.append(HEALTH_MATCHED)
        elif (
            not _verified_product_value(product, "target_users")
            or not _verified_product_value(product, "nutrition")
            or not _verified_product_value(product, "ingredients")
        ):
            statuses.append(HEALTH_UNVERIFIED)
        else:
            statuses.append(HEALTH_UNVERIFIED)

    preference = context.get("dietary_preference")
    if preference in {"vegan", "vegetarian"}:
        ingredients = _verified_product_value(product, "ingredients")
        if not isinstance(ingredients, str) or not ingredients.strip():
            statuses.append(HEALTH_UNVERIFIED)
        elif _health_product_is_preference_eligible(product, context):
            statuses.append(HEALTH_MATCHED)
        else:
            statuses.append(HEALTH_NOT_MATCHED)

    allergies = context.get("allergies")
    if allergies:
        ingredients = _verified_product_value(product, "ingredients")
        if not isinstance(ingredients, str) or not ingredients.strip():
            statuses.append(HEALTH_UNVERIFIED)
        elif _health_product_is_allergy_eligible(product, context):
            statuses.append(HEALTH_MATCHED)
        else:
            statuses.append(HEALTH_NOT_MATCHED)

    if HEALTH_NOT_MATCHED in statuses:
        return HEALTH_NOT_MATCHED
    condition = context.get("condition")
    if condition and condition not in HEALTH_SPECIAL_DIET_CONDITIONS and condition != "allergy":
        # A symptom or unspecified illness is not evidence that a grocery item
        # is suitable for that condition.
        statuses.append(HEALTH_UNVERIFIED)
    if HEALTH_UNVERIFIED in statuses:
        return HEALTH_UNVERIFIED
    return HEALTH_MATCHED


def _health_product_is_preference_eligible(
    product: dict[str, Any],
    context: dict[str, Any],
) -> bool:
    preference = context.get("dietary_preference")
    if preference in {"vegetarian_unspecified", "unknown"}:
        return False
    if preference not in {"vegan", "vegetarian"}:
        return True
    ingredients = _verified_product_value(product, "ingredients")
    if not isinstance(ingredients, str) or not ingredients.strip():
        return False
    normalized_ingredients = _normalized(ingredients)
    normalized_category = _normalized(str(product.get("DanhMuc") or ""))
    if any(term in normalized_category for term in ("thit", "thuy san", "meat", "fish", "seafood")):
        return False
    animal_ingredients = (
        "thit", "thit bo", "beef", "bo vien", "bo xay", "heo", "lon", "ga", "fish",
        "ca hoi", "ca basa", "ca ngu", "ca loc", "ca thu", "hai san", "tom", "cua",
        "gelatin", "collagen", "mo dong vat", "animal fat", "fish oil",
    )
    if any(re.search(rf"\b{re.escape(term)}\b", normalized_ingredients) for term in animal_ingredients):
        return False
    vegan_exclusions = ("sua", "whey", "casein", "lactose", "trung", "egg", "mat ong", "honey")
    if preference == "vegan" and any(
        re.search(rf"\b{re.escape(term)}\b", normalized_ingredients)
        for term in vegan_exclusions
    ):
        return False
    return True


def _health_product_is_condition_eligible(
    product: dict[str, Any],
    context: dict[str, Any],
) -> bool:
    condition = context.get("condition")
    goal = context.get("goal")
    if condition not in HEALTH_SPECIAL_DIET_CONDITIONS and goal != "weight_management":
        return True
    target_users = _verified_product_value(product, "target_users")
    if not isinstance(target_users, str):
        return False
    target = _normalized(target_users)
    condition_phrases = HEALTH_CONDITION_TERMS.get(str(condition), ())
    verified_nutrition = _verified_product_value(product, "nutrition")
    if not isinstance(verified_nutrition, (str, dict, list)) or not verified_nutrition:
        return False
    nutrition_text = _normalized(_health_verified_text(product, "nutrition") or "")
    uses_text = _normalized(_health_verified_text(product, "uses") or "")
    ingredients = _verified_product_value(product, "ingredients")
    if not isinstance(ingredients, str) or not ingredients.strip():
        return False
    if goal == "weight_management":
        return (
            any(term in target or term in uses_text for term in ("weight management", "kiem soat can nang", "giam can"))
            and any(term in nutrition_text for term in ("calorie", "energy", "kcal", "nang luong"))
        )
    if not any(phrase in target for phrase in condition_phrases):
        return False
    if condition == "diabetes":
        return (
            bool(re.search(r"\b(?:carbohydrate|carb|bot duong)\b.{0,40}\d", nutrition_text))
            and bool(re.search(r"\b(?:sugar|duong)\b.{0,40}\d", nutrition_text))
        )
    if condition in {"hypertension", "heart_disease"}:
        return (
            any(phrase in nutrition_text for phrase in ("low sodium", "it natri", "natri thap", "low salt"))
            and bool(re.search(r"\b(?:sodium|natri)\b.{0,40}\d", nutrition_text))
        )
    if condition == "kidney_disease":
        return all(
            bool(re.search(rf"\b(?:{names})\b.{{0,40}}\d", nutrition_text))
            for names in ("sodium|natri", "potassium|kali", "phosphorus|phot pho")
        )
    if condition == "anemia":
        return any(term in nutrition_text for term in ("iron", "sat")) and bool(
            re.search(r"\b(?:iron|sat)\b.{0,40}\d", nutrition_text)
        )
    if condition == "stomach_condition":
        return any(term in nutrition_text for term in (
            "de tieu hoa", "easy to digest", "low acid", "it axit",
        ))
    return False


def _health_product_is_allergy_eligible(
    product: dict[str, Any],
    context: dict[str, Any],
) -> bool:
    allergy_text = context.get("allergies")
    if not allergy_text:
        return True
    if allergy_text in {"unknown", "unspecified"}:
        return False
    ingredients = _verified_product_value(product, "ingredients")
    if not isinstance(ingredients, str) or not ingredients.strip():
        return False
    normalized_ingredients = _normalized(ingredients)
    normalized_allergy = _normalized(str(allergy_text))
    allergen_aliases = {
        "sua bo": ("sua bo", "sua", "casein", "whey", "lactose"),
        "lactose": ("lactose", "sua", "sua bo"),
        "lac to": ("lactose", "sua", "sua bo"),
        "dau phong": ("dau phong", "lac", "peanut"),
        "dau nanh": ("dau nanh", "soy"),
        "soy": ("dau nanh", "soy"),
        "hai san": ("hai san", "tom", "cua", "shrimp", "crab"),
        "trung": ("trung", "egg"),
        "fish": ("ca", "fish"),
        "gluten": ("gluten", "lua mi", "bot mi"),
        "me": ("me", "sesame"),
        "sesame": ("me", "sesame"),
        "hat dieu": ("hat dieu", "cashew"),
        "cashew": ("hat dieu", "cashew"),
        "hanh nhan": ("hanh nhan", "almond"),
        "almond": ("hanh nhan", "almond"),
        "oc cho": ("oc cho", "walnut"),
        "walnut": ("oc cho", "walnut"),
        "hazelnut": ("hazelnut", "hat phi"),
        "nuts": ("hat dieu", "hanh nhan", "oc cho", "hazelnut", "nuts"),
        "tree nuts": ("hat dieu", "hanh nhan", "oc cho", "hazelnut", "nuts"),
        "wheat": ("lua mi", "bot mi", "wheat"),
    }
    terms = next((aliases for key, aliases in allergen_aliases.items() if key in normalized_allergy), (normalized_allergy,))
    return not any(term in normalized_ingredients for term in terms)


def _health_product_is_category_eligible(
    product: dict[str, Any],
    context: dict[str, Any],
) -> bool:
    product_text = _normalized(
        f"{product.get('TenSP') or ''} {product.get('MoTa') or ''} "
        f"{product.get('DanhMuc') or ''} {_health_verified_text(product, 'uses') or ''} "
        f"{_health_verified_text(product, 'ingredients') or ''}"
    )
    category = context.get("product_category")
    if category == "complementary_food":
        if context.get("age_months") is None or context.get("age_months") < 6:
            return False
        if not isinstance(_verified_product_value(product, "ingredients"), str):
            return False
        return any(term in product_text for term in (
            "an dam", "weaning", "baby food", "infant cereal", "bot an", "chao an dam",
        ))
    if category == "sports_nutrition":
        uses = _normalized(_health_verified_text(product, "uses") or "")
        nutrition = _verified_product_value(product, "nutrition")
        return bool(nutrition) and any(term in uses for term in (
            "the thao", "tap luyen", "tap gym", "sports", "exercise", "muscle",
        ))
    if category == "personal_care":
        uses = _normalized(_health_verified_text(product, "uses") or "")
        eligible = (
            "hoa my pham" in product_text
            or "cham soc ca nhan" in product_text
        ) and bool(uses)
        if not eligible:
            return False
        query = _normalized(str(context.get("product_query") or ""))
        specific_terms = {
            "dau goi": ("dau goi", "shampoo"),
            "sua tam": ("sua tam", "body wash", "shower gel"),
            "kem chong nang": ("chong nang", "sunscreen", "sun protection"),
            "kem duong da": ("duong da", "moisturizer", "skin care"),
            "cham soc da": ("duong da", "cham soc da", "skin care", "moisturizer"),
            "cham soc toc": ("cham soc toc", "hair care", "dau goi", "shampoo"),
            "nuoc rua tay": ("rua tay", "hand wash", "hand sanitizer"),
            "kem danh rang": ("danh rang", "toothpaste"),
        }
        return all(
            any(term in product_text or term in uses for term in required_terms)
            for key, required_terms in specific_terms.items()
            if key in query
        )
    if category == "all_food":
        if context.get("dietary_preference") in {"vegan", "vegetarian"}:
            return isinstance(_verified_product_value(product, "ingredients"), str)
        return bool(_verified_product_value(product, "nutrition"))
    if category not in {"juice", "all_drinks"}:
        return True
    excluded_drinks = (
        "nuoc ngot", "soft drink", "soda", "energy drink", "nuoc tang luc",
        "redbull", "sting", "coca cola", "cocacola", "pepsi", "coffee",
        "ca phe", "caffeine",
    )
    if any(term in product_text for term in excluded_drinks):
        return False
    is_water = any(term in product_text for term in ("nuoc suoi", "nuoc khoang", "bottled water"))
    return is_water or bool(_verified_product_value(product, "nutrition"))


def _health_verified_text(product: dict[str, Any], field: str) -> str | None:
    value = _verified_product_value(product, field)
    if isinstance(value, str) and value.strip():
        return value.strip()[:500]
    if isinstance(value, dict):
        details = []
        for key, raw_item in value.items():
            item = raw_item.get("value") if isinstance(raw_item, dict) and "value" in raw_item else raw_item
            if item is None or isinstance(item, (dict, list)):
                continue
            details.append(f"{str(key).replace('_', ' ')}: {item}")
        if details:
            return "; ".join(details)[:500]
    if isinstance(value, list):
        return "; ".join(str(item) for item in value if item is not None)[:500] or None
    return None


def _health_reference_products(
    context: dict[str, Any],
    catalog_products: list[dict[str, Any]],
    *,
    limit: int = 5,
) -> tuple[list[dict[str, Any]], str]:
    limit = max(0, min(int(limit), 5))
    if not limit:
        return [], "not_needed"
    if not settings.health_reference_search_enabled:
        return [], "disabled"
    if context.get("condition") == "allergy" or context.get("allergy_declared") or context.get("allergies"):
        return [], "not_verifiable"

    category_names = {
        "milk": "sữa/dinh dưỡng dạng sữa",
        "juice": "nước ép",
        "all_drinks": "đồ uống dinh dưỡng",
        "fruit": "trái cây",
        "all_food": "thực phẩm dinh dưỡng",
        "complementary_food": "thực phẩm ăn dặm",
        "sports_nutrition": "dinh dưỡng thể thao",
        "personal_care": "sản phẩm chăm sóc cá nhân",
    }
    category = str(context.get("product_category") or "")
    category_name = category_names.get(category)
    if not category_name:
        return [], "not_searched"
    age_group = str(context.get("age_group") or "")
    audience = {
        "under_1": "trẻ dưới 1 tuổi",
        "1_5": "trẻ 1 đến 5 tuổi",
        "6_12": "trẻ 6 đến 12 tuổi",
        "13_17": "thanh thiếu niên",
        "18_59": "người trưởng thành",
        "60_plus": "người từ 60 tuổi trở lên",
    }.get(age_group)
    if _health_age_is_required(context) and not audience:
        return [], "not_searched"
    condition = context.get("condition")
    condition_query = {
        "diabetes": "tiểu đường thông tin đường carbohydrate",
        "hypertension": "huyết áp thông tin natri",
        "heart_disease": "tim mạch thông tin natri",
        "kidney_disease": "bệnh thận thông tin natri kali phốt pho",
        "anemia": "thiếu máu sắt",
        "stomach_condition": "dạ dày dễ tiêu hóa",
    }.get(str(condition), " ".join(HEALTH_CONDITION_TERMS.get(str(condition), ())))
    preference = context.get("dietary_preference")
    preference_query = "thuần chay thành phần hãng" if preference == "vegan" else (
        "ăn chay thành phần hãng" if preference == "vegetarian" else ""
    )
    query_parts = [category_name]
    if context.get("product_query"):
        query_parts.append(str(context["product_query"]))
    if audience:
        query_parts.append(audience)
    if condition_query:
        query_parts.append(condition_query)
    if context.get("goal") == "weight_management":
        query_parts.append("kiểm soát cân nặng năng lượng dinh dưỡng")
    if preference_query:
        query_parts.append(preference_query)
    query_parts.append("thông tin nhà sản xuất")
    allowed_domains = settings.health_reference_domain_set
    try:
        results, search_status = search_web_with_status(
            " ".join(query_parts),
            limit=limit,
            product_search=True,
            allowed_domains=allowed_domains,
        )
    except Exception as exc:
        logger.warning("Health reference search failed: %s", type(exc).__name__)
        return [], "unavailable"
    if search_status != "ok":
        return [], search_status

    catalog_names = [
        _normalized(str(product.get("TenSP") or ""))
        for product in catalog_products
        if product.get("TenSP")
    ]
    references: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in results:
        title = str(item.get("name") or item.get("title") or "").strip()
        snippet = str(item.get("description") or item.get("snippet") or "").strip()
        source_url = str(item.get("source_url") or item.get("url") or "").strip()
        host = (urlparse(source_url).hostname or "").lower()
        if not title or not snippet or not source_url.startswith("https://"):
            continue
        if not any(host == domain or host.endswith("." + domain) for domain in allowed_domains):
            continue
        source_audience = str(item.get("audience") or "").strip()
        source_category = str(item.get("category") or "").strip()
        evidence = _normalized(f"{title} {snippet} {source_audience} {source_category}")
        if not _health_reference_evidence_matches(evidence, context):
            continue
        key = _normalized(title)
        if not key or key in seen or any(key in name or name in key for name in catalog_names if name):
            continue
        seen.add(key)
        reference = {
            "name": title[:160],
            "description": snippet[:320],
            "audience": source_audience or None,
            "category": source_category or category_name,
            "source_name": host,
            "source_url": source_url,
            "kind": "external_product",
        }
        for field in (
            "brand", "image_url", "package_size", "ingredients", "nutrition",
            "flavor", "origin", "uses",
        ):
            value = item.get(field)
            if value is not None:
                reference[field] = value
        references.append(reference)
        if len(references) >= limit:
            break
    return references, "verified" if references else "unverified"


def _external_products_from_history(
    history: list[dict[str, str]] | None,
) -> list[dict[str, Any]]:
    for item in reversed(history or []):
        if item.get("role") != "assistant":
            continue
        content = str(item.get("content") or "")
        marker_index = content.rfind(EXTERNAL_PRODUCTS_CONTEXT_MARKER)
        if marker_index < 0:
            continue
        encoded = content[marker_index + len(EXTERNAL_PRODUCTS_CONTEXT_MARKER):].strip()
        try:
            value, _ = json.JSONDecoder().raw_decode(encoded)
        except (ValueError, TypeError):
            return []
        if not isinstance(value, list):
            return []
        return [
            dict(product)
            for product in value[:5]
            if isinstance(product, dict) and product.get("kind") == "external_product"
        ]
    return []


def _is_external_product_follow_up(question: str) -> bool:
    normalized = _normalized(question)
    return any(phrase in normalized for phrase in (
        "re hon", "gia re hon", "loai nay", "san pham nay", "hop nay",
        "chai nay", "no co", "nay co", "bao nhieu duong", "thanh phan",
        "dinh duong", "gia bao nhieu", "bao nhieu tien", "tim o winmart",
        "tim tai winmart", "o winmart", "tim o bach hoa xanh", "tim o go",
        "huong vi", "vi gi", "nguon goc", "xuat xu", "bao quan",
        "han su dung", "cach su dung", "cong dung", "dung tich", "khoi luong",
    )) or bool(re.search(r"\b(?:n[oó]|this one|that one)\b", normalized))


def _prior_product_search_query(history: list[dict[str, str]] | None) -> str:
    for item in reversed(history or []):
        if item.get("role") == "user":
            text = str(item.get("content") or "").strip()
            if text:
                return text[:250]
    return ""


def _same_external_product(left: str, right: str) -> bool:
    ignored = {"sua", "milk", "nutrition", "formula", "product", "san", "pham", "cho", "loai"}
    left_tokens = {
        token for token in _normalized(left).split()
        if (len(token) > 2 or token in {"it", "co", "khong"}) and token not in ignored
    }
    right_tokens = set(_normalized(right).split())
    return bool(left_tokens) and left_tokens.issubset(right_tokens)


def _reference_search_answer(
    query: str,
    *,
    limit: int = 5,
    max_price: Decimal | None = None,
    prior_reference: dict[str, Any] | None = None,
    catalog_product_exists: bool = False,
    internal_product_match: bool = False,
) -> dict[str, Any]:
    try:
        references, status = search_product_references(
            query,
            limit=min(max(int(limit), 1), 5),
            max_price=max_price,
        )
    except Exception as exc:
        logger.warning("Official product reference search failed: %s", type(exc).__name__)
        references, status = [], "unavailable"
    if references and _is_product_advice_request(query):
        references = [
            item for item in references
            if isinstance(item, dict)
            and _product_advice_constraints_match(item, query, catalog_item=False)
        ]
        if not references:
            status = "unverified"
    note = (
        "Mặt hàng này có trong catalog SmartMart. Thông tin dưới đây được tham khảo bên ngoài "
        "và không phản ánh tồn kho SmartMart."
        if catalog_product_exists else
        "Mình tìm thấy thông tin về sản phẩm; các mục dưới đây là gợi ý tham khảo bên ngoài "
        "và không phản ánh tồn kho SmartMart."
        if internal_product_match else
        "Mình chưa tìm thấy sản phẩm phù hợp trong catalog SmartMart. Các mục dưới đây chỉ là "
        "gợi ý bên ngoài, không phải hàng trong cửa hàng và không thể thêm vào giỏ SmartMart."
    )
    if references:
        answer = note
        if max_price is not None:
            answer += " Mình đã lọc theo mức giá tối đa bạn nêu."
        elif prior_reference and any(
            phrase in _normalized(query) for phrase in ("re hon", "gia re hon")
        ):
            answer += " Giá có thể thay đổi; bạn nên kiểm tra lại trước khi mua."
        return {
            "answer": answer,
            "products": [],
            "reference_products": references,
            "reference_search_status": "ok",
            "intent": "product_search",
            "source": "internet",
        }
    if status == "disabled":
        answer = "Hiện mình chỉ có thể gợi ý sản phẩm trong catalog SmartMart."
    elif status == "timeout":
        answer = "Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài. Bạn có thể thử lại sau."
    elif status == "rate_limited":
        answer = "Nguồn tham khảo đang tạm bận; bạn có thể thử lại sau."
    elif status == "provider_blocked":
        answer = "Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
    elif status == "connection_refused":
        answer = "Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
    elif status == "dns_error":
        answer = "Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
    elif status == "forbidden":
        answer = "Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
    elif status == "unavailable":
        answer = "Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài. Bạn có thể thử lại sau."
    elif status == "misconfigured":
        answer = "Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
    elif status == "unverified":
        answer = "Mình chưa tìm thấy đủ thông tin phù hợp để gợi ý sản phẩm."
    else:
        answer = "Mình chưa tìm thấy sản phẩm phù hợp trong catalog SmartMart hoặc nguồn tham khảo."
    return {
        "answer": answer,
        "products": [],
        "reference_products": [],
        "reference_search_status": status,
        "intent": "product_search",
        "source": "internet" if status in {"ok", "no_results", "unverified"} else "web_search_unavailable",
    }


def _supplement_product_reference_cards(
    query: str,
    catalog_products: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    try:
        records, status = search_product_references(query, limit=5)
    except Exception as exc:
        logger.warning("Official product supplement search failed: %s", type(exc).__name__)
        return [], "unavailable"
    catalog_names = [
        _normalized(str(product.get("TenSP") or ""))
        for product in catalog_products
        if product.get("TenSP")
    ]
    references: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        name = str(record.get("name") or "").strip()
        url = str(record.get("source_url") or "").strip()
        host = (urlparse(url).hostname or "").lower()
        key = _normalized(name)
        if (
            not key or not url.startswith("https://")
            or not record.get("description")
            or not record.get("source_type") == "internet"
            or key in seen
            or any(key in catalog_name or catalog_name in key for catalog_name in catalog_names if catalog_name)
        ):
            continue
        if host not in settings.product_reference_domain_set and not any(
            host.endswith("." + domain)
            for domain in settings.product_reference_domain_set
        ):
            continue
        if not _product_advice_constraints_match(record, query, catalog_item=False):
            continue
        seen.add(key)
        reference = {
            "name": name[:200],
            "description": str(record["description"])[:500],
            "source_name": str(record.get("source_name") or host),
            "source_url": url,
            "kind": "external_product",
            "source_type": "internet",
        }
        for field in (
            "brand", "image_url", "price", "price_qualifier", "currency",
            "package_size", "audience", "category", "ingredients", "nutrition",
            "flavor", "origin", "uses",
        ):
            if record.get(field) is not None:
                reference[field] = record[field]
        references.append(reference)
        if len(references) >= 5:
            break
    return references, ("verified" if references else status)


def _gemini_product_advice_fallback(
    db: Session,
    question: str,
    history: list[dict[str, str]] | None,
    *,
    reference_status: str,
    search_note: str,
) -> dict[str, Any]:
    """Keep the chat useful after both verified product sources fail."""
    try:
        response = answer_with_gemini(
            db,
            "Chưa tìm thấy gợi ý sản phẩm cụ thể phù hợp. Trả lời hữu ích theo hướng dẫn chung, "
            "không giải thích quy trình nội bộ, không nêu tên thương hiệu/SKU, không đoán giá, "
            "tồn kho, thành phần hay công dụng của một sản phẩm cụ thể. Câu hỏi của người dùng: "
            + question,
            history,
            intent="general",
            enable_tools=False,
            catalog_unavailable=True,
        )
    except Exception as exc:
        logger.warning("Product search Gemini fallback failed: %s", type(exc).__name__)
        response = None
    answer = str(response.get("answer") or "").strip() if isinstance(response, dict) else ""
    if not answer and search_note:
        answer = search_note
    if not answer:
        answer = "Mình chưa tìm thấy sản phẩm phù hợp trong lần tra cứu này."
    return {
        "answer": sanitize_user_facing_answer(answer),
        "products": [],
        "reference_products": [],
        "reference_search_status": reference_status,
        "intent": "product_search",
        "source": "gemini" if response else (
            "gemini_unavailable"
            if gemini_api_manager.is_configured()
            else "web_search_unavailable"
        ),
    }


def _answer_after_unverified_product_search(
    db: Session,
    question: str,
    history: list[dict[str, str]] | None,
    result: dict[str, Any],
    *,
    intent: str,
) -> dict[str, Any]:
    if result.get("reference_products"):
        result["intent"] = intent
        return result
    fallback = _gemini_product_advice_fallback(
        db,
        question,
        history,
        reference_status=str(result.get("reference_search_status") or "unverified"),
        search_note=str(result.get("answer") or ""),
    )
    fallback["intent"] = intent
    return fallback


def _external_product_follow_up(
    question: str,
    history: list[dict[str, str]] | None,
    external_products: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not external_products or not _is_external_product_follow_up(question):
        return None
    normalized = _normalized(question)
    prior = external_products[0]
    query = str(prior.get("name") or "").strip()
    if not query:
        return None
    max_price = None
    if any(phrase in normalized for phrase in ("re hon", "gia re hon")):
        previous_price = prior.get("price")
        if prior.get("currency") == "VND" and previous_price is not None:
            try:
                max_price = Decimal(str(previous_price))
            except (InvalidOperation, ValueError):
                max_price = None
        query = f"{_prior_product_search_query(history)} {query} {question}"
    elif any(term in normalized for term in ("winmart", "bach hoa xanh", "go vietnam", "tim o go")):
        query = f"{query} {question}"
    else:
        query = f"{query} {question}"
    result = _reference_search_answer(
        query,
        max_price=max_price,
        prior_reference=prior,
    )
    is_cheaper_request = any(phrase in normalized for phrase in ("re hon", "gia re hon"))
    prior_identity = f"{prior.get('brand') or ''} {prior.get('name') or ''}"
    if result.get("reference_products"):
        if is_cheaper_request:
            result["reference_products"] = [
                product for product in result["reference_products"]
                if not _same_external_product(
                    prior_identity,
                    f"{product.get('brand') or ''} {product.get('name') or ''}",
                )
            ]
        else:
            result["reference_products"] = [
                product for product in result["reference_products"]
                if _same_external_product(
                    prior_identity,
                    f"{product.get('brand') or ''} {product.get('name') or ''}",
                )
            ]
        if not result["reference_products"]:
            result["answer"] = (
                "Mình chưa xác minh được lựa chọn khác trên nguồn chính thức; "
                "không thể kết luận giá thấp hơn hoặc thông tin của sản phẩm được nhắc đến."
            )
            result["reference_search_status"] = "unverified"
            result["source"] = "internet"
    result["intent"] = "product_information" if any(
        term in normalized for term in ("thanh phan", "dinh duong", "duong", "gia bao nhieu", "bao nhieu tien")
    ) else "product_search"
    if result.get("reference_products"):
        facts = []
        for product in result["reference_products"]:
            if "duong" in normalized or "dinh duong" in normalized:
                facts.append(product.get("nutrition") or "Trang chính thức chưa công bố thông tin dinh dưỡng có cấu trúc.")
            elif "thanh phan" in normalized:
                facts.append(product.get("ingredients") or "Trang chính thức chưa công bố thành phần có cấu trúc.")
            elif any(term in normalized for term in ("huong vi", "vi gi")):
                facts.append(product.get("flavor") or "Trang chính thức chưa công bố hương vị có cấu trúc.")
            elif any(term in normalized for term in ("nguon goc", "xuat xu")):
                facts.append(product.get("origin") or "Trang chính thức chưa công bố nguồn gốc có cấu trúc.")
            elif any(term in normalized for term in ("dung tich", "khoi luong")):
                facts.append(product.get("package_size") or "Trang chính thức chưa công bố quy cách có cấu trúc.")
            elif "cong dung" in normalized or "use" in normalized:
                facts.append(product.get("description") or "Trang chính thức chưa công bố mô tả sản phẩm có cấu trúc.")
            elif "gia" in normalized or "tien" in normalized:
                facts.append(
                    f"{'Giá từ ' if product.get('price_qualifier') == 'from' else ''}{product.get('price')} {product.get('currency')}" if product.get("price") is not None
                    else "Giá chưa xác minh – vui lòng kiểm tra tại website."
                )
        if facts:
            result["answer"] = " ".join(dict.fromkeys(str(item) for item in facts)) + " Nguồn chi tiết nằm trên thẻ tham khảo."
    prior_health_context = _health_context_from_history(history)
    if prior_health_context and (
        prior_health_context.get("condition")
        or prior_health_context.get("age_group") in {"under_1", "1_5", "6_12", "13_17"}
        or prior_health_context.get("allergies")
    ):
        result["answer"] = str(result.get("answer") or "") + (
            " Các thông tin Internet này không xác nhận sản phẩm phù hợp với bệnh lý, độ tuổi hoặc dị ứng; "
            "hãy kiểm tra thành phần và dinh dưỡng đã công bố với chuyên gia khi cần."
        )
    return result


def _missing_verified_product_fact(
    question: str,
    products: list[dict[str, Any]] | None,
) -> bool:
    normalized = _normalized(question)
    requested_field: str | None = None
    if any(term in normalized for term in ("thanh phan", "ingredients")):
        requested_field = "ingredients"
    elif any(term in normalized for term in ("duong", "calo", "protein", "vitamin", "dinh duong", "nutrition")):
        requested_field = "nutrition"
    elif any(term in normalized for term in ("huong vi", "vi gi", "taste", "flavor")):
        requested_field = "flavor"
    elif any(term in normalized for term in ("nguon goc", "xuat xu", "origin")):
        requested_field = "origin"
    elif any(term in normalized for term in ("bao quan", "storage")):
        requested_field = "storage_instructions"
    elif any(term in normalized for term in ("han su dung", "expiration", "shelf life")):
        requested_field = "shelf_life_information"
    elif any(term in normalized for term in ("cach su dung", "huong dan su dung", "usage")):
        requested_field = "usage_instructions"
    elif any(term in normalized for term in ("dung tich", "bao nhieu ml")):
        requested_field = "category_attributes.volume"
    elif any(term in normalized for term in (
        "khoi luong", "bao nhieu gram", "bao nhieu g", "quy cach", "dong goi",
        "packaging", "package size",
    )):
        requested_field = "packaging"
    elif any(term in normalized for term in ("mo ta", "chi tiet san pham", "description")):
        requested_field = "detailed_description"
    elif any(term in normalized for term in ("cong dung", "uses", "use")):
        requested_field = "uses"
    if not requested_field:
        return False
    for product in products or []:
        verified = (
            product.get("product_knowledge", {})
            .get("verified_fields", {})
        )
        field_value = verified.get(requested_field) if isinstance(verified, dict) else None
        if requested_field.startswith("category_attributes.") and isinstance(verified, dict):
            attributes = verified.get("category_attributes")
            field_value = attributes.get(requested_field.split(".", 1)[1]) if isinstance(attributes, dict) else None
        if field_value is None:
            continue
        value = field_value.get("value") if isinstance(field_value, dict) else field_value
        if requested_field != "nutrition":
            if value:
                return False
            continue
        if "duong" in normalized:
            if isinstance(value, dict):
                sugar_value = next((
                    item for key, item in value.items()
                    if any(word in _normalized(str(key)) for word in ("duong", "sugar"))
                ), None)
                if sugar_value is not None:
                    return False
            elif isinstance(value, str) and re.search(r"\b(?:duong|sugar)\b", _normalized(value)):
                return False
        elif value:
            return False
    return True


def _health_reference_evidence_matches(evidence: str, context: dict[str, Any]) -> bool:
    age_group = str(context.get("age_group") or "")
    if age_group:
        if not _health_target_matches_age(
            evidence,
            age_group,
            context.get("age_years"),
            context.get("age_months"),
        ):
            return False
    category = context.get("product_category")
    category_terms = {
        "milk": ("sua", "milk", "dinh duong dang sua", "nutrition formula", "nutritional drink", "dinh duong", "formula"),
        "juice": ("nuoc ep", "juice"),
        "all_drinks": ("do uong", "dinh duong", "drink"),
        "fruit": ("trai cay", "hoa qua", "fruit"),
        "all_food": ("thuc pham", "food", "dinh duong"),
        "complementary_food": ("an dam", "weaning", "baby food", "infant cereal"),
        "sports_nutrition": ("protein", "whey", "the thao", "sports nutrition"),
        "personal_care": ("cham soc", "personal care", "hoa my pham"),
    }
    if not any(term in evidence for term in category_terms.get(str(category), ())):
        return False

    condition = context.get("condition")
    condition_terms = HEALTH_CONDITION_TERMS.get(str(condition), ())
    if condition in HEALTH_SPECIAL_DIET_CONDITIONS:
        if not any(_normalized(term) in evidence for term in condition_terms):
            return False
        if condition == "diabetes" and not (
            any(term in evidence for term in ("carbohydrate", "carb", "bot duong"))
            and any(term in evidence for term in ("sugar", "duong"))
            and len(re.findall(r"\b\d+(?:\.\d+)?\s*(?:g|gram|mg)\b", evidence)) >= 2
        ):
            return False
        if condition in {"hypertension", "heart_disease"} and not any(
            term in evidence for term in ("natri", "sodium")
        ):
            return False
        if condition in {"hypertension", "heart_disease"} and not any(
            term in evidence for term in ("low sodium", "natri thap", "it natri")
        ):
            return False
        if condition == "kidney_disease" and not all(
            any(term in evidence for term in nutrient_terms)
            and bool(re.search(rf"\b(?:{pattern})\b.{{0,40}}\d", evidence))
            for nutrient_terms, pattern in (
                (("natri", "sodium"), "natri|sodium"),
                (("kali", "potassium"), "kali|potassium"),
                (("phot pho", "phosphorus"), "phot pho|phosphorus"),
            )
        ):
            return False
        if condition == "anemia" and not any(term in evidence for term in ("sat", "iron")):
            return False
        if condition == "stomach_condition" and not any(
            term in evidence for term in ("de tieu hoa", "easy to digest", "it axit")
        ):
            return False
    elif condition and condition not in {"allergy", "unspecified_illness"}:
        condition_terms = HEALTH_CONDITION_TERMS.get(str(condition), ())
        if not condition_terms or not any(_normalized(term) in evidence for term in condition_terms):
            return False
    if context.get("goal") == "weight_management" and not any(
        term in evidence for term in ("kiem soat can nang", "weight management", "calorie", "kcal")
    ):
        return False
    preference = context.get("dietary_preference")
    if preference == "vegan" and not any(term in evidence for term in ("thuan chay", "vegan", "plant based")):
        return False
    if preference == "vegetarian" and not any(term in evidence for term in ("an chay", "vegetarian", "plant based")):
        return False
    if category == "complementary_food" and (
        context.get("age_months") is None or context.get("age_months") < 6
    ):
        return False
    return True


def _health_product_identity_matches(product: dict[str, Any], evidence: str) -> bool:
    name = _normalized(str(product.get("TenSP") or ""))
    brand = _normalized(str(product.get("ThuongHieu") or ""))
    if not name:
        return False
    if name in evidence:
        return True
    generic = {
        "sua", "bot", "dinh", "duong", "thuc", "pham", "nutrition", "milk",
        "formula", "powder", "drink", "adult", "cho", "danh", "nguoi", "tu",
    }
    tokens = [
        token for token in (brand + " " + name).split()
        if len(token) > 2 and token not in generic and not token.isdigit()
        and not re.fullmatch(r"\d+(?:g|kg|ml|l)", token)
    ]
    return bool(tokens) and all(token in evidence for token in dict.fromkeys(tokens))


def _verify_unverified_health_catalog_products(
    context: dict[str, Any],
    products: list[dict[str, Any]],
) -> tuple[list[tuple[dict[str, Any], dict[str, str]]], str]:
    """Verify uncertain catalog candidates against allowlisted manufacturer sources."""
    if not products:
        return [], "not_needed"
    if not settings.health_reference_search_enabled:
        return [], "disabled"
    if context.get("condition") == "allergy" or context.get("allergy_declared") or context.get("allergies"):
        return [], "not_verifiable"
    allowed_domains = settings.health_reference_domain_set
    if not allowed_domains:
        return [], "not_verifiable"

    candidates = [product for product in products[:6] if str(product.get("TenSP") or "").strip()]
    if not candidates:
        return [], "not_verifiable"
    audience_query = {
        "under_1": "infant newborn",
        "1_5": "toddler children age 1 to 5",
        "6_12": "children age 6 to 12",
        "13_17": "teenager adolescent",
        "18_59": "adult",
        "60_plus": "senior elderly age 60",
    }.get(str(context.get("age_group") or ""), "")
    product_names = " OR ".join(f'"{str(product.get("TenSP") or "")}"' for product in candidates)
    query_parts = [product_names, "official manufacturer product information"]
    if audience_query:
        query_parts.append(audience_query)
    condition_query = {
        "diabetes": "diabetes carbohydrate sugar nutrition information",
        "hypertension": "hypertension low sodium nutrition information",
        "heart_disease": "heart health low sodium nutrition information",
        "kidney_disease": "kidney disease sodium potassium phosphorus nutrition information",
        "anemia": "iron nutrition information",
        "stomach_condition": "easy to digest nutrition information",
    }.get(str(context.get("condition") or ""))
    if condition_query:
        query_parts.append(condition_query)
    if context.get("dietary_preference") == "vegan":
        query_parts.append("vegan ingredients")
    elif context.get("dietary_preference") == "vegetarian":
        query_parts.append("vegetarian ingredients")
    if context.get("goal") == "weight_management":
        query_parts.append("weight management nutrition facts")
    results, status = search_web_with_status(
        " ".join(query_parts),
        limit=20,
        product_search=True,
        allowed_domains=allowed_domains,
    )
    if status != "ok":
        return [], status

    verified: list[tuple[dict[str, Any], dict[str, str]]] = []
    matched_ids: set[int] = set()
    for result in results:
        title = str(result.get("title") or "").strip()
        snippet = str(result.get("snippet") or "").strip()
        source_url = str(result.get("url") or "").strip()
        parsed = urlparse(source_url)
        host = (parsed.hostname or "").lower()
        if not title or not snippet or parsed.scheme != "https":
            continue
        if not any(host == domain or host.endswith("." + domain) for domain in allowed_domains):
            continue
        evidence = _normalized(f"{title} {snippet}")
        if not _health_reference_evidence_matches(evidence, context):
            continue
        for product in candidates:
            product_id = product.get("MaSP")
            if product_id in matched_ids or not _health_product_identity_matches(product, evidence):
                continue
            verification = {
                "description": snippet[:320],
                "source_name": host,
                "source_url": source_url,
            }
            verified_product = dict(product)
            verified_product["health_external_verification"] = verification
            verified.append((verified_product, verification))
            if isinstance(product_id, int):
                matched_ids.add(product_id)
            break
    return verified, "verified" if verified else "unverified"


HEALTH_GENERAL_FOOD_CATEGORIES = (
    "milk", "juice", "fruit", "vegetable", "meat", "fish", "candy",
    "Thực phẩm khô", "Gia vị", "Đồ uống",
)


def _health_catalog_candidates(db: Session, context: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    category = str(context.get("product_category") or "")
    query = str(context.get("product_query") or "").strip() or None
    searches: list[tuple[str | None, str | None]] = []
    if category == "milk":
        searches = [(query or "sua", "milk")]
    elif category == "juice":
        searches = [(query, "juice")]
    elif category == "all_drinks":
        searches = [(query, "milk"), (query, "juice")]
    elif category == "fruit":
        searches = [(query, "fruit")]
    elif category == "personal_care":
        searches = [(query, "Hóa mỹ phẩm")]
    elif category == "complementary_food":
        searches = [(query or "an dam", None)]
        searches.extend((None, name) for name in ("milk", "Thực phẩm khô", "Bánh kẹo"))
    elif category == "sports_nutrition":
        for term in dict.fromkeys((query, "protein", "whey", None)):
            searches.extend((term, name) for name in ("milk", "Thực phẩm khô", "Đồ uống"))
    elif category == "all_food":
        searches = [(query, name) for name in HEALTH_GENERAL_FOOD_CATEGORIES]
    else:
        return [], True

    found: list[dict[str, Any]] = []
    seen: set[int] = set()
    try:
        for keyword, catalog_category in searches:
            rows = search_products(
                db,
                keyword=keyword,
                category=catalog_category,
                in_stock_only=False,
                limit=80,
                sort_by="relevance",
            )
            for row in rows:
                product_id = row.get("MaSP")
                if isinstance(product_id, int) and product_id not in seen:
                    seen.add(product_id)
                    found.append(row)
        return (enrich_products_with_knowledge(db, found) if found else []), True
    except Exception as exc:
        logger.warning("Health consultation catalog lookup failed: %s", exc)
        return [], False


def _health_consultation_offline_guidance(context: dict[str, Any]) -> str:
    condition = str(context.get("condition") or "")
    if context.get("allergies") or condition == "allergy":
        return (
            "Nếu có dị ứng, hãy đọc kỹ danh sách thành phần và cảnh báo dị ứng trên nhãn; "
            "tránh dùng khi thành phần gây dị ứng chưa rõ."
        )
    if condition == "diabetes":
        return (
            "Nếu đang kiểm soát đường huyết, hãy đối chiếu chất bột đường (carbohydrate) và tổng đường "
            "trên nhãn; trao đổi với bác sĩ hoặc chuyên gia dinh dưỡng về khẩu phần phù hợp."
        )
    if condition in {"hypertension", "heart_disease"}:
        return (
            "Bạn có thể so sánh lượng natri ghi trên nhãn và hỏi chuyên gia y tế về lựa chọn "
            "phù hợp với chế độ ăn của mình."
        )
    if condition == "kidney_disease":
        return (
            "Nhu cầu về đạm, natri, kali và phospho có thể cần cá thể hóa; hãy hỏi bác sĩ "
            "hoặc chuyên gia dinh dưỡng trước khi chọn sản phẩm."
        )
    if context.get("age_group") in {"under_1", "1_5", "6_12"}:
        return (
            "Hãy chọn sản phẩm ghi rõ độ tuổi phù hợp trên nhãn; với trẻ nhỏ, nên hỏi "
            "bác sĩ nhi khoa nếu chưa chắc về lựa chọn."
        )
    if context.get("condition") or context.get("goal") == "weight_management":
        return (
            "Hãy đối chiếu thành phần và khẩu phần trên nhãn với nhu cầu cá nhân; "
            "nếu đang điều trị bệnh, nên hỏi chuyên gia y tế."
        )
    return (
        "Hãy kiểm tra độ tuổi sử dụng, khẩu phần và thành phần trên nhãn trước khi chọn; "
        "nhu cầu dinh dưỡng có thể khác nhau ở mỗi người."
    )


def _answer_health_consultation(
    db: Session,
    context: dict[str, Any],
) -> dict[str, Any]:
    awaiting = context.get("awaiting")
    follow_up = {
        "age": "Bé nhà mình bao nhiêu tuổi rồi ạ?" if context.get("age_group") == "child_unknown" else (
            "Bạn cho mình biết người sử dụng thuộc nhóm tuổi nào nhé: dưới 1, 1–5, 6–12, 13–17, 18–59 hay từ 60 tuổi?"
        ),
        "age_detail": "Bé dưới 1 tuổi được mấy tháng rồi ạ? Độ tuổi này giúp mình tránh chọn nhầm sản phẩm theo giai đoạn.",
        "condition": "Bạn đang gặp tình trạng cụ thể nào, chẳng hạn cảm cúm, đau họng hay mệt/chán ăn?",
        "special_need": "Người sử dụng cần dinh dưỡng thông thường hay có yêu cầu riêng như hạn chế đường hoặc kiểm soát một bệnh lý nào đó ạ?",
        "dietary_detail": "Bạn ăn chay thuần hay có sử dụng sữa và trứng ạ?",
        "allergy": (
            "Bé có dị ứng thực phẩm hoặc thành phần nào cần tránh không ạ?"
            if context.get("age_group") in {"under_1", "1_5", "6_12", "13_17"}
            and context.get("product_category") == "all_food"
            else "Bé có dị ứng sữa bò hoặc cần tránh thành phần nào không ạ?"
            if context.get("age_group") in {"under_1", "1_5", "6_12", "13_17"}
            else "Bạn có dị ứng với thành phần nào cần tránh không ạ?"
        ),
        "allergy_detail": "Bạn cho mình biết tên thành phần bé cần tránh nhé.",
        "product_type": (
            "Bạn đang cần sản phẩm chăm sóc nào ạ: chăm sóc da, tóc, tắm rửa hay vệ sinh răng miệng?"
            if "cham soc ca nhan" in _normalized(str(context.get("concern") or ""))
            or "hoa my pham" in _normalized(str(context.get("concern") or ""))
            else "Bạn muốn ưu tiên sữa, đồ uống hay nhóm thực phẩm nào khác?"
        ),
    }
    if awaiting:
        return {
            "answer": follow_up.get(str(awaiting), "Bạn cho mình biết thêm thông tin cần thiết để chọn sản phẩm phù hợp nhé."),
            "products": [],
            "intent": "health_consultation",
            "source": "sql",
            "health_consultation": context,
        }

    if (
        context.get("product_category") == "complementary_food"
        and isinstance(context.get("age_months"), int)
        and context["age_months"] < 6
    ):
        return {
            "answer": (
                "Mình không gợi ý thực phẩm ăn dặm cho bé dưới 6 tháng. WHO khuyến nghị bắt đầu thức ăn bổ sung "
                "khoảng 6 tháng tuổi; bạn nên trao đổi với bác sĩ nhi khoa nếu có lý do cần cho bé ăn sớm. "
                "[Thông tin WHO](https://www.who.int/health-topics/complementary-feeding)."
            ),
            "products": [],
            "reference_products": [],
            "intent": "health_consultation",
            "source": "sql",
            "health_consultation": context,
        }

    normalized_question = _normalized(str(context.get("concern") or ""))
    if any(term in normalized_question for term in HEALTH_URGENT_TERMS):
        return {
            "answer": "Triệu chứng bạn mô tả có thể cần được xử trí y tế khẩn cấp. Hãy liên hệ cấp cứu hoặc đến cơ sở y tế ngay; đừng chờ tư vấn sản phẩm. Sản phẩm siêu thị không thay thế thuốc hay chăm sóc y tế.",
            "products": [],
            "intent": "health_consultation",
            "source": "sql",
            "urgent": True,
            "health_consultation": context,
        }

    catalog_candidates, catalog_lookup_available = _health_catalog_candidates(db, context)
    matched_products: list[dict[str, Any]] = []
    unverified_products: list[dict[str, Any]] = []
    match_status_counts = {
        HEALTH_MATCHED: 0,
        HEALTH_UNVERIFIED: 0,
        HEALTH_NOT_MATCHED: 0,
    }
    for product in catalog_candidates:
        status = _health_product_match_status(product, context)
        match_status_counts[status] += 1
        if status == HEALTH_MATCHED:
            matched_products.append(product)
        elif status == HEALTH_UNVERIFIED:
            unverified_products.append(product)

    verified_unverified_products: list[tuple[dict[str, Any], dict[str, str]]] = []
    catalog_source_status = "not_needed"
    can_verify_health_fit = (
        context.get("condition") in HEALTH_SPECIAL_DIET_CONDITIONS
        or (not context.get("condition") and context.get("goal") == "weight_management")
        or not context.get("condition")
    )
    if len(matched_products) < 3 and unverified_products and can_verify_health_fit:
        verified_unverified_products, catalog_source_status = _verify_unverified_health_catalog_products(
            context,
            unverified_products,
        )
        for product, _ in verified_unverified_products:
            matched_products.append(product)
            match_status_counts[HEALTH_MATCHED] += 1
            match_status_counts[HEALTH_UNVERIFIED] = max(0, match_status_counts[HEALTH_UNVERIFIED] - 1)
    # Fit comes before availability: in-stock items are ordered first only after
    # every candidate has passed the same target, ingredient, and need checks.
    matched_products.sort(key=lambda product: int(product.get("SoLuongTon") or 0) <= 0)
    advisory_products: list[dict[str, Any]] = []
    if (
        not matched_products
        and context.get("age_group") not in {None, "unknown", "child_unknown"}
        and not context.get("condition")
        and not context.get("allergies")
        and not context.get("dietary_preference")
        and context.get("goal") != "weight_management"
    ):
        advisory_products = [
            product
            for product in unverified_products
            if _health_advisory_age_match(product, context)
        ][:3]
    products = matched_products[:5] or advisory_products
    for product in products:
        is_advisory_match = product in advisory_products
        target_users = _health_verified_text(product, "target_users")
        ingredients = _health_verified_text(product, "ingredients")
        nutrition = _health_verified_text(product, "nutrition")
        usage = _health_verified_text(product, "usage_instructions")
        if is_advisory_match:
            advisory_target_users = " / ".join(
                _health_advisory_values(product, "target_users")
            )
            product["health_advice"] = {
                "reason": (
                    "Thông tin sản phẩm gợi ý nhóm tuổi này; hãy xem hướng dẫn trên nhãn để chọn đúng phiên bản."
                ),
                "ingredients": "Chưa có thông tin thành phần trong hồ sơ sản phẩm.",
                "nutrition": "Chưa có thông tin dinh dưỡng trong hồ sơ sản phẩm.",
                "age_note": f"Thông tin sản phẩm: {advisory_target_users}",
                "usage_note": "Hãy theo độ tuổi và hướng dẫn sử dụng trên nhãn.",
                "match_status": HEALTH_UNVERIFIED,
            }
        else:
            product["health_advice"] = {
                "reason": "Đây là gợi ý thực phẩm theo nhu cầu, không phải sản phẩm điều trị.",
                "ingredients": ingredients or "Chưa có thông tin thành phần cho sản phẩm này; vui lòng xem nhãn.",
                "nutrition": nutrition or "Chưa có thông tin dinh dưỡng cho sản phẩm này.",
                "age_note": target_users or "Chưa có thông tin độ tuổi phù hợp; vui lòng kiểm tra nhãn trước khi dùng.",
                "usage_note": usage or "Làm theo hướng dẫn trên nhãn sản phẩm.",
                "match_status": HEALTH_MATCHED,
            }
        external_verification = product.pop("health_external_verification", None)
        if isinstance(external_verification, dict) and not is_advisory_match:
            product["health_advice"].update(
                reason="Thông tin sản phẩm được đối chiếu với nhà sản xuất.",
                age_note=external_verification.get("description") or product["health_advice"]["age_note"],
                source_name=external_verification.get("source_name"),
                source_url=external_verification.get("source_url"),
            )

    if advisory_products:
        answer = (
            "Trong catalog SmartMart có sản phẩm được gợi ý cho nhóm tuổi bạn nêu. "
            "Hãy xem hướng dẫn trên nhãn để chọn đúng phiên bản."
        )
    elif products:
        answer = (
            "Mình tìm thấy các sản phẩm trong catalog SmartMart phù hợp với đối tượng và nhu cầu bạn nêu. "
            "Các sản phẩm này chỉ bổ sung thực phẩm/dinh dưỡng, không chữa bệnh và không thay thế thuốc. "
            "Với bệnh cần chế độ ăn riêng, bạn nên hỏi bác sĩ hoặc chuyên gia dinh dưỡng."
        )
    else:
        child_milk_consultation = (
            context.get("product_category") == "milk"
            and context.get("age_group") in {"under_1", "1_5", "6_12", "13_17"}
        )
        if child_milk_consultation and catalog_lookup_available:
            answer = (
                "Mình chưa tìm thấy sản phẩm có thông tin phù hợp với độ tuổi của bé. "
                "Bé đang cần sữa công thức theo giai đoạn hay sữa tươi ạ?"
            )
        else:
            answer = (
                "SmartMart hiện chưa có sản phẩm trong catalog với thông tin phù hợp "
                "với đối tượng và nhu cầu bạn nêu."
                if catalog_lookup_available
                else "Mình chưa tìm thấy thông tin phù hợp để gợi ý sản phẩm trong lần này."
            )
    references: list[dict[str, Any]] = []
    reference_search_status = "not_needed"
    if len(products) < 5 and not context.get("catalog_only"):
        references, reference_search_status = _health_reference_products(
            context,
            catalog_candidates,
            limit=5,
        )
        if catalog_source_status in {"unavailable", "no_results"} and reference_search_status in {"unavailable", "no_results"}:
            reference_search_status = catalog_source_status
        if reference_search_status == "unavailable":
            answer += " Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
        elif reference_search_status == "timeout":
            answer += " Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
        elif reference_search_status == "rate_limited":
            answer += " Nguồn tham khảo đang tạm bận; bạn có thể thử lại sau."
        elif reference_search_status == "provider_blocked":
            answer += " Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
        elif reference_search_status == "connection_refused":
            answer += " Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
        elif reference_search_status == "dns_error":
            answer += " Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
        elif reference_search_status == "forbidden":
            answer += " Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
        elif reference_search_status == "misconfigured":
            answer += " Hiện mình chưa thể tìm thêm sản phẩm tham khảo bên ngoài."
        elif reference_search_status == "disabled":
            answer += " Hiện mình chỉ có thể gợi ý sản phẩm trong catalog SmartMart."
        elif reference_search_status in {"unverified", "not_verifiable", "no_results"}:
            answer += " Mình chưa tìm thấy thông tin phù hợp để bổ sung sản phẩm tham khảo."
    elif context.get("catalog_only"):
        reference_search_status = "catalog_only"
    if references:
        answer += (
            " Các thẻ bên dưới là gợi ý tham khảo bên ngoài, không phải hàng trong catalog SmartMart."
        )
    if references and context.get("condition"):
        answer += (
            " Các mục bên ngoài chỉ để tham khảo, không xác nhận sản phẩm phù hợp với bệnh lý/triệu chứng "
            "và không thay thế tư vấn y tế."
        )
    response_source = "sql"
    if (
        not products
        and not references
        and context.get("awaiting") is None
        and not context.get("catalog_only")
        and not (
            context.get("product_category") == "milk"
            and context.get("age_group") in {"under_1", "1_5", "6_12", "13_17"}
        )
    ):
        if gemini_api_manager.is_configured():
            response_source = "gemini_unavailable"
        general = None
        try:
            general = answer_with_gemini(
                db,
                "Chưa tìm thấy sản phẩm phù hợp trong catalog hoặc nguồn tham khảo. "
                "Hãy đưa thông tin tham khảo chung, không nêu thương hiệu hay khẳng định công dụng, "
                "thành phần, giá hoặc độ an toàn của sản phẩm cụ thể. Yêu cầu: "
                + str(context.get("concern") or context.get("product_query") or "Tư vấn dinh dưỡng"),
                intent="general",
                enable_tools=False,
                catalog_unavailable=True,
            )
            if general and isinstance(general.get("answer"), str) and general["answer"].strip():
                answer += "\n\nThông tin tham khảo chung: " + general["answer"].strip()
                response_source = "gemini"
        except Exception as exc:
            logger.warning("Health advice Gemini fallback failed: %s", type(exc).__name__)
        if not isinstance(general, dict) or not str(general.get("answer") or "").strip():
            answer += "\n\n" + _health_consultation_offline_guidance(context)
            response_source = "internal_fallback"
    return {
        "answer": answer,
        "products": products,
        "reference_products": references,
        "reference_search_status": reference_search_status,
        "catalog_lookup_available": catalog_lookup_available,
        "catalog_match_status_counts": match_status_counts,
        "intent": "health_consultation",
        "source": response_source,
        "health_consultation": context,
    }


def _is_taste_question(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    if "phan nao" in normalized_question and any(
        term in normalized_question.split()
        for term in ("bo", "heo", "lon", "ga", "ca")
    ):
        return False
    if re.match(
        r"^co\s+(?:nuoc ngot|nuoc giai khat|do uong)\b",
        normalized_question,
    ):
        return False
    quality = (
        r"(?:chua|ngot|cay|man|beo|dai|mem|gion|thom|ngon|"
        r"nhieu nuoc|nhieu hat|nhieu xuong)"
    )
    return (
        any(
            phrase in normalized_question
            for phrase in (
                "chua hay ngot", "ngot hay chua", "vi gi", "co vi gi",
                "huong vi the nao", "vi nhu the nao", "vi the nao",
            )
        )
        or bool(
            re.search(
                rf"\bco\b.*\b{quality}\b.*\bkhong\b",
                normalized_question,
            )
        )
        or bool(re.search(rf"\b{quality}\b\s+khong\b", normalized_question))
        or bool(re.search(rf"\bnao\b.*\b{quality}\b", normalized_question))
    )


def _is_food_knowledge_question(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    return any(
        phrase in normalized_question
        for phrase in (
            "phan nao mem", "phan nao dai", "phan nao de nau",
            "thich hop de nau", "bao nhieu nuoc", "loi ich",
        )
    )


def _is_generic_food_nutrition_question(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    return any(
        phrase in normalized_question
        for phrase in ("dinh duong", "gia tri dinh duong", "calo", "protein", "chat xo", "vitamin")
    )


def _extract_product_from_attribute_query(question: str) -> str | None:
    """Extract the product name from attribute questions like 'thành phần của X' or 'X có thành phần gì'.

    E.g.:
      "Thành phần của Nước mắm Chinsu 500ml?" → "nuoc mam chinsu 500ml"
      "Nước mắm Chinsu 500ml có thành phần gì?" → "nuoc mam chinsu"
      "Giá Nước mắm Chinsu 500ml?" → "nuoc mam chinsu 500ml"
    """
    normalized = _normalized(question)
    # Pattern 1: "ATTR của PRODUCT" — take everything after "cua"
    _attr_prefixes = (
        "thanh phan cua", "cong dung cua", "huong dan su dung cua",
        "cach su dung cua", "han su dung cua", "bao quan cua",
        "doi tuong su dung cua", "huong vi cua", "gia cua",
        "gia ban cua", "thanh phan trong", "cong dung cua",
        "dinh duong cua", "gia tri dinh duong cua", "thong tin dinh duong cua",
        "mo ta chi tiet cua", "nguon goc cua", "quy cach dong goi cua",
    )
    for prefix in _attr_prefixes:
        if normalized.startswith(prefix + " "):
            rest = normalized[len(prefix):].strip().rstrip("?!.")
            if rest:
                return rest
    # Pattern 2: "PRODUCT có ATTR gì / không" — take everything before "co" + attribute
    _attr_mid_patterns = (
        r"^(.+?)\s+co\s+(?:thanh phan|cong dung|huong vi|duong|calo|protein)\b",
        r"^(.+?)\s+(?:thanh phan|cong dung|huong vi|dinh duong|gia tri dinh duong|mo ta chi tiet)\s+(?:la gi|gom nhung gi|nhu the nao)\b",
        r"^(.+?)\s+(?:thanh phan|cong dung|dinh duong|gia tri dinh duong)\s+(?:gi|gi vay|nhu the nao)\b",
    )
    # Demonstrative words indicating "this product" (not a specific name)
    _demonstratives = {"nay", "do", "kia", "vua roi", "vua", "roi", "o tren"}
    for pat in _attr_mid_patterns:
        m = re.search(pat, normalized)
        if m:
            candidate = m.group(1).strip().rstrip("?!.")
            # Remove common filler words at start
            for filler in ("cho toi biet", "biet", "xem", "kiem tra"):
                if candidate.startswith(filler + " "):
                    candidate = candidate[len(filler):].strip()
            # Reject if candidate is purely a demonstrative (e.g. "sua nay", "loai do")
            candidate_words = set(candidate.split())
            if candidate_words.issubset(_demonstratives | {"sua", "loai", "hang", "san pham", "cai", "mon"}):
                continue
            if candidate and len(candidate.split()) >= 2:
                return candidate
    # Pattern 3: "giá X" or simple "X 500ml" — take product words without stop/attribute words
    return None


def _requires_product_identification(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    return any(
        phrase in normalized_question
        for phrase in (
            "thanh phan", "co duong", "duong khong",
            "dinh duong", "gia tri dinh duong", "mo ta chi tiet",
            "han su dung", "cong dung", "huong dan su dung", "cach su dung",
            "bao nhieu ml", "bao nhieu gram", "bao nhieu g", "khoi luong", "dung tich",
        )
    )


def _is_food_selection_question(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    return any(
        phrase in normalized_question
        for phrase in ("cach chon", "nen chon", "chon loai", "chon qua", "chon thuc pham")
    ) or bool(re.search(r"\bchon\b.*\b(?:ngon|tuoi|chin|ngot)\b", normalized_question))


def _is_food_storage_question(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    storage_phrases = (
        "bao quan", "tu lanh", "ngan mat", "ngan dong", "cap dong",
        "dong lanh", "ra dong", "rua truoc khi cap dong", "giu tuoi",
        "de duoc bao lau", "de duoc lau khong", "bao lau trong tu lanh",
    )
    return any(phrase in normalized_question for phrase in storage_phrases)


def _is_contextual_storage_follow_up(normalized_question: str) -> bool:
    normalized = _normalized(normalized_question)
    if not _is_food_storage_question(normalized):
        return False
    subject = normalized
    removable = (
        "cach", "bao quan", "the nao", "ra sao", "nhu the nao", "nhu nao", "nhu", "bao lau",
        "de duoc", "de duoc lau khong", "de duoc bao lau", "trong tu lanh",
        "tu lanh", "ngan mat", "ngan dong", "cap dong", "dong lanh",
        "rua truoc khi", "truoc khi cap dong", "co nen", "khong",
    )
    for phrase in sorted(removable, key=len, reverse=True):
        subject = re.sub(rf"\b{re.escape(phrase)}\b", " ", subject)
    subject = re.sub(r"\s+", " ", subject).strip()
    return not subject


def _extract_budget(question: str) -> Decimal | None:
    normalized = _normalized(question).replace(".", "").replace(",", "")
    match = re.search(r"(\d+(?:\s*\d{3})?)\s*(trieu|tr|k|nghin|ngan|dong|d)?", normalized)
    if not match:
        return None
    amount = Decimal(match.group(1).replace(" ", ""))
    unit = match.group(2) or ""
    if unit in {"trieu", "tr"}:
        amount *= 1_000_000
    elif unit in {"k", "nghin", "ngan"}:
        amount *= 1_000
    return amount


def _extract_keyword(question: str) -> str | None:
    normalized_question = _normalized(question)
    # Normalize before tokenizing so every Vietnamese code point is handled;
    # the old À-ỹ range split extended characters such as "ề" into fragments.
    words = re.findall(r"[a-z0-9-]+", normalized_question)
    taste_question = _is_taste_question(normalized_question)
    preserve_sugar_negation = (
        "khong duong" in normalized_question
        or "khong co duong" in normalized_question
    )
    useful = [
        _normalized(word)
        for word in words
        if (
            word not in NORMALIZED_STOP_WORDS
            or (
                preserve_sugar_negation
                and word == "khong"
            )
        )
        and not (
            taste_question
            and word in {"chua", "hay", "ngot", "vi"}
        )
        and not word.isdigit()
        and (len(word) > 2 or word in SHORT_PRODUCT_TERMS)
    ]
    return " ".join(useful[:4]) or None


def _is_product_advice_request(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    if is_recipe_question(normalized_question):
        return False
    return any(phrase in normalized_question for phrase in (
        "nao tot", "loai nao tot", "danh cho", "tot cho", "phu hop voi",
        "cho tre em", "cho tre nho", "cho nguoi cao tuoi", "cho toc kho", "goi y san pham",
        "tu van san pham", "giau protein",
    ))


def _product_advice_keyword(question: str) -> str | None:
    excluded = (NORMALIZED_STOP_WORDS - {"kho"}) | {
        "tot", "nhat", "danh", "cho", "tre", "em", "nguoi", "cao", "tuoi", "gia",
        "suc", "khoe", "giau", "phu", "hop", "voi", "loai", "nen", "giup",
    }
    words = [word for word in _normalized(question).split() if word not in excluded]
    return " ".join(words[:8]) or None


def _product_advice_constraints_match(
    item: dict[str, Any],
    question: str,
    *,
    catalog_item: bool,
) -> bool:
    normalized = _normalized(question)
    if catalog_item:
        category_evidence = _normalized(
            f"{item.get('TenSP') or ''} {item.get('DanhMuc') or ''}"
        )
    else:
        category_evidence = _normalized(
            f"{item.get('name') or ''} {item.get('category') or ''} {item.get('description') or ''}"
        )
    if category_evidence and any(term in normalized for term in ("sua", "milk")) and not any(
        term in category_evidence
        for term in ("sua", "milk", "dairy", "formula", "nutritional drink")
    ):
        return False
    if category_evidence and any(term in normalized for term in ("dau an", "cooking oil")) and not any(
        term in category_evidence
        for term in ("dau an", "dau thuc vat", "cooking oil", "vegetable oil", "olive oil")
    ):
        return False
    if category_evidence and any(term in normalized for term in ("banh an sang", "bua sang", "breakfast")):
        if not any(
            term in category_evidence
            for term in ("banh", "bread", "biscuit", "cookie", "cereal")
        ) or not any(term in category_evidence for term in ("an sang", "breakfast")):
            return False
    if category_evidence and "vitamin" in normalized and any(
        term in normalized for term in ("nuoc", "do uong", "drink", "beverage")
    ):
        has_vitamin = "vitamin" in category_evidence
        is_drink = any(
            term in category_evidence
            for term in ("nuoc", "drink", "beverage", "juice")
        )
        if not has_vitamin or not is_drink:
            return False
    if any(term in normalized for term in (
        "nguoi cao tuoi", "nguoi lon tuoi", "nguoi gia", "nguoi cao nien",
    )):
        if catalog_item:
            evidence = " ".join((
                _health_verified_text(item, "target_users") or "",
                _health_verified_text(item, "uses") or "",
            ))
        else:
            evidence = " ".join((
                str(item.get("audience") or ""),
                str(item.get("uses") or ""),
                str(item.get("description") or ""),
                str(item.get("name") or ""),
            ))
        evidence = _normalized(evidence)
        has_senior_audience = any(term in evidence for term in (
            "nguoi cao tuoi", "nguoi lon tuoi", "nguoi gia", "nguoi cao nien",
            "elderly", "senior", "older adult", "older adults",
        ))
        has_senior_age_range = bool(re.search(
            r"\b(?:50|55|60|65|70)\s*(?:\+|\bplus\b|years?\b|tuoi\b)",
            evidence,
        ))
        if not has_senior_audience and not has_senior_age_range:
            return False
    if any(term in normalized for term in ("cho tre em", "cho tre nho", "cho be")):
        audience = (
            _health_verified_text(item, "target_users")
            if catalog_item else str(item.get("audience") or "")
        )
        audience = _normalized(audience)
        if not any(term in audience for term in (
            "tre em", "tre nho", "tre tu", "child", "children", "kid", "kids", "baby",
        )):
            return False
    if "toc kho" in normalized:
        evidence = (
            " ".join((
                _health_verified_text(item, "uses") or "",
                _health_verified_text(item, "target_users") or "",
            ))
            if catalog_item else
            " ".join((str(item.get("uses") or ""), str(item.get("description") or "")))
        )
        evidence = _normalized(evidence)
        if not any(hair in evidence for hair in ("toc", "hair")) or not any(
            dry in evidence for dry in ("kho", "dry")
        ):
            return False
    return True


def _is_product_reference_question(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    return bool(
        PRODUCT_REFERENCE_PATTERN.search(normalized_question)
        or re.search(r"\bsan pham\b", normalized_question)
        or re.search(r"\b(?:do|cai|hop|chai|goi) nay\b", normalized_question)
    )


def _is_product_attribute_question(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    return any(
        re.search(rf"\b{re.escape(phrase)}\b", normalized_question)
        for phrase in (
            "thanh phan", "cong dung", "huong vi", "vi gi", "co duong",
            "duong khong", "it duong", "khong duong", "co cay", "cay khong",
            "bao nhieu ml", "bao nhieu gram", "bao nhieu g", "khoi luong",
            "dung tich", "han su dung", "bao quan", "huong dan su dung",
            "cach su dung", "dung chien duoc", "dung de chien",
            "dinh duong", "gia tri dinh duong", "mo ta chi tiet", "mo ta san pham",
            "doi tuong su dung", "nguon goc", "xuat xu", "quy cach dong goi",
        )
    ) or bool(re.search(r"\b(?:calo|protein|vitamin|chat xo)\b", normalized_question))


def _has_specific_product_identity(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    if any(marker in normalized_question for marker in SPECIFIC_PRODUCT_MARKERS):
        return True
    # Detect "thành phần của X", "X có thành phần gì", "giá X" patterns
    # where X is a multi-word product name (brand + type + volume/weight)
    # e.g. "nuoc mam chinsu 500ml", "sua vinamilk 1 lit"
    # Require BOTH an attribute keyword AND a volume/weight indicator to be sure.
    _has_attribute = any(phrase in normalized_question for phrase in (
        "thanh phan", "cong dung", "huong dan su dung", "cach su dung",
        "han su dung", "bao nhieu ml", "bao nhieu gram", "khoi luong", "dung tich",
    ))
    _has_volume = bool(re.search(
        r"\b\d+\s*(?:ml|lit|l|g|gram|kg|chai|lon|goi|hop|tuyp)\b",
        normalized_question,
    ))
    # Also consider specific product terms (brand-like tokens that look like product names)
    # A product name usually has ≥ 2 non-stop, non-attribute words PLUS a volume indicator
    _words_excl_attr = [
        w for w in normalized_question.split()
        if w not in NORMALIZED_STOP_WORDS
        and w not in PRODUCT_ATTRIBUTE_TERMS
        and w not in {"nay", "do", "kia", "vua", "roi", "truoc"}
        and not w.isdigit()
    ]
    # Attribute question + volume (e.g. "thanh phan Chinsu 500ml") → specific product
    if _has_attribute and _has_volume:
        return True
    if not _has_volume and any(
        group in normalized_question
        for group in (
            "sua it beo",
            "sua giam beo",
            "sua danh cho tre",
            "sua cho tre",
            "sua dinh duong",
            "nuoc giai khat",
            "thuc pham giau protein",
            "san pham cham soc da",
        )
    ):
        return False
    # Attribute question + ≥ 3 specific product words (not generic reference words)
    # Exclude queries that only use demonstratives ("sua nay", "san pham do")
    _has_demonstrative_only = any(w in normalized_question.split() for w in (
        "nay", "do", "kia", "vua", "roi", "san pham", "loai",
    ))
    if _has_attribute and len(_words_excl_attr) >= 3 and not _has_demonstrative_only:
        return True
    return False


def _recent_product_discussion_context(
    history: list[dict[str, str]] | None,
) -> ChatIntent | None:
    """Return the latest broad product topic without carrying stale topics across chat."""
    for item in reversed(history or []):
        if item.get("role") != "user":
            continue
        previous_question = str(item.get("content") or "")
        normalized_previous = _normalized(previous_question)
        previous_intent = detect_intent(previous_question)
        if _has_specific_product_identity(normalized_previous):
            return None
        if previous_intent.category:
            return previous_intent
        if _is_generic_product_fact_request(normalized_previous):
            # A short attribute follow-up should inherit the earlier category,
            # rather than replacing it with its own extraction keyword.
            continue
        if previous_intent.kind in {
            "recommendation", "search", "availability", "price",
            "product_information", "attribute", "nutrition_advice",
            "health_consultation",
        }:
            if previous_intent.kind not in {
                "product_information", "attribute", "nutrition_advice",
            }:
                return previous_intent
            # Attribute-only turns can inherit the broader topic from an
            # earlier turn in the same conversation.
            continue
        return None
    return None


def _is_generic_product_fact_request(normalized_question: str) -> bool:
    normalized = _normalized(normalized_question)
    return any(phrase in normalized for phrase in (
        "thanh phan", "bao nhieu duong", "luong duong", "co duong",
        "co nhieu duong", "duong khong", "it duong hon", "cong dung",
        "tac dung", "an toan", "dung cho ai", "phu hop voi ai",
        "phu hop khong", "tot khong", "huong dan su dung",
        "cach su dung", "ingredients", "how much sugar",
        "safe ingredients", "who is it for",
    )) or (
        any(phrase in normalized for phrase in ("loai nao", "loai nao hon"))
        and any(phrase in normalized for phrase in ("it duong", "less sugar"))
    )


def _is_generic_product_knowledge_question(
    question: str,
    history: list[dict[str, str]] | None,
    intent: ChatIntent,
    recent_product_ids: list[int] | None,
) -> bool:
    """Route group-level facts to Gemini with conversation context, not catalog lookup."""
    normalized = _normalized(question)
    if _has_specific_product_identity(normalized):
        return False
    if not _is_generic_product_fact_request(normalized):
        return False
    if any(phrase in normalized for phrase in (
        "gia bao nhieu", "bao nhieu tien", "gia cua", "con hang",
        "ton kho", "han su dung", "bao nhieu ml", "bao nhieu gram",
        "bao nhieu g", "khoi luong", "dung tich", "ma san pham", "ma sp",
    )):
        return False

    # A named group such as low-fat milk can be discussed generally. A bare
    # demonstrative ("this product") needs prior context to resolve its subject.
    has_current_group = bool(intent.category) and not _is_product_reference_question(normalized)
    if has_current_group:
        return True
    if recent_product_ids:
        return False
    return _recent_product_discussion_context(history) is not None


def _specific_identity_matches_product(question: str, product: dict[str, Any]) -> bool:
    normalized_question = _normalized(question)
    product_text = _normalized(
        f"{product.get('TenSP') or ''} {product.get('ThuongHieu') or ''}"
    )
    code_match = re.search(r"\bma (?:san pham|sp) (\d+)\b", normalized_question)
    if code_match:
        try:
            return int(product.get("MaSP")) == int(code_match.group(1))
        except (TypeError, ValueError):
            return False
    markers = [
        marker for marker in SPECIFIC_PRODUCT_MARKERS
        if marker not in {"ma sp", "ma san pham"}
        and re.search(rf"\b{re.escape(marker)}\b", normalized_question)
    ]
    return all(
        bool(re.search(rf"\b{re.escape(marker)}\b", product_text))
        for marker in markers
    )


def _food_subject_keyword(question: str) -> str | None:
    normalized = _normalized(question)
    excluded = NORMALIZED_STOP_WORDS | PRODUCT_ATTRIBUTE_TERMS | {
        "co", "khong", "hay", "nao", "the", "gi", "vi", "huong",
        "de", "nen", "chon", "cach", "loai", "ep", "nuoc", "lam",
        "ngon", "tuoi",
    }
    subject = [token for token in normalized.split() if token not in excluded]
    return " ".join(subject[:5]) or None


def _product_subject_keyword(question: str) -> str | None:
    normalized = _normalized(question)
    if _is_product_reference_question(normalized):
        return None
    excluded = NORMALIZED_STOP_WORDS | PRODUCT_ATTRIBUTE_TERMS | {
        "co", "khong", "hay", "nao", "the", "gi", "vi", "huong",
        "la", "nay", "do", "san", "pham", "loai", "bao", "nhieu",
    }
    subject = [token for token in normalized.split() if token not in excluded]
    return " ".join(subject[:5]) or None


def _contains_category_alias(normalized_question: str, alias: str) -> bool:
    # Vietnamese "cà phê" and "cá" become ambiguous after accent removal.
    # Treat the standalone fish alias as a match only when the query is not
    # explicitly about coffee.
    if alias == "cua" and re.search(
        r"\b(?:thanh phan|cong dung|mo ta|huong dan|cach su dung|han su dung|"
        r"huong vi|gia(?: ban)?|doi tuong|thong tin)\s+cua\b|"
        r"\bcua\s+(?:thuong hieu|danh muc|san pham)\b",
        normalized_question,
    ):
        # "của" loses its accent to "cua"; it is a relationship word in
        # product fact questions, not a crab category signal.
        return False
    if alias == "ca" and "ca phe" in f" {normalized_question} ":
        return False
    if " " in alias:
        return f" {alias} " in f" {normalized_question} "
    return alias in normalized_question.split()


@track_latency("chat.classify")
def detect_intent(
    question: str,
    history: list[dict[str, str]] | None = None,
) -> ChatIntent:
    normalized = _normalized(question)
    health_context = _health_context_for_turn(question, history)
    if health_context is not None:
        health_intent = ChatIntent(
            "health_consultation",
            keyword=health_context.get("product_query"),
            category=health_context.get("product_category"),
            in_stock_only=True,
        )
        if _is_generic_product_knowledge_question(
            question,
            history,
            health_intent,
            None,
        ):
            return ChatIntent(
                "product_information",
                keyword=_food_subject_keyword(question),
                category=health_context.get("product_category"),
            )
        return ChatIntent(
            "health_consultation",
            keyword=health_context.get("product_query"),
            category=health_context.get("product_category"),
            in_stock_only=True,
        )
    budget = _extract_budget(question)
    keyword = _extract_keyword(question)
    # Strip category-browse filler words from keyword (e.g. "tat ca", "cac loai")
    _CATEGORY_BROWSE_FILLERS = {
        "tat ca", "cac loai", "cac", "nhung loai", "nhung", "loai",
        "trong sieu thi", "trong cua hang", "sieu thi co",
    }
    if keyword:
        _kw_clean = keyword
        for filler in sorted(_CATEGORY_BROWSE_FILLERS, key=len, reverse=True):
            _kw_clean = _kw_clean.replace(filler, " ").strip()
        _kw_clean = re.sub(r"\s+", " ", _kw_clean).strip()
        keyword = _kw_clean or keyword
    category = next(
        (
            value
            for aliases, value in (
                (("nuoc cam", "nuoc ep", "do uong", "nuoc uong", "juice"), "juice"),
                (("trai cay", "fruit", "hoa qua", "cam", "orange", "dua hau", "watermelon", "xoai", "mango", "chuoi", "banana", "apple", "apples"), "fruit"),
                (("ca chua", "rau", "rau cu", "vegetable", "vegetables"), "vegetable"),
                (("thit", "meat", "ga", "chicken", "heo", "lon", "pork"), "meat"),
                # "nuoc mam" must come before "ca" to avoid false fish match
                (("nuoc mam", "nuoc cham", "mam tom", "mam nem"), "condiment"),
                # Note: avoid "duong"/"muoi" as they're common attribute question words
                (("dau an", "dau hao", "nuoc tuong", "xi dau", "giam", "hat nem", "bot ngot"), "condiment"),
                (("ca", "fish", "hai san", "tom", "cua", "muc", "bach tuoc"), "fish"),
                (("banh keo", "banh", "keo", "candy", "snack", "biscuit"), "candy"),
                (("nuoc ngot", "nuoc giai khat", "bia", "ruou"), "juice"),
                (("sua", "milk", "dairy", "yogurt", "pho mai"), "milk"),
            )
            if any(_contains_category_alias(normalized, alias) for alias in aliases)
        ),
        None,
    )
    explicit_search_phrase = any(
        phrase in normalized
        for phrase in ("tim san pham", "tim kiem san pham", "find product", "search product")
    )
    natural_named_search = bool(re.match(r"^tim\s+(?!hieu\b)", normalized)) and not _requested_product_knowledge_field(question)
    if (
        (explicit_search_phrase or natural_named_search)
        and _has_specific_product_identity(normalized)
    ):
        search_subject = normalized
        for phrase in (
            "tim kiem san pham", "tim san pham", "find product", "search product", "tim",
            "theo ten va thuong hieu", "theo ten", "cua thuong hieu", "thuong hieu",
        ):
            search_subject = search_subject.replace(phrase, " ")
        search_subject = re.sub(r"[^a-z0-9]+", " ", search_subject)
        search_subject = re.sub(r"\s+", " ", search_subject).strip()
        return ChatIntent("search", keyword=search_subject or keyword, category=category)
    generic_knowledge_intent = ChatIntent(
        "product_information",
        keyword=_food_subject_keyword(question),
        category=category,
    )
    if _is_generic_product_knowledge_question(
        question,
        history,
        generic_knowledge_intent,
        None,
    ):
        recent_topic = _recent_product_discussion_context(history)
        return ChatIntent(
            "product_information",
            keyword=(
                _food_subject_keyword(question)
                or (recent_topic.keyword if recent_topic else None)
            ),
            category=category or (recent_topic.category if recent_topic else None),
        )
    explicit_stock_query = any(
        phrase in normalized
        for phrase in (
            "con hang", "ton kho", "trong kho", "co ban khong",
            "co hang khong", "con san pham",
        )
    ) or bool(re.search(
        r"\b(?:gia\b.*\b(?:bao nhieu|re|cao|thap|cua|ban)|price|how much|bao nhieu tien)\b",
        normalized,
    ) and "gia tri" not in normalized)
    if not explicit_stock_query and _is_product_advice_request(normalized):
        return ChatIntent(
            "recommendation",
            keyword=_product_advice_keyword(question),
            category=category,
            in_stock_only=True,
        )
    if re.search(r"\b(?:in stock|check stock|stock of|available at|availability of)\b", normalized):
        return ChatIntent(
            "availability",
            keyword=_product_subject_keyword(question) or keyword,
            category=category,
            in_stock_only=True,
        )
    explicit_availability_question = bool(
        re.search(r"^(?:(?:sieu thi|cua hang)\s+)?co\s+.+\s+khong$", normalized)
    ) and not any(phrase in normalized for phrase in (
        "loai nao", "san pham nao", "thuc pham nao", "mon nao",
        "re hon", "gia re hon", "tot hon", "dat hon",
    )) and not (
        is_recipe_question(question, history)
        and _cooking_request_mode(question, history) == "suggestions"
    )
    contextual_recipe_availability = bool(
        history
        and any(
            "[COOKING_CONTEXT]" in str(item.get("content") or "")
            for item in history
            if item.get("role") == "assistant"
        )
        and any(phrase in normalized for phrase in (
            "sieu thi co ban khong", "sieu thi co ban du nguyen lieu khong",
            "co ban nguyen lieu khong", "co hang nguyen lieu khong",
        ))
    )
    if contextual_recipe_availability:
        return ChatIntent("ingredient_lookup", keyword=keyword, category=category)
    if explicit_availability_question and not contextual_recipe_availability:
        return ChatIntent(
            "availability",
            keyword=_product_subject_keyword(question) or keyword,
            category=category,
            in_stock_only=True,
        )
    if not explicit_stock_query and _is_product_attribute_question(normalized) and (
        _is_product_reference_question(normalized)
        or _has_specific_product_identity(normalized)
    ):
        # Extract product name from "ATTR của/của PRODUCT" or "PRODUCT có ATTR gì" patterns
        attr_product_keyword = _extract_product_from_attribute_query(question) or _product_subject_keyword(question)
        return ChatIntent(
            "product_information",
            keyword=attr_product_keyword,
            category=category,
        )
    if (
        is_recipe_question(question, history)
        and "nguyen lieu" in normalized
        and any(phrase in normalized for phrase in ("nau ", "nau mon", "cong thuc", "cach lam", "cach nau"))
        and any(phrase in normalized for phrase in ("sieu thi", "cua hang", "co ban", "mua"))
    ):
        return ChatIntent(
            "recipe_instruction",
            keyword=keyword,
            category=category,
            additional_intents=("ingredient_lookup", "product_search"),
        )
    if any(phrase in normalized for phrase in ("thuc don", "len thuc don")):
        return ChatIntent("meal_planning", keyword=keyword, category=category)
    if (
        is_recipe_question(question, history)
        and _cooking_request_mode(question, history) == "suggestions"
        and not any(term in normalized for term in (
            "san pham", "lua chon", "mua hang", "gia ban", "ton kho",
            "thanh phan", "bao quan", "han su dung",
        ))
    ):
        return ChatIntent("recipe_suggestion", keyword=keyword, category=category)
    if _is_food_selection_question(normalized):
        return ChatIntent(
            "food_selection",
            keyword=_food_subject_keyword(question),
            category=category,
        )
    if _is_taste_question(normalized):
        return ChatIntent(
            "food_taste",
            keyword=_food_subject_keyword(question),
            category=category,
        )
    if _is_food_storage_question(normalized):
        return ChatIntent("food_storage", keyword=keyword, category=category)
    if _is_food_knowledge_question(normalized):
        return ChatIntent(
            "food_knowledge",
            keyword=_food_subject_keyword(question),
            category=category,
        )
    if _is_generic_food_nutrition_question(normalized):
        return ChatIntent(
            "food_knowledge",
            keyword=_food_subject_keyword(question),
            category=category,
        )
    if not explicit_stock_query and _requires_product_identification(normalized):
        return ChatIntent(
            "product_information",
            keyword=_product_subject_keyword(question) or _food_subject_keyword(question),
            category=category,
        )
    if any(word in normalized for word in ("xin chao", "hello", "chao ban", "cam on")):
        return ChatIntent("greeting")
    # Resolve explicit informational questions before recipe and shopping
    # heuristics. In particular, food nouns alone must never trigger recipes.
    if any(phrase in normalized for phrase in (
        "dinh duong", "gia tri dinh duong", "calo", "protein", "chat xo",
        "vitamin", "it duong", "giam duong", "bua sang",
    )):
        subject = normalized
        for phrase in ("gia tri dinh duong", "dinh duong", "calo", "protein", "chat xo", "vitamin", "it duong", "giam duong", "bua sang"):
            subject = subject.replace(phrase, " ")
        subject = re.sub(r"\b(?:san pham|thuc pham|la|co|gi|cua|nay|chat|gia tri|giau|giau chat|nao)\b", " ", subject)
        return ChatIntent("nutrition_advice", keyword=re.sub(r"\s+", " ", subject).strip() or keyword, category=category)
    product_info_requested = any(phrase in normalized for phrase in (
        "thanh phan", "cong dung", "huong dan su dung", "cach su dung", "han su dung",
        "phu hop voi nhu cau",
    )) or bool(re.search(r"\bla gi\b", normalized))
    explicit_product_subject = (
        _is_product_reference_question(normalized)
        or _has_specific_product_identity(normalized)
        or any(signal in normalized for signal in (
            "san pham", "ma san pham", "ma sp", "hang hoa", "thuong hieu",
        ))
        or (category is not None and any(term in normalized for term in (
            "thanh phan", "cong dung", "huong dan su dung", "cach su dung", "han su dung",
        )))
    )
    if product_info_requested and explicit_product_subject:
        subject = normalized
        for phrase in ("gia tri dinh duong", "thanh phan", "cong dung", "dinh duong", "bao quan", "huong dan su dung", "cach su dung", "han su dung", "la gi", "phu hop voi nhu cau"):
            subject = subject.replace(phrase, " ")
        subject = re.sub(r"\b(?:san pham|thuc pham|la|co|gi|the nao|cua|cho|nay|nhiem|nhung)\b", " ", subject)
        subject = re.sub(r"\s+", " ", subject).strip()
        return ChatIntent("product_information", keyword=subject or keyword, category=category)
    instruction_phrases = (
        "cong thuc", "cach lam", "cach nau", "huong dan nau",
        "huong dan lam", "huong dan che bien", "cach che bien",
    )
    named_dish_request = bool(
        re.search(r"\blam mon\s+(?!gi\b|nao\b|tu\b)[a-z0-9]+", normalized)
    )
    named_dish_title = bool(_requested_recipe_name(question, history))
    if "nguyen lieu lam" in normalized or "mua nguyen lieu" in normalized:
        return ChatIntent("ingredient_lookup", keyword=keyword, category=category)
    if any(phrase in normalized for phrase in ("thuc don", "len thuc don")):
        return ChatIntent("meal_planning", keyword=keyword, category=category)
    if (
        is_recipe_question(question, history)
        and _cooking_request_mode(question, history) == "suggestions"
        and not any(term in normalized for term in ("san pham", "lua chon", "mua hang"))
    ):
        return ChatIntent("recipe_suggestion", keyword=keyword, category=category)
    if history and is_recipe_question(question, history):
        request_mode = _cooking_request_mode(question, history)
        if request_mode == "follow_up":
            if any(term in normalized for term in ("nguyen lieu", "mua", "ban", "san pham")):
                return ChatIntent("ingredient_lookup", keyword=keyword, category=category)
            return ChatIntent("recipe_instruction", keyword=keyword, category=category)
        if request_mode == "instructions":
            return ChatIntent("recipe_instruction", keyword=keyword, category=category)
    if (
        any(phrase in normalized for phrase in instruction_phrases)
        or named_dish_request
        or named_dish_title
        or (
        history
        and any(phrase in normalized for phrase in (
            "huong dan", "cach lam", "lam sao", "mon dau tien", "mon thu nhat",
        ))
        and is_recipe_question(question, history)
        )
    ):
        return ChatIntent("recipe_instruction", keyword=keyword, category=category)
    if re.search(r"\bgoi y (?:\d+ )?mon\b", normalized) or any(phrase in normalized for phrase in (
        "goi y mon", "mon gi", "mon nao", "nau gi", "nau mon",
        "lam mon gi", "lam mon tu", "co the nau", "nau duoc mon", "hom nay an gi",
    )):
        return ChatIntent("recipe_suggestion", keyword=keyword, category=category)
    if any(phrase in normalized for phrase in (
        "khuyen mai", "uu dai", "giam gia", "dang giam", "sale",
    )):
        return ChatIntent("promotion_search", keyword=keyword, category=category)
    if any(phrase in normalized for phrase in ("thuc don", "len thuc don", "thuc don  ")):
        return ChatIntent("meal_planning", keyword=keyword, category=category)
    if any(phrase in normalized for phrase in ("khong co", "thay bang", "thay the", "thay cho")) and any(
        word in normalized for word in ("bo", "heo", "ga", "trung", "rau", "sua", "bơ", "butter")
    ):
        return ChatIntent("ingredient_substitution", keyword=keyword, category=category)
    commercial_comparison = any(signal in normalized for signal in (
        "san pham", "gia ban", "thuong hieu", "ton kho", "mua", "price", "in stock",
    ))
    if ("so sanh" in normalized and (category is not None or commercial_comparison or "loai" in normalized)) or (
        "khac nhau" in normalized
        and (category is not None or commercial_comparison)
    ):
        return ChatIntent("comparison", keyword=keyword, category=category, sort_by="price")
    if any(phrase in normalized for phrase in ("re hon", "gia re hon", "re nhat", "thap nhat", "gia thap hon")):
        return ChatIntent("price", keyword=keyword, category=category, sort_by="price")
    if any(phrase in normalized for phrase in ("dat hon", "dat nhat", "cao nhat", "gia cao hon")):
        return ChatIntent("price", keyword=keyword, category=category, sort_by="price", descending=True)
    if (
        "con hang" in normalized
        or "ton kho" in normalized
        or "trong kho" in normalized
        or "co ban khong" in normalized
        or "co hang khong" in normalized
        or "con san pham" in normalized
        or (
            "co " in normalized
            and " khong" in normalized
            and not any(phrase in normalized for phrase in ("re hon", "gia re hon"))
        )
    ):
        return ChatIntent("availability", keyword=keyword, category=category, in_stock_only=True)
    if re.search(
        r"\b(?:gia\b.*\b(?:bao nhieu|re|cao|thap|cua|ban)|price|how much|bao nhieu (?:tien|dong))\b",
        normalized,
    ) and "gia tri" not in normalized:
        return ChatIntent("price", keyword=keyword, category=category, sort_by="price")
    if budget is not None and any(
        phrase in normalized
        for phrase in (
            "ngan sach",
            "ngân sách",
            "theo ngan sach",
            "theo ngân sách",
            "trong ngan sach",
            "trong ngân sách",
            "duoi",
            "dưới",
            "trong tam",
            "phu hop",
            "phù hợp",
            "nen mua",
            "nên mua",
            "mua gi",
            "mua gì",
        )
    ):
        return ChatIntent("budget", keyword=keyword, category=category, max_price=budget, in_stock_only=True, sort_by="price")
    if any(word in normalized for word in ("goi y", "tu van", "phu hop", "tuong tu", "similar")):
        return ChatIntent("recommendation", keyword=keyword, category=category, in_stock_only=True)
    if (
        any(
            phrase in normalized
            for phrase in (
                "che bien",
                "mon an",
                "su dung",
                "bao quan",
                "cong thuc",
            )
        )
        or re.search(r"\b(?:nau|nuong|chien|xao|kho|rim|luoc|ham|recipe|cook)\b", normalized)
    ):
        return ChatIntent("recommendation", category=category, in_stock_only=True)
    return ChatIntent("search", keyword=keyword, category=category)


def _resolve_follow_up(
    question: str,
    history: list[dict[str, str]] | None,
    intent: ChatIntent,
) -> ChatIntent:
    normalized = _normalized(question)
    is_follow_up = any(
        phrase in normalized
        for phrase in (
            "re hon", "re nhat", "dat hon", "dat nhat", "cao nhat",
            "thap nhat", "ton kho", "trong kho", "con hang", "con san pham",
            "co hang khong", "loai nao", "them lua chon", "con lua chon",
            "xem them", "xem tiep", "san pham khac", "goi y them",
            "tuong tu", "similar", "show more", "more options",
            "bao nhieu",
        )
    ) or _is_product_reference_question(normalized)
    is_follow_up = is_follow_up or _is_contextual_storage_follow_up(normalized)
    if not is_follow_up:
        return intent
    for item in reversed(history or []):
        if item.get("role") != "user":
            continue
        previous = detect_intent(item.get("content", ""))
        if previous.kind != "greeting" and (previous.category or previous.keyword):
            return replace(
                intent,
                category=intent.category or previous.category,
                keyword=intent.keyword or previous.keyword,
            )
    return intent


def _statistics_answer(question: str, statistics: dict[str, Any]) -> str:
    normalized = _normalized(question)
    if "het hang" in normalized:
        return f"Hiện có {statistics['out_of_stock_products']} sản phẩm hết hàng."
    if "con hang" in normalized or "ton kho" in normalized:
        return f"Hiện có {statistics['in_stock_products']} sản phẩm còn hàng."
    return f"SmartMart hiện có {statistics['total_products']} sản phẩm đang hoạt động."


def _select_recent_products(
    question: str,
    products: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    normalized = _normalized(question)
    # Ordinal selection (1st, 2nd, 3rd, 4th, 5th)
    if any(phrase in normalized for phrase in ("dau tien", "thu nhat", "san pham thu nhat", "cai dau tien")):
        return products[:1]
    if any(phrase in normalized for phrase in ("thu hai", "san pham thu hai", "cai thu hai")):
        return products[1:2]
    if any(phrase in normalized for phrase in ("thu ba", "san pham thu ba", "cai thu ba")):
        return products[2:3]
    if any(phrase in normalized for phrase in ("thu tu", "san pham thu tu", "cai thu tu")):
        return products[3:4]
    if any(phrase in normalized for phrase in ("thu nam", "san pham thu nam", "cai thu nam")):
        return products[4:5]
    # Numeric ordinal: "số 2", "số 3", "loại 2", "loại 3"
    _ordinal_match = re.search(r"\b(?:so|loai|san pham|cai)\s+(\d+)\b", normalized)
    if _ordinal_match:
        idx = int(_ordinal_match.group(1)) - 1
        if 0 <= idx < len(products):
            return products[idx:idx + 1]
    if any(
        phrase in normalized
        for phrase in (
            "san pham nay",
            "loai nay",
            "san pham vua roi",
            "loai vua roi",
        )
    ):
        return products[:1]
    if _is_product_reference_question(normalized):
        return products[:1]
    if _requires_product_identification(normalized):
        return products[:1]
    return products


def _references_recent_product(question: str) -> bool:
    normalized = _normalized(question)
    return _is_product_reference_question(normalized) or any(
        phrase in normalized
        for phrase in (
            "dau tien",
            "thu nhat",
            "thu hai",
            "san pham nay",
            "loai nay",
            "san pham vua roi",
            "loai vua roi",
        )
    )


def _is_explicit_additional_request(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    return any(
        phrase in normalized_question
        for phrase in (
            "xem them",
            "xem tiep",
            "them lua chon",
            "lua chon khac",
            "san pham khac",
            "goi y them",
            "tuong tu",
            "similar",
            "so sanh",
            "compare",
            "show more",
            "more options",
            "re hon",
            "gia re hon",
        )
    )


def _is_explicit_comparison(normalized_question: str) -> bool:
    normalized_question = _normalized(normalized_question)
    return "so sanh" in normalized_question or "compare" in normalized_question


def _is_product_information_question(normalized_question: str) -> bool:
    return (
        (
            normalized_question.startswith("gia ")
            and not normalized_question.startswith("gia vi ")
        )
        or bool(re.search(r"\b(?:price|how much)\b", normalized_question))
        or any(
            phrase in normalized_question
            for phrase in (
                "thanh phan",
                "cong dung",
                "bao quan",
                "huong dan",
                "cach dung",
                "cach su dung",
                "dinh duong",
                "calo",
                "han su dung",
                "con hang",
                "ton kho",
                "gia bao nhieu",
                "gia cua",
                "bao nhieu tien",
            )
        )
        or (
            _is_product_attribute_question(normalized_question)
            and (
                _is_product_reference_question(normalized_question)
                or _has_specific_product_identity(normalized_question)
            )
        )
    )


def _recipe_shopping_response(
    db: Session,
    response: dict[str, Any],
    additional_intents: tuple[str, ...],
) -> dict[str, Any]:
    recipes = response.get("recipes") if isinstance(response.get("recipes"), list) else []
    products_by_id = {
        int(product["MaSP"]): product
        for product in response.get("products", [])
        if isinstance(product, dict) and isinstance(product.get("MaSP"), int)
    }
    ingredient_names: list[str] = []
    matched_names: set[str] = set()
    ingredient_records: list[tuple[str, dict[str, Any]]] = []
    for recipe in recipes:
        if not isinstance(recipe, dict):
            continue
        rows = recipe.get("Ingredients") or recipe.get("ingredients") or []
        for item in rows:
            if not isinstance(item, dict):
                continue
            name = str(item.get("IngredientName") or item.get("ingredientName") or "").strip()
            if not name:
                continue
            normalized_name = _normalized(name)
            if normalized_name not in ingredient_names:
                ingredient_names.append(normalized_name)
                ingredient_records.append((normalized_name, item))
            matches = item.get("productMatches") if isinstance(item.get("productMatches"), list) else []
            match = matches[0] if matches and isinstance(matches[0], dict) else {}
            product_id = item.get("ProductID") or match.get("productId")
            product_name = item.get("StoreProductName") or match.get("name")
            try:
                product_id = int(product_id) if product_id is not None else None
            except (TypeError, ValueError):
                product_id = None
            if product_id and product_name:
                matched_names.add(normalized_name)
                products_by_id.setdefault(product_id, {
                    "MaSP": product_id,
                    "TenSP": product_name,
                    "ThuongHieu": item.get("StoreBrand") or match.get("brand") or "",
                    "DanhMuc": item.get("StoreCategory") or match.get("category") or "",
                    "DonViTinh": item.get("StoreUnit") or match.get("unit") or "",
                    "GiaBan": item.get("StorePrice") or match.get("price"),
                    "SoLuongTon": item.get("SoLuongTon", match.get("stock")),
                    "Anh": item.get("ProductImageURL") or match.get("image"),
                })

    cache: dict[str, dict[str, Any] | None] = {}
    for normalized_name, item in ingredient_records[:20]:
        if normalized_name in matched_names:
            continue
        display_name = str(item.get("IngredientName") or item.get("ingredientName") or normalized_name)
        candidates = search_products(db, keyword=display_name, limit=5, sort_by="relevance")
        product = _match_catalog_product(db, display_name, candidates, cache)
        if not product:
            continue
        product_id = int(product["MaSP"])
        products_by_id[product_id] = product
        matched_names.add(normalized_name)

    missing = [
        str(item.get("IngredientName") or item.get("ingredientName") or normalized)
        for normalized, item in ingredient_records
        if normalized not in matched_names
    ]
    response = dict(response)
    response["products"] = list(products_by_id.values())[:20]
    if additional_intents:
        response["intent"] = "food_recipe"
        response["intents"] = ["food_recipe", *additional_intents]
    if ingredient_names:
        response["shoppingCoverage"] = {
            "matched": len(matched_names),
            "total": len(ingredient_names),
            "missing": missing,
        }
        response["reference_products"] = [
            {"name": name, "brand": None, "kind": "recipe_ingredient"}
            for name in dict.fromkeys(missing)
        ][:4]
    if ingredient_names:
        coverage = (
            f"Mình đã đối chiếu catalog cho {len(ingredient_names)} nguyên liệu và tìm thấy "
            f"{len(matched_names)} nguyên liệu phù hợp."
        )
        if missing:
            coverage += " Chưa tìm thấy: " + ", ".join(missing) + "."
        else:
            coverage += " Catalog có kết quả cho toàn bộ nguyên liệu trong công thức."
        response["answer"] = coverage + "\n\n" + str(response.get("answer") or "")
    return response


def _is_broad_product_request(intent: ChatIntent) -> bool:
    if not intent.keyword:
        return True
    keyword = _normalized(intent.keyword)
    if intent.category:
        category_aliases = CATEGORY_ALIASES.get(intent.category, ())
        if any(keyword == _normalized(alias) for alias in category_aliases):
            return True
    return keyword in {
        "sua",
        "milk",
        "rau",
        "rau cu",
        "vegetable",
        "vegetables",
        "trai cay",
        "fruit",
        "hoa qua",
        "thit",
        "meat",
        "ca",
        "fish",
        "hai san",
        "nuoc ep",
        "juice",
        "banh keo",
        "candy",
    }


def is_recommendation_candidate(
    question: str,
    response: dict[str, Any],
) -> bool:
    products = response.get("products")
    if not isinstance(products, list) or not products:
        return False
    if response.get("recipes") or response.get("intent") == "recipe_recommendation":
        return False
    if response.get("intent") == "health_consultation":
        return True
    if _is_product_information_question(_normalized(question)):
        return False
    intent = detect_intent(question)
    return intent.kind in {"search", "recommendation", "budget", "comparison", "health_consultation"} or (
        response.get("intent") == "recommendation"
    )


def _infer_question_domain(question: str) -> str:
    normalized = _normalized(question)
    detected = detect_intent(question)
    if detected.kind in {
        "availability", "price", "attribute", "product_information",
        "recommendation", "budget", "comparison", "promotion_search",
        "health_consultation",
    }:
        return "shopping"
    if detected.kind == "search" and detected.category:
        if len(normalized.split()) <= 3 or re.search(
            r"^(?:tim|mua|show me|find|search for)\b", normalized,
        ):
            return "shopping"
    if detected.kind == "search" and any(phrase in normalized for phrase in (
        "show me", "find products", "search for products", "tim san pham", "mua san pham",
    )):
        return "shopping"
    # Explicitly recognized requests about products use SQL first. Unclear
    # questions default to Gemini, which may call read-only product tools when
    # the meaning is commercial. No subject-area keyword allowlist is needed.
    if _is_product_advice_request(normalized):
        return "shopping"
    if any(phrase in normalized for phrase in (
        "san pham", "hang hoa", "thuong hieu", "danh muc", "gia ban", "ton kho",
        "con hang", "het hang", "sieu thi", "cua hang", "in stock", "price",
        "stock", "do you sell", "do you have", "mua san pham", "tim san pham",
    )):
        return "shopping"
    return "general"


def _format_money(value: Any) -> str:
    return f"{Decimal(str(value)):,.0f}".replace(",", ".") + " đồng"


def _deterministic_answer(intent: ChatIntent, products: list[dict[str, Any]]) -> str:
    if intent.kind == "greeting":
        return "Xin chào! Tôi có thể tra giá, tồn kho, tìm sản phẩm theo ngân sách và tư vấn sản phẩm đang có bán."
    if not products:
        if intent.kind == "budget" and intent.max_price is not None:
            return f"Hiện chưa tìm thấy sản phẩm đang còn hàng trong ngân sách {_format_money(intent.max_price)}."
        if intent.kind in {"search", "availability"} and (intent.keyword or intent.category):
            return "Hiện tại siêu thị chưa tìm thấy sản phẩm này trong danh mục đang kinh doanh. Bạn có thể thử tên gọi khác hoặc tìm nhóm sản phẩm gần hơn."
        return "Tôi chưa tìm thấy sản phẩm phù hợp trong dữ liệu siêu thị. Bạn có thể thử tên hoặc danh mục cụ thể hơn."
    if intent.kind == "price":
        return "\n".join(
            f"- {item['TenSP']}: {_format_money(item['GiaBan'])}; "
            f"{'còn hàng' if item['SoLuongTon'] > 0 else 'hết hàng'}."
            for item in products[:3]
        )
    if intent.kind == "availability":
        return "\n".join(
            f"- {item['TenSP']}: {'còn ' + str(item['SoLuongTon']) + ' sản phẩm' if item['SoLuongTon'] > 0 else 'hết hàng'}."
            for item in products[:3]
        )
    if intent.kind == "budget":
        return "Các sản phẩm đang còn hàng phù hợp ngân sách:\n" + "\n".join(
            f"- {item['TenSP']}: {_format_money(item['GiaBan'])}."
            for item in products[:3]
        )
    if intent.kind == "comparison":
        return "Các sản phẩm để bạn so sánh theo giá:\n" + "\n".join(
            f"- {item['TenSP']}: {_format_money(item['GiaBan'])}; "
            f"{'còn hàng' if item['SoLuongTon'] > 0 else 'hết hàng'}."
            for item in products[:3]
        )
    return "Tôi tìm thấy các sản phẩm phù hợp:\n" + "\n".join(
        f"- {item['TenSP']} ({item['DanhMuc']}): {_format_money(item['GiaBan'])}; "
        f"{'còn hàng' if item['SoLuongTon'] > 0 else 'hết hàng'}."
        for item in products[:10]
    ) + (
        f"\n\n*Tìm thấy {len(products)} sản phẩm. Bạn muốn biết thêm chi tiết về sản phẩm nào?*"
        if len(products) >= 5
        else ""
    )


def _taste_answer(products: list[dict[str, Any]]) -> dict[str, Any]:
    if not products:
        return {
            "answer": "Tôi chưa tìm thấy sản phẩm phù hợp trong dữ liệu siêu thị.",
            "products": [],
            "intent": "attribute",
            "source": "sql",
        }

    lines = []
    for product in products:
        verified_flavor = (
            product.get("product_knowledge", {})
            .get("verified_fields", {})
            .get("flavor", {})
            .get("value")
        )
        if isinstance(verified_flavor, str) and verified_flavor.strip():
            lines.append(f"- {product['TenSP']}: {verified_flavor.strip()} (đã xác minh).")
            continue
        description = str(product.get("MoTa") or "").strip()
        normalized_description = _normalized(description)
        if "ngot thanh" in normalized_description:
            taste = "vị ngọt thanh"
        elif "chua ngot" in normalized_description:
            taste = "vị chua ngọt"
        elif "ngot" in normalized_description and "khong ngot" not in normalized_description:
            taste = "vị ngọt"
        elif "chua" in normalized_description and "khong chua" not in normalized_description:
            taste = "vị chua"
        else:
            lines.append(
                f"- {product['TenSP']}: mô tả hiện có chưa nêu rõ vị chua hay ngọt."
            )
            continue
        lines.append(
            f"- {product['TenSP']}: {taste}"
            + (f' (theo mô tả: "{description}")' if description else "")
            + "."
        )

    return {
        "answer": "Theo mô tả sản phẩm trong dữ liệu siêu thị:\n" + "\n".join(lines),
        "products": products,
        "intent": "attribute",
        "source": "sql",
    }


def _requested_product_knowledge_field(question: str) -> str | None:
    normalized = _normalized(question)
    if any(term in normalized for term in ("han su dung", "de duoc bao lau", "shelf life", "expiration")):
        return "shelf_life_information"
    if any(term in normalized for term in ("thanh phan", "ingredients")):
        return "ingredients"
    if any(term in normalized for term in (
        "dinh duong", "gia tri dinh duong", "calo", "kcal", "protein", "vitamin",
        "bao nhieu duong", "luong duong", "sugar content",
    )):
        return "nutrition"
    if any(term in normalized for term in (
        "cong dung", "tac dung", "dung lam gi", "su dung lam gi", "uses",
    )):
        return "uses"
    if any(term in normalized for term in ("huong dan su dung", "cach su dung", "usage")):
        return "usage_instructions"
    if any(term in normalized for term in ("bao quan", "storage")):
        return "storage_instructions"
    if any(term in normalized for term in (
        "doi tuong su dung", "doi tuong nao", "danh cho ai", "phu hop voi ai",
        "phu hop voi doi tuong", "phu hop voi nhung ai", "target users",
    )):
        return "target_users"
    if any(term in normalized for term in ("huong vi", "vi gi", "flavor", "taste")):
        return "flavor"
    if any(term in normalized for term in ("dung tich", "bao nhieu ml")):
        return "category_attributes.volume"
    if any(term in normalized for term in (
        "khoi luong", "bao nhieu gram", "bao nhieu g", "quy cach", "quy cach dong goi",
        "package size", "packaging",
    )) or bool(re.search(r"\bdong goi (?:san pham|the nao|ra sao|bao nhieu)\b", normalized)):
        return "packaging"
    if any(term in normalized for term in ("nguon goc", "xuat xu", "origin")):
        return "origin"
    if any(term in normalized for term in ("mo ta", "chi tiet san pham", "description")):
        return "detailed_description"
    return None


def _is_verified_product_information_summary(question: str) -> bool:
    normalized = _normalized(question)
    asks_for_fields = any(term in normalized for term in (
        "thong tin", "truong nao", "nhung truong", "verified fields", "verified information",
    ))
    asks_for_verification = any(term in normalized for term in (
        "xac minh", "verified",
    ))
    return asks_for_fields and asks_for_verification


def _verified_knowledge_entries(
    question: str,
    knowledge: dict[str, Any],
    field: str,
) -> list[tuple[str, dict[str, Any]]]:
    verified = knowledge.get("verified_fields")
    if not isinstance(verified, dict):
        return []
    if field == "nutrition":
        nutrition = verified.get("nutrition")
        if not isinstance(nutrition, dict):
            return []
        normalized = _normalized(question)
        if any(term in normalized for term in (
            "bao nhieu duong", "luong duong", "duong tong so", "sugar content",
        )):
            return [
                (key, value)
                for key, value in nutrition.items()
                if isinstance(value, dict)
                and any(term in _normalized(str(key)) for term in ("duong", "sugar"))
            ]
        if any(term in normalized for term in ("calo", "kcal", "nang luong")):
            return [
                (key, value)
                for key, value in nutrition.items()
                if isinstance(value, dict)
                and any(term in _normalized(str(key)) for term in ("nang luong", "energy", "calo", "kcal"))
            ]
        return [(key, value) for key, value in nutrition.items() if isinstance(value, dict)]
    if field.startswith("category_attributes."):
        attributes = verified.get("category_attributes")
        if not isinstance(attributes, dict):
            return []
        key = field.split(".", 1)[1]
        entry = attributes.get(key)
        return [(key, entry)] if isinstance(entry, dict) else []
    entry = verified.get(field)
    return [(field, entry)] if isinstance(entry, dict) else []


def _knowledge_answer_label(field: str, key: str | None = None) -> str:
    if field == "category_attributes.volume":
        return "Dung tích"
    if field == "nutrition" and key:
        labels = {
            "don_vi": "Đơn vị",
            "nang_luong": "Năng lượng",
            "energy": "Năng lượng",
            "calo": "Năng lượng",
            "chat_dam": "Chất đạm",
            "protein": "Chất đạm",
            "chat_beo": "Chất béo",
            "fat": "Chất béo",
            "carbohydrate": "Carbohydrate",
            "duong_tong_so": "Đường tổng số",
            "sugar": "Đường",
            "canxi": "Canxi",
            "calcium": "Canxi",
            "phospho": "Phospho",
            "selen": "Selen",
            "selenium": "Selen",
            "natri": "Natri",
            "sodium": "Natri",
            "vitamin_a": "Vitamin A",
        }
        return labels.get(key, key.replace("_", " ").capitalize())
    return {
        "detailed_description": "Mô tả",
        "ingredients": "Thành phần",
        "uses": "Công dụng",
        "usage_instructions": "Hướng dẫn sử dụng",
        "storage_instructions": "Cách bảo quản",
        "shelf_life_information": "Hạn sử dụng",
        "target_users": "Đối tượng sử dụng",
        "flavor": "Hương vị",
        "packaging": "Quy cách đóng gói",
        "origin": "Nguồn gốc",
    }.get(field, field.replace("_", " ").capitalize())


def _unverified_product_field_values(
    product: dict[str, Any],
    field: str,
    question: str,
) -> tuple[list[dict[str, Any]], bool]:
    candidates: dict[str, list[dict[str, Any]]] = {}
    identity_mismatch = False

    def add(
        key: str,
        raw_value: Any,
        *,
        source_kind: str = "product_knowledge",
        field_status: str = "NEEDS_REVIEW",
        source_file: str | None = None,
        identity_match: bool = True,
    ) -> None:
        nonlocal identity_mismatch
        if not identity_match:
            identity_mismatch = True
            return
        value = raw_value.get("value") if isinstance(raw_value, dict) and "value" in raw_value else raw_value
        if not isinstance(value, (str, int, float, bool)):
            return
        if isinstance(value, str):
            value = value.strip()
            normalized_value = _normalized(value)
            if not normalized_value or normalized_value.startswith((
                "chua co du lieu xac minh",
                "chua xac minh",
            )):
                return
        candidates.setdefault(key, []).append({
            "value": value,
            "source_kind": source_kind,
            "field_status": field_status,
            "source_file": source_file,
            "identity_match": identity_match,
        })

    knowledge = product.get("product_knowledge") or {}
    provided = knowledge.get("provided_fields")
    if isinstance(provided, dict):
        if field == "nutrition":
            nutrition = provided.get("nutrition")
            if isinstance(nutrition, dict):
                for key, entry in nutrition.items():
                    add(
                        f"nutrition.{key}",
                        entry,
                        source_kind="sql",
                        field_status="UNVERIFIED",
                    )
        elif field.startswith("category_attributes."):
            attributes = provided.get("category_attributes")
            key = field.split(".", 1)[1]
            if isinstance(attributes, dict) and key in attributes:
                add(field, attributes[key], source_kind="sql", field_status="UNVERIFIED")
        elif field in provided:
            add(field, provided[field], source_kind="sql", field_status="UNVERIFIED")

    advisory_fields = knowledge.get("advisory_fields")
    if isinstance(advisory_fields, dict):
        for candidate_field, field_data in advisory_fields.items():
            if not isinstance(field_data, dict):
                continue
            matches_field = (
                candidate_field.startswith("nutrition.")
                if field == "nutrition"
                else candidate_field == field
            )
            if not matches_field:
                continue
            entries = field_data.get("values")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                add(
                    candidate_field,
                    entry.get("value"),
                    source_kind=str(entry.get("source_kind") or "json"),
                    field_status=str(entry.get("field_status") or "NEEDS_REVIEW"),
                    source_file=entry.get("source_file"),
                    identity_match=entry.get("identity_match") is not False,
                )

    record = product.get("_json_record")
    if isinstance(record, dict):
        primary_record = {
            key: value
            for key, value in record.items()
            if key not in {"_draft_record", "_approved_draft_fields"}
        }
        for candidate_field, values in _record_field_candidates(primary_record).items():
            if field == "nutrition":
                if candidate_field.startswith("nutrition."):
                    for value in values:
                        add(candidate_field, value, source_kind="json", field_status="NEEDS_REVIEW")
            elif candidate_field == field:
                for value in values:
                    add(candidate_field, value, source_kind="json", field_status="NEEDS_REVIEW")

    if field == "nutrition":
        normalized_question = _normalized(question)
        metric_filters = (
            (("bao nhieu duong", "luong duong", "duong tong so", "sugar"), ("duong", "sugar")),
            (("calo", "kcal", "nang luong", "energy"), ("nang luong", "energy", "calo", "kcal")),
            (("protein", "chat dam"), ("protein", "chat dam")),
            (("chat beo", "fat"), ("chat beo", "fat")),
        )
        selected_terms = next(
            (
                terms
                for phrases, terms in metric_filters
                if any(phrase in normalized_question for phrase in phrases)
            ),
            None,
        )
        if selected_terms:
            candidates = {
                key: values
                for key, values in candidates.items()
                if any(term in _normalized(key) for term in selected_terms)
            }

    values: list[dict[str, Any]] = []
    has_conflict = identity_mismatch
    for key, field_values in candidates.items():
        unique_values: dict[str, dict[str, Any]] = {}
        for candidate in field_values:
            value = candidate["value"]
            normalized = _normalized(str(value))
            entry = unique_values.setdefault(normalized, {
                "field": key,
                "value": value,
                "source_kinds": set(),
                "field_statuses": set(),
                "source_files": set(),
            })
            entry["source_kinds"].add(candidate["source_kind"])
            entry["field_statuses"].add(candidate["field_status"])
            if candidate["source_file"]:
                entry["source_files"].add(candidate["source_file"])
        if len(unique_values) > 1:
            has_conflict = True
        for entry in unique_values.values():
            values.append({
                **entry,
                "source_kinds": sorted(entry["source_kinds"]),
                "field_statuses": sorted(entry["field_statuses"]),
                "source_files": sorted(entry["source_files"]),
            })
    return values, has_conflict


_PRODUCT_FACT_GUIDANCE = {
    "ingredients": "Mình chưa có thông tin thành phần của đúng phiên bản. Nếu bạn có tên đầy đủ hoặc nội dung nhãn, mình có thể giúp đối chiếu.",
    "nutrition": "Mình chưa có bảng dinh dưỡng của đúng phiên bản. Nếu bạn chia sẻ nội dung nhãn, mình có thể giúp đọc các chỉ số.",
    "shelf_life_information": "Hạn sử dụng phụ thuộc từng lô; hãy xem ngày in trên bao bì.",
    "target_users": "Mình chưa có thông tin về đối tượng sử dụng của đúng phiên bản. Hướng dẫn trên bao bì sẽ cho biết độ tuổi phù hợp.",
    "usage_instructions": "Cách dùng có thể khác theo phiên bản; hãy theo hướng dẫn trên bao bì.",
    "storage_instructions": "Mình chưa có hướng dẫn bảo quản của đúng phiên bản; hãy theo chỉ dẫn trên bao bì.",
    "origin": "Mình chưa có thông tin xuất xứ của đúng phiên bản.",
    "packaging": "Mình chưa có thông tin quy cách của đúng phiên bản.",
    "category_attributes.volume": "Mình chưa có thông tin dung tích của đúng phiên bản.",
}


def _conflicting_product_fact_answer(
    display_name: str,
    label: str,
    values: list[str],
) -> str:
    distinct: dict[str, str] = {}
    for value in values:
        clean_value = value.strip().rstrip(".。; ")
        distinct.setdefault(_normalized(clean_value), clean_value)
    return (
        f"Các thông tin về {label.lower()} của {display_name} khác nhau: "
        + "; ".join(list(distinct.values())[:4])
        + ". Chi tiết có thể khác theo phiên bản; hãy kiểm tra nhãn sản phẩm."
    )


def _answer_unverified_product_fact(
    db: Session,
    question: str,
    product: dict[str, Any],
    field: str,
    *,
    history: list[dict[str, str]] | None = None,
    reference_products: list[dict[str, Any]] | None = None,
    reference_search_status: str | None = None,
) -> dict[str, Any]:
    name = str(product.get("TenSP") or product.get("ten_san_pham") or "sản phẩm")
    brand = str(product.get("ThuongHieu") or product.get("thuong_hieu") or "").strip()
    display_name = (
        f"{brand} {name}".strip()
        if brand and _normalized(brand) not in _normalized(name)
        else name
    )
    label = _knowledge_answer_label(field)
    values, has_conflict = _unverified_product_field_values(product, field, question)
    fact_status = "NEEDS_REVIEW"
    source = "product_knowledge_unverified"

    if has_conflict:
        if not values:
            answer = (
                f"Mình chưa nhận diện chắc đúng phiên bản {display_name}. "
                "Bạn cho biết tên đầy đủ hoặc dung tích/khối lượng để mình đối chiếu nhé."
            )
            fact_status = "CONFLICT"
            knowledge = product.get("product_knowledge") or {}
            return {
                "answer": answer,
                "products": [],
                "reference_products": reference_products or [],
                "reference_search_status": reference_search_status,
                "intent": "product_information",
                "source": source,
                "product_id": product.get("MaSP"),
                "requested_field": field,
                "verification_status": knowledge.get("status", "unverified"),
                "fact_status": fact_status,
                "confidence": None,
                "source_files": knowledge.get("source_files", []),
            }
        conflicting_values = []
        for entry in values:
            value_label = (
                _knowledge_answer_label("nutrition", entry["field"].split(".", 1)[1])
                if field == "nutrition"
                else label
            )
            conflicting_values.append(f"{value_label}: {entry['value']}")
        answer = _conflicting_product_fact_answer(
            display_name,
            label,
            conflicting_values,
        )
        fact_status = "CONFLICT"
    elif (
        field == "shelf_life_information"
        and len(values) == 1
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(values[0]["value"]).strip())
    ):
        answer = (
            f"Thông tin sản phẩm có ghi ngày {values[0]['value']}; hạn sử dụng của từng lô "
            "được in trên bao bì."
        )
    elif values:
        rendered_values = []
        for entry in values:
            key = entry["field"]
            value_label = (
                _knowledge_answer_label("nutrition", key.split(".", 1)[1])
                if field == "nutrition"
                else label
            )
            rendered_values.append(f"{value_label}: {entry['value']}")
        answer = (
            f"Thông tin tham khảo về {display_name}: "
            + "; ".join(rendered_values)
            + ". Chi tiết có thể khác theo phiên bản sản phẩm."
        )
    elif field in {"uses", "flavor", "detailed_description"}:
        prompt = (
            "Trả lời ngắn gọn bằng tiếng Việt về đúng sản phẩm/phiên bản dưới đây. "
            "Chỉ dùng kiến thức nội tại nếu thực sự nhận diện được chính xác sản phẩm; "
            "không đoán theo sản phẩm cùng loại. Không nêu thành phần, chất gây dị ứng, "
            "số liệu dinh dưỡng, hạn sử dụng, xuất xứ, độ tuổi, giá hoặc tồn kho. "
            "Không khẳng định đây là dữ liệu đã xác minh của SmartMart hay công bố của hãng. "
            "Không nêu tên website, nguồn hoặc URL. Bắt đầu bằng 'Gợi ý tham khảo:'. "
            "Nếu không biết chắc, "
            "nói rõ chưa xác định được và gợi ý kiểm tra nhãn.\n"
            f"Sản phẩm: {display_name}\n"
            f"Danh mục: {product.get('DanhMuc') or product.get('danh_muc') or 'không rõ'}\n"
            f"Trường được hỏi: {label}\n"
            f"Câu hỏi: {question}"
        )
        try:
            response = answer_with_gemini(
                db,
                prompt,
                (history or [])[-8:],
                verified_products=None,
                intent="general",
                enable_tools=False,
                general_knowledge_mode=True,
            )
            generated = str(response.get("answer") or "").strip() if isinstance(response, dict) else ""
        except Exception as exc:
            logger.warning("Unverified product fact fallback failed: %s", type(exc).__name__)
            generated = ""
        if generated:
            answer = generated[:900]
            if "goi y tham khao" not in _normalized(answer):
                answer = "Gợi ý tham khảo: " + answer
            fact_status = "AI_INFERRED" if field != "detailed_description" else "AI_GENERATED"
            source = "gemini_unverified"
        else:
            answer = (
                f"Mình chưa xác định chắc {label.lower()} của đúng phiên bản {display_name}. "
                "Nếu bạn có tên đầy đủ hoặc nội dung nhãn, mình có thể giúp đối chiếu."
            )
            source = "gemini_unavailable"
    else:
        answer = (
            f"{display_name}: " + _PRODUCT_FACT_GUIDANCE.get(
                field,
                f"Mình chưa có {label.lower()} của đúng phiên bản. Nếu có tên đầy đủ, mình sẽ giúp đối chiếu.",
            )
        )
        fact_status = "UNKNOWN"

    knowledge = product.get("product_knowledge") or {}
    return {
        "answer": answer,
        "products": [],
        "reference_products": reference_products or [],
        "reference_search_status": reference_search_status,
        "intent": "product_information",
        "source": source,
        "product_id": product.get("MaSP"),
        "requested_field": field,
        "verification_status": knowledge.get("status", "unverified"),
        "fact_status": fact_status,
        "confidence": "LOW" if fact_status in {"AI_INFERRED", "AI_GENERATED"} else None,
        "source_files": knowledge.get("source_files", []),
    }


def _answer_verified_product_information_summary(question: str) -> dict[str, Any]:
    try:
        matches = search_official_product_knowledge(
            question,
            limit=5,
            include_unverified=True,
        )
    except ProductKnowledgeLoadError:
        matches = []
    if not matches:
        return {
            "answer": "Mình chưa tìm thấy thông tin phù hợp về sản phẩm này.",
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_unverified",
            "product_id": None,
            "verified_fields": [],
            "verification_status": "unverified",
            "source_files": [],
        }
    if len(matches) > 1 and matches[0]["_json_match_score"] - matches[1]["_json_match_score"] < 1:
        names = [str(item.get("TenSP") or "") for item in matches[:3] if item.get("TenSP")]
        return {
            "answer": "Mình thấy vài sản phẩm có thể phù hợp: " + "; ".join(names) + ". Bạn muốn hỏi phiên bản nào?",
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_json",
        }

    product = matches[0]
    knowledge = product.get("product_knowledge") or {}
    verified = knowledge.get("verified_fields") or {}
    product_name = str(product.get("TenSP") or "").strip()
    brand = str(product.get("ThuongHieu") or "").strip()
    display_name = (
        f"{brand} {product_name}".strip()
        if brand and _normalized(brand) not in _normalized(product_name)
        else product_name
    )
    lines = [f"**{display_name or product.get('TenSP') or 'Sản phẩm'}**"]
    citations: list[tuple[str, str]] = []
    source_files: set[str] = set()
    field_names: list[str] = []
    verified_flat: set[str] = set()
    verified_values: dict[str, list[str]] = {}
    verified_line_indices: dict[str, int] = {}
    for field, raw_entry in verified.items():
        nested = field in {"nutrition", "category_attributes"} and isinstance(raw_entry, dict)
        entries = raw_entry.items() if nested else [(None, raw_entry)]
        for subfield, entry in entries:
            canonical_field = f"{field}.{subfield}" if subfield is not None else field
            if not isinstance(entry, dict) or entry.get("value") in (None, ""):
                continue
            source = entry.get("source") or {}
            source_name = source.get("source_name")
            reference = source.get("reference")
            if not source_name or not reference:
                continue
            lines.append(f"- {_knowledge_answer_label(field, subfield)}: {entry['value']}")
            verified_flat.add(canonical_field)
            verified_values.setdefault(canonical_field, []).append(str(entry["value"]))
            verified_line_indices[canonical_field] = len(lines) - 1
            field_names.append(f"{field}.{subfield}" if subfield else field)
            citation = (str(source_name), str(reference))
            if citation not in citations:
                citations.append(citation)
            if source.get("source_file"):
                source_files.add(str(source["source_file"]))
    advisory_names: list[str] = []
    advisory_fields = knowledge.get("advisory_fields")
    if isinstance(advisory_fields, dict):
        preferred_fields = (
            "detailed_description",
            "uses",
            "ingredients",
            "target_users",
            "flavor",
            "packaging",
            "category_attributes.volume",
            "nutrition.nang_luong",
            "nutrition.chat_dam",
            "origin",
            "usage_instructions",
            "storage_instructions",
        )
        ordered_fields = [
            field for field in preferred_fields if field in advisory_fields
        ] + [
            field for field in advisory_fields
            if field not in preferred_fields
        ]
        for field in ordered_fields:
            if field in {"product_name", "brand", "selling_price", "unit"}:
                continue
            data = advisory_fields.get(field)
            entries = data.get("values") if isinstance(data, dict) else None
            if not isinstance(entries, list):
                continue
            usable = [
                entry for entry in entries
                if isinstance(entry, dict)
                and entry.get("identity_match") is not False
                and entry.get("value") not in (None, "")
            ]
            unique_values: dict[str, Any] = {}
            for entry in usable:
                unique_values.setdefault(_normalized(str(entry["value"])), entry)
            if not unique_values:
                continue
            all_values: dict[str, str] = {
                _normalized(value): value
                for value in verified_values.get(field, [])
            }
            all_values.update({
                key: str(entry["value"])
                for key, entry in unique_values.items()
            })
            label = _knowledge_answer_label(
                "nutrition",
                field.split(".", 1)[1],
            ) if field.startswith("nutrition.") else _knowledge_answer_label(field)
            has_conflict = len(all_values) > 1 or (
                isinstance(data, dict) and data.get("conflict")
            )
            if field in verified_flat and not has_conflict:
                continue
            if len(all_values) > 1:
                value_text = "; ".join(value[:220] for value in all_values.values())
                conflict_line = (
                    f"- {label}: Có các mô tả khác nhau: {value_text}. "
                    "Thông tin có thể khác theo phiên bản."
                )
                verified_line_index = verified_line_indices.get(field)
                if verified_line_index is not None:
                    lines[verified_line_index] = conflict_line
                else:
                    lines.append(conflict_line)
            elif has_conflict:
                lines.append(
                    f"- {label}: {next(iter(all_values.values()))[:300]} "
                    "(thông tin có thể khác theo phiên bản)"
                )
            else:
                entry = next(iter(unique_values.values()))
                lines.append(
                    f"- {label}: {str(entry['value'])[:300]} (tham khảo)"
                )
            advisory_names.append(field)
            if len(advisory_names) >= 6:
                break
    if not field_names and not advisory_names:
        return {
            "answer": f"Mình tìm thấy {product.get('TenSP')}, nhưng chưa có thông tin chi tiết phù hợp để cung cấp.",
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_unverified",
            "product_id": product.get("MaSP"),
            "verified_fields": [],
            "verification_status": knowledge.get("status", "unverified"),
            "source_files": [],
        }
    return {
        "answer": "\n".join(lines),
        "products": [],
        "intent": "product_information",
        "source": "product_knowledge_json" if field_names else "product_knowledge_advisory",
        "source_files": sorted(source_files),
        "product_id": product.get("MaSP"),
        "verified_fields": field_names,
        "advisory_fields": advisory_names,
        "verification_status": knowledge.get("status", "unverified"),
    }


def _same_json_external_product(product: dict[str, Any], reference: dict[str, Any]) -> bool:
    record = product.get("_json_record")
    if not isinstance(record, dict):
        return False
    reference_text = _normalized(
        f"{reference.get('brand') or ''} {reference.get('name') or ''}"
    )
    if not reference_text:
        return False
    brand = _normalized(str(record.get("thuong_hieu") or ""))
    brand_tokens = [token for token in brand.split() if len(token) > 2]
    if brand_tokens and not all(token in reference_text.split() for token in brand_tokens):
        return False
    identity_names = [record.get("ten_san_pham"), record.get("ten_goc")]
    aliases = record.get("ten_goi_khac")
    if isinstance(aliases, list):
        identity_names.extend(aliases)
    generic = {
        "sua", "tuoi", "tiet", "trung", "hop", "chai", "goi", "lit", "ml",
        "product", "fresh", "milk", "sweetened", "unsweetened", "100", "1000ml",
    }
    for name in identity_names:
        tokens = {
            token for token in _normalized(str(name or "")).split()
            if token not in generic and not token.isdigit()
        }
        if tokens and tokens.issubset(set(reference_text.split())):
            return True
    return not brand_tokens and _same_external_product(
        str(record.get("ten_san_pham") or ""),
        str(reference.get("name") or ""),
    )


def _external_product_fact(
    reference: dict[str, Any],
    field: str,
    question: str,
) -> str | None:
    field_keys = {
        "ingredients": ("ingredients",),
        "nutrition": ("nutrition",),
        "uses": ("uses", "description"),
        "usage_instructions": ("usage_instructions", "description"),
        "storage_instructions": ("storage_instructions",),
        "shelf_life_information": ("shelf_life_information", "shelf_life"),
        "target_users": ("audience", "target_users"),
        "flavor": ("flavor",),
        "packaging": ("package_size",),
        "origin": ("origin",),
        "detailed_description": ("description",),
    }
    values = [reference.get(key) for key in field_keys.get(field, ()) if reference.get(key) is not None]
    if not values:
        return None
    value = values[0]
    if isinstance(value, dict):
        normalized = _normalized(question)
        if field == "nutrition" and any(term in normalized for term in ("duong", "sugar")):
            value = next(
                (
                    item for key, item in value.items()
                    if any(term in _normalized(str(key)) for term in ("duong", "sugar"))
                ),
                None,
            )
            return str(value).strip() if value is not None else None
        return "; ".join(f"{key}: {item}" for key, item in value.items() if item is not None) or None
    if isinstance(value, (str, int, float)):
        return str(value).strip() or None
    return None


def _resolve_product_knowledge_follow_up(
    question: str,
    history: list[dict[str, str]] | None,
) -> str:
    """Resolve an unnamed product fact from the latest product in this chat."""
    if (
        not _requested_product_knowledge_field(question)
        or _has_specific_product_identity(_normalized(question))
    ):
        return question

    for item in reversed(history or []):
        if item.get("role") != "user":
            continue
        previous_question = str(item.get("content") or "").strip()
        previous_normalized = _normalized(previous_question)
        if _has_specific_product_identity(previous_normalized):
            try:
                matches = search_official_product_knowledge(
                    previous_question,
                    limit=2,
                    include_unverified=True,
                )
            except ProductKnowledgeLoadError:
                return question
            if not matches:
                return question
            if (
                len(matches) > 1
                and float(matches[0].get("_json_match_score") or 0)
                - float(matches[1].get("_json_match_score") or 0) < 1
            ):
                return question
            product_id = matches[0].get("MaSP")
            if isinstance(product_id, int) and not isinstance(product_id, bool):
                return f"{question} ma san pham {product_id}"
            return question
        if _requested_product_knowledge_field(previous_question):
            continue
        # Do not carry an old product into a new, unrelated subject.
        return question
    return question


def _answer_product_information_from_json_impl(
    db: Session,
    question: str,
    *,
    allow_external_on_no_match: bool = False,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Answer a product fact from matching knowledge while preserving its status metadata."""
    requested_field = _requested_product_knowledge_field(question)
    if not requested_field:
        return None
    try:
        matches = search_official_product_knowledge(
            question,
            limit=5,
            include_unverified=True,
        )
    except ProductKnowledgeLoadError:
        logger.error(
            "[PRODUCT_KNOWLEDGE] product_lookup_failed requested_field=%s",
            requested_field,
        )
        matches = []

    if not matches:
        if not allow_external_on_no_match:
            return None
        if not _has_specific_product_identity(_normalized(question)):
            return None
        catalog_product = None
        try:
            candidates = search_products(
                db,
                keyword=_product_subject_keyword(question) or question,
                limit=10,
                sort_by="relevance",
            )
            catalog_product = next(
                (
                    candidate for candidate in candidates
                    if _specific_identity_matches_product(question, candidate)
                ),
                None,
            )
        except Exception as exc:
            logger.info(
                "[PRODUCT_KNOWLEDGE] catalog_identity_lookup_failed error=%s",
                type(exc).__name__,
            )
        if catalog_product:
            try:
                enriched = enrich_products_with_knowledge(db, [catalog_product])
                catalog_product = enriched[0] if enriched else catalog_product
            except Exception as exc:
                logger.info(
                    "[PRODUCT_KNOWLEDGE] catalog_product_enrichment_failed error=%s",
                    type(exc).__name__,
                )
            product_name = str(catalog_product.get("TenSP") or "sản phẩm")
            field_query = {
                "ingredients": "thành phần",
                "nutrition": "thông tin dinh dưỡng",
                "uses": "công dụng",
                "usage_instructions": "hướng dẫn sử dụng",
                "storage_instructions": "cách bảo quản",
                "target_users": "đối tượng sử dụng",
                "flavor": "hương vị",
                "packaging": "quy cách đóng gói",
                "category_attributes.volume": "dung tích",
                "origin": "nguồn gốc",
                "shelf_life_information": "hạn sử dụng",
                "detailed_description": "mô tả chi tiết",
            }.get(requested_field, requested_field)
            external = _reference_search_answer(
                f"{catalog_product.get('ThuongHieu') or ''} {product_name} {field_query}".strip(),
                catalog_product_exists=True,
            )
            references = [
                item for item in external.get("reference_products", [])
                if isinstance(item, dict)
                and _same_external_product(
                    f"{catalog_product.get('ThuongHieu') or ''} {product_name}",
                    f"{item.get('brand') or ''} {item.get('name') or ''}",
                )
            ]
            external["reference_products"] = references
            if references:
                fact = next(
                    (
                        value for item in references
                        if (value := _external_product_fact(item, requested_field, question))
                    ),
                    None,
                )
            else:
                fact = None
            if fact:
                fact = str(fact).rstrip().rstrip(".。")
                external["answer"] = (
                    f"Thông tin tham khảo bên ngoài, chưa được xác minh trong SmartMart — "
                    f"{product_name}: {fact}."
                )
                external["source"] = "internet"
            else:
                return _answer_unverified_product_fact(
                    db,
                    question,
                    catalog_product,
                    requested_field,
                    history=history,
                    reference_products=references,
                    reference_search_status=external.get("reference_search_status"),
                )
            external["intent"] = "product_information"
            external["product_id"] = catalog_product.get("MaSP")
            external["requested_field"] = requested_field
            external["verification_status"] = "unverified"
            external["source_files"] = []
        else:
            external = _reference_search_answer(question)
            if external.get("reference_products"):
                external["answer"] = (
                    "Mình chưa nhận diện được đúng phiên bản trong SmartMart. "
                    "Các sản phẩm bên dưới chỉ để tham khảo ngoài cửa hàng."
                )
            else:
                external["answer"] = (
                    "Mình chưa nhận diện được đúng sản phẩm để trả lời chính xác. "
                    "Bạn gửi thương hiệu, dung tích/khối lượng hoặc ảnh nhãn để mình kiểm tra tiếp nhé."
                )
            external["intent"] = "product_information"
            external["product_id"] = None
            external["requested_field"] = requested_field
            external["verification_status"] = "unverified"
            external["source_files"] = []
        logger.info(
            "[PRODUCT_KNOWLEDGE] requested_field=%s match_method=none final_source=%s",
            requested_field,
            external.get("source", "none"),
        )
        return external

    if len(matches) > 1 and matches[0]["_json_match_score"] - matches[1]["_json_match_score"] < 1:
        names = [str(product.get("TenSP") or "") for product in matches[:3] if product.get("TenSP")]
        logger.info(
            "[PRODUCT_KNOWLEDGE] product_id=ambiguous requested_field=%s match_method=ambiguous candidates=%s",
            requested_field,
            len(names),
        )
        return {
            "answer": "Mình thấy vài sản phẩm có thể phù hợp: " + "; ".join(names) + ". Bạn muốn hỏi phiên bản nào?",
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_json",
        }

    product = matches[0]
    try:
        enriched = enrich_products_with_knowledge(db, [product])
        product = enriched[0] if enriched else product
    except Exception as exc:
        logger.warning(
            "[PRODUCT_KNOWLEDGE] product_id=%s database_enrichment_failed error=%s",
            product.get("MaSP"),
            type(exc).__name__,
        )
    knowledge = product.get("product_knowledge") or {}
    verified_fields = knowledge.get("verified_fields") or {}
    entries = _verified_knowledge_entries(question, knowledge, requested_field)
    eligible = bool(entries) and all(
        isinstance(entry.get("value"), (str, int, float, bool))
        and entry.get("value") not in (None, "")
        and isinstance(entry.get("source"), dict)
        and bool(entry["source"].get("reference"))
        for _, entry in entries
    )
    internal_product_match = {
        **product,
        "product_knowledge": knowledge,
    }
    advisory_values, _ = _unverified_product_field_values(
        internal_product_match,
        requested_field,
        question,
    )
    verified_values = [
        str(entry["value"])
        for _, entry in entries
        if isinstance(entry, dict) and entry.get("value") not in (None, "")
    ]
    all_fact_values = verified_values + [
        str(entry["value"])
        for entry in advisory_values
        if entry.get("value") not in (None, "")
    ]
    if eligible and len({_normalized(value) for value in all_fact_values}) > 1:
        product_name = str(product.get("TenSP") or "Sản phẩm").strip()
        brand = str(product.get("ThuongHieu") or "").strip()
        display_name = (
            f"{brand} {product_name}"
            if brand and _normalized(brand) not in _normalized(product_name)
            else product_name
        )

        def fact_label(field_name: str) -> str:
            if requested_field == "nutrition":
                metric = field_name.partition(".")[2] or field_name
                return _knowledge_answer_label("nutrition", metric)
            return _knowledge_answer_label(requested_field)

        conflict_values = [
            f"{fact_label(field_name)}: {value}"
            for field_name, entry in entries
            if isinstance(entry, dict)
            and (value := entry.get("value")) not in (None, "")
        ] + [
            f"{fact_label(value['field'])}: {value['value']}"
            for value in advisory_values
            if value.get("value") not in (None, "")
        ]
        return {
            "answer": _conflicting_product_fact_answer(
                display_name,
                _knowledge_answer_label(requested_field),
                conflict_values,
            ),
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_advisory",
            "product_id": product.get("MaSP"),
            "requested_field": requested_field,
            "verification_status": knowledge.get("status", "unverified"),
            "fact_status": "CONFLICT",
            "source_files": knowledge.get("source_files", []),
        }
    rejection = None
    if not eligible:
        rejection = knowledge.get("rejection_reasons", {}).get(requested_field)
        if requested_field == "nutrition" and rejection is None:
            rejection = "requested_nutrition_subfield_not_verified"
        rejection = rejection or "requested_field_not_verified"
    logger.info(
        "[PRODUCT_KNOWLEDGE] product_id=%s product_name=%s match_method=%s requested_field=%s verification_status=%s verified_fields=%s field_eligible=%s rejection_reason=%s source_file=%s",
        product.get("MaSP"),
        product.get("TenSP"),
        product.get("_json_match_method") or knowledge.get("match_method"),
        requested_field,
        knowledge.get("status", "unverified"),
        sorted(verified_fields.keys()) if isinstance(verified_fields, dict) else [],
        str(eligible).lower(),
        rejection or "none",
        knowledge.get("source_file", "products_knowledge.json"),
    )

    if eligible:
        direct_answer = _build_product_info_answer_from_knowledge(question, [product])
        if direct_answer:
            sources = []
            for _, entry in entries:
                source = entry.get("source") or {}
                citation = (source.get("source_name"), source.get("reference"))
                if citation[0] and citation[1] and citation not in sources:
                    sources.append(citation)
            if sources:
                missing_citations = [
                    f"{name} ({reference})"
                    for name, reference in sources
                    if f"{name} ({reference})" not in direct_answer
                ]
                if missing_citations:
                    direct_answer += "\n- Nguồn xác minh: " + "; ".join(missing_citations)
            source_files = {
                source.get("source_file")
                for _, entry in entries
                for source in [entry.get("source") or {}]
                if source.get("source_file")
            }
            final_source = "product_knowledge_json" if source_files else "sql"
            logger.info(
                "[PRODUCT_KNOWLEDGE] product_id=%s requested_field=%s context_created=false final_source=%s",
                product.get("MaSP"),
                requested_field,
                final_source,
            )
            return {
                "answer": direct_answer,
                "products": [],
                "intent": "product_information",
                "source": final_source,
                "source_files": sorted(source_files),
                "product_id": product.get("MaSP"),
                "requested_field": requested_field,
                "verification_status": knowledge.get("status", "unverified"),
            }

    if advisory_values:
        return _answer_unverified_product_fact(
            db,
            question,
            internal_product_match,
            requested_field,
            history=history,
        )

    field_query = {
        "ingredients": "thành phần",
        "nutrition": "thông tin dinh dưỡng",
        "uses": "công dụng",
        "usage_instructions": "hướng dẫn sử dụng",
        "storage_instructions": "cách bảo quản",
        "shelf_life_information": "hạn sử dụng",
        "target_users": "đối tượng sử dụng",
        "flavor": "hương vị",
        "packaging": "quy cách đóng gói",
        "category_attributes.volume": "dung tích",
        "origin": "nguồn gốc",
        "detailed_description": "mô tả chi tiết",
    }.get(requested_field, requested_field)
    external_query = f"{product.get('ThuongHieu') or ''} {product.get('TenSP') or ''} {field_query}".strip()
    external = _reference_search_answer(
        external_query,
        limit=3,
        internal_product_match=True,
    )
    references = [
        item for item in external.get("reference_products", [])
        if isinstance(item, dict) and _same_json_external_product(internal_product_match, item)
    ]
    if references:
        external_value = next(
            (
                fact for reference in references
                if (fact := _external_product_fact(reference, requested_field, question))
            ),
            None,
        )
        if external_value:
            external_value = str(external_value).rstrip().rstrip(".。")
            external["answer"] = (
                f"Thông tin tham khảo bên ngoài, chưa được xác minh trong SmartMart — "
                f"{product.get('TenSP')}: {external_value}."
            )
        else:
            return _answer_unverified_product_fact(
                db,
                question,
                product,
                requested_field,
                history=history,
                reference_products=references,
                reference_search_status=external.get("reference_search_status"),
            )
        external["reference_products"] = references
        external["intent"] = "product_information"
        external["source"] = "internet"
    else:
        return _answer_unverified_product_fact(
            db,
            question,
            product,
            requested_field,
            history=history,
            reference_products=[],
            reference_search_status=external.get("reference_search_status"),
        )
    logger.info(
        "[PRODUCT_KNOWLEDGE] product_id=%s requested_field=%s context_created=false final_source=%s",
        product.get("MaSP"),
        requested_field,
        external.get("source", "none"),
    )
    external["product_id"] = product.get("MaSP")
    external["requested_field"] = requested_field
    external["verification_status"] = knowledge.get("status", "unverified")
    external["source_files"] = sorted({
        str(source.get("source_file"))
        for _, entry in entries
        for source in [entry.get("source") or {}]
        if source.get("source_file")
    })
    return external


def answer_product_information_from_json(
    db: Session,
    question: str,
    *,
    allow_external_on_no_match: bool = False,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    result = _answer_product_information_from_json_impl(
        db,
        question,
        allow_external_on_no_match=allow_external_on_no_match,
        history=history,
    )
    if result is not None:
        result = dict(result)
        result["answer"] = sanitize_user_facing_answer(result.get("answer"))
    return result


def _answer_combined_usage_storage_from_json(
    db: Session,
    question: str,
) -> dict[str, Any]:
    """Answer combined use/storage questions without promoting raw values."""
    fields = ("usage_instructions", "storage_instructions")
    try:
        matches = search_official_product_knowledge(
            question,
            limit=5,
            include_unverified=True,
        )
    except ProductKnowledgeLoadError:
        logger.error("[PRODUCT_KNOWLEDGE] combined usage/storage lookup failed")
        matches = []
    if not matches:
        catalog_product = None
        try:
            candidates = search_products(
                db,
                keyword=_product_subject_keyword(question) or question,
                limit=10,
                sort_by="relevance",
            )
            catalog_product = next(
                (
                    candidate for candidate in candidates
                    if _specific_identity_matches_product(question, candidate)
                ),
                None,
            )
        except Exception as exc:
            logger.info(
                "[PRODUCT_KNOWLEDGE] combined_catalog_lookup_failed error=%s",
                type(exc).__name__,
            )
        if catalog_product:
            try:
                enriched = enrich_products_with_knowledge(db, [catalog_product])
                catalog_product = enriched[0] if enriched else catalog_product
            except Exception as exc:
                logger.info(
                    "[PRODUCT_KNOWLEDGE] combined_catalog_enrichment_failed error=%s",
                    type(exc).__name__,
                )
            product_name = str(catalog_product.get("TenSP") or "Sản phẩm")
            brand = str(catalog_product.get("ThuongHieu") or "").strip()
            display_name = (
                f"{brand} {product_name}".strip()
                if brand and not _normalized(product_name).startswith(_normalized(brand))
                else product_name
            )
            lines = [f"**{display_name}**"]
            for field in fields:
                label = _knowledge_answer_label(field)
                values, conflict = _unverified_product_field_values(catalog_product, field, question)
                if conflict:
                    detail = "Có các mô tả khác nhau: " + "; ".join(
                        str(entry["value"]) for entry in values[:4]
                    )
                    detail += ". Chi tiết có thể khác theo phiên bản."
                elif values:
                    detail = "Thông tin sản phẩm hiện có: " + "; ".join(
                        str(entry["value"]) for entry in values
                    )
                    detail += " (tham khảo)."
                else:
                    detail = _PRODUCT_FACT_GUIDANCE[field]
                lines.append(f"- {label}: {detail}")
            knowledge = catalog_product.get("product_knowledge") or {}
            return {
                "answer": "\n".join(lines),
                "products": [],
                "reference_products": [],
                "intent": "product_information",
                "source": "product_knowledge_unverified",
                "product_id": catalog_product.get("MaSP"),
                "requested_fields": list(fields),
                "verification_status": knowledge.get("status", "unverified"),
                "source_files": knowledge.get("source_files", []),
            }
        return {
            "answer": (
                "Mình chưa nhận diện được đúng phiên bản để hướng dẫn sử dụng và bảo quản chính xác. "
                "Bạn gửi tên đầy đủ hoặc ảnh nhãn, mình sẽ kiểm tra tiếp nhé."
            ),
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_unverified",
            "product_id": None,
            "requested_fields": ["usage_instructions", "storage_instructions"],
            "verification_status": "unverified",
            "source_files": [],
        }
    if len(matches) > 1 and matches[0]["_json_match_score"] - matches[1]["_json_match_score"] < 1:
        names = [str(item.get("TenSP") or "") for item in matches[:3] if item.get("TenSP")]
        return {
            "answer": "Mình thấy vài sản phẩm có thể phù hợp: " + "; ".join(names) + ". Bạn muốn hỏi phiên bản nào?",
            "products": [],
            "intent": "product_information",
            "source": "product_knowledge_json",
            "product_id": None,
        }

    product = matches[0]
    try:
        enriched = enrich_products_with_knowledge(db, [product])
        product = enriched[0] if enriched else product
    except Exception as exc:
        logger.warning(
            "[PRODUCT_KNOWLEDGE] product_id=%s combined enrichment failed error=%s",
            product.get("MaSP"),
            type(exc).__name__,
        )
    knowledge = product.get("product_knowledge") or {}
    display_name = " ".join(filter(None, (
        str(product.get("ThuongHieu") or "").strip(),
        str(product.get("TenSP") or "").strip(),
    )))
    lines = [f"**{display_name or product.get('TenSP') or 'Sản phẩm'}**"]
    citations: list[str] = []
    source_files: set[str] = set()
    has_verified_field = False
    for field in fields:
        entries = _verified_knowledge_entries(question, knowledge, field)
        eligible = [
            entry for _, entry in entries
            if isinstance(entry, dict)
            and entry.get("value") not in (None, "")
            and isinstance(entry.get("source"), dict)
            and bool(entry["source"].get("reference"))
        ]
        advisory_values, advisory_conflict = _unverified_product_field_values(
            product,
            field,
            question,
        )
        label = _knowledge_answer_label(field)
        verified_values = [str(entry["value"]).strip() for entry in eligible]
        all_values: dict[str, str] = {
            _normalized(value): value
            for value in verified_values
        }
        all_values.update({
            _normalized(str(entry["value"])): str(entry["value"])
            for entry in advisory_values
        })
        has_conflict = len(all_values) > 1 or (
            advisory_conflict and bool(advisory_values)
        )
        if has_conflict:
            has_verified_field = has_verified_field or bool(eligible)
            lines.append(
                f"- {label}: Có các mô tả khác nhau: "
                + "; ".join(list(all_values.values())[:4])
                + ". Chi tiết có thể khác theo phiên bản."
            )
        elif eligible:
            has_verified_field = True
            value = "; ".join(verified_values)
            lines.append(f"- {label}: {value}")
            for entry in eligible:
                source = entry["source"]
                if source.get("source_file"):
                    source_files.add(str(source["source_file"]))
                name, reference = source.get("source_name"), source.get("reference")
                if name and reference:
                    citation = f"{name} ({reference})"
                    if citation not in citations:
                        citations.append(citation)
        elif advisory_values:
            details = "; ".join(
                str(entry["value"]) for entry in advisory_values
            )
            lines.append(f"- {label}: {details} (tham khảo).")
        else:
            lines.append(
                f"- {label}: Mình chưa có thông tin cho đúng phiên bản; "
                "hãy xem hướng dẫn trên bao bì."
            )
    if citations:
        lines.append("- Nguồn xác minh: " + "; ".join(citations))
    return {
        "answer": "\n".join(lines),
        "products": [],
        "intent": "product_information",
        "source": "product_knowledge_json" if has_verified_field else "product_knowledge_unverified",
        "source_files": sorted(source_files),
        "product_id": product.get("MaSP"),
        "requested_fields": list(fields),
        "verification_status": knowledge.get("status", "unverified"),
    }


def _build_product_info_answer_from_knowledge(
    question: str,
    products: list[dict[str, Any]],
) -> str | None:
    """Build a direct answer from SQL+knowledge data without calling Gemini.

    Returns a formatted string answer, or None if the data is insufficient
    (which means we should fall back to Gemini).
    """
    if not products:
        return None
    normalized = _normalized(question)
    product = products[0]
    name = str(product.get("TenSP") or "")
    brand = str(product.get("ThuongHieu") or "")
    price = product.get("GiaBan")
    stock = product.get("SoLuongTon")
    knowledge = product.get("product_knowledge") or {}
    verified = knowledge.get("verified_fields") or {}

    def _vget(field: str) -> str | None:
        entry = verified.get(field)
        if isinstance(entry, dict):
            value = entry.get("value")
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    lines: list[str] = []
    display_name = (
        f"{brand} {name}".strip()
        if brand and _normalized(brand) not in {"smartmart", ""}
        else name
    )
    lines.append(f"**{display_name}**")
    if price is not None:
        try:
            lines.append(f"- Giá bán: {_format_money(price)}")
        except Exception:
            pass
    if stock is not None:
        lines.append(
            f"- Tồn kho: {'còn ' + str(stock) + ' sản phẩm' if stock > 0 else 'hết hàng'}"
        )

    # Map question keywords to knowledge fields
    answered_fields: list[str] = []
    if "thanh phan" in normalized:
        val = _vget("ingredients")
        if val:
            lines.append(f"- Thành phần: {val}")
            answered_fields.append("ingredients")
    if any(k in normalized for k in (
        "cong dung", "tac dung", "dung lam gi", "su dung lam gi",
    )):
        val = _vget("uses")
        if val:
            lines.append(f"- Công dụng: {val}")
            answered_fields.append("uses")
    if any(k in normalized for k in ("huong dan su dung", "cach su dung")):
        val = _vget("usage_instructions")
        if val:
            lines.append(f"- Hướng dẫn sử dụng: {val}")
            answered_fields.append("usage_instructions")
    if "bao quan" in normalized:
        val = _vget("storage_instructions")
        if val:
            lines.append(f"- Cách bảo quản: {val}")
            answered_fields.append("storage_instructions")
    if "han su dung" in normalized:
        val = _vget("shelf_life_information")
        if val:
            lines.append(f"- Hạn sử dụng: {val}")
            answered_fields.append("shelf_life_information")
    if _requested_product_knowledge_field(question) == "nutrition":
        nutrition_entries = _verified_knowledge_entries(question, knowledge, "nutrition")
        if nutrition_entries:
            values = [
                f"{_knowledge_answer_label('nutrition', key)}: {entry['value']}"
                for key, entry in nutrition_entries
                if entry.get("value") not in (None, "")
            ]
            if values:
                lines.append("- Thông tin dinh dưỡng: " + "; ".join(values))
                answered_fields.append("nutrition")
    if any(k in normalized for k in ("doi tuong", "danh cho", "phu hop voi")):
        val = _vget("target_users")
        if val:
            lines.append(f"- Đối tượng sử dụng: {val}")
            answered_fields.append("target_users")
    if any(k in normalized for k in ("huong vi", "vi gi", "co cay", "co ngot")):
        val = _vget("flavor")
        if val:
            lines.append(f"- Hương vị: {val}")
            answered_fields.append("flavor")
    requested_field = _requested_product_knowledge_field(question)
    if requested_field in {"packaging", "origin", "detailed_description"} or requested_field.startswith("category_attributes."):
        field_entries = _verified_knowledge_entries(question, knowledge, requested_field)
        values = [
            str(entry["value"]).strip()
            for _, entry in field_entries
            if isinstance(entry, dict) and entry.get("value") not in (None, "")
        ]
        if values:
            lines.append(
                f"- {_knowledge_answer_label(requested_field)}: " + "; ".join(values)
            )
            answered_fields.append(requested_field)

    # Also add description if no attribute fields matched but product was found
    if not answered_fields:
        description = str(product.get("MoTa") or "").strip()
        detail = _vget("detailed_description")
        if detail:
            lines.append(f"- Mô tả: {detail}")
        elif description:
            lines.append(f"- Mô tả: {description}")
        # Return None if we have almost nothing useful — let Gemini handle it
        if len(lines) <= 2:
            return None

    # If a specific attribute was asked but not found in knowledge, let Gemini answer
    _attr_requested = _is_product_attribute_question(normalized)
    if _attr_requested and not answered_fields:
        description = str(product.get("MoTa") or "").strip()
        if description:
            lines.append(f"- Mô tả sản phẩm: {description}")
        else:
            # Cannot answer without knowledge data — fall back to Gemini
            return None

    if len(products) > 1:
        others = [str(p.get("TenSP") or "") for p in products[1:3] if p.get("TenSP")]
        if others:
            lines.append(f"\n*Xem thêm sản phẩm tương tự: {', '.join(others)}*")

    citations: list[tuple[str, str]] = []
    for field in answered_fields:
        entries = _verified_knowledge_entries(
            question,
            knowledge,
            "nutrition" if field == "nutrition" else field,
        )
        for _, entry in entries:
            if not isinstance(entry, dict):
                continue
            source = entry.get("source") or {}
            citation = (source.get("source_name"), source.get("reference"))
            if citation[0] and citation[1] and citation not in citations:
                citations.append(citation)
    if citations:
        lines.append(
            "- Nguồn xác minh: "
            + "; ".join(f"{name} ({reference})" for name, reference in citations)
        )

    return "\n".join(lines)


@track_latency("chat.answer")
def _answer_question_impl(
    db: Session,
    question: str,
    history: list[dict[str, str]] | None = None,
    recent_product_ids: list[int] | None = None,
    recommendation_state: dict[str, Any] | None = None,
    on_text_delta: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Trả về câu trả lời và nguồn sản phẩm để frontend hiển thị minh bạch."""
    intent = _resolve_follow_up(question, history, detect_intent(question, history))
    normalized = _normalized(question)
    if "cach su dung" in normalized and "bao quan" in normalized:
        return _answer_combined_usage_storage_from_json(db, question)
    if _is_verified_product_information_summary(question):
        return _answer_verified_product_information_summary(question)
    knowledge_question = _resolve_product_knowledge_follow_up(question, history)
    requested_knowledge_field = _requested_product_knowledge_field(knowledge_question)
    if requested_knowledge_field and not _is_generic_product_knowledge_question(
        knowledge_question,
        history,
        intent,
        recent_product_ids,
    ):
        # Explicit product-fact questions must go through the source-filtered
        # JSON path before generic advice or Gemini can answer from prior knowledge.
        json_answer = answer_product_information_from_json(
            db,
            knowledge_question,
            allow_external_on_no_match=True,
            history=history,
        )
        if json_answer is not None:
            return json_answer
    specific_variant = bool(re.search(
        r"\b\d+(?:[.,]\d+)?\s*(?:ml|l|lit|g|gram|kg|chai|lon|goi|hop)\b",
        normalized,
    ))
    if not specific_variant and intent.keyword:
        generic_search_terms = {
            "sua", "milk", "san", "pham", "hang", "tim", "kiem",
            "loai", "product", "products", "find", "search",
        }
        specific_variant = len(
            set(_normalized(intent.keyword).split()) - generic_search_terms
        ) >= 2
    explicit_named_product_search = (
        intent.kind == "search"
        and _has_specific_product_identity(normalized)
        and specific_variant
    )
    if explicit_named_product_search:
        try:
            catalog_products = search_products(
                db,
                keyword=intent.keyword,
                category=None,
                limit=1,
                sort_by="relevance",
            )
        except Exception as exc:
            logger.warning("Named product catalog lookup failed: %s", type(exc).__name__)
            catalog_products = []
        catalog_products = [
            product for product in catalog_products
            if _specific_identity_matches_product(question, product)
        ]
        if catalog_products:
            return {
                "answer": _deterministic_answer(intent, catalog_products),
                "products": catalog_products,
                "intent": "search",
                "source": "sql",
            }
        return {
            "answer": "Mình chưa tìm thấy sản phẩm khớp tên và thương hiệu trong catalog SmartMart.",
            "products": [],
            "intent": "search",
            "source": "sql",
            "catalog_lookup_status": "no_match",
        }
    if _is_generic_product_knowledge_question(
        question,
        history,
        intent,
        recent_product_ids,
    ):
        try:
            general_response = answer_with_gemini(
                db,
                question,
                (history or [])[-8:],
                verified_products=None,
                intent="general",
                enable_tools=False,
                general_knowledge_mode=True,
                on_text_delta=on_text_delta,
            )
        except GeminiProviderError as exc:
            logger.warning("Contextual product-group answer failed: %s", exc.kind)
            if exc.partial_response:
                raise
            general_response = None
        if general_response is not None:
            return {
                **general_response,
                "products": [],
                "intent": intent.kind,
                "source": "gemini",
            }
        return {
            "answer": (
                "Thông tin chung có thể khác nhau tùy thương hiệu và công thức. "
                "Hiện AI chưa trả lời được nên mình không đoán thành phần hay định lượng; "
                "bạn có thể thử lại, hoặc gửi tên sản phẩm nếu cần xác minh đúng nhãn."
            ),
            "products": [],
            "intent": intent.kind,
            "source": "gemini_unavailable",
            "retryable": True,
        }
    if intent.kind == "product_information":
        json_answer = answer_product_information_from_json(db, question, history=history)
        if json_answer is not None:
            return json_answer
    if intent.kind == "health_consultation":
        health_context = _health_context_for_turn(question, history)
        if health_context is not None:
            return _answer_health_consultation(db, health_context)
    external_context = _external_products_from_history(history)
    external_follow_up = _external_product_follow_up(question, history, external_context)
    if external_follow_up is not None:
        return external_follow_up
    contextual_storage_follow_up = (
        intent.kind == "food_storage"
        and _is_contextual_storage_follow_up(normalized)
    )
    recommendation_state = recommendation_state or {}
    has_recommended = recommendation_state.get("hasRecommended") is True
    specific_product_lookup = (
        intent.kind in {"price", "availability"}
        and _is_product_information_question(normalized)
        and not _is_broad_product_request(intent)
    )
    specific_product_search = (
        intent.kind == "search"
        and _has_specific_product_identity(normalized)
        and any(phrase in normalized for phrase in (
            "tim san pham", "tim kiem san pham", "find product", "search product",
        ))
    )
    recommended_product_ids = {
        product_id
        for product_id in recommendation_state.get("recommendedProductIds", [])
        if isinstance(product_id, int)
        and not isinstance(product_id, bool)
        and product_id > 0
    }
    allow_additional_products = _is_explicit_additional_request(normalized)
    allow_recommended_duplicates = _is_explicit_comparison(normalized)
    previous_user_intent = None
    previous_user_question = ""
    if contextual_storage_follow_up:
        for item in reversed(history or []):
            if item.get("role") == "user":
                previous_user_question = str(item.get("content") or "")
                previous_user_intent = detect_intent(previous_user_question)
                break
    latest_message_is_catalog_results = bool(
        history
        and history[-1].get("role") == "assistant"
        and "[CATALOG_PRODUCTS_CONTEXT]" in str(history[-1].get("content") or "")
    )
    needs_recent_products = intent.kind in {
        "product_information", "price", "availability", "search", "comparison",
        "attribute", "recommendation", "promotion_search",
    } or contextual_storage_follow_up or (
        intent.kind in {"recipe_instruction", "recipe_suggestion"}
        and bool(history)
        and any(phrase in normalized for phrase in (
            "nau mon gi", "lam mon gi", "che bien mon gi", "mon gi ngon",
            "mon ngon tu", "nguyen lieu vua tim", "nguyen lieu co san",
            "nguyen lieu o tren", "nguyen lieu nay", "nhung nguyen lieu",
            "cac nguyen lieu", "ingredients above", "these ingredients",
            "those ingredients",
        ))
    ) or (
        is_recipe_question(question, history)
        and _cooking_request_mode(question, history) == "follow_up"
    ) or (
        intent.kind in {"recipe_instruction", "recipe_suggestion"}
        and latest_message_is_catalog_results
    )
    try:
        recent_products = (
            get_products_by_ids(db, recent_product_ids or [])
            if recent_product_ids and needs_recent_products
            else []
        )
    except Exception as exc:
        logger.warning(
            "Recent product lookup failed; continuing the current assistant request: %s",
            type(exc).__name__,
        )
        recent_products = []
    if (
        contextual_storage_follow_up
        and recent_products
        and previous_user_intent
        and previous_user_intent.kind in {
            "search", "availability", "price", "product_information", "attribute",
        }
    ):
        intent = replace(
            intent,
            kind="product_information",
            keyword=previous_user_intent.keyword,
            category=previous_user_intent.category,
        )
    elif (
        contextual_storage_follow_up
        and previous_user_intent
        and previous_user_intent.kind in {
            "search", "availability", "price", "product_information", "attribute",
        }
        and (previous_user_intent.category or previous_user_intent.kind != "search")
    ):
        return {
            "answer": "Bạn đang hỏi cách bảo quản sản phẩm nào? Hãy cho mình biết tên sản phẩm để mình kiểm tra đúng thông tin nhé.",
            "products": [],
            "intent": "clarification",
            "source": "sql",
        }
    if is_recipe_question(question, history):
        explicit_product_request = any(
            term in normalized
            for term in (
                "san pham",
                "ma san pham",
                "ma sp",
                "gia ban",
                "ton kho",
                "con hang",
                "co ban khong",
                "co hang khong",
                "thuong hieu",
                "mua san pham",
                "tim san pham",
            )
        ) or bool(re.search(r"\b(?:gia|bao nhieu)\b", normalized))
        if intent.kind in {"product_information", "promotion_search", "food_storage", "nutrition_advice"}:
            pass
        elif intent.kind in {"budget", "comparison", "price", "availability", "recommendation", "search"} and (
            explicit_product_request
        ):
            pass
        else:
            recipe_response = build_recipe_consultation(
                db,
                question,
                recent_products,
                history,
            )
            if "va nau" in normalized or "va nau duoc" in normalized:
                try:
                    catalog_matches = search_products(
                        db,
                        keyword=extract_recipe_product_query(question),
                        category=intent.category,
                        in_stock_only=True,
                        limit=3,
                        sort_by="relevance",
                    )
                except Exception as exc:
                    logger.warning(
                        "Recipe ingredient availability lookup failed: %s",
                        type(exc).__name__,
                    )
                    catalog_matches = []
                availability = (
                    "Mình tìm thấy trong cửa hàng: "
                    + ", ".join(str(product.get("TenSP")) for product in catalog_matches)
                    + ".\n\n"
                    if catalog_matches else
                    "Mình chưa tìm thấy nguyên liệu đó còn hàng trong catalog hiện tại.\n\n"
                )
                recipe_response = {**recipe_response, "answer": availability + str(recipe_response.get("answer", ""))}
                recipe_response["products"] = catalog_matches or recipe_response.get("products", [])
            if has_recommended:
                recipe_response = {**recipe_response, "products": []}
            if not recipe_response.get("recipe_suggestions_only"):
                try:
                    recipe_response = _recipe_shopping_response(
                        db,
                        recipe_response,
                        intent.additional_intents,
                    )
                except Exception as exc:
                    logger.warning(
                        "Recipe ingredient catalog matching failed; returning generated recipes: %s",
                        type(exc).__name__,
                    )
                    recipe_response = dict(recipe_response)
                    known_ingredients: set[str] = set()
                    missing_ingredients: list[str] = []
                    for recipe in recipe_response.get("recipes", []):
                        if not isinstance(recipe, dict):
                            continue
                        for ingredient in recipe.get("Ingredients") or []:
                            if not isinstance(ingredient, dict):
                                continue
                            name = str(ingredient.get("IngredientName") or "").strip()
                            if not name:
                                continue
                            if ingredient.get("ProductID") and ingredient.get("StoreProductName"):
                                known_ingredients.add(name.casefold())
                            elif name.casefold() not in {item.casefold() for item in missing_ingredients}:
                                missing_ingredients.append(name)
                    recipe_response["reference_products"] = [
                        {"name": name, "brand": None, "kind": "recipe_ingredient"}
                        for name in missing_ingredients[:4]
                    ]
                    recipe_response["shoppingCoverage"] = {
                        "matched": len(known_ingredients),
                        "total": len(known_ingredients) + len(missing_ingredients),
                        "missing": missing_ingredients[:20],
                        "catalogLookupAvailable": False,
                    }
                    recipe_response["answer"] = (
                        "Ch\u01b0a th\u1ec3 x\u00e1c minh catalog nguy\u00ean li\u1ec7u trong l\u01b0\u1ee3t n\u00e0y; "
                        "c\u00e1c c\u00f4ng th\u1ee9c v\u1eabn \u0111\u01b0\u1ee3c hi\u1ec3n th\u1ecb, c\u00f2n tr\u1ea1ng th\u00e1i kinh doanh c\u1ee7a nguy\u00ean li\u1ec7u ch\u01b0a \u0111\u01b0\u1ee3c x\u00e1c nh\u1eadn.\n\n"
                        + str(recipe_response.get("answer") or "")
                    )
            if has_recommended:
                recipe_response = {**recipe_response, "products": []}
            return recipe_response

    if intent.kind in {"food_taste", "food_knowledge", "food_storage", "food_selection"}:
        prior_intent = previous_user_intent
        prior_food_context = bool(
            contextual_storage_follow_up
            and prior_intent
            and (
                prior_intent.kind in {
                    "food_taste", "food_knowledge", "food_storage", "food_selection",
                    "recipe_instruction", "recipe_suggestion",
                }
                or is_recipe_question(previous_user_question)
            )
        )
        food_history = (history or [])[-4:] if prior_food_context else None
        try:
            food_response = answer_with_gemini(
                db,
                question,
                food_history,
                verified_products=None,
                intent="general",
                food_knowledge_kind=intent.kind,
                on_text_delta=on_text_delta,
            )
        except GeminiProviderError as exc:
            logger.warning("Food knowledge Gemini request failed: %s", exc)
            if exc.partial_response:
                raise
            food_response = None
        if food_response is not None:
            return {
                **food_response,
                "products": [],
                "intent": intent.kind,
                "source": "gemini",
            }
        return {
            "answer": (
                "Mình chưa thể trả lời câu hỏi kiến thức thực phẩm lúc này. "
                "Bạn thử lại sau nhé."
            ),
            "products": [],
            "intent": intent.kind,
            "source": "gemini_unavailable",
        }

    if (
        intent.kind == "product_information"
        and (
            _is_product_reference_question(normalized)
            or _requires_product_identification(normalized)
        )
        and not _has_specific_product_identity(normalized)
        and not recent_products
    ):
        return {
            "answer": "Bạn đang nhắc đến sản phẩm nào? Hãy cho mình biết tên sản phẩm hoặc chọn sản phẩm trong tin nhắn trước nhé.",
            "products": [],
            "intent": "clarification",
            "source": "sql",
        }

    domain = _infer_question_domain(question)
    if (
        domain == "general"
        and intent.kind not in {
            "recipe_instruction", "recipe_suggestion", "ingredient_lookup",
            "meal_planning", "ingredient_substitution",
        }
        and not recent_products
    ):
        try:
            general_response = answer_with_gemini(
                db,
                question,
                history,
                verified_products=None,
                intent="general",
                food_knowledge_kind=(
                    intent.kind
                    if intent.kind in {
                        "nutrition_advice", "food_storage", "food_knowledge",
                        "food_selection", "food_taste",
                    }
                    else None
                ),
                on_text_delta=on_text_delta,
                enable_tools=True,
            )
            if general_response is not None:
                if (
                    general_response.get("intent") == "shopping"
                    and not general_response.get("products")
                    and settings.product_web_search_enabled
                ):
                    # Gemini selected catalog lookup semantically; if it found no
                    # catalog records, use the existing verified external-product flow.
                    external = _reference_search_answer(question, limit=5)
                    if not external.get("reference_products"):
                        return _gemini_product_advice_fallback(
                            db,
                            question,
                            history,
                            reference_status=str(external.get("reference_search_status") or "unverified"),
                            search_note=str(external.get("answer") or ""),
                        )
                    return external
                if general_response.get("intent") == "shopping" and general_response.get("products"):
                    catalog_products = list(general_response["products"])[:5]
                    references, reference_status = _supplement_product_reference_cards(
                        question,
                        catalog_products,
                    ) if len(catalog_products) < 5 else ([], "not_needed")
                    return {
                        **general_response,
                        "products": catalog_products,
                        "reference_products": references,
                        "reference_search_status": reference_status,
                        "intent": "shopping",
                        "source": "gemini",
                    }
                return {
                    **general_response,
                    "intent": general_response.get("intent") or "general",
                    "source": "gemini",
                }
        except GeminiProviderError as exc:
            logger.warning("General Gemini fallback failed: %s", str(exc))
            if exc.partial_response:
                raise
        except Exception as exc:
            logger.warning("General Gemini request failed: %s", type(exc).__name__)
        if not gemini_api_manager.is_configured():
            return {
                "answer": (
                    "Trợ lý kiến thức chung chưa được cấu hình Gemini. "
                    "Quản trị viên cần thiết lập GEMINI_API_KEY trong backend/.env "
                    "và khởi động lại backend."
                ),
                "products": [],
                "intent": "general",
                "source": "sql",
            }
        return {
            "answer": (
                "Tôi có thể hỗ trợ nhiều chủ đề khác nhau như lập trình, học tập, toán học, khoa học, "
                "và tư vấn sản phẩm. Hiện mô hình Gemini đang không khả dụng cho câu hỏi chung, "
                "vui lòng thử lại sau hoặc đặt câu hỏi liên quan đến sản phẩm trong cửa hàng."
            ),
            "products": [],
            "intent": "general",
            "source": "gemini_unavailable",
        }

    if intent.kind == "attribute" and intent.keyword:
        products = search_products(
            db,
            keyword=intent.keyword,
            limit=20,
            sort_by="relevance",
        )
        query_terms = set(intent.keyword.split())
        category_aliases = CATEGORY_ALIASES.get(
            intent.category,
            (intent.category,) if intent.category else (),
        )
        products = [
            product
            for product in products
            if query_terms.issubset(
                set(_normalized(str(product.get("TenSP") or "")).split())
            )
            and (
                not category_aliases
                or any(
                    _contains_category_alias(
                        _normalized(str(product.get("DanhMuc") or "")),
                        _normalized(alias),
                    )
                    for alias in category_aliases
                )
            )
        ]
        products = products[:3]
        products = enrich_products_with_knowledge(db, products)
        taste_response = _taste_answer(products)
        taste_response = {**taste_response, "products": []}
        return taste_response
    if (
        recent_products
        and intent.kind == "availability"
        and (_references_recent_product(question) or not _extract_keyword(question))
    ):
        recent_products = _select_recent_products(question, recent_products)
        if recent_products:
            return {
                "answer": "Tồn kho hiện tại của các sản phẩm vừa gợi ý:\n" + "\n".join(
                    f"- {item['TenSP']}: "
                    f"{'còn ' + str(item['SoLuongTon']) + ' ' + str(item['DonViTinh'] or 'sản phẩm') if item['SoLuongTon'] > 0 else 'đã hết hàng'}."
                    for item in recent_products
                ),
                "products": [] if has_recommended else recent_products,
                "intent": "availability",
                "source": "sql",
            }
    if (
        recent_products
        and intent.kind == "price"
        and _references_recent_product(question)
    ):
        selected_products = _select_recent_products(question, recent_products)
        if not selected_products:
            return {
                "answer": "Tôi không thấy sản phẩm đó trong danh sách vừa gợi ý.",
                "products": [] if has_recommended else selected_products,
                "intent": "price",
                "source": "sql",
            }
        return {
            "answer": "Giá hiện tại của sản phẩm vừa nhắc đến:\n"
            + "\n".join(
                f"- {item['TenSP']}: {_format_money(item['GiaBan'])}; "
                f"{'còn hàng' if item['SoLuongTon'] > 0 else 'hết hàng'}."
                for item in selected_products
            ),
            "products": [] if has_recommended else selected_products,
            "intent": "price",
            "source": "sql",
        }
    if recent_products and any(
        phrase in normalized for phrase in ("re hon", "gia re hon", "re nhat", "thap nhat")
    ):
        cheapest_price = min(Decimal(str(item["GiaBan"])) for item in recent_products)
        categories = {item.get("DanhMuc") for item in recent_products}
        category_filter = next(iter(categories)) if len(categories) == 1 else intent.category
        cheaper_products = search_products(
            db,
            category=category_filter,
            max_price=cheapest_price - Decimal("0.01"),
            in_stock_only=True,
            limit=3,
            sort_by="price",
        )
        if has_recommended:
            cheaper_products = [
                product
                for product in cheaper_products
                if product.get("MaSP") not in recommended_product_ids
            ][:5]
        if not cheaper_products:
            reference_names = " ".join(
                str(product.get("TenSP") or "") for product in recent_products[:3]
            )
            external = _reference_search_answer(
                f"{_prior_product_search_query(history)} {reference_names} {question}",
                max_price=cheapest_price,
            )
            external["intent"] = "recommendation"
            return external
        return {
            "answer": (
                "Các lựa chọn còn hàng có giá thấp hơn sản phẩm vừa xem:\n"
                + "\n".join(
                    f"- {item['TenSP']}: {_format_money(item['GiaBan'])}."
                    for item in cheaper_products
                )
                if cheaper_products
                else "Tôi chưa tìm thấy lựa chọn cùng danh mục có giá thấp hơn trong kho hiện tại."
            ),
            "products": cheaper_products,
            "intent": "recommendation",
            "source": "sql",
        }

    if intent.kind == "greeting":
        return {
            "answer": _deterministic_answer(intent, []),
            "products": [],
            "intent": intent.kind,
            "source": "sql",
        }

    if intent.kind == "promotion_search":
        return {
            "answer": "Hiện catalog SmartMart chưa có dữ liệu chương trình khuyến mãi để xác nhận sản phẩm đang giảm giá.",
            "products": [],
            "intent": intent.kind,
            "source": "sql",
        }

    is_count_question = (
        "bao nhieu" in normalized
        and any(term in normalized for term in ("san pham", "hang", "ton kho"))
    )
    if is_count_question and not any(
        term in normalized for term in ("loai nao", "san pham nao", "nhung san pham")
    ):
        statistics = get_product_statistics(db, intent.category)
        return {
            "answer": _statistics_answer(question, statistics),
            "products": [],
            "intent": "statistics",
            "statistics": statistics,
            "source": "sql",
        }

    if "sap het" in normalized or "sắp hết" in question:
        products = get_low_stock_products(db, category=intent.category)
        fallback = (
            "Sản phẩm sắp hết hàng (tồn kho từ 1 đến 5):\n"
            + "\n".join(
                f"- {item['TenSP']}: còn {item['SoLuongTon']}."
                for item in products
            )
            if products
            else "Không có sản phẩm nào đang ở ngưỡng tồn kho từ 1 đến 5."
        )
        return {
            "answer": fallback,
            "products": products,
            "intent": "low_stock",
            "source": "sql",
            "threshold": 5,
        }

    if has_recommended and not allow_additional_products and (
        intent.kind in {"recommendation", "budget"}
        or (intent.kind == "search" and _is_broad_product_request(intent))
    ):
        return {
            "answer": (
                "Mình đã gợi ý sản phẩm phù hợp nhất trong cuộc trò chuyện này; "
                "mình sẽ không tự động liệt kê thêm sản phẩm."
            ),
            "products": [],
            "intent": intent.kind,
            "source": "sql",
        }

    if intent.kind in {"search", "availability", "price", "recommendation"}:
        if not intent.keyword and not intent.category and not any(
            phrase in normalized
            for phrase in ("san pham nao", "nhung san pham", "loai nao", "co gi", "hang nao")
        ):
            return {
                "answer": "Bạn muốn tìm hoặc kiểm tra giá/tồn kho sản phẩm nào? Hãy cho mình biết tên hoặc nhóm sản phẩm nhé.",
                "products": [],
                "intent": "clarification",
                "source": "sql",
            }
        result_limit = (
            1
            if specific_product_lookup or specific_product_search
            else 10 if allow_additional_products
            else 10 if (intent.kind == "search" and _is_broad_product_request(intent))
            else 5 if intent.kind in {"search", "recommendation"}
            else 3
        )
        result_sort = (
            "relevance"
            if intent.keyword
            and (
                intent.kind in {"search", "recommendation", "availability"}
                or specific_product_lookup
            )
            else intent.sort_by
        )
        catalog_lookup_status = "ok"
        try:
            products = search_products(
                db,
                keyword=intent.keyword,
                category=intent.category,
                max_price=intent.max_price,
                min_price=intent.min_price,
                in_stock_only=intent.in_stock_only and intent.kind != "availability",
                limit=result_limit,
                sort_by=result_sort,
                descending=intent.descending,
            )
            if not products and intent.keyword:
                products = search_products_by_verified_knowledge(
                    db,
                    intent.keyword,
                    limit=result_limit,
                )
        except Exception as exc:
            logger.warning("Catalog search failed; continuing without product records: %s", type(exc).__name__)
            products = []
            catalog_lookup_status = "unavailable"
        products = products[:result_limit]
        if intent.kind == "recommendation":
            products = [
                product for product in products
                if _product_advice_constraints_match(product, question, catalog_item=True)
            ]
        if has_recommended and not allow_recommended_duplicates:
            products = [
                product
                for product in products
                if product.get("MaSP") not in recommended_product_ids
            ][:3]
        if products:
            references: list[dict[str, Any]] = []
            reference_status = "not_needed"
            if intent.kind in {"search", "recommendation"} and len(products) < 5:
                references, reference_status = _supplement_product_reference_cards(
                    question,
                    products,
                )
            answer = _deterministic_answer(intent, products)
            if references:
                answer += " Các thẻ tham khảo Internet được ghi nguồn riêng và không phải hàng trong catalog SmartMart."
            elif reference_status not in {"not_needed", "no_results", "unverified", "ok", "verified"}:
                answer += " Chưa thể xác minh thêm lựa chọn từ Internet trong lần tra cứu này."
            return {
                "answer": answer,
                "products": products,
                "reference_products": references,
                "reference_search_status": reference_status,
                "catalog_lookup_status": catalog_lookup_status,
                "intent": intent.kind,
                "source": "sql",
            }
        external = _reference_search_answer(
            question,
            max_price=intent.max_price if intent.kind == "budget" else None,
        )
        external["intent"] = intent.kind
        if not external.get("reference_products"):
            search_note = str(external.get("answer") or "")
            if catalog_lookup_status == "unavailable":
                search_note = "Hiện mình chưa thể tra cứu mã hàng, giá hoặc tồn kho trong cửa hàng. " + search_note
            fallback = _gemini_product_advice_fallback(
                db,
                question,
                history,
                reference_status=str(external.get("reference_search_status") or "unverified"),
                search_note=search_note,
            )
            fallback["intent"] = intent.kind
            fallback["catalog_lookup_status"] = catalog_lookup_status
            return fallback
        return external

    gemini_unavailable = False
    verified_products = recent_products or None
    product_catalog_status = "ok"
    if intent.kind in {"product_information", "nutrition_advice", "food_storage"}:
        if contextual_storage_follow_up and recent_products:
            verified_products = _select_recent_products(question, recent_products)
        elif (
            _requires_product_identification(normalized)
            and recent_products
            and not _has_specific_product_identity(normalized)
        ):
            verified_products = _select_recent_products(question, recent_products)
        elif (
            _is_product_reference_question(normalized)
            and recent_products
            and not _has_specific_product_identity(normalized)
        ):
            verified_products = _select_recent_products(question, recent_products)
        else:
            try:
                verified_products = search_products(
                    db,
                    keyword=intent.keyword,
                    category=intent.category,
                    limit=5,
                    sort_by="relevance",
                ) or None
                if not verified_products and intent.keyword:
                    verified_products = search_products_by_verified_knowledge(
                        db,
                        intent.keyword,
                        limit=5,
                    ) or None
            except Exception as exc:
                logger.warning("Product fact catalog lookup failed: %s", type(exc).__name__)
                verified_products = None
                product_catalog_status = "unavailable"
            if verified_products and _has_specific_product_identity(normalized):
                verified_products = [
                    product for product in verified_products
                    if _specific_identity_matches_product(question, product)
                ] or None
            products_needing_knowledge = [
                product for product in verified_products or []
                if not isinstance(product.get("product_knowledge"), dict)
            ]
            if products_needing_knowledge:
                try:
                    enriched_products = enrich_products_with_knowledge(
                        db,
                        products_needing_knowledge,
                    ) or None
                    enriched_by_id = {
                        product.get("MaSP"): product
                        for product in enriched_products or []
                        if isinstance(product, dict)
                    }
                    verified_products = [
                        (
                            enriched_by_id.get(product.get("MaSP"), product)
                            if not isinstance(product.get("product_knowledge"), dict)
                            else product
                        )
                        for product in verified_products or []
                    ] or None
                except Exception as exc:
                    logger.warning(
                        "[PRODUCT_KNOWLEDGE] product_id=%s enrichment_before_field_check_failed error=%s",
                        verified_products[0].get("MaSP") if verified_products else "unknown",
                        type(exc).__name__,
                    )
        if _has_specific_product_identity(normalized) and not verified_products:
            external = _reference_search_answer(question)
            if product_catalog_status == "unavailable":
                external["answer"] = "Hiện mình chưa thể tra cứu dữ liệu sản phẩm trong cửa hàng. " + str(external.get("answer") or "")
            return _answer_after_unverified_product_search(
                db, question, history, external, intent="product_information",
            )
        if not verified_products and (intent.keyword or intent.category):
            external = _reference_search_answer(question)
            if product_catalog_status == "unavailable":
                external["answer"] = "Hiện mình chưa thể tra cứu dữ liệu sản phẩm trong cửa hàng. " + str(external.get("answer") or "")
            return _answer_after_unverified_product_search(
                db, question, history, external, intent="product_information",
            )
        if verified_products and _missing_verified_product_fact(question, verified_products):
            product = verified_products[0]
            product_name = " ".join(filter(None, (
                str(product.get("ThuongHieu") or "").strip(),
                str(product.get("TenSP") or "").strip(),
                question,
            )))
            external = _reference_search_answer(product_name, catalog_product_exists=True)
            external["intent"] = "product_information"
            product_brand = str(product.get("ThuongHieu") or "").strip()
            expected_identity = (
                f"{product_brand} {product.get('TenSP') or ''}"
                if _normalized(product_brand) not in {"", "smartmart"}
                else str(product.get("TenSP") or "")
            )
            external["reference_products"] = [
                item for item in external.get("reference_products", [])
                if _same_external_product(
                    expected_identity,
                    f"{item.get('brand') or ''} {item.get('name') or ''}",
                )
            ]
            if not external.get("reference_products"):
                external["answer"] = (
                    "Mặt hàng có trong SmartMart, nhưng mình chưa tìm thấy thông tin phù hợp về "
                    "phiên bản và trường bạn hỏi."
                )
                external["reference_search_status"] = "unverified"
            return _answer_after_unverified_product_search(
                db, question, history, external, intent="product_information",
            )
    # Fast-path: for product_information intent, if we found the product in SQL
    # AND the product has enriched knowledge data, answer directly without Gemini.
    # This eliminates the main source of timeout for simple product queries.
    if (
        intent.kind == "product_information"
        and verified_products
        and not _missing_verified_product_fact(question, verified_products)
    ):
        try:
            enriched = enrich_products_with_knowledge(db, verified_products[:3])
            fast_answer = _build_product_info_answer_from_knowledge(question, enriched)
        except Exception as exc:
            logger.debug("Fast-path SQL enrichment failed; falling back to Gemini: %s", type(exc).__name__)
            fast_answer = None
        if fast_answer:
            logger.info(
                "Fast-path SQL answer for product_information (bypassed Gemini): "
                "keyword=%s products=%d",
                intent.keyword,
                len(enriched),
            )
            return {
                "answer": fast_answer,
                "products": [],
                "intent": "product_information",
                "source": "sql",
            }

    try:
        gemini_response = answer_with_gemini(
            db,
            question,
            history,
            verified_products=verified_products,
            intent=intent.kind,
            has_recommended=has_recommended,
            recommended_product_ids=sorted(recommended_product_ids),
            allow_additional_products=allow_additional_products,
            allow_recommended_duplicates=allow_recommended_duplicates,
        )
        if gemini_response is not None:
            gemini_response = dict(gemini_response)
            if intent.kind == "product_information" or intent.kind == "food_storage":
                gemini_response["products"] = []
            elif has_recommended and not allow_recommended_duplicates:
                gemini_response["products"] = [
                    product
                    for product in gemini_response.get("products", [])
                    if product.get("MaSP") not in recommended_product_ids
                ][:3]
            if not gemini_response.get("products") and intent.kind in {
                "recommendation", "budget", "comparison",
            }:
                catalog_products = search_products(
                    db,
                    keyword=intent.keyword,
                    category=intent.category,
                    max_price=intent.max_price,
                    min_price=intent.min_price,
                    in_stock_only=intent.in_stock_only and intent.kind != "availability",
                    limit=10 if allow_additional_products else 3,
                    sort_by="relevance" if intent.keyword else intent.sort_by,
                    descending=intent.descending,
                )
                if has_recommended and not allow_recommended_duplicates:
                    catalog_products = [
                        product for product in catalog_products
                        if product.get("MaSP") not in recommended_product_ids
                    ]
                if catalog_products:
                    return {
                        "answer": _deterministic_answer(intent, catalog_products[:3]),
                        "products": catalog_products[:3],
                        "intent": intent.kind,
                        "source": "sql",
                    }
                external = _reference_search_answer(
                    question,
                    max_price=intent.max_price if intent.kind == "budget" else None,
                )
                external["intent"] = intent.kind
                return external
            gemini_response.setdefault("intent", intent.kind)
            gemini_response.setdefault("source", "gemini")
            return gemini_response
    except GeminiProviderError as exc:
        logger.warning("Gemini request failed: %s", str(exc))
        gemini_unavailable = True
    except Exception as exc:
        logger.warning("Gemini request failed: %s", type(exc).__name__)
        gemini_unavailable = True

    if intent.kind in {
        "product_information", "food_storage", "nutrition_advice"
    }:
        detail = (
            "Gemini hiện không khả dụng. "
            if gemini_unavailable
            else ""
        )
        return {
            "answer": (
                detail
                + "Mình chưa có đủ thông tin để trả lời chính xác câu hỏi này."
            ),
            "products": [],
            "intent": intent.kind,
            "source": "gemini_unavailable" if gemini_unavailable else "sql",
        }

    result_sort = (
        "relevance"
        if intent.keyword
        and (
            intent.kind in {"search", "recommendation", "availability"}
            or specific_product_lookup
        )
        else intent.sort_by
    )
    products = search_products(
        db,
        keyword=intent.keyword,
        category=intent.category,
        max_price=intent.max_price,
        min_price=intent.min_price,
        in_stock_only=intent.in_stock_only and intent.kind != "availability",
        limit=1 if specific_product_lookup else 10 if allow_additional_products else 3,
        sort_by=result_sort,
        descending=intent.descending,
    )
    if not products and intent.keyword:
        products = search_products_by_verified_knowledge(
            db,
            intent.keyword,
            limit=10 if allow_additional_products else 3,
        )
    products = products[
        :1 if specific_product_lookup else 10 if allow_additional_products else 3
    ]
    if has_recommended and not allow_recommended_duplicates:
        products = [
            product
            for product in products
            if product.get("MaSP") not in recommended_product_ids
        ][:3]
    if not products and intent.kind in {"recommendation", "budget", "comparison"}:
        external = _reference_search_answer(
            question,
            max_price=intent.max_price if intent.kind == "budget" else None,
        )
        external["intent"] = intent.kind
        return external
    fallback = _deterministic_answer(intent, products)
    if gemini_unavailable:
        fallback += "\n\n(Lưu ý: Gemini hiện không khả dụng; câu trả lời dựa trên truy vấn SQL.)"
    return {"answer": fallback, "products": products, "intent": intent.kind, "source": "sql"}


def answer_question(
    db: Session,
    question: str,
    history: list[dict[str, str]] | None = None,
    recent_product_ids: list[int] | None = None,
    recommendation_state: dict[str, Any] | None = None,
    on_text_delta: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    result = _answer_question_impl(
        db,
        question,
        history=history,
        recent_product_ids=recent_product_ids,
        recommendation_state=recommendation_state,
        on_text_delta=None,
    )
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
    if on_text_delta and result["answer"]:
        on_text_delta(result["answer"])
    return result
