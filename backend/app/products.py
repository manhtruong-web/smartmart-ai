"""Các truy vấn sản phẩm dùng tham số hóa, tránh ghép chuỗi SQL."""

from decimal import Decimal
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any
import logging
import math
import re
import unicodedata

from sqlalchemy import text
from sqlalchemy.orm import Session

from .performance import track_latency

logger = logging.getLogger(__name__)

SEARCH_ALIASES = {
    "sua": ("sua", "milk"),
    "milk": ("milk", "sua"),
    "tao": ("tao", "apple"),
    "apple": ("apple", "tao"),
    "chuoi": ("chuoi", "banana"),
    "banana": ("banana", "chuoi"),
    "cam": ("cam", "orange"),
    "orange": ("orange", "cam"),
    "dua": ("dua", "cucumber", "melon"),
    "cucumber": ("cucumber", "dua chuot"),
    "ca chua": ("ca chua", "tomato"),
    "tomato": ("tomato", "ca chua"),
    "khoai tay": ("khoai tay", "potato"),
    "potato": ("potato", "khoai tay"),
    "ca rot": ("ca rot", "carrot"),
    "carrot": ("carrot", "ca rot"),
    "bo": ("bo", "avocado"),
    "avocado": ("avocado", "bo"),
    "nam": ("nam", "mushroom"),
    "mushroom": ("mushroom", "nam"),
    "nuoc ep": ("nuoc ep", "juice"),
    "juice": ("juice", "nuoc ep"),
    "ga": ("ga", "chicken"),
    "chicken": ("chicken", "ga"),
    "heo": ("heo", "lon", "pork"),
    "lon": ("lon", "heo", "pork"),
    "pork": ("pork", "heo", "lon"),
}

MAX_SEARCH_CANDIDATES = 5000

SEARCH_STOP_WORDS = {
    "cac", "cho", "co", "cua", "gi", "giup", "hay", "khong", "la", "loai", "nao",
    "nhe", "nhung", "san", "pham", "toi", "tim", "tu", "va", "voi", "muon",
    "mua", "nen", "hang", "gia", "hon", "re", "can", "xin", "vui", "long",
    "tai", "ton",
    # Vietnamese classifiers add grammatical context, not product identity.
    "qua", "cu", "con", "mieng",
}

SEARCH_PHRASE_ALIASES = {
    "nuoc ngot": (
        "nuoc ngot", "nuoc co gas", "soft drink", "soft drinks",
        "coca cola", "cocacola", "pepsi", "7up", "sprite", "sting",
        "mirinda", "fanta", "red bull", "redbull",
    ),
    "nuoc giai khat": ("nuoc giai khat", "do uong", "nuoc ep", "nuoc uong"),
    "banh an sang": ("banh mi sandwich", "ngu coc", "yen mach"),
}

CATEGORY_ALIASES = {
    "fruit": ("fruit", "trai cay", "hoa qua"),
    "vegetable": ("vegetable", "rau cu", "rau", "vegetables"),
    "meat": ("meat", "thit"),
    "fish": ("fish", "ca", "hai san"),
    "juice": ("juice", "nuoc ep", "do uong", "nuoc uong"),
    "candy": ("candy", "banh keo", "banh", "keo"),
    "milk": ("milk", "sua", "dairy"),
}


@lru_cache(maxsize=16384)
def _normalize_search_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value.casefold())
    without_marks = "".join(
        character for character in decomposed if unicodedata.category(character) != "Mn"
    )
    normalized = without_marks.replace("đ", "d")
    return re.sub(r"[^a-z0-9]+", " ", normalized).strip()


def _search_tokens(value: str) -> list[str]:
    normalized = _normalize_search_text(value)
    preserve_sugar_negation = (
        "khong duong" in normalized or "khong co duong" in normalized
    )
    return [
        token
        for token in normalized.split()
        if token not in SEARCH_STOP_WORDS
        or (token == "khong" and preserve_sugar_negation)
    ]


@lru_cache(maxsize=16384)
def _product_field_tokens(value: str) -> frozenset[str]:
    return frozenset(value.split())


def search_cache_status() -> dict[str, int | float]:
    info = _normalize_search_text.cache_info()
    lookups = info.hits + info.misses
    return {
        "hits": info.hits,
        "misses": info.misses,
        "entries": info.currsize,
        "hit_rate": round(info.hits / lookups, 4) if lookups else 0.0,
    }


def _term_match_score(term: str, field_tokens: set[str] | frozenset[str]) -> float:
    if term in field_tokens:
        return 1.0
    if any(alias in field_tokens for alias in SEARCH_ALIASES.get(term, ())):
        return 0.9
    if len(term) < 3:
        return 0.0

    best = 0.0
    for candidate in field_tokens:
        if len(candidate) >= 3 and (
            candidate.startswith(term) or term.startswith(candidate)
        ):
            best = max(best, 0.82)
            continue
        if len(term) >= 4 and len(candidate) >= 4 and abs(len(term) - len(candidate)) <= 2:
            similarity = SequenceMatcher(None, term, candidate, autojunk=False).ratio()
            threshold = 0.75 if min(len(term), len(candidate)) <= 5 else 0.8
            if similarity >= threshold:
                best = max(best, similarity)
    return best


def _product_relevance(product: dict[str, Any], keyword: str) -> tuple[float, int, int]:
    normalized_query = _normalize_search_text(keyword)
    terms = _search_tokens(keyword)
    if not terms:
        return 0.0, 0, 0

    product_name = _normalize_search_text(str(product.get("TenSP") or ""))
    product_category = _normalize_search_text(str(product.get("DanhMuc") or ""))
    query_terms = set(terms)

    # "Gà" denotes chicken meat unless the user explicitly asks for eggs.
    # Avoid matching the shared species word in "trứng gà".
    if "ga" in query_terms and "trung" not in query_terms and "trung" in product_name.split():
        return 0.0, 0, len(terms)

    # A generic milk query should return dairy products, not bakery items or
    # drinks that merely contain milk in their name.
    if query_terms <= {"sua", "milk"} and product_category:
        dairy_category = (
            product_category.startswith("sua va che pham")
            or "dairy" in product_category.split()
        )
        if not dairy_category:
            return 0.0, 0, len(terms)

    if len(terms) == 1 and terms[0] in {"sua", "milk"}:
        product_name_tokens = set(product_name.split())
        if not product_name_tokens.intersection({"sua", "milk"}):
            return 0.0, 0, len(terms)

    fields = (
        (12.0, _normalize_search_text(str(product.get("TenSP") or ""))),
        (10.0, _normalize_search_text(str(product.get("ThuongHieu") or ""))),
        (6.0, _normalize_search_text(str(product.get("DanhMuc") or ""))),
        (3.0, _normalize_search_text(str(product.get("MoTa") or ""))),
    )
    is_sugar_negation = (
        "khong duong" in normalized_query or "khong co duong" in normalized_query
    )
    if is_sugar_negation:
        field_text = [value for _, value in fields]
        explicitly_sweetened = any("co duong" in value for value in field_text)
        explicitly_sugar_free = any(
            phrase in value
            for value in field_text
            for phrase in ("khong duong", "khong co duong")
        )
        if not explicitly_sugar_free or explicitly_sweetened:
            return 0.0, 0, len(terms)

    product_id = str(product.get("MaSP") or "")
    if product_id in terms:
        return 1000.0, 1, 1

    aliases = SEARCH_PHRASE_ALIASES.get(" ".join(terms), ())
    if aliases:
        alias_score = max(
            (weight * 4.0 for weight, value in fields for alias in aliases if alias in value),
            default=0.0,
        )
        if alias_score:
            return alias_score, len(terms), len(terms)

    field_tokens = [(weight, _product_field_tokens(value)) for weight, value in fields]
    score = 0.0
    matched_terms = 0
    for term in terms:
        best_match = max(
            (
                weight * _term_match_score(term, tokens)
                for weight, tokens in field_tokens
            ),
            default=0.0,
        )
        if best_match:
            matched_terms += 1
            score += best_match

    required_matches = (
        len(terms)
        if is_sugar_negation
        else max(1, math.ceil(len(terms) * 0.6))
    )
    if matched_terms < required_matches:
        return 0.0, matched_terms, len(terms)

    for weight, value in fields:
        if normalized_query in value:
            score += weight * 2.0
            break
    return score, matched_terms, len(terms)


def _row_to_dict(row: Any) -> dict[str, Any]:
    return dict(row._mapping)


def get_product_by_id(db: Session, product_id: int) -> dict[str, Any] | None:
    query = text("""
        SELECT sp.MaSP, sp.TenSP, dm.TenDM AS DanhMuc,
               sp.MoTa, sp.ThuongHieu, sp.Anh, sp.DonViTinh,
               sp.GiaBan, sp.SoLuongTon, sp.HanSuDung
        FROM dbo.SanPham sp
        INNER JOIN dbo.DanhMuc dm ON dm.MaDM = sp.MaDM
        WHERE sp.MaSP = :product_id AND sp.TrangThai = 1
    """)
    row = db.execute(query, {"product_id": product_id}).mappings().first()
    return dict(row) if row else None


def get_products_by_ids(db: Session, product_ids: list[int]) -> list[dict[str, Any]]:
    valid_ids = list(
        dict.fromkeys(
            product_id
            for product_id in product_ids
            if isinstance(product_id, int)
            and not isinstance(product_id, bool)
            and product_id > 0
        )
    )[:30]
    if not valid_ids:
        return []

    placeholders = ", ".join(
        f":product_id_{index}" for index in range(len(valid_ids))
    )
    params = {
        f"product_id_{index}": product_id
        for index, product_id in enumerate(valid_ids)
    }
    rows = db.execute(
        text(f"""
            SELECT sp.MaSP, sp.TenSP, dm.TenDM AS DanhMuc,
                   sp.MoTa, sp.ThuongHieu, sp.Anh, sp.DonViTinh,
                   sp.GiaBan, sp.SoLuongTon, sp.HanSuDung
            FROM dbo.SanPham sp
            INNER JOIN dbo.DanhMuc dm ON dm.MaDM = sp.MaDM
            WHERE sp.TrangThai = 1 AND sp.MaSP IN ({placeholders})
        """),
        params,
    ).mappings().all()
    products_by_id = {int(row["MaSP"]): dict(row) for row in rows}
    return [
        products_by_id[product_id]
        for product_id in valid_ids
        if product_id in products_by_id
    ]


def get_product_statistics(
    db: Session,
    category: str | None = None,
) -> dict[str, int | str | None]:
    category_filter = ""
    params: dict[str, Any] = {}
    if category:
        category_filter = "AND dm.TenDM COLLATE Vietnamese_CI_AI LIKE :category"
        params["category"] = f"%{category.strip()}%"
    row = db.execute(
        text(f"""
            SELECT COUNT(*) AS total_products,
                   SUM(CASE WHEN sp.SoLuongTon > 0 THEN 1 ELSE 0 END) AS in_stock_products,
                   SUM(CASE WHEN sp.SoLuongTon = 0 THEN 1 ELSE 0 END) AS out_of_stock_products
            FROM dbo.SanPham sp
            INNER JOIN dbo.DanhMuc dm ON dm.MaDM = sp.MaDM
            WHERE sp.TrangThai = 1 {category_filter}
        """),
        params,
    ).mappings().one()
    return {
        "category": category,
        "total_products": int(row["total_products"] or 0),
        "in_stock_products": int(row["in_stock_products"] or 0),
        "out_of_stock_products": int(row["out_of_stock_products"] or 0),
    }


def get_low_stock_products(
    db: Session,
    threshold: int = 5,
    category: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    safe_threshold = min(max(threshold, 1), 100)
    safe_limit = min(max(limit, 1), 100)
    category_filter = ""
    params: dict[str, Any] = {"threshold": safe_threshold}
    if category:
        category_filter = "AND dm.TenDM COLLATE Vietnamese_CI_AI LIKE :category"
        params["category"] = f"%{category.strip()}%"
    query = text(f"""
        SELECT TOP {safe_limit} sp.MaSP, sp.TenSP, dm.TenDM AS DanhMuc,
               sp.MoTa, sp.ThuongHieu, sp.Anh, sp.DonViTinh,
               sp.GiaBan, sp.SoLuongTon, sp.HanSuDung
        FROM dbo.SanPham sp
        INNER JOIN dbo.DanhMuc dm ON dm.MaDM = sp.MaDM
        WHERE sp.TrangThai = 1 AND sp.SoLuongTon BETWEEN 1 AND :threshold
              {category_filter}
        ORDER BY sp.SoLuongTon ASC, sp.TenSP ASC
    """)
    return [_row_to_dict(row) for row in db.execute(query, params).fetchall()]


def list_categories(db: Session) -> list[dict[str, Any]]:
    query = text("""
        SELECT dm.MaDM, dm.TenDM, dm.MoTa,
               COUNT(CASE WHEN sp.TrangThai = 1 THEN sp.MaSP END) AS SoLuongSanPham
        FROM dbo.DanhMuc dm
        LEFT JOIN dbo.SanPham sp ON sp.MaDM = dm.MaDM
        WHERE dm.TrangThai = 1
        GROUP BY dm.MaDM, dm.TenDM, dm.MoTa
        ORDER BY dm.TenDM
    """)
    return [dict(row) for row in db.execute(query).mappings().all()]


def list_brands(db: Session) -> list[dict[str, Any]]:
    query = text("""
        SELECT LTRIM(RTRIM(sp.ThuongHieu)) AS ThuongHieu,
               COUNT(*) AS SoLuongSanPham
        FROM dbo.SanPham sp
        WHERE sp.TrangThai = 1
          AND NULLIF(LTRIM(RTRIM(sp.ThuongHieu)), '') IS NOT NULL
        GROUP BY LTRIM(RTRIM(sp.ThuongHieu))
        ORDER BY LTRIM(RTRIM(sp.ThuongHieu))
    """)
    return [dict(row) for row in db.execute(query).mappings().all()]


def get_product_filter_options(db: Session) -> dict[str, Any]:
    rows = db.execute(
        text("""
            WITH ActiveProductCounts AS (
                SELECT MaDM, COUNT(*) AS SoLuongSanPham
                FROM dbo.SanPham
                WHERE TrangThai = 1
                GROUP BY MaDM
            ),
            ActiveProductTotals AS (
                SELECT COUNT(*) AS total_products,
                       MIN(GiaBan) AS min_price,
                       MAX(GiaBan) AS max_price
                FROM dbo.SanPham
                WHERE TrangThai = 1
            )
            SELECT dm.MaDM, dm.TenDM, dm.MoTa,
                   COALESCE(counts.SoLuongSanPham, 0) AS SoLuongSanPham,
                   totals.total_products, totals.min_price, totals.max_price
            FROM dbo.DanhMuc dm
            CROSS JOIN ActiveProductTotals totals
            LEFT JOIN ActiveProductCounts counts ON counts.MaDM = dm.MaDM
            WHERE dm.TrangThai = 1
            ORDER BY dm.TenDM
        """)
    ).mappings().all()
    totals = rows[0] if rows else {
        "total_products": 0,
        "min_price": 0,
        "max_price": 0,
    }
    categories = [
        {
            "MaDM": row["MaDM"],
            "TenDM": row["TenDM"],
            "MoTa": row["MoTa"],
            "SoLuongSanPham": row["SoLuongSanPham"],
        }
        for row in rows
    ]
    return {
        "total_products": int(totals["total_products"] or 0),
        "min_price": int(totals["min_price"] or 0),
        "max_price": int(totals["max_price"] or 0),
        "categories": categories,
        "brands": list_brands(db),
    }


@track_latency("search.products")
def search_products(
    db: Session,
    keyword: str | None = None,
    category: str | None = None,
    brand: str | list[str] | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    in_stock_only: bool = False,
    out_of_stock_only: bool = False,
    limit: int = 50,
    sort_by: str = "name",
    descending: bool = False,
    offset: int = 0,
) -> list[dict[str, Any]]:
    conditions = ["sp.TrangThai = 1"]
    params: dict[str, Any] = {}
    safe_limit = min(max(limit, 1), 100)
    safe_offset = min(max(offset, 0), 1_000_000)
    if category:
        category_conditions = []
        normalized_category = _normalize_search_text(category)
        for index, alias in enumerate(CATEGORY_ALIASES.get(normalized_category, (category,))):
            param_name = f"category_{index}"
            category_conditions.append(f"dm.TenDM COLLATE Vietnamese_CI_AI LIKE :{param_name}")
            params[param_name] = f"%{alias}%"
        conditions.append("(" + " OR ".join(category_conditions) + ")")
    brands = [brand] if isinstance(brand, str) else (brand or [])
    brands = [item.strip() for item in brands if item and item.strip()]
    if brands:
        brand_conditions = []
        for index, value in enumerate(brands):
            param_name = f"brand_{index}"
            brand_conditions.append(
                f"sp.ThuongHieu COLLATE Vietnamese_CI_AI LIKE :{param_name}"
            )
            params[param_name] = f"%{value}%"
        conditions.append("(" + " OR ".join(brand_conditions) + ")")
    if min_price is not None:
        conditions.append("sp.GiaBan >= :min_price")
        params["min_price"] = min_price
    if max_price is not None:
        conditions.append("sp.GiaBan <= :max_price")
        params["max_price"] = max_price
    if in_stock_only and not out_of_stock_only:
        conditions.append("sp.SoLuongTon > 0")
    elif out_of_stock_only and not in_stock_only:
        conditions.append("sp.SoLuongTon = 0")

    query = text(f"""
        SELECT TOP {MAX_SEARCH_CANDIDATES} sp.MaSP, sp.TenSP, dm.TenDM AS DanhMuc,
               sp.MoTa, sp.ThuongHieu, sp.Anh, sp.DonViTinh,
               sp.GiaBan, sp.SoLuongTon, sp.HanSuDung
        FROM dbo.SanPham sp
        INNER JOIN dbo.DanhMuc dm ON dm.MaDM = sp.MaDM
        WHERE {' AND '.join(conditions)}
        ORDER BY sp.MaSP ASC
    """)
    products = [_row_to_dict(row) for row in db.execute(query, params).fetchall()]
    scored_products = []
    for product in products:
        score = _product_relevance(product, keyword)[0] if keyword else 0.0
        if keyword and score <= 0:
            continue
        scored_products.append((score, product))

    if sort_by == "relevance" and keyword:
        scored_products.sort(
            key=lambda item: (-item[0], _normalize_search_text(str(item[1].get("TenSP") or "")), int(item[1]["MaSP"]))
        )
    elif sort_by == "price":
        scored_products.sort(
            key=lambda item: (
                -Decimal(str(item[1].get("GiaBan") or 0)) if descending else Decimal(str(item[1].get("GiaBan") or 0)),
                _normalize_search_text(str(item[1].get("TenSP") or "")),
            )
        )
    elif sort_by == "stock":
        scored_products.sort(
            key=lambda item: (
                -int(item[1].get("SoLuongTon") or 0) if descending else int(item[1].get("SoLuongTon") or 0),
                _normalize_search_text(str(item[1].get("TenSP") or "")),
            )
        )
    else:
        scored_products.sort(
            key=lambda item: (
                _normalize_search_text(str(item[1].get("TenSP") or "")),
                int(item[1].get("MaSP") or 0),
            ),
            reverse=descending,
        )
    return [product for _, product in scored_products[safe_offset:safe_offset + safe_limit]]


@track_latency("search.products.verified_knowledge")
def search_products_by_verified_knowledge(
    db: Session,
    keyword: str | None,
    *,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Find catalog items by verified ingredients and attributes when names miss.

    This secondary lookup intentionally reads only fields whose verification
    metadata names them. It never promotes user supplied or otherwise unverified
    ingredient/nutrition notes into product matches.
    """
    terms = _search_tokens(keyword or "")
    if not terms:
        return []
    terms = terms[:5]
    safe_limit = min(max(limit, 1), 10)
    bind = db.get_bind()
    sqlite = bind.dialect.name == "sqlite"
    params: dict[str, Any] = {}
    conditions: list[str] = []
    for index, term in enumerate(terms):
        param = f"knowledge_term_{index}"
        params[param] = f"%{term}%"
        if sqlite:
            verified_table = "json_each(k.TruongDaXacMinhJson)"
            nested_nutrition = """
                EXISTS (
                    SELECT 1 FROM json_each(k.ThongTinDinhDuongJson) n
                    JOIN json_each(k.TruongDaXacMinhJson) v
                      ON v.value = 'nutrition.' || n.key
                    WHERE CAST(n.value AS TEXT) LIKE :{param} COLLATE NOCASE
                )
            """.format(param=param)
            nested_attributes = """
                EXISTS (
                    SELECT 1 FROM json_each(k.ThuocTinhDanhMucJson) a
                    JOIN json_each(k.TruongDaXacMinhJson) v
                      ON v.value = 'category_attributes.' || a.key
                    WHERE CAST(a.value AS TEXT) LIKE :{param} COLLATE NOCASE
                )
            """.format(param=param)
            verified_open = "json_each(k.TruongDaXacMinhJson) v"
            verified_value = "v.value"
            collation = "COLLATE NOCASE"
        else:
            nested_nutrition = """
                EXISTS (
                    SELECT 1 FROM OPENJSON(k.ThongTinDinhDuongJson) n
                    JOIN OPENJSON(k.TruongDaXacMinhJson) v
                      ON v.[value] = N'nutrition.' + n.[key]
                    WHERE CONVERT(NVARCHAR(2000), n.[value]) COLLATE Vietnamese_CI_AI LIKE :{param}
                )
            """.format(param=param)
            nested_attributes = """
                EXISTS (
                    SELECT 1 FROM OPENJSON(k.ThuocTinhDanhMucJson) a
                    JOIN OPENJSON(k.TruongDaXacMinhJson) v
                      ON v.[value] = N'category_attributes.' + a.[key]
                    WHERE CONVERT(NVARCHAR(2000), a.[value]) COLLATE Vietnamese_CI_AI LIKE :{param}
                )
            """.format(param=param)
            verified_open = "OPENJSON(k.TruongDaXacMinhJson) v"
            verified_value = "v.[value]"
            collation = "COLLATE Vietnamese_CI_AI"

        scalar_fields = (
            ("detailed_description", "MoTaChiTiet"),
            ("ingredients", "ThanhPhan"),
            ("flavor", "HuongVi"),
            ("uses", "CongDung"),
            ("target_users", "DoiTuongSuDung"),
            ("usage_instructions", "HuongDanSuDung"),
            ("storage_instructions", "CachBaoQuan"),
            ("packaging", "QuyCachDongGoi"),
            ("origin", "NguonGoc"),
            ("shelf_life_information", "ThongTinHanSuDung"),
        )
        scalar_checks = [
            f"(v.{verified_value.split('.')[-1]} = :knowledge_field_{index}_{field_index} "
            f"AND k.{column} {collation} LIKE :{param})"
            for field_index, (field, column) in enumerate(scalar_fields)
        ]
        for field_index, (field, _column) in enumerate(scalar_fields):
            params[f"knowledge_field_{index}_{field_index}"] = field
        conditions.append(
            "(EXISTS (SELECT 1 FROM " + verified_open + " WHERE "
            + " OR ".join(scalar_checks)
            + ") OR " + nested_nutrition + " OR " + nested_attributes + ")"
        )

    # Fetch enough candidates before Python removes rows whose verified value
    # lacks a usable source record. Applying the requested result limit here
    # could otherwise hide later, fully sourced matches.
    candidate_limit = max(50, safe_limit)
    top_clause = "" if sqlite else f"TOP {candidate_limit} "
    sqlite_limit = " LIMIT :result_limit" if sqlite else ""
    if sqlite:
        params["result_limit"] = candidate_limit
    query = text(f"""
        SELECT {top_clause}sp.MaSP, sp.TenSP, dm.TenDM AS DanhMuc,
               sp.MoTa, sp.ThuongHieu, sp.Anh, sp.DonViTinh,
               sp.GiaBan, sp.SoLuongTon, sp.HanSuDung
        FROM dbo.SanPham sp
        INNER JOIN dbo.DanhMuc dm ON dm.MaDM = sp.MaDM
        INNER JOIN dbo.ChiTietSanPham k ON k.MaSP = sp.MaSP
        WHERE sp.TrangThai = 1
          AND k.TrangThaiXacMinh IN ('partially_verified', 'verified')
          AND {' AND '.join(conditions)}
        ORDER BY sp.MaSP ASC{sqlite_limit}
    """)
    try:
        rows = db.execute(query, params).fetchall()
    except Exception as exc:
        logger.info("Verified product-knowledge search unavailable (%s)", type(exc).__name__)
        try:
            db.rollback()
        except Exception:
            pass
        return []
    products = [_row_to_dict(row) for row in rows]
    if not products:
        return []
    from .product_knowledge import enrich_products_with_knowledge

    products = enrich_products_with_knowledge(db, products)

    def verified_text(value: Any) -> str:
        if isinstance(value, dict):
            if "value" in value:
                return verified_text(value["value"])
            return " ".join(verified_text(item) for item in value.values())
        if isinstance(value, list):
            return " ".join(verified_text(item) for item in value)
        return _normalize_search_text(str(value)) if value is not None else ""

    results = []
    for product in products:
        fields = product.get("product_knowledge", {}).get("verified_fields", {})
        text_value = verified_text(fields)
        if all(term in text_value for term in terms):
            results.append(product)
    return results[:safe_limit]


def find_products_by_dataset_labels(db: Session, labels: list[str]) -> list[dict[str, Any]]:
    """Chỉ trả về sản phẩm có ánh xạ thật trong SQL Server."""
    if not labels:
        return []
    placeholders = ", ".join(f":label_{i}" for i in range(len(labels)))
    params = {f"label_{i}": label for i, label in enumerate(labels)}
    query = text(f"""
        SELECT DISTINCT TOP 50 sp.MaSP, sp.TenSP, dm.TenDM AS DanhMuc,
               sp.MoTa, sp.ThuongHieu, sp.Anh, sp.DonViTinh,
               sp.GiaBan, sp.SoLuongTon, sp.HanSuDung
        FROM dbo.SanPham sp
        INNER JOIN dbo.DanhMuc dm ON dm.MaDM = sp.MaDM
        INNER JOIN dbo.SanPhamAnh spa ON spa.MaSP = sp.MaSP
        WHERE sp.TrangThai = 1 AND spa.NhanDataset IN ({placeholders})
        ORDER BY sp.TenSP
    """)
    return [_row_to_dict(row) for row in db.execute(query, params).fetchall()]


def format_product_context(products: list[dict[str, Any]]) -> str:
    """Tạo dữ liệu có nguồn cho prompt; không tạo sản phẩm ngoài DB."""
    if not products:
        return "Không tìm thấy sản phẩm phù hợp trong cơ sở dữ liệu siêu thị."
    lines = []
    for product in products:
        stock = "còn hàng" if product["SoLuongTon"] > 0 else "hết hàng"
        lines.append(
            f"- {product['TenSP']} | danh mục: {product['DanhMuc']} | "
            f"thương hiệu: {product['ThuongHieu'] or 'chưa cập nhật'} | "
            f"giá: {product['GiaBan']} | {stock} | tồn: {product['SoLuongTon']}"
        )
    return "\n".join(lines)
