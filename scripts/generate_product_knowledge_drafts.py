"""Generate non-chatbot editorial drafts from the live SmartMart catalog."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import text

from backend.app.database import engine


EXPECTED_PRODUCT_COUNT = 200
OUTPUT_PATH = PROJECT_ROOT / "backend" / "knowledge" / "product_knowledge_drafts.json"

CATEGORY_ATTRIBUTES = {
    "Sữa và chế phẩm từ sữa": (
        "flavor",
        "ingredients",
        "nutrition",
        "sugar_content",
        "fat_content",
        "calcium_content",
        "uses",
        "target_users",
        "volume_and_packaging",
        "official_shelf_life",
        "storage_instructions",
    ),
    "Đồ uống": (
        "ingredients",
        "flavor",
        "sweetness",
        "sugar_content",
        "volume",
        "uses",
        "brand",
        "target_users",
        "official_shelf_life",
        "storage_instructions",
    ),
    "Rau củ": (
        "identifying_features",
        "freshness",
        "origin",
        "nutrition",
        "food_preparation_uses",
        "preparation_methods",
        "storage_instructions",
        "season",
        "ripeness",
        "flavor",
    ),
    "Trái cây": (
        "identifying_features",
        "ripeness",
        "sweetness",
        "flavor",
        "origin",
        "nutrition",
        "nutritional_uses",
        "size_and_weight",
        "storage_instructions",
        "season",
        "freshness",
    ),
    "Thịt và thủy sản": (
        "meat_or_fish_type",
        "identifying_features",
        "nutrition",
        "lean_and_fat_profile",
        "flavor",
        "preparation_methods",
        "storage_instructions",
        "official_shelf_life",
        "food_safety",
    ),
    "Bánh kẹo": (
        "flavor",
        "ingredients",
        "sweetness",
        "sugar_content",
        "calories",
        "weight",
        "brand",
        "target_users",
        "packaging",
        "official_shelf_life",
    ),
    "Gia vị": (
        "ingredients",
        "flavor",
        "saltiness",
        "spiciness",
        "official_concentration",
        "uses",
        "usage_instructions",
        "brand",
        "volume_and_weight",
        "official_shelf_life",
        "storage_instructions",
    ),
    "Thực phẩm khô": (
        "ingredients",
        "origin",
        "nutrition",
        "flavor",
        "dryness",
        "preparation_methods",
        "storage_duration",
        "weight",
        "official_shelf_life",
    ),
    "Hóa mỹ phẩm": (
        "ingredients",
        "uses",
        "fragrance",
        "volume_and_weight",
        "suitable_skin_or_hair_type",
        "target_users",
        "brand",
        "origin",
        "usage_instructions",
        "official_shelf_life",
        "safety_notes",
    ),
    "Đồ gia dụng": (
        "material",
        "dimensions",
        "color",
        "uses",
        "durability",
        "features",
        "usage_instructions",
        "brand",
        "origin",
    ),
}


def build_draft(product: dict[str, Any]) -> dict[str, Any]:
    category = product["DanhMuc"]
    if category not in CATEGORY_ATTRIBUTES:
        raise ValueError(f"Unrecognized product category for MaSP={product['MaSP']}.")

    product_name = str(product["TenSP"]).strip()
    brand = str(product.get("ThuongHieu") or "").strip() or None
    description = str(product.get("MoTa") or "").strip() or None
    unit = str(product.get("DonViTinh") or "").strip() or None

    known_items = [
        f"tên sản phẩm: {product_name}",
        f"danh mục: {category}",
    ]
    if brand:
        known_items.append(f"thương hiệu ghi trong catalog: {brand}")
    if description:
        known_items.append(f"mô tả catalog: “{description}”")
    if unit:
        known_items.append(f"đơn vị bán ghi trong catalog: {unit}")

    return {
        "ma_san_pham": int(product["MaSP"]),
        "ten_san_pham": product_name,
        "danh_muc": category,
        "thuong_hieu_catalog": brand,
        "mo_ta_catalog": description,
        "don_vi_ban_catalog": unit,
        "mo_ta_nhap_ban": (
            "Bản nháp biên tập từ dữ liệu catalog hiện có: "
            + "; ".join(known_items)
            + ". Chưa được xác minh độc lập."
        ),
        "thong_tin_chi_tiet": {
            "mo_ta_chi_tiet": None,
            "thanh_phan": None,
            "huong_vi": None,
            "thong_tin_dinh_duong": None,
            "cong_dung": None,
            "doi_tuong_su_dung": None,
            "huong_dan_su_dung": None,
            "cach_bao_quan": None,
            "quy_cach_dong_goi": None,
            "nguon_goc": None,
            "thong_tin_han_su_dung": None,
            "thuoc_tinh_danh_muc": {
                field: None for field in CATEGORY_ATTRIBUTES[category]
            },
        },
        "nguon_du_lieu": ["dbo.SanPham", "dbo.DanhMuc"],
        "trang_thai_xac_minh": "unverified_draft",
        "chatbot_usable": False,
    }


def load_catalog() -> list[dict[str, Any]]:
    if engine is None:
        raise RuntimeError("DATABASE_URL is not configured.")
    with engine.connect() as connection:
        rows = connection.execute(
            text("""
                SELECT sp.MaSP, sp.TenSP, dm.TenDM AS DanhMuc,
                       sp.ThuongHieu, sp.MoTa, sp.DonViTinh
                FROM dbo.SanPham AS sp
                INNER JOIN dbo.DanhMuc AS dm ON dm.MaDM = sp.MaDM
                WHERE sp.TrangThai = 1
                ORDER BY sp.MaSP
            """)
        ).mappings().all()
    return [dict(row) for row in rows]


def generate(output_path: Path, *, overwrite: bool = False) -> dict[str, Any]:
    if output_path.exists() and not overwrite:
        raise FileExistsError(
            f"{output_path} exists; pass --overwrite only if replacing the draft file is intended."
        )

    products = load_catalog()
    if len(products) != EXPECTED_PRODUCT_COUNT:
        raise RuntimeError(
            f"Expected {EXPECTED_PRODUCT_COUNT} active catalog products; found {len(products)}."
        )
    product_ids = [int(product["MaSP"]) for product in products]
    if len(set(product_ids)) != EXPECTED_PRODUCT_COUNT:
        raise RuntimeError("Catalog contains duplicate MaSP values.")

    drafts = [build_draft(product) for product in products]
    category_counts = Counter(draft["danh_muc"] for draft in drafts)
    if len(category_counts) != 10 or any(count != 20 for count in category_counts.values()):
        raise RuntimeError("Expected 10 catalog categories with 20 products each.")

    document = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_database": "SmartMartAI",
        "source_tables": ["dbo.SanPham", "dbo.DanhMuc"],
        "product_count": len(drafts),
        "category_counts": dict(sorted(category_counts.items())),
        "verification_policy": (
            "Editorial drafts only. Unsupported product properties are null. "
            "Do not import these drafts into the chatbot knowledge context."
        ),
        "products": drafts,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return document


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace the generated draft file if it already exists.",
    )
    args = parser.parse_args()
    document = generate(OUTPUT_PATH, overwrite=args.overwrite)
    print(f"Generated {document['product_count']} unverified drafts.")
    print(f"Output: {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
