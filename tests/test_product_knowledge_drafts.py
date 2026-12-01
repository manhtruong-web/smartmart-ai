from __future__ import annotations

import unittest

from scripts.generate_product_knowledge_drafts import build_draft


class ProductKnowledgeDraftTests(unittest.TestCase):
    def test_draft_uses_only_catalog_text_and_keeps_unknown_facts_empty(self) -> None:
        draft = build_draft(
            {
                "MaSP": 2,
                "TenSP": "Sữa tươi Vinamilk không đường 1L",
                "DanhMuc": "Sữa và chế phẩm từ sữa",
                "ThuongHieu": "Vinamilk",
                "MoTa": "Sữa tươi tiệt trùng không đường.",
                "DonViTinh": "Hộp",
                "GiaBan": 35000,
                "SoLuongTon": 45,
                "HanSuDung": "2027-01-01",
            }
        )

        self.assertIn("Sữa tươi tiệt trùng không đường.", draft["mo_ta_nhap_ban"])
        self.assertEqual(draft["trang_thai_xac_minh"], "unverified_draft")
        self.assertFalse(draft["chatbot_usable"])
        self.assertIsNone(draft["thong_tin_chi_tiet"]["thanh_phan"])
        self.assertIsNone(draft["thong_tin_chi_tiet"]["thong_tin_dinh_duong"])
        self.assertTrue(
            all(
                value is None
                for value in draft["thong_tin_chi_tiet"]["thuoc_tinh_danh_muc"].values()
            )
        )
        self.assertNotIn("GiaBan", draft)
        self.assertNotIn("SoLuongTon", draft)
        self.assertNotIn("HanSuDung", draft)

    def test_unknown_catalog_categories_fail_explicitly(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unrecognized product category"):
            build_draft(
                {
                    "MaSP": 999,
                    "TenSP": "Unknown product",
                    "DanhMuc": "Unknown category",
                    "DonViTinh": "Each",
                }
            )


if __name__ == "__main__":
    unittest.main()
