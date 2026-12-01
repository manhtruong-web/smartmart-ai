"""Import only source-backed product knowledge into the SQL Server knowledge table."""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT_PATH = PROJECT_ROOT / "backend" / "knowledge" / "products_knowledge.json"
sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import text

from backend.app.database import engine


_SUPPORTED_SOURCE_TYPES = {
    "official_manufacturer",
    "official_government",
    "official_regulator",
    "product_label",
}


def _normalized(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value.casefold())
    without_marks = "".join(
        character
        for character in decomposed
        if unicodedata.category(character) != "Mn"
    )
    return re.sub(r"\s+", " ", without_marks.replace("đ", "d")).strip()


def _usable_value(value: Any) -> bool:
    if isinstance(value, str):
        normalized = _normalized(value)
        return bool(normalized) and not (
            normalized.startswith("chua co du lieu xac minh")
            or normalized.startswith("chua xac minh")
            or normalized in {"unknown", "not verified", "n/a", "na"}
        )
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _valid_source(source: dict[str, Any]) -> dict[str, str] | None:
    source_type = source.get("loai_nguon")
    name = source.get("ten_nguon")
    reference = source.get("url")
    if not isinstance(source_type, str) or source_type not in _SUPPORTED_SOURCE_TYPES:
        return None
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(reference, str) or len(reference) > 500:
        return None
    parsed = urlsplit(reference.strip())
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return {
        "ten_nguon": name.strip()[:160],
        "tham_chieu": reference.strip(),
    }


def build_verified_payload(product: dict[str, Any]) -> dict[str, Any] | None:
    """Map explicitly cited fields to the runtime SQL knowledge schema."""
    product_id = product.get("ma_san_pham")
    name = product.get("ten_san_pham") or product.get("ten_goc")
    if (
        not isinstance(product_id, int)
        or isinstance(product_id, bool)
        or product_id <= 0
        or not isinstance(name, str)
        or not name.strip()
    ):
        raise ValueError("Each product needs a positive ID and catalog name.")

    sources = product.get("du_lieu_tham_khao")
    if not isinstance(sources, list):
        return None

    ingredients = None
    nutrition: dict[str, Any] = {}
    attributes: dict[str, Any] = {}
    verified_fields: set[str] = set()
    field_sources: dict[str, dict[str, str]] = {}

    for source in sources:
        if not isinstance(source, dict):
            continue
        labels = source.get("noi_dung_xac_minh")
        if not isinstance(labels, list):
            continue
        normalized_labels = {
            _normalized(label)
            for label in labels
            if isinstance(label, str)
        }
        source_fields = {
            label
            for label in normalized_labels
            if label
            in {
                "thanh phan",
                "gia tri dinh duong",
                "dac diem noi bat",
                "dung tich",
            }
        }
        if not source_fields:
            continue

        citation = _valid_source(source)
        if citation is None:
            raise ValueError(
                f"Product {product_id} has a supported claim without a valid trusted HTTPS source."
            )

        if "thanh phan" in source_fields:
            value = product.get("thanh_phan")
            if _usable_value(value):
                ingredients = str(value).strip()
                verified_fields.add("ingredients")
                field_sources["ingredients"] = citation

        if "gia tri dinh duong" in source_fields:
            values = product.get("thong_tin_dinh_duong")
            if isinstance(values, dict):
                for key, value in values.items():
                    if not isinstance(key, str) or not key or not _usable_value(value):
                        continue
                    nutrition[key] = value
                    field_name = f"nutrition.{key}"
                    verified_fields.add(field_name)
                    field_sources[field_name] = citation

        if "dac diem noi bat" in source_fields:
            value = product.get("dac_diem_noi_bat")
            if _usable_value(value):
                attributes["highlights"] = str(value).strip()
                field_name = "category_attributes.highlights"
                verified_fields.add(field_name)
                field_sources[field_name] = citation

        if "dung tich" in source_fields:
            match = re.search(
                r"(?<![a-z0-9])\d+(?:[.,]\d+)?\s?(?:ml|l)(?![a-z])",
                name,
                re.IGNORECASE,
            )
            if match:
                attributes["volume"] = re.sub(r"\s+", "", match.group(0)).upper()
                field_name = "category_attributes.volume"
                verified_fields.add(field_name)
                field_sources[field_name] = citation

    if not verified_fields:
        return None
    return {
        "product_id": product_id,
        "name": name.strip(),
        "ingredients": ingredients,
        "nutrition": nutrition,
        "attributes": attributes,
        "verified_fields": sorted(verified_fields),
        "sources": field_sources,
    }


def load_products(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Product knowledge JSON must contain a list.")
    if not all(isinstance(item, dict) for item in data):
        raise ValueError("Every product knowledge entry must be an object.")
    ids = [item.get("ma_san_pham") for item in data]
    if any(
        not isinstance(product_id, int)
        or isinstance(product_id, bool)
        or product_id <= 0
        for product_id in ids
    ):
        raise ValueError("Every product must have a positive integer ID.")
    if len(ids) != len(set(ids)):
        raise ValueError("Product knowledge JSON contains duplicate product IDs.")
    return data


def _json_object(raw_value: Any, *, product_id: int, field: str) -> dict[str, Any]:
    if raw_value is None:
        return {}
    try:
        value = json.loads(raw_value) if isinstance(raw_value, str) else raw_value
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Product {product_id} has invalid {field} JSON."
        ) from exc
    if not isinstance(value, dict):
        raise ValueError(f"Product {product_id} has invalid {field} JSON.")
    return value


def _apply_payload(connection: Any, payload: dict[str, Any]) -> None:
    product_id = payload["product_id"]
    row = connection.execute(
        text("""
            SELECT ThanhPhan, ThongTinDinhDuongJson, ThuocTinhDanhMucJson,
                   TruongDaXacMinhJson, NguonDuLieuJson, TrangThaiXacMinh
            FROM dbo.ChiTietSanPham
            WHERE MaSP = :product_id
        """),
        {"product_id": product_id},
    ).mappings().first()
    if row is None:
        connection.execute(
            text("INSERT INTO dbo.ChiTietSanPham (MaSP) VALUES (:product_id)"),
            {"product_id": product_id},
        )
        row = connection.execute(
            text("""
                SELECT ThanhPhan, ThongTinDinhDuongJson, ThuocTinhDanhMucJson,
                       TruongDaXacMinhJson, NguonDuLieuJson, TrangThaiXacMinh
                FROM dbo.ChiTietSanPham
                WHERE MaSP = :product_id
            """),
            {"product_id": product_id},
        ).mappings().one()

    try:
        current_verified_value = row["TruongDaXacMinhJson"]
        current_verified = (
            json.loads(current_verified_value)
            if isinstance(current_verified_value, str)
            else current_verified_value
        )
        if not isinstance(current_verified, list):
            raise ValueError
    except (TypeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(
            f"Product {product_id} has invalid verification metadata."
        ) from exc

    current_sources = _json_object(
        row["NguonDuLieuJson"],
        product_id=product_id,
        field="NguonDuLieuJson",
    )
    for field in payload["verified_fields"]:
        old_source = current_sources.get(field)
        new_source = payload["sources"][field]
        if field in current_verified and old_source != new_source:
            raise ValueError(
                f"Product {product_id} field {field} is already verified from another source."
            )

    nutrition = _json_object(
        row["ThongTinDinhDuongJson"],
        product_id=product_id,
        field="ThongTinDinhDuongJson",
    )
    nutrition.update(payload["nutrition"])
    attributes = _json_object(
        row["ThuocTinhDanhMucJson"],
        product_id=product_id,
        field="ThuocTinhDanhMucJson",
    )
    attributes.update(payload["attributes"])
    verified = sorted(set(current_verified).union(payload["verified_fields"]))
    current_sources.update(payload["sources"])
    status = (
        "verified"
        if row["TrangThaiXacMinh"] == "verified"
        else "partially_verified"
    )

    connection.execute(
        text("""
            UPDATE dbo.ChiTietSanPham
            SET ThanhPhan = COALESCE(:ingredients, ThanhPhan),
                ThongTinDinhDuongJson = :nutrition,
                ThuocTinhDanhMucJson = :attributes,
                TruongDaXacMinhJson = :verified_fields,
                NguonDuLieuJson = :sources,
                TrangThaiXacMinh = :status,
                NgayXacMinh = COALESCE(NgayXacMinh, SYSDATETIME()),
                NgayCapNhat = SYSDATETIME()
            WHERE MaSP = :product_id
        """),
        {
            "product_id": product_id,
            "ingredients": payload["ingredients"],
            "nutrition": json.dumps(nutrition, ensure_ascii=False, allow_nan=False),
            "attributes": json.dumps(attributes, ensure_ascii=False, allow_nan=False),
            "verified_fields": json.dumps(verified, ensure_ascii=False),
            "sources": json.dumps(current_sources, ensure_ascii=False, allow_nan=False),
            "status": status,
        },
    )


def sync_file(path: Path, *, apply: bool = False) -> dict[str, int | str]:
    if engine is None or engine.dialect.name != "mssql":
        raise RuntimeError("Product knowledge import requires the configured SQL Server.")

    products = load_products(path)
    with engine.begin() as connection:
        database_name = connection.execute(text("SELECT DB_NAME()")).scalar()
        if database_name != "SmartMartAI":
            raise RuntimeError("Refusing to import outside the SmartMartAI database.")
        table_exists = connection.execute(
            text(
                "SELECT CASE WHEN OBJECT_ID(N'dbo.ChiTietSanPham', N'U') "
                "IS NULL THEN 0 ELSE 1 END"
            )
        ).scalar()
        if not table_exists:
            raise RuntimeError(
                "dbo.ChiTietSanPham is missing; apply migration 003 before importing."
            )

        catalog_rows = connection.execute(
            text("SELECT MaSP, TenSP FROM dbo.SanPham WHERE TrangThai = 1")
        ).mappings().all()
        catalog = {int(row["MaSP"]): str(row["TenSP"]).strip() for row in catalog_rows}
        payloads = []
        for product in products:
            product_id = product.get("ma_san_pham")
            if not isinstance(product_id, int) or isinstance(product_id, bool):
                raise ValueError("Every product must have an integer ma_san_pham.")
            catalog_name = catalog.get(product_id)
            product_name = str(
                product.get("ten_san_pham") or product.get("ten_goc") or ""
            ).strip()
            if catalog_name is None or product_name != catalog_name:
                raise ValueError(
                    f"Product {product_id} does not match the active SQL catalog."
                )
            payload = build_verified_payload(product)
            if payload is not None:
                payloads.append(payload)

        if apply:
            for payload in payloads:
                _apply_payload(connection, payload)

    return {
        "mode": "applied" if apply else "dry_run",
        "json_products": len(products),
        "source_backed_products": len(payloads),
        "verified_fields": sum(len(item["verified_fields"]) for item in payloads),
    }


def load_supplied_product_files(
    json_path: Path,
    csv_path: Path,
) -> list[dict[str, Any]]:
    data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError("The supplied product JSON must contain a list of objects.")

    def index_rows(rows: list[dict[str, Any]], source_name: str) -> dict[int, dict[str, Any]]:
        indexed: dict[int, dict[str, Any]] = {}
        for row in rows:
            raw_id = row.get("MaSP")
            try:
                product_id = int(raw_id)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{source_name} contains an invalid MaSP.") from exc
            if product_id <= 0 or product_id in indexed:
                raise ValueError(f"{source_name} contains an invalid or duplicate MaSP.")
            indexed[product_id] = row
        return indexed

    json_by_id = index_rows(data, json_path.name)
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or not {"MaSP", "TenSP"}.issubset(reader.fieldnames):
            raise ValueError("The supplied CSV must include MaSP and TenSP columns.")
        csv_by_id = index_rows(list(reader), csv_path.name)
    if set(json_by_id) != set(csv_by_id):
        raise ValueError("JSON and CSV product IDs do not match.")

    imported: list[dict[str, Any]] = []
    for product_id in sorted(json_by_id):
        json_product = json_by_id[product_id]
        csv_product = csv_by_id[product_id]
        name = str(json_product.get("TenSP") or "").strip()
        if not name or name != str(csv_product.get("TenSP") or "").strip():
            raise ValueError(f"Product {product_id} does not match between JSON and CSV.")

        source_text = str(json_product.get("NguonDuLieu") or "").strip()
        url_match = re.search(r"https://\S+", source_text)
        if not url_match:
            raise ValueError(f"Product {product_id} has no HTTPS source reference.")
        url = url_match.group(0).rstrip(".,;)")
        if not urlsplit(url).netloc:
            raise ValueError(f"Product {product_id} has an invalid source URL.")
        source_label = source_text.replace(url_match.group(0), "").strip(" -:;–")
        citation = {
            "ten_nguon": f"Tệp SmartMart cung cấp; {source_label}"[:160],
            "tham_chieu": f"{json_path.name}; {csv_path.name}; {url}"[:500],
        }

        def text_value(field: str) -> str | None:
            value = csv_product.get(field)
            if value is None:
                return None
            value = str(value).strip()
            return value[:2000] if value else None

        nutrition_note = text_value("ThongTinDinhDuong")
        attributes = {"weight": text_value("KhoiLuong")}
        attributes = {key: value for key, value in attributes.items() if value}
        provided_fields: dict[str, Any] = {}
        for field, column in (
            ("ingredients", "ThanhPhan"),
            ("uses", "CongDung"),
            ("usage_instructions", "HuongDanSuDung"),
            ("storage_instructions", "HuongDanBaoQuan"),
            ("shelf_life_information", "HanSuDung"),
        ):
            value = text_value(column)
            if value:
                provided_fields[field] = {"value": value, "source": citation}
        if nutrition_note:
            provided_fields["nutrition"] = {
                "provided_note": {"value": nutrition_note, "source": citation}
            }
        if attributes:
            provided_fields["category_attributes"] = {
                key: {"value": value, "source": citation}
                for key, value in attributes.items()
            }

        imported.append(
            {
                "product_id": product_id,
                "name": name,
                "provided_fields": provided_fields,
                "file_claimed_verified": json_product.get("TrangThaiXacMinh") is True,
            }
        )
    return imported


def _supplied_row_updates(
    row: Any,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], int, int]:
    product_id = payload["product_id"]
    if row is None:
        row_values: dict[str, Any] = {}
        verified_fields: list[str] = []
        current_sources: dict[str, Any] = {}
    else:
        row_values = dict(row)
        if row_values.get("TrangThaiXacMinh") == "rejected":
            return {}, 0, len(payload["provided_fields"])
        try:
            verified_fields = json.loads(row_values["TruongDaXacMinhJson"] or "[]")
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Product {product_id} has invalid verification metadata.") from exc
        if not isinstance(verified_fields, list):
            raise ValueError(f"Product {product_id} has invalid verification metadata.")
        current_sources = _json_object(
            row_values["NguonDuLieuJson"],
            product_id=product_id,
            field="NguonDuLieuJson",
        )

    updates: dict[str, Any] = {}
    source_updates: dict[str, Any] = {}
    written = 0
    preserved = 0

    def add_scalar(field: str, column: str, item: dict[str, Any] | None) -> None:
        nonlocal written, preserved
        if not item or field in verified_fields:
            return
        value = item["value"]
        current = row_values.get(column)
        if current is None or (isinstance(current, str) and not current.strip()):
            updates[column] = value
            source_updates[field] = item["source"]
            written += 1
        elif str(current).strip() == str(value).strip():
            if field not in current_sources:
                source_updates[field] = item["source"]
            preserved += 1
        else:
            preserved += 1

    scalar_columns = {
        "ingredients": "ThanhPhan",
        "uses": "CongDung",
        "usage_instructions": "HuongDanSuDung",
        "storage_instructions": "CachBaoQuan",
        "shelf_life_information": "ThongTinHanSuDung",
    }
    provided = payload["provided_fields"]
    for field, column in scalar_columns.items():
        add_scalar(field, column, provided.get(field))

    nutrition = _json_object(
        row_values.get("ThongTinDinhDuongJson"),
        product_id=product_id,
        field="ThongTinDinhDuongJson",
    )
    nutrition_update = False
    for key, item in provided.get("nutrition", {}).items():
        field = f"nutrition.{key}"
        if field in verified_fields:
            continue
        current = nutrition.get(key)
        if current is None:
            nutrition[key] = item["value"]
            source_updates[field] = item["source"]
            written += 1
            nutrition_update = True
        elif str(current).strip() == str(item["value"]).strip():
            if field not in current_sources:
                source_updates[field] = item["source"]
            preserved += 1
        else:
            preserved += 1
    if nutrition_update:
        updates["ThongTinDinhDuongJson"] = json.dumps(
            nutrition,
            ensure_ascii=False,
            allow_nan=False,
        )

    attributes = _json_object(
        row_values.get("ThuocTinhDanhMucJson"),
        product_id=product_id,
        field="ThuocTinhDanhMucJson",
    )
    attributes_update = False
    for key, item in provided.get("category_attributes", {}).items():
        field = f"category_attributes.{key}"
        if field in verified_fields:
            continue
        current = attributes.get(key)
        if current is None:
            attributes[key] = item["value"]
            source_updates[field] = item["source"]
            written += 1
            attributes_update = True
        elif str(current).strip() == str(item["value"]).strip():
            if field not in current_sources:
                source_updates[field] = item["source"]
            preserved += 1
        else:
            preserved += 1
    if attributes_update:
        updates["ThuocTinhDanhMucJson"] = json.dumps(
            attributes,
            ensure_ascii=False,
            allow_nan=False,
        )

    if source_updates:
        current_sources.update(source_updates)
        updates["NguonDuLieuJson"] = json.dumps(
            current_sources,
            ensure_ascii=False,
            allow_nan=False,
        )
    return updates, written, preserved


def sync_supplied_files(
    json_path: Path,
    csv_path: Path,
    *,
    apply: bool = False,
) -> dict[str, int | str]:
    if engine is None or engine.dialect.name != "mssql":
        raise RuntimeError("Product knowledge import requires the configured SQL Server.")
    products = load_supplied_product_files(json_path, csv_path)
    with engine.begin() as connection:
        if connection.execute(text("SELECT DB_NAME()")).scalar() != "SmartMartAI":
            raise RuntimeError("Refusing to import outside the SmartMartAI database.")
        if not connection.execute(
            text(
                "SELECT CASE WHEN OBJECT_ID(N'dbo.ChiTietSanPham', N'U') "
                "IS NULL THEN 0 ELSE 1 END"
            )
        ).scalar():
            raise RuntimeError("dbo.ChiTietSanPham is missing; apply migration 003 first.")

        catalog_rows = connection.execute(
            text("SELECT MaSP, TenSP FROM dbo.SanPham WHERE TrangThai = 1")
        ).mappings().all()
        catalog = {int(row["MaSP"]): str(row["TenSP"]).strip() for row in catalog_rows}
        if set(catalog) != {item["product_id"] for item in products}:
            raise ValueError("Supplied files must match the complete active SQL catalog.")

        written = 0
        preserved = 0
        for product in products:
            product_id = product["product_id"]
            if catalog[product_id] != product["name"]:
                raise ValueError(f"Product {product_id} does not match the active SQL catalog.")
            row = connection.execute(
                text("""
                    SELECT ThanhPhan, CongDung, HuongDanSuDung, CachBaoQuan,
                           ThongTinHanSuDung, ThongTinDinhDuongJson,
                           ThuocTinhDanhMucJson, TruongDaXacMinhJson,
                           NguonDuLieuJson, TrangThaiXacMinh
                    FROM dbo.ChiTietSanPham
                    WHERE MaSP = :product_id
                """),
                {"product_id": product_id},
            ).mappings().first()
            if row is None:
                if apply:
                    connection.execute(
                        text("INSERT INTO dbo.ChiTietSanPham (MaSP) VALUES (:product_id)"),
                        {"product_id": product_id},
                    )
                row = {
                    "ThanhPhan": None,
                    "CongDung": None,
                    "HuongDanSuDung": None,
                    "CachBaoQuan": None,
                    "ThongTinHanSuDung": None,
                    "ThongTinDinhDuongJson": None,
                    "ThuocTinhDanhMucJson": None,
                    "TruongDaXacMinhJson": "[]",
                    "NguonDuLieuJson": "{}",
                    "TrangThaiXacMinh": "unverified",
                }
            updates, product_written, product_preserved = _supplied_row_updates(
                row,
                product,
            )
            written += product_written
            preserved += product_preserved
            if apply and updates:
                assignments = ", ".join(f"{column} = :{column}" for column in updates)
                connection.execute(
                    text(
                        f"UPDATE dbo.ChiTietSanPham SET {assignments}, "
                        "NgayCapNhat = SYSDATETIME() WHERE MaSP = :product_id"
                    ),
                    {**updates, "product_id": product_id},
                )

    return {
        "mode": "applied" if apply else "dry_run",
        "json_products": len(products),
        "csv_products": len(products),
        "matched_products": len(products),
        "written_fields": written,
        "preserved_existing_fields": preserved,
        "file_claimed_verified_products": sum(
            bool(item["file_claimed_verified"]) for item in products
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, default=DEFAULT_INPUT_PATH)
    parser.add_argument(
        "--csv",
        type=Path,
        help="Also load the supplied CSV, matching products by MaSP and preserving SQL catalog fields.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write only source-backed fields to dbo.ChiTietSanPham",
    )
    args = parser.parse_args()
    result = (
        sync_supplied_files(args.file, args.csv, apply=args.apply)
        if args.csv
        else sync_file(args.file, apply=args.apply)
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
